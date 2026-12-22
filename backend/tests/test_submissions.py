"""Tests for MYS-51 + MYS-116: song submission endpoints.

The link assembler is overridden with a fake (no live HTTP). Covers
auth/membership gates, the mix-state gate, the happy path + platform_links
persistence, degraded-links behaviour, the per-club songs_per_submission cap
(add up to the cap, then 409), edit (PATCH) + delete of individual songs,
uniform per-player vibe stance across a player's songs, participation-mode
defaulting, and the read endpoints (mine as a list, and the reveal-after-close
list gate).
"""

import asyncio
import uuid
from collections.abc import AsyncGenerator

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.youtube_resolver import YouTubeLookup
from app.auth.jwt import create_access_token
from app.db.session import get_db
from app.main import create_app
from app.models.club import Club
from app.models.club_member import ClubMember
from app.models.mix import Mix
from app.models.submission import Submission
from app.models.user import User
from app.services.song_links import SongLinkAssembler, get_link_assembler
from app.services.youtube_resolver import get_youtube_resolver

_LINKS = {
    "spotify": "https://open.spotify.com/search/bad%20guy",
    "appleMusic": "https://music.apple.com/track/9",
    "deezer": "https://www.deezer.com/track/1",
    "youtube": "https://music.youtube.com/search?q=bad%20guy",
}


class _FakeAssembler:
    def __init__(self, links: dict[str, str] | None = None):
        self._links = _LINKS if links is None else links

    async def assemble(
        self, title, artist=None, isrc=None, *, youtube_video_id=None, fuzzy=True
    ) -> dict[str, str]:
        return self._links


class _FakeYouTube:
    """Returns a fixed video id (or None) so submit tests never hit the real API."""

    def __init__(self, video_id: str | None = None):
        self._video_id = video_id

    async def resolve(self, title, artist=None):
        """ADR 0015: these fakes always stand in for a reachable YouTube, so
        every outcome is an answer. Delegates so each fake keeps one behaviour."""
        return YouTubeLookup(video_id=await self.video_id_for(title, artist), answered=True)

    async def video_id_for(self, title, artist=None) -> str | None:
        return self._video_id


def _build_client(session_factory, *, assembler=None, youtube=None) -> AsyncClient:
    app = create_app()

    async def override_db() -> AsyncGenerator[AsyncSession, None]:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_link_assembler] = lambda: assembler or _FakeAssembler()
    # Always override the YouTube resolver so submit tests stay offline.
    app.dependency_overrides[get_youtube_resolver] = lambda: youtube or _FakeYouTube()
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


# --------------------------------------------------------------------------- #
# Seeding helpers
# --------------------------------------------------------------------------- #


async def _seed_user(db_session, email: str) -> User:
    user = User(email=email, display_name="U")
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


async def _seed_club_with_mix(
    db_session,
    organizer: User,
    *,
    state: str = "open_submission",
    vibe: bool = False,
    songs: int = 1,
) -> Mix:
    # `vibe` seeds the organizer's per-club vibe_mode, so their submission
    # defaults to that mode (MYS-112). `songs` is the per-club songs_per_submission
    # cap (MYS-116; default 1 = classic one-song behaviour).
    club = Club(
        name="L",
        organizer_id=organizer.id,
        total_mixes=3,
        votes_per_player=3,
        songs_per_submission=songs,
    )
    db_session.add(club)
    await db_session.flush()
    db_session.add(ClubMember(club_id=club.id, user_id=organizer.id, vibe_mode=vibe))
    mix_ = Mix(club_id=club.id, mix_number=1, theme="late summer", state=state)
    db_session.add(mix_)
    await db_session.commit()
    await db_session.refresh(mix_)
    return mix_


async def _add_member(db_session, club_id: uuid.UUID, user: User) -> None:
    db_session.add(ClubMember(club_id=club_id, user_id=user.id))
    await db_session.commit()


def _auth(user_id: uuid.UUID) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(user_id)}"}


def _body(**over) -> dict:
    title = over.get("title", "bad guy")
    body = {
        "isrc": f"USABC{abs(hash(title)):07d}",
        "title": "bad guy",
        "artist": "Billie Eilish",
    }
    body.update(over)
    return body


def _sub_url(mix_id) -> str:
    return f"/api/v1/mixes/{mix_id}/submissions"


# --------------------------------------------------------------------------- #
# POST — gates
# --------------------------------------------------------------------------- #


async def test_submit_requires_auth(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    async with _build_client(session_factory) as client:
        resp = await client.post(_sub_url(mix_.id), json=_body())
    assert resp.status_code == 401


async def test_submit_non_member_forbidden(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    outsider = await _seed_user(db_session, "x@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    async with _build_client(session_factory) as client:
        resp = await client.post(_sub_url(mix_.id), json=_body(), headers=_auth(outsider.id))
    assert resp.status_code == 403


async def test_submit_to_unknown_mix_404(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    await _seed_club_with_mix(db_session, organizer)
    async with _build_client(session_factory) as client:
        resp = await client.post(_sub_url(uuid.uuid4()), json=_body(), headers=_auth(organizer.id))
    assert resp.status_code == 404


async def test_submit_when_not_open_for_submission_409(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer, state="open_voting")
    async with _build_client(session_factory) as client:
        resp = await client.post(_sub_url(mix_.id), json=_body(), headers=_auth(organizer.id))
    assert resp.status_code == 409


async def test_submit_note_too_long_422(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    async with _build_client(session_factory) as client:
        resp = await client.post(
            _sub_url(mix_.id), json=_body(note="x" * 281), headers=_auth(organizer.id)
        )
    assert resp.status_code == 422


async def test_submit_missing_isrc_422(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    body = _body()
    del body["isrc"]
    async with _build_client(session_factory) as client:
        resp = await client.post(_sub_url(mix_.id), json=body, headers=_auth(organizer.id))
    assert resp.status_code == 422


# --------------------------------------------------------------------------- #
# POST — happy paths
# --------------------------------------------------------------------------- #


async def test_submit_happy_path_persists_platform_links(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    async with _build_client(session_factory) as client:
        resp = await client.post(
            _sub_url(mix_id), json=_body(note="a quiet banger"), headers=_auth(organizer.id)
        )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["isrc"] == _body(note="a quiet banger")["isrc"]
    assert body["title"] == "bad guy"
    assert body["participation_mode"] == "playing"
    assert body["note"] == "a quiet banger"
    # platform_links are stored server-side (not exposed in the response).
    assert "platform_links" not in body
    db_session.expire_all()
    stored = await db_session.scalar(select(Submission).where(Submission.mix_id == mix_id))
    assert stored.platform_links == _LINKS


async def test_submit_resolves_and_persists_youtube_video_id(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    youtube = _FakeYouTube(video_id="PRpiBpDy7MQ")
    async with _build_client(session_factory, youtube=youtube) as client:
        resp = await client.post(_sub_url(mix_id), json=_body(), headers=_auth(organizer.id))
    assert resp.status_code == 201, resp.text
    db_session.expire_all()
    stored = await db_session.scalar(select(Submission).where(Submission.mix_id == mix_id))
    assert stored.youtube_video_id == "PRpiBpDy7MQ"


async def test_submit_succeeds_when_youtube_resolution_yields_none(session_factory, db_session):
    # A failed/empty YouTube resolve must not block the submission.
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    youtube = _FakeYouTube(video_id=None)
    async with _build_client(session_factory, youtube=youtube) as client:
        resp = await client.post(_sub_url(mix_id), json=_body(), headers=_auth(organizer.id))
    assert resp.status_code == 201, resp.text
    db_session.expire_all()
    stored = await db_session.scalar(select(Submission).where(Submission.mix_id == mix_id))
    assert stored.youtube_video_id is None


async def test_edit_updates_youtube_video_id(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    async with _build_client(session_factory, youtube=_FakeYouTube(video_id="FIRST")) as client:
        first = await client.post(_sub_url(mix_id), json=_body(), headers=_auth(organizer.id))
        assert first.status_code == 201
        sid = first.json()["id"]
    async with _build_client(session_factory, youtube=_FakeYouTube(video_id="SECOND")) as client:
        edited = await client.patch(
            f"{_sub_url(mix_id)}/{sid}", json=_body(title="new pick"), headers=_auth(organizer.id)
        )
    assert edited.status_code == 200, edited.text
    assert edited.json()["title"] == "new pick"
    db_session.expire_all()
    stored = await db_session.scalar(select(Submission).where(Submission.mix_id == mix_id))
    assert stored.youtube_video_id == "SECOND"


async def test_submit_defaults_to_vibing_for_vibe_user(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer, vibe=True)
    async with _build_client(session_factory) as client:
        resp = await client.post(_sub_url(mix_.id), json=_body(), headers=_auth(organizer.id))
    assert resp.status_code == 201
    assert resp.json()["participation_mode"] == "vibing"


async def test_submit_explicit_mode_overrides_default(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer, vibe=True)
    async with _build_client(session_factory) as client:
        resp = await client.post(
            _sub_url(mix_.id),
            json=_body(participation_mode="playing"),
            headers=_auth(organizer.id),
        )
    assert resp.json()["participation_mode"] == "playing"


async def test_submit_succeeds_with_degraded_links(session_factory, db_session):
    # If the assembler can only return some links (or none), the submission
    # still succeeds — whatever it returns is stored as-is.
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    degraded = _FakeAssembler({"deezer": "https://www.deezer.com/search/x"})
    async with _build_client(session_factory, assembler=degraded) as client:
        resp = await client.post(_sub_url(mix_id), json=_body(), headers=_auth(organizer.id))
    assert resp.status_code == 201, resp.text
    db_session.expire_all()
    stored = await db_session.scalar(select(Submission).where(Submission.mix_id == mix_id))
    assert stored.platform_links == {"deezer": "https://www.deezer.com/search/x"}


# --------------------------------------------------------------------------- #
# POST — songs_per_submission cap (MYS-116)
# --------------------------------------------------------------------------- #


async def test_submit_at_cap_409(session_factory, db_session):
    # Default cap is 1: a second song from the same player is rejected.
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    async with _build_client(session_factory) as client:
        first = await client.post(
            _sub_url(mix_.id), json=_body(title="first"), headers=_auth(organizer.id)
        )
        assert first.status_code == 201
        second = await client.post(
            _sub_url(mix_.id), json=_body(title="second"), headers=_auth(organizer.id)
        )
    assert second.status_code == 409, second.text
    assert "maximum" in second.json()["detail"]


async def test_submit_multiple_up_to_cap(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer, songs=3)
    mix_id = mix_.id
    async with _build_client(session_factory) as client:
        for i in range(3):
            resp = await client.post(
                _sub_url(mix_id), json=_body(title=f"pick {i}"), headers=_auth(organizer.id)
            )
            assert resp.status_code == 201, resp.text
        # The 4th exceeds the cap of 3.
        over = await client.post(
            _sub_url(mix_id), json=_body(title="too many"), headers=_auth(organizer.id)
        )
    assert over.status_code == 409, over.text
    db_session.expire_all()
    count = await db_session.scalar(
        select(func.count()).select_from(Submission).where(Submission.mix_id == mix_id)
    )
    assert count == 3


# --------------------------------------------------------------------------- #
# PATCH / DELETE — manage individual songs (MYS-116)
# --------------------------------------------------------------------------- #


async def test_edit_replaces_track(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    async with _build_client(session_factory) as client:
        first = await client.post(
            _sub_url(mix_.id), json=_body(title="first pick"), headers=_auth(organizer.id)
        )
        sid = first.json()["id"]
        edited = await client.patch(
            f"{_sub_url(mix_.id)}/{sid}",
            json=_body(title="changed my mind", isrc="GBXYZ9999999"),
            headers=_auth(organizer.id),
        )
    assert edited.status_code == 200, edited.text
    assert edited.json()["title"] == "changed my mind"
    assert edited.json()["isrc"] == "GBXYZ9999999"
    assert edited.json()["id"] == sid


async def test_edit_not_your_submission_403(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    member = await _seed_user(db_session, "m@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    await _add_member(db_session, mix_.club_id, member)
    async with _build_client(session_factory) as client:
        mine = await client.post(_sub_url(mix_.id), json=_body(), headers=_auth(organizer.id))
        sid = mine.json()["id"]
        resp = await client.patch(
            f"{_sub_url(mix_.id)}/{sid}", json=_body(title="hijack"), headers=_auth(member.id)
        )
    assert resp.status_code == 403


async def test_edit_unknown_submission_404(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    async with _build_client(session_factory) as client:
        resp = await client.patch(
            f"{_sub_url(mix_.id)}/{uuid.uuid4()}", json=_body(), headers=_auth(organizer.id)
        )
    assert resp.status_code == 404


async def test_edit_when_not_open_409(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    async with _build_client(session_factory) as client:
        first = await client.post(_sub_url(mix_id), json=_body(), headers=_auth(organizer.id))
        sid = first.json()["id"]
        db_mix = await db_session.scalar(select(Mix).where(Mix.id == mix_id))
        db_mix.state = "open_voting"
        await db_session.commit()
        resp = await client.patch(
            f"{_sub_url(mix_id)}/{sid}", json=_body(title="late"), headers=_auth(organizer.id)
        )
    assert resp.status_code == 409


async def test_delete_removes_song(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer, songs=2)
    mix_id = mix_.id
    async with _build_client(session_factory) as client:
        a = await client.post(
            _sub_url(mix_id), json=_body(title="keep"), headers=_auth(organizer.id)
        )
        b = await client.post(
            _sub_url(mix_id), json=_body(title="drop"), headers=_auth(organizer.id)
        )
        resp = await client.delete(
            f"{_sub_url(mix_id)}/{b.json()['id']}", headers=_auth(organizer.id)
        )
        assert resp.status_code == 204, resp.text
        mine = await client.get(f"{_sub_url(mix_id)}/mine", headers=_auth(organizer.id))
    titles = [s["title"] for s in mine.json()]
    assert titles == ["keep"]
    assert a.json()["id"] != b.json()["id"]


async def test_delete_not_your_submission_403(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    member = await _seed_user(db_session, "m@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    await _add_member(db_session, mix_.club_id, member)
    async with _build_client(session_factory) as client:
        mine = await client.post(_sub_url(mix_.id), json=_body(), headers=_auth(organizer.id))
        resp = await client.delete(
            f"{_sub_url(mix_.id)}/{mine.json()['id']}", headers=_auth(member.id)
        )
    assert resp.status_code == 403


# --------------------------------------------------------------------------- #
# PATCH note — edit only the submitter note without replacing the track (MYS-150)
# --------------------------------------------------------------------------- #


async def test_update_note_sets_and_clears(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    async with _build_client(session_factory) as client:
        sub = await client.post(_sub_url(mix_.id), json=_body(), headers=_auth(organizer.id))
        sub_id = sub.json()["id"]
        # Set a note, leaving the track untouched.
        set_resp = await client.patch(
            f"{_sub_url(mix_.id)}/{sub_id}/note",
            json={"note": "a quiet banger"},
            headers=_auth(organizer.id),
        )
        assert set_resp.status_code == 200, set_resp.text
        assert set_resp.json()["note"] == "a quiet banger"
        assert set_resp.json()["title"] == sub.json()["title"]
        # Clearing with null removes it.
        clear_resp = await client.patch(
            f"{_sub_url(mix_.id)}/{sub_id}/note",
            json={"note": None},
            headers=_auth(organizer.id),
        )
        assert clear_resp.status_code == 200, clear_resp.text
        assert clear_resp.json()["note"] is None


async def test_update_note_not_your_submission_403(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    member = await _seed_user(db_session, "m@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    await _add_member(db_session, mix_.club_id, member)
    async with _build_client(session_factory) as client:
        sub = await client.post(_sub_url(mix_.id), json=_body(), headers=_auth(organizer.id))
        resp = await client.patch(
            f"{_sub_url(mix_.id)}/{sub.json()['id']}/note",
            json={"note": "not mine"},
            headers=_auth(member.id),
        )
    assert resp.status_code == 403


async def test_update_note_when_not_open_409(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    async with _build_client(session_factory) as client:
        sub = await client.post(_sub_url(mix_.id), json=_body(), headers=_auth(organizer.id))
        sub_id = sub.json()["id"]
        # Move the mix past submissions.
        mix_.state = "open_voting"
        await db_session.commit()
        resp = await client.patch(
            f"{_sub_url(mix_.id)}/{sub_id}/note",
            json={"note": "too late"},
            headers=_auth(organizer.id),
        )
    assert resp.status_code == 409


async def test_update_note_too_long_422(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    async with _build_client(session_factory) as client:
        sub = await client.post(_sub_url(mix_.id), json=_body(), headers=_auth(organizer.id))
        resp = await client.patch(
            f"{_sub_url(mix_.id)}/{sub.json()['id']}/note",
            json={"note": "x" * 281},
            headers=_auth(organizer.id),
        )
    assert resp.status_code == 422


# --------------------------------------------------------------------------- #
# Uniform per-player vibe stance across a player's songs (MYS-116)
# --------------------------------------------------------------------------- #


async def test_mode_stays_uniform_across_songs(session_factory, db_session):
    # Adding a second song as "vibing" flips the player's whole stance for the
    # mix — both songs end up vibing.
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer, songs=2)
    mix_id = mix_.id
    async with _build_client(session_factory) as client:
        await client.post(_sub_url(mix_id), json=_body(title="one"), headers=_auth(organizer.id))
        await client.post(
            _sub_url(mix_id),
            json=_body(title="two", participation_mode="vibing"),
            headers=_auth(organizer.id),
        )
        mine = await client.get(f"{_sub_url(mix_id)}/mine", headers=_auth(organizer.id))
    modes = {s["participation_mode"] for s in mine.json()}
    assert modes == {"vibing"}


# --------------------------------------------------------------------------- #
# GET mine
# --------------------------------------------------------------------------- #


async def test_get_mine_returns_list(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer, songs=2)
    async with _build_client(session_factory) as client:
        await client.post(_sub_url(mix_.id), json=_body(title="a"), headers=_auth(organizer.id))
        await client.post(_sub_url(mix_.id), json=_body(title="b"), headers=_auth(organizer.id))
        resp = await client.get(f"{_sub_url(mix_.id)}/mine", headers=_auth(organizer.id))
    assert resp.status_code == 200, resp.text
    titles = sorted(s["title"] for s in resp.json())
    assert titles == ["a", "b"]


async def test_get_mine_empty_list_when_none(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    async with _build_client(session_factory) as client:
        resp = await client.get(f"{_sub_url(mix_.id)}/mine", headers=_auth(organizer.id))
    assert resp.status_code == 200
    assert resp.json() == []


# --------------------------------------------------------------------------- #
# GET list (reveal after close)
# --------------------------------------------------------------------------- #


async def test_list_hidden_before_close_409(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer, state="open_voting")
    async with _build_client(session_factory) as client:
        resp = await client.get(_sub_url(mix_.id), headers=_auth(organizer.id))
    assert resp.status_code == 409


async def test_list_visible_after_close(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    member = await _seed_user(db_session, "m@example.com")
    # Seed an open mix, submit, then flip to closed directly in the DB.
    mix_ = await _seed_club_with_mix(db_session, organizer)
    await _add_member(db_session, mix_.club_id, member)
    mix_id = mix_.id
    async with _build_client(session_factory) as client:
        await client.post(_sub_url(mix_id), json=_body(), headers=_auth(organizer.id))
        await client.post(
            _sub_url(mix_id), json=_body(title="member pick"), headers=_auth(member.id)
        )
        # Close the mix (membership read still allowed).
        db_mix = await db_session.scalar(select(Mix).where(Mix.id == mix_id))
        db_mix.state = "closed"
        await db_session.commit()
        resp = await client.get(_sub_url(mix_id), headers=_auth(member.id))
    assert resp.status_code == 200, resp.text
    titles = sorted(s["title"] for s in resp.json())
    assert titles == ["bad guy", "member pick"]


# --------------------------------------------------------------------------- #
# MYS-144: concurrent submissions must not exceed the per-club cap
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# MYS-201: source-only submissions (no ISRC — Bandcamp/YouTube-only tracks)
# --------------------------------------------------------------------------- #


def _no_http_assembler() -> SongLinkAssembler:
    """The real link assembler wired to a transport that fails on any request.

    A source-only track must be linked with NO fuzzy lookup, so a correct
    ``assemble(..., fuzzy=False)`` makes zero HTTP calls — this asserts that by
    blowing up if any is attempted, while still returning the real exact links."""

    def factory() -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
            raise AssertionError(f"no HTTP expected for a source-only track, got {request.url}")

        return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0)

    return SongLinkAssembler(client_factory=factory)


class _BoomYouTube:
    """A YouTube resolver that fails if consulted — a source-only submission must
    never fuzzy-resolve a video id (that is the isrc/catalog path only)."""

    async def resolve(self, title, artist=None):
        """ADR 0015: these fakes always stand in for a reachable YouTube, so
        every outcome is an answer. Delegates so each fake keeps one behaviour."""
        return YouTubeLookup(video_id=await self.video_id_for(title, artist), answered=True)

    async def video_id_for(self, title, artist=None) -> str | None:  # pragma: no cover
        raise AssertionError("YouTube resolver must not be called for a source-only track")


def _source_body(source_key: str, **over) -> dict:
    body = {"source_key": source_key, "title": "obscure", "artist": "Some Artist"}
    body.update(over)
    return body


async def _seed_second_mix(db_session, club_id: uuid.UUID, *, number: int = 2) -> Mix:
    mix_ = Mix(club_id=club_id, mix_number=number, theme="t2", state="open_submission")
    db_session.add(mix_)
    await db_session.commit()
    await db_session.refresh(mix_)
    return mix_


async def test_submit_neither_isrc_nor_source_key_422(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    body = {"title": "no identity", "artist": "A"}
    async with _build_client(session_factory) as client:
        resp = await client.post(_sub_url(mix_.id), json=body, headers=_auth(organizer.id))
    assert resp.status_code == 422


async def test_submit_both_isrc_and_source_key_422(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    body = _body(source_key="youtube:PRpiBpDy7MQ")
    async with _build_client(session_factory) as client:
        resp = await client.post(_sub_url(mix_.id), json=body, headers=_auth(organizer.id))
    assert resp.status_code == 422


@pytest.mark.parametrize(
    "bad_key",
    [
        "not a key",
        "spotify:3PfIrDoz19",  # wrong source prefix
        "youtube:short",  # wrong length id
        "youtube:toolongvideoid",  # too long
        "bandcamp:CoolBand/song",  # uppercase artist slug
        "bandcamp:../etc/passwd",  # path traversal
        "bandcamp:artist",  # missing track segment
    ],
)
async def test_submit_malformed_source_key_422(session_factory, db_session, bad_key):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    async with _build_client(session_factory) as client:
        resp = await client.post(
            _sub_url(mix_.id), json=_source_body(bad_key), headers=_auth(organizer.id)
        )
    assert resp.status_code == 422, resp.text


async def test_submit_bandcamp_source_only_happy_path(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    async with _build_client(
        session_factory, assembler=_no_http_assembler(), youtube=_BoomYouTube()
    ) as client:
        resp = await client.post(
            _sub_url(mix_id),
            json=_source_body("bandcamp:coolband/song-title", note="only on bandcamp"),
            headers=_auth(organizer.id),
        )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    # Response carries the source identity, never an ISRC.
    assert body["isrc"] is None
    assert body["source"] == "bandcamp"
    assert body["source_url"] == "https://coolband.bandcamp.com/track/song-title"
    db_session.expire_all()
    stored = await db_session.scalar(select(Submission).where(Submission.mix_id == mix_id))
    assert stored.source_key == "bandcamp:coolband/song-title"
    assert stored.isrc is None
    # The stored Bandcamp link is the exact reconstructed track page, and YouTube
    # is only a search deep link (a bandcamp track never gets a guessed video).
    assert stored.platform_links["bandcamp"] == "https://coolband.bandcamp.com/track/song-title"
    assert stored.platform_links["youtube"].startswith("https://www.youtube.com/results?")
    assert stored.youtube_video_id is None


async def test_submit_youtube_source_only_uses_exact_video_id(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    async with _build_client(
        session_factory, assembler=_no_http_assembler(), youtube=_BoomYouTube()
    ) as client:
        resp = await client.post(
            _sub_url(mix_id),
            json=_source_body("youtube:PRpiBpDy7MQ"),
            headers=_auth(organizer.id),
        )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["isrc"] is None
    assert body["source"] == "youtube"
    assert body["source_url"] == "https://www.youtube.com/watch?v=PRpiBpDy7MQ"
    db_session.expire_all()
    stored = await db_session.scalar(select(Submission).where(Submission.mix_id == mix_id))
    assert stored.source_key == "youtube:PRpiBpDy7MQ"
    # The exact submitted video id drives the watch links and is cached — no search.
    assert stored.youtube_video_id == "PRpiBpDy7MQ"
    assert stored.platform_links["youtube"] == "https://www.youtube.com/watch?v=PRpiBpDy7MQ"
    assert stored.platform_links["youtubeMusic"] == "https://music.youtube.com/watch?v=PRpiBpDy7MQ"


async def test_duplicate_source_key_within_mix_409(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    member = await _seed_user(db_session, "m@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    await _add_member(db_session, mix_.club_id, member)
    key = "bandcamp:coolband/song-title"
    async with _build_client(
        session_factory, assembler=_no_http_assembler(), youtube=_BoomYouTube()
    ) as client:
        first = await client.post(
            _sub_url(mix_.id), json=_source_body(key), headers=_auth(organizer.id)
        )
        assert first.status_code == 201, first.text
        second = await client.post(
            _sub_url(mix_.id), json=_source_body(key), headers=_auth(member.id)
        )
    assert second.status_code == 409, second.text
    assert "already in this mystery mix" in second.json()["detail"]


async def test_distinct_source_keys_do_not_collide(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    member = await _seed_user(db_session, "m@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    await _add_member(db_session, mix_.club_id, member)
    async with _build_client(
        session_factory, assembler=_no_http_assembler(), youtube=_BoomYouTube()
    ) as client:
        a = await client.post(
            _sub_url(mix_.id),
            json=_source_body("bandcamp:coolband/song-title"),
            headers=_auth(organizer.id),
        )
        b = await client.post(
            _sub_url(mix_.id),
            json=_source_body("bandcamp:coolband/other-song"),
            headers=_auth(member.id),
        )
    assert a.status_code == 201, a.text
    assert b.status_code == 201, b.text


async def test_source_key_repeat_across_prior_mix_flags_but_allows(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix1 = await _seed_club_with_mix(db_session, organizer)
    mix2 = await _seed_second_mix(db_session, mix1.club_id)
    key = "youtube:PRpiBpDy7MQ"
    async with _build_client(
        session_factory, assembler=_no_http_assembler(), youtube=_BoomYouTube()
    ) as client:
        first = await client.post(
            _sub_url(mix1.id), json=_source_body(key), headers=_auth(organizer.id)
        )
        assert first.status_code == 201, first.text
        assert first.json()["club_previously_submitted"] is False
        repeat = await client.post(
            _sub_url(mix2.id), json=_source_body(key), headers=_auth(organizer.id)
        )
    # A repeat in a later mix of the same club is allowed, but flagged.
    assert repeat.status_code == 201, repeat.text
    assert repeat.json()["club_previously_submitted"] is True


# --------------------------------------------------------------------------- #
# MYS-201: Bandcamp numeric track id rides along in platform_links (MYS-204)
# --------------------------------------------------------------------------- #


async def test_submit_persists_bandcamp_track_id_under_reserved_key(session_factory, db_session):
    # A catalog track (isrc) that came from a Bandcamp paste carries the id back;
    # it persists under the reserved non-URL key alongside the real platform links.
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    async with _build_client(session_factory) as client:
        resp = await client.post(
            _sub_url(mix_id), json=_body(bandcamp_track_id="12345"), headers=_auth(organizer.id)
        )
    assert resp.status_code == 201, resp.text
    db_session.expire_all()
    stored = await db_session.scalar(select(Submission).where(Submission.mix_id == mix_id))
    assert stored.platform_links == {**_LINKS, "bandcampTrackId": "12345"}


async def test_submit_source_only_bandcamp_track_id_rides_along(session_factory, db_session):
    # Source-only Bandcamp track: the id persists next to the exact source links.
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    async with _build_client(
        session_factory, assembler=_no_http_assembler(), youtube=_BoomYouTube()
    ) as client:
        resp = await client.post(
            _sub_url(mix_id),
            json=_source_body("bandcamp:coolband/song-title", bandcamp_track_id="98765"),
            headers=_auth(organizer.id),
        )
    assert resp.status_code == 201, resp.text
    db_session.expire_all()
    stored = await db_session.scalar(select(Submission).where(Submission.mix_id == mix_id))
    assert stored.platform_links["bandcampTrackId"] == "98765"
    # The real exact links are untouched by the extra key.
    assert stored.platform_links["bandcamp"] == "https://coolband.bandcamp.com/track/song-title"


async def test_submit_without_bandcamp_track_id_adds_no_key(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    async with _build_client(session_factory) as client:
        resp = await client.post(_sub_url(mix_id), json=_body(), headers=_auth(organizer.id))
    assert resp.status_code == 201, resp.text
    db_session.expire_all()
    stored = await db_session.scalar(select(Submission).where(Submission.mix_id == mix_id))
    assert "bandcampTrackId" not in stored.platform_links
    assert stored.platform_links == _LINKS


@pytest.mark.parametrize(
    "bad_id",
    [
        "abc",  # non-digit
        "12 34",  # embedded whitespace
        "12.5",  # non-digit separator
        "1" * 21,  # over the 20-digit bound
        "",  # empty
    ],
)
async def test_submit_malformed_bandcamp_track_id_422(session_factory, db_session, bad_id):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    async with _build_client(session_factory) as client:
        resp = await client.post(
            _sub_url(mix_.id), json=_body(bandcamp_track_id=bad_id), headers=_auth(organizer.id)
        )
    assert resp.status_code == 422, resp.text


async def test_concurrent_submit_at_cap_1_produces_exactly_one_submission(
    real_session_factory, real_db_session
):
    # Uses real_session_factory/real_db_session (genuinely separate real
    # connections, ADR 0005), not session_factory/db_session: the submit
    # route's serialization is a `pg_advisory_xact_lock` (MYS-144), which is
    # scoped per Postgres backend session and re-entrant for the *same*
    # session — so racing two requests over one shared connection wouldn't
    # actually contend for the lock (and asyncpg can't run two concurrent
    # operations on one connection regardless). The two "concurrent" submits
    # below need two real connections/transactions racing each other.
    organizer = await _seed_user(real_db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(real_db_session, organizer, songs=1)
    mix_id = mix_.id
    organizer_id = organizer.id

    async with _build_client(real_session_factory) as client:
        resp1, resp2 = await asyncio.gather(
            client.post(
                _sub_url(mix_id),
                json=_body(title="song a", isrc="USAAA0000001"),
                headers=_auth(organizer_id),
            ),
            client.post(
                _sub_url(mix_id),
                json=_body(title="song b", isrc="USAAA0000002"),
                headers=_auth(organizer_id),
            ),
        )

    statuses = sorted([resp1.status_code, resp2.status_code])
    assert statuses == [201, 409], f"expected one success and one cap rejection, got {statuses}"

    real_db_session.expire_all()
    count = await real_db_session.scalar(
        select(func.count()).select_from(Submission).where(Submission.mix_id == mix_id)
    )
    assert count == 1, "concurrent submissions must not exceed the cap"


# --------------------------------------------------------------------------- #
# Client-supplied youtube_video_id (MysteryMixClub-0rkm)
# --------------------------------------------------------------------------- #
#
# POST /songs/resolve already resolves the id when the player picks the track.
# Submit re-resolving it doubled the cost of every song against search.list's
# dedicated 100-calls/day bucket, capping the platform at 50 songs/day.


class _CountingYouTube:
    """Records every lookup so a test can assert the resolver was never asked."""

    def __init__(self, video_id: str | None = None):
        self._video_id = video_id
        self.calls: list[tuple[str, str | None]] = []

    async def resolve(self, title, artist=None):
        self.calls.append((title, artist))
        return YouTubeLookup(video_id=self._video_id, answered=True)

    async def video_id_for(self, title, artist=None) -> str | None:
        self.calls.append((title, artist))
        return self._video_id


async def test_submit_with_video_id_makes_no_youtube_call(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    youtube = _CountingYouTube(video_id="SHOULDNOTASK")

    async with _build_client(session_factory, youtube=youtube) as client:
        resp = await client.post(
            _sub_url(mix_id),
            json=_body(youtube_video_id="dQw4w9WgXcQ"),
            headers=_auth(organizer.id),
        )

    assert resp.status_code == 201, resp.text
    assert youtube.calls == []  # the whole point: zero upstream calls
    db_session.expire_all()
    stored = await db_session.scalar(select(Submission).where(Submission.mix_id == mix_id))
    assert stored.youtube_video_id == "dQw4w9WgXcQ"


async def test_passed_through_id_counts_as_an_answered_attempt(session_factory, db_session):
    # ADR 0015 bookkeeping: a resolve DID happen, one request earlier. Leaving
    # the row unstamped would queue a backfill job with nothing to find.
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id

    async with _build_client(session_factory, youtube=_CountingYouTube()) as client:
        resp = await client.post(
            _sub_url(mix_id),
            json=_body(youtube_video_id="dQw4w9WgXcQ"),
            headers=_auth(organizer.id),
        )
    assert resp.status_code == 201, resp.text

    db_session.expire_all()
    stored = await db_session.scalar(select(Submission).where(Submission.mix_id == mix_id))
    assert stored.youtube_lookup_attempted_at is not None


async def test_submit_without_video_id_still_resolves(session_factory, db_session):
    # Older clients (and the paste flow) omit it — behaviour must be unchanged.
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    youtube = _CountingYouTube(video_id="RESOLVED123")

    async with _build_client(session_factory, youtube=youtube) as client:
        resp = await client.post(_sub_url(mix_id), json=_body(), headers=_auth(organizer.id))

    assert resp.status_code == 201, resp.text
    assert youtube.calls == [("bad guy", "Billie Eilish")]
    db_session.expire_all()
    stored = await db_session.scalar(select(Submission).where(Submission.mix_id == mix_id))
    assert stored.youtube_video_id == "RESOLVED123"


async def test_edit_with_video_id_makes_no_youtube_call(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    async with _build_client(session_factory, youtube=_CountingYouTube("FIRST")) as client:
        first = await client.post(_sub_url(mix_id), json=_body(), headers=_auth(organizer.id))
        sid = first.json()["id"]

    youtube = _CountingYouTube(video_id="SHOULDNOTASK")
    async with _build_client(session_factory, youtube=youtube) as client:
        edited = await client.patch(
            f"{_sub_url(mix_id)}/{sid}",
            json=_body(title="new pick", youtube_video_id="aBcDeFgHiJk"),
            headers=_auth(organizer.id),
        )

    assert edited.status_code == 200, edited.text
    assert youtube.calls == []
    db_session.expire_all()
    stored = await db_session.scalar(select(Submission).where(Submission.id == uuid.UUID(sid)))
    assert stored.youtube_video_id == "aBcDeFgHiJk"


@pytest.mark.parametrize(
    "bad_id",
    [
        "too-short",
        "waaaaaaaaaytoolong",
        "has spaces!",
        # The reason this is pattern-bound at all: the value lands straight in a
        # watch?v= URL, so anything that could steer that link must be rejected.
        "abc/../../xy",
        "abcdefghijk&list=EVIL",
    ],
)
async def test_submit_rejects_malformed_video_id(session_factory, db_session, bad_id):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    youtube = _CountingYouTube(video_id="X")

    async with _build_client(session_factory, youtube=youtube) as client:
        resp = await client.post(
            _sub_url(mix_id), json=_body(youtube_video_id=bad_id), headers=_auth(organizer.id)
        )

    assert resp.status_code == 422, resp.text
    assert youtube.calls == []


async def test_source_only_ignores_a_supplied_video_id(session_factory, db_session):
    # A source-only track derives its exact id from source_key; a client-supplied
    # one must never override that (MYS-201: exact, never guessed).
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id

    async with _build_client(session_factory, youtube=_BoomYouTube()) as client:
        resp = await client.post(
            _sub_url(mix_id),
            json={
                "source_key": "youtube:dQw4w9WgXcQ",
                "title": "source pick",
                "artist": "A",
                "youtube_video_id": "aBcDeFgHiJk",
            },
            headers=_auth(organizer.id),
        )

    assert resp.status_code == 201, resp.text
    db_session.expire_all()
    stored = await db_session.scalar(select(Submission).where(Submission.mix_id == mix_id))
    assert stored.youtube_video_id == "dQw4w9WgXcQ"  # from source_key, not the payload


# --------------------------------------------------------------------------- #
# youtube_video_id_origin (MysteryMixClub-vmlf, ADR 0044)
# --------------------------------------------------------------------------- #
#
# "pasted" marks an id taken from a URL the player pasted: user-supplied, so the
# 30-day retention sweep (ADR 0016) leaves it alone. It is written on every
# submit and every replace, so it never carries over onto an API-sourced id.


async def _stored(db_session, mix_id) -> Submission:
    db_session.expire_all()
    return await db_session.scalar(select(Submission).where(Submission.mix_id == mix_id))


async def test_submit_pasted_origin_is_persisted_and_stamped(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    org_id = organizer.id
    youtube = _CountingYouTube(video_id="SHOULDNOTASK")

    async with _build_client(session_factory, youtube=youtube) as client:
        resp = await client.post(
            _sub_url(mix_id),
            json=_body(youtube_video_id="PRpiBpDy7MQ", youtube_video_id_origin="pasted"),
            headers=_auth(org_id),
        )

    assert resp.status_code == 201, resp.text
    assert youtube.calls == []
    stored = await _stored(db_session, mix_id)
    assert stored.youtube_video_id == "PRpiBpDy7MQ"
    assert stored.youtube_video_id_origin == "pasted"
    assert stored.youtube_lookup_attempted_at is not None


async def test_submit_without_origin_persists_null(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    org_id = organizer.id

    async with _build_client(session_factory, youtube=_CountingYouTube()) as client:
        resp = await client.post(
            _sub_url(mix_id),
            json=_body(youtube_video_id="dQw4w9WgXcQ"),
            headers=_auth(org_id),
        )

    assert resp.status_code == 201, resp.text
    stored = await _stored(db_session, mix_id)
    assert stored.youtube_video_id == "dQw4w9WgXcQ"
    assert stored.youtube_video_id_origin is None


async def test_submit_explicit_null_origin_persists_null(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    org_id = organizer.id

    async with _build_client(session_factory, youtube=_CountingYouTube()) as client:
        resp = await client.post(
            _sub_url(mix_id),
            json=_body(youtube_video_id="dQw4w9WgXcQ", youtube_video_id_origin=None),
            headers=_auth(org_id),
        )

    assert resp.status_code == 201, resp.text
    assert (await _stored(db_session, mix_id)).youtube_video_id_origin is None


@pytest.mark.parametrize("bad_origin", ["api", "PASTED", "", "user", 1, True])
async def test_submit_rejects_any_origin_but_pasted(session_factory, db_session, bad_origin):
    # Only "pasted" can be asserted by a client; "api" in particular is a
    # server-side value from /songs/resolve and is never accepted on submit.
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    org_id = organizer.id

    async with _build_client(session_factory, youtube=_CountingYouTube()) as client:
        resp = await client.post(
            _sub_url(mix_id),
            json=_body(youtube_video_id="dQw4w9WgXcQ", youtube_video_id_origin=bad_origin),
            headers=_auth(org_id),
        )

    assert resp.status_code == 422, resp.text
    count = await db_session.scalar(
        select(func.count()).select_from(Submission).where(Submission.mix_id == mix_id)
    )
    assert count == 0


async def test_origin_without_a_video_id_is_not_persisted_as_pasted(session_factory, db_session):
    # No id to vouch for: the server resolves its own via search.list, and that
    # API-sourced id must stay subject to the retention sweep.
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    org_id = organizer.id
    youtube = _CountingYouTube(video_id="RESOLVED123")

    async with _build_client(session_factory, youtube=youtube) as client:
        resp = await client.post(
            _sub_url(mix_id),
            json=_body(youtube_video_id_origin="pasted"),
            headers=_auth(org_id),
        )

    assert resp.status_code == 201, resp.text
    assert youtube.calls == [("bad guy", "Billie Eilish")]
    stored = await _stored(db_session, mix_id)
    assert stored.youtube_video_id == "RESOLVED123"
    assert stored.youtube_video_id_origin is None


async def test_origin_without_a_video_id_and_no_match_stores_nothing(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    org_id = organizer.id

    async with _build_client(session_factory, youtube=_CountingYouTube(None)) as client:
        resp = await client.post(
            _sub_url(mix_id),
            json=_body(youtube_video_id_origin="pasted"),
            headers=_auth(org_id),
        )

    assert resp.status_code == 201, resp.text
    stored = await _stored(db_session, mix_id)
    assert stored.youtube_video_id is None
    assert stored.youtube_video_id_origin is None


async def test_youtube_source_only_is_stored_as_pasted(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    org_id = organizer.id
    async with _build_client(
        session_factory, assembler=_no_http_assembler(), youtube=_BoomYouTube()
    ) as client:
        resp = await client.post(
            _sub_url(mix_id), json=_source_body("youtube:PRpiBpDy7MQ"), headers=_auth(org_id)
        )
    assert resp.status_code == 201, resp.text
    stored = await _stored(db_session, mix_id)
    assert stored.youtube_video_id == "PRpiBpDy7MQ"
    assert stored.youtube_video_id_origin == "pasted"


async def test_bandcamp_source_only_has_no_origin(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    org_id = organizer.id
    async with _build_client(
        session_factory, assembler=_no_http_assembler(), youtube=_BoomYouTube()
    ) as client:
        resp = await client.post(
            _sub_url(mix_id),
            json=_source_body("bandcamp:coolband/song-title", youtube_video_id_origin="pasted"),
            headers=_auth(org_id),
        )
    assert resp.status_code == 201, resp.text
    stored = await _stored(db_session, mix_id)
    assert stored.youtube_video_id is None
    assert stored.youtube_video_id_origin is None


async def _submit_pasted(session_factory, mix_id, org_id) -> str:
    async with _build_client(session_factory, youtube=_CountingYouTube()) as client:
        first = await client.post(
            _sub_url(mix_id),
            json=_body(youtube_video_id="PRpiBpDy7MQ", youtube_video_id_origin="pasted"),
            headers=_auth(org_id),
        )
    assert first.status_code == 201, first.text
    return first.json()["id"]


async def test_edit_to_a_searched_song_clears_the_pasted_origin(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    org_id = organizer.id
    sid = await _submit_pasted(session_factory, mix_id, org_id)
    assert (await _stored(db_session, mix_id)).youtube_video_id_origin == "pasted"

    # The new pick came from search: /songs/resolve gave an "api" id, which the
    # client echoes without an origin.
    async with _build_client(session_factory, youtube=_CountingYouTube()) as client:
        edited = await client.patch(
            f"{_sub_url(mix_id)}/{sid}",
            json=_body(title="new pick", youtube_video_id="aBcDeFgHiJk"),
            headers=_auth(org_id),
        )

    assert edited.status_code == 200, edited.text
    stored = await _stored(db_session, mix_id)
    assert stored.youtube_video_id == "aBcDeFgHiJk"
    assert stored.youtube_video_id_origin is None


async def test_edit_to_a_server_resolved_song_clears_the_pasted_origin(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    org_id = organizer.id
    sid = await _submit_pasted(session_factory, mix_id, org_id)

    async with _build_client(session_factory, youtube=_CountingYouTube("RESOLVED123")) as client:
        edited = await client.patch(
            f"{_sub_url(mix_id)}/{sid}",
            json=_body(title="new pick"),
            headers=_auth(org_id),
        )

    assert edited.status_code == 200, edited.text
    stored = await _stored(db_session, mix_id)
    assert stored.youtube_video_id == "RESOLVED123"
    assert stored.youtube_video_id_origin is None


async def test_edit_to_a_pasted_song_sets_the_origin(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    org_id = organizer.id
    async with _build_client(session_factory, youtube=_CountingYouTube("FIRST123456")) as client:
        first = await client.post(_sub_url(mix_id), json=_body(), headers=_auth(org_id))
        sid = first.json()["id"]
    assert (await _stored(db_session, mix_id)).youtube_video_id_origin is None

    async with _build_client(session_factory, youtube=_CountingYouTube()) as client:
        edited = await client.patch(
            f"{_sub_url(mix_id)}/{sid}",
            json=_body(
                title="new pick", youtube_video_id="aBcDeFgHiJk", youtube_video_id_origin="pasted"
            ),
            headers=_auth(org_id),
        )

    assert edited.status_code == 200, edited.text
    stored = await _stored(db_session, mix_id)
    assert stored.youtube_video_id == "aBcDeFgHiJk"
    assert stored.youtube_video_id_origin == "pasted"


async def test_edit_rejects_api_origin(session_factory, db_session):
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id = mix_.id
    org_id = organizer.id
    sid = await _submit_pasted(session_factory, mix_id, org_id)

    async with _build_client(session_factory, youtube=_CountingYouTube()) as client:
        edited = await client.patch(
            f"{_sub_url(mix_id)}/{sid}",
            json=_body(youtube_video_id="aBcDeFgHiJk", youtube_video_id_origin="api"),
            headers=_auth(org_id),
        )

    assert edited.status_code == 422, edited.text
    stored = await _stored(db_session, mix_id)
    assert stored.youtube_video_id == "PRpiBpDy7MQ"  # untouched
    assert stored.youtube_video_id_origin == "pasted"


# --------------------------------------------------------------------------- #
# End to end: pasted YouTube link -> resolve -> submit -> sweep -> backfill
# (MysteryMixClub-vmlf, ADR 0044)
# --------------------------------------------------------------------------- #


class _NoSearchYouTube:
    """Fails the test if any YouTube Data API lookup is attempted, anywhere."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def resolve(self, title, artist=None):
        self.calls.append(title)
        raise AssertionError("no YouTube search may run for a pasted video")

    async def video_id_for(self, title, artist=None) -> str | None:
        self.calls.append(title)
        raise AssertionError("no YouTube search may run for a pasted video")


class _WatchLinkAssembler:
    """Builds exact watch links from the id it's handed, like the real assembler,
    and records which id that was."""

    def __init__(self) -> None:
        self.video_ids: list[str | None] = []

    async def assemble(
        self, title, artist=None, isrc=None, *, youtube_video_id=None, fuzzy=True
    ) -> dict[str, str]:
        self.video_ids.append(youtube_video_id)
        links = {"deezer": "https://www.deezer.com/track/3156285"}
        if youtube_video_id:
            links["youtube"] = f"https://www.youtube.com/watch?v={youtube_video_id}"
            links["youtubeMusic"] = f"https://music.youtube.com/watch?v={youtube_video_id}"
        return links


def _pasted_link_resolver():
    from app.services.link_resolver import LinkResolver

    hit = {
        "data": [
            {
                "id": 3156285,
                "title": "American Pie",
                "isrc": "USEM38600088",
                "artist": {"name": "Don McLean"},
                "album": {"title": "American Pie", "cover_medium": "https://img/d.jpg"},
                "link": "https://www.deezer.com/track/3156285",
            }
        ],
        "total": 1,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.youtube.com" and request.url.path.startswith("/oembed"):
            return httpx.Response(200, json={"title": "Don McLean - American Pie (Official Video)"})
        if request.url.host == "api.deezer.com" and request.url.path.startswith("/search"):
            return httpx.Response(200, json=hit)
        raise AssertionError(f"unexpected request to {request.url}")

    return LinkResolver(
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )


async def test_pasted_video_survives_submit_sweep_and_backfill(
    session_factory, db_session, monkeypatch
):
    from datetime import datetime, timedelta, timezone

    from app.config import Settings
    from app.jobs import expire_youtube_ids
    from app.jobs.expire_youtube_ids import RETENTION_DAYS
    from app.services.link_resolver import get_link_resolver
    from app.services.youtube_backfill import BackfillResult, backfill_mix, has_pending

    pasted_id = "PRpiBpDy7MQ"
    organizer = await _seed_user(db_session, "o@example.com")
    mix_ = await _seed_club_with_mix(db_session, organizer)
    mix_id, org_id = mix_.id, organizer.id

    youtube = _NoSearchYouTube()
    assembler = _WatchLinkAssembler()
    app = create_app()

    async def override_db() -> AsyncGenerator[AsyncSession, None]:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_link_resolver] = _pasted_link_resolver
    app.dependency_overrides[get_link_assembler] = lambda: assembler
    app.dependency_overrides[get_youtube_resolver] = lambda: youtube

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Resolve the pasted link (a /shorts/ form, to prove canonicalization).
        resolved = await client.post(
            "/api/v1/songs/resolve",
            json={"url": f"https://www.youtube.com/shorts/{pasted_id}"},
            headers=_auth(org_id),
        )
        assert resolved.status_code == 200, resolved.text
        song = resolved.json()
        assert song["isrc"] == "USEM38600088"
        assert song["youtube_video_id"] == pasted_id
        assert song["youtube_video_id_origin"] == "pasted"

        # 2. Submit, echoing the id and origin exactly as the frontend does.
        submitted = await client.post(
            _sub_url(mix_id),
            json={
                "isrc": song["isrc"],
                "title": song["title"],
                "artist": song["artist"],
                "youtube_video_id": song["youtube_video_id"],
                "youtube_video_id_origin": song["youtube_video_id_origin"],
            },
            headers=_auth(org_id),
        )
        assert submitted.status_code == 201, submitted.text

    stored = await _stored(db_session, mix_id)
    sub_id = stored.id
    assert stored.youtube_video_id == pasted_id
    assert stored.youtube_video_id_origin == "pasted"
    watch_links = dict(stored.platform_links)
    assert watch_links["youtube"] == f"https://www.youtube.com/watch?v={pasted_id}"

    # 3. Age it well past the retention window.
    backdated = datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS + 5)
    stored.youtube_lookup_attempted_at = backdated
    await db_session.commit()

    # 4. Run the sweep through its real entry point, flag on.
    monkeypatch.setattr(
        expire_youtube_ids,
        "get_settings",
        lambda: Settings(youtube_retention_sweep_enabled=True),
    )

    class _Factory:
        def __call__(self):
            return self

        async def __aenter__(self):
            return db_session

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(expire_youtube_ids, "async_session_factory", _Factory())
    await expire_youtube_ids._run()

    # 5. The backfill finds nothing to do and asks YouTube nothing.
    assert await has_pending(db_session, mix_id) is False
    assert await backfill_mix(db_session, mix_id, youtube) == BackfillResult(0, 0, 0)

    db_session.expire_all()
    final = await db_session.get(Submission, sub_id)
    assert final.youtube_video_id == pasted_id
    assert final.youtube_video_id_origin == "pasted"
    assert final.youtube_lookup_attempted_at == backdated
    assert final.platform_links == watch_links
    assert youtube.calls == []
    assert assembler.video_ids == [pasted_id, pasted_id]  # resolve, then submit
