"""Spotify playlists for person-to-person mystery mixes (MysteryMixClub-ucsmr6.8.2).

Worker tests use the real-connection factory for the same reason as
test_playlist_worker.py (a job opens more than one session). Route tests patch
the shared-account lookup so they never depend on a local .env.
"""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.jobs.playlist_worker import _claim_one_job, _run_job
from app.models.exchange import DirectMix, DirectMixTrack, SpotifyDirectMixPlaylist
from app.models.playlist_job import PlaylistJob
from app.services.playlist_jobs import enqueue_direct_mix_playlist_job
from app.services.spotify_client import IsrcLookup
from app.services.song_links import get_link_assembler
from tests.test_mix_exchange import _FakeAssembler, _auth, _mix, _send, _thread, _user
from tests.test_playlist_worker import _NoopYouTube
from tests.test_spotify_routes import _SHARED_ACCOUNT_ID, FakeSpotifyClient, _seed_shared_account


@pytest.fixture
def mix_exchange_enabled() -> bool:
    return True


@pytest.fixture
def offline_links(client):
    """Keep sends offline (link assembly calls keyless public APIs)."""
    client._transport.app.dependency_overrides[get_link_assembler] = lambda: _FakeAssembler()


@pytest.fixture
def shared_account(monkeypatch):
    monkeypatch.setattr(
        "app.api.routes.exchange.playlist_account_user_id", lambda _s: _SHARED_ACCOUNT_ID
    )


@pytest.fixture
def no_shared_account(monkeypatch):
    monkeypatch.setattr("app.api.routes.exchange.playlist_account_user_id", lambda _s: None)


async def _direct_mix_with(db_session, isrcs: list[str | None]) -> DirectMix:
    ann = await _user(db_session, "ann@example.com", name="Ann")
    bo = await _user(db_session, "bo@example.com", name="Bo")
    mix = DirectMix(
        thread_id=(await _thread(db_session, ann, bo)).id,
        sender_id=ann.id,
        recipient_id=bo.id,
        recipient_email=bo.email,
        theme="  rainy sunday ",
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
    await db_session.refresh(mix)
    return mix


async def _run_queued(real_session_factory, fake: FakeSpotifyClient) -> PlaylistJob:
    from app.config import Settings

    async with real_session_factory() as db:
        job = await _claim_one_job(db)
    assert job is not None and job.direct_mix_id is not None
    settings = Settings(spotify_playlist_account_user_id=str(_SHARED_ACCOUNT_ID))
    await _run_job(job, settings, fake, _NoopYouTube())
    return job


async def test_worker_builds_an_unlisted_playlist_in_the_senders_order(
    real_session_factory, real_db_session, monkeypatch
):
    monkeypatch.setattr("app.jobs.playlist_worker.async_session_factory", real_session_factory)
    await _seed_shared_account(real_db_session)
    # Third song is Bandcamp-only and the second isn't on Spotify: both are skipped.
    mix = await _direct_mix_with(real_db_session, ["I-C", "I-GONE", None, "I-A"])
    mix_id = mix.id
    await enqueue_direct_mix_playlist_job(real_db_session, mix_id)
    await real_db_session.commit()
    fake = FakeSpotifyClient(isrc_map={"I-A": "spotify:track:a", "I-C": "spotify:track:c"})

    job = await _run_queued(real_session_factory, fake)

    assert fake.created == {
        "name": "MysteryMixClub: rainy sunday",
        "description": "A mystery mix someone made for a friend on MysteryMixClub.",
        "public": False,
    }
    assert fake.added == ["spotify:track:c", "spotify:track:a"]
    assert fake.searched_isrcs == ["I-C", "I-GONE", "I-A"]
    real_db_session.expire_all()
    row = await real_db_session.get(SpotifyDirectMixPlaylist, mix_id)
    assert row is not None and row.playlist_id == "pl1" and row.track_count == 2
    assert (await real_db_session.get(PlaylistJob, job.id)).status == "complete"


async def test_worker_fails_rather_than_publish_a_throttled_partial_playlist(
    real_session_factory, real_db_session, monkeypatch
):
    monkeypatch.setattr("app.jobs.playlist_worker.async_session_factory", real_session_factory)
    monkeypatch.setattr("app.services.spotify_playlist_generation._sleep", _no_sleep)
    await _seed_shared_account(real_db_session)
    mix = await _direct_mix_with(real_db_session, ["I-A", "I-B", "I-C"])
    mix_id = mix.id
    await enqueue_direct_mix_playlist_job(real_db_session, mix_id)
    await real_db_session.commit()
    fake = FakeSpotifyClient(
        isrc_map={"I-A": "spotify:track:a", "I-C": "spotify:track:c"},
        lookup_overrides={"I-B": IsrcLookup("error", status=429, retry_after=0)},
    )

    job = await _run_queued(real_session_factory, fake)

    assert fake.created is None
    real_db_session.expire_all()
    assert await real_db_session.get(SpotifyDirectMixPlaylist, mix_id) is None
    failed = await real_db_session.get(PlaylistJob, job.id)
    assert failed.status == "failed" and "429" in failed.error


async def _no_sleep(_seconds: float) -> None:
    return None


async def test_sending_queues_the_playlist(client, db_session, shared_account, offline_links):
    ann = await _user(db_session, "ann@example.com", name="Ann")
    await _user(db_session, "bo@example.com", name="Bo")
    res = await _send(client, ann, "bo@example.com")
    assert res.status_code == 201, res.text
    assert res.json()["mix"]["spotify_status"] == "building"
    jobs = (await db_session.scalars(select(PlaylistJob))).all()
    assert [(j.provider, j.status, str(j.direct_mix_id)) for j in jobs] == [
        ("spotify", "queued", res.json()["mix"]["id"])
    ]


async def test_no_shared_account_means_no_spotify_row(
    client, db_session, no_shared_account, offline_links
):
    ann = await _user(db_session, "ann@example.com", name="Ann")
    await _user(db_session, "bo@example.com", name="Bo")
    res = await _send(client, ann, "bo@example.com")
    mix = res.json()["mix"]
    assert mix["spotify_status"] is None and mix["spotify_playlist_url"] is None
    got = (await client.get(f"/api/v1/exchange/mixes/{mix['id']}", headers=_auth(ann))).json()
    assert got["spotify_status"] is None
    assert (await db_session.scalars(select(PlaylistJob))).all() == []


async def test_opening_an_older_mix_queues_it_once(client, db_session, shared_account):
    ann = await _user(db_session, "ann@example.com", name="Ann")
    bo = await _user(db_session, "bo@example.com", name="Bo")
    mix = await _mix(db_session, ann, recipient=bo, thread=await _thread(db_session, ann, bo))
    url = f"/api/v1/exchange/mixes/{mix.id}"

    assert (await client.get(url, headers=_auth(bo))).json()["spotify_status"] == "building"
    assert (await client.get(url, headers=_auth(bo))).json()["spotify_status"] == "building"
    assert len((await db_session.scalars(select(PlaylistJob))).all()) == 1


async def test_ready_playlist_is_linked_with_its_count(client, db_session, shared_account):
    ann = await _user(db_session, "ann@example.com", name="Ann")
    bo = await _user(db_session, "bo@example.com", name="Bo")
    mix = await _mix(db_session, ann, recipient=bo, thread=await _thread(db_session, ann, bo))
    db_session.add(SpotifyDirectMixPlaylist(direct_mix_id=mix.id, playlist_id="pl9", track_count=2))
    await db_session.commit()

    body = (await client.get(f"/api/v1/exchange/mixes/{mix.id}", headers=_auth(bo))).json()
    assert body["spotify_status"] == "ready"
    assert body["spotify_playlist_url"] == "https://open.spotify.com/playlist/pl9"
    assert body["spotify_track_count"] == 2
    assert (await db_session.scalars(select(PlaylistJob))).all() == []


async def test_a_failure_is_retried_only_once_it_is_an_hour_old(client, db_session, shared_account):
    ann = await _user(db_session, "ann@example.com", name="Ann")
    bo = await _user(db_session, "bo@example.com", name="Bo")
    mix = await _mix(db_session, ann, recipient=bo, thread=await _thread(db_session, ann, bo))
    mix_id = mix.id
    now = datetime.now(timezone.utc)
    failed = PlaylistJob(
        direct_mix_id=mix_id,
        provider="spotify",
        status="failed",
        created_at=now - timedelta(minutes=5),
        finished_at=now - timedelta(minutes=5),
        error="boom",
    )
    db_session.add(failed)
    await db_session.commit()
    url = f"/api/v1/exchange/mixes/{mix_id}"

    assert (await client.get(url, headers=_auth(bo))).json()["spotify_status"] == "failed"
    assert len((await db_session.scalars(select(PlaylistJob))).all()) == 1

    failed.created_at = failed.finished_at = now - timedelta(hours=2)
    await db_session.commit()
    assert (await client.get(url, headers=_auth(bo))).json()["spotify_status"] == "building"
    assert len((await db_session.scalars(select(PlaylistJob))).all()) == 2
