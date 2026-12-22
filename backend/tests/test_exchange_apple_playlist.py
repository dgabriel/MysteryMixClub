"""Apple Music library playlists for person-to-person mystery mixes
(MysteryMixClub-ucsmr6.8.3). Apple is mocked with httpx.MockTransport."""

import json

import httpx
import pytest
from sqlalchemy import select

from app.models.exchange import AppleDirectMixPlaylist, DirectMix, DirectMixTrack
from app.services.apple_music_client import get_apple_music_client
from tests.test_apple_music import _client
from tests.test_mix_exchange import _auth, _thread, _user


@pytest.fixture
def mix_exchange_enabled() -> bool:
    return True


class _Apple:
    """Answers catalog lookups from an ISRC map and records playlist creation."""

    def __init__(self, catalog: dict[str, str], *, create_status: int = 201):
        self.catalog = catalog
        self.create_status = create_status
        self.created: dict | None = None
        self.looked_up: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/me/storefront"):
            return httpx.Response(200, json={"data": [{"id": "gb"}]})
        if "/catalog/" in path and path.endswith("/songs"):
            isrc = request.url.params["filter[isrc]"]
            self.looked_up.append(isrc)
            song = self.catalog.get(isrc)
            data = [{"id": song, "attributes": {"name": "t", "artistName": "a"}}] if song else []
            return httpx.Response(200, json={"data": data})
        if path.endswith("/me/library/playlists"):
            if self.create_status != 201:
                return httpx.Response(self.create_status)
            self.created = json.loads(request.content)
            return httpx.Response(201, json={"data": [{"id": "p.MIX"}]})
        return httpx.Response(404)


@pytest.fixture
def apple(client):
    fake = _Apple({"I-A": "s.a", "I-C": "s.c"})
    client._transport.app.dependency_overrides[get_apple_music_client] = lambda: _client(fake)
    return fake


async def _mix(db_session, isrcs: list[str | None]):
    ann = await _user(db_session, "ann@example.com", name="Ann")
    bo = await _user(db_session, "bo@example.com", name="Bo")
    mix = DirectMix(
        thread_id=(await _thread(db_session, ann, bo)).id,
        sender_id=ann.id,
        recipient_id=bo.id,
        recipient_email=bo.email,
        theme="rainy sunday",
    )
    db_session.add(mix)
    await db_session.flush()
    for i, isrc in enumerate(isrcs):
        db_session.add(
            DirectMixTrack(
                direct_mix_id=mix.id,
                position=i,
                isrc=isrc,
                source_key=None if isrc else f"bandcamp:{i}",
                title=f"t{i}",
                artist="a",
            )
        )
    await db_session.commit()
    return ann, bo, str(mix.id)


def _build(mix_id: str) -> str:
    return f"/api/v1/exchange/mixes/{mix_id}/apple-playlist"


async def test_builds_into_the_callers_library_in_the_senders_order(client, db_session, apple):
    ann, bo, mix_id = await _mix(db_session, ["I-C", "I-GONE", None, "I-A"])

    res = await client.post(_build(mix_id), json={"music_user_token": "mut"}, headers=_auth(bo))

    assert res.status_code == 200, res.text
    assert res.json() == {
        "url": "https://music.apple.com/library/playlist/p.MIX",
        "name": "MysteryMixClub: rainy sunday",
        "track_count": 2,
    }
    # The Bandcamp-only song is never looked up; the rest keep the sender's order.
    assert apple.looked_up == ["I-C", "I-GONE", "I-A"]
    assert [t["id"] for t in apple.created["relationships"]["tracks"]["data"]] == ["s.c", "s.a"]
    assert "Ann" not in json.dumps(apple.created) and "Bo" not in json.dumps(apple.created)


async def test_the_copy_is_the_viewers_own(client, db_session, apple):
    ann, bo, mix_id = await _mix(db_session, ["I-A"])
    await client.post(_build(mix_id), json={"music_user_token": "mut"}, headers=_auth(bo))

    url = f"/api/v1/exchange/mixes/{mix_id}"
    mine = (await client.get(url, headers=_auth(bo))).json()["apple_playlist"]
    assert mine == {
        "url": "https://music.apple.com/library/playlist/p.MIX",
        "name": "MysteryMixClub: rainy sunday",
        "track_count": 1,
    }
    assert (await client.get(url, headers=_auth(ann))).json()["apple_playlist"] is None


async def test_building_again_replaces_the_record(client, db_session, apple):
    _ann, bo, mix_id = await _mix(db_session, ["I-A"])
    for _ in range(2):
        res = await client.post(_build(mix_id), json={"music_user_token": "mut"}, headers=_auth(bo))
        assert res.status_code == 200
    assert len((await db_session.scalars(select(AppleDirectMixPlaylist))).all()) == 1


async def test_nothing_on_apple_creates_nothing(client, db_session, apple):
    _ann, bo, mix_id = await _mix(db_session, ["I-GONE", None])
    res = await client.post(_build(mix_id), json={"music_user_token": "mut"}, headers=_auth(bo))
    assert res.status_code == 422
    assert res.json()["detail"] == "apple music doesn't have any of these songs."
    assert apple.created is None


async def test_an_expired_apple_sign_in_is_a_401_the_page_can_recover_from(
    client, db_session, apple
):
    apple.create_status = 401
    _ann, bo, mix_id = await _mix(db_session, ["I-A"])
    res = await client.post(_build(mix_id), json={"music_user_token": "mut"}, headers=_auth(bo))
    assert res.status_code == 401
    assert res.json()["detail"]["code"] == "apple_auth_expired"


async def test_only_the_two_people_on_the_mix_can_build_it(client, db_session, apple):
    _ann, _bo, mix_id = await _mix(db_session, ["I-A"])
    eve = await _user(db_session, "eve@example.com", name="Eve")
    res = await client.post(_build(mix_id), json={"music_user_token": "mut"}, headers=_auth(eve))
    assert res.status_code == 404
    assert apple.created is None


async def test_unconfigured_apple_is_a_503(client, db_session):
    client._transport.app.dependency_overrides[get_apple_music_client] = lambda: _client(
        _Apple({}), configured=False
    )
    _ann, bo, mix_id = await _mix(db_session, ["I-A"])
    res = await client.post(_build(mix_id), json={"music_user_token": "mut"}, headers=_auth(bo))
    assert res.status_code == 503
