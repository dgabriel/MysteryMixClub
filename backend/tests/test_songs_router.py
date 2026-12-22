"""Endpoint tests for app.routers.songs (MYS-44, MYS-81).

The link-resolver and Deezer service dependencies are overridden with in-memory
fakes so we test the router's auth gate, request/response contract, and the
mapping from service errors to HTTP status codes — without any network or live
keys.
"""

import uuid
from collections.abc import AsyncGenerator

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.jwt import create_access_token
from app.db.session import get_db
from app.main import create_app
from app.models.user import User
from app.services.deezer_search import (
    DeezerRateLimitError,
    DeezerTimeoutError,
    DeezerUnavailableError,
    SongSearchResult,
    SongTrack,
    get_deezer_client,
)
from app.services.link_resolver import (
    ResolverRateLimitError,
    ResolverTimeoutError,
    ResolverUnavailableError,
    SongIdentity,
    SongNotFoundError,
    get_link_resolver,
)
from app.services.song_links import get_link_assembler
from app.services.youtube_resolver import get_youtube_resolver

RESOLVE_URL = "/api/v1/songs/resolve"
SEARCH_URL = "/api/v1/songs/search"

# What the (faked) link assembler returns for any song.
_ASSEMBLED = {
    "spotify": "https://open.spotify.com/search/bad%20guy",
    "appleMusic": "https://music.apple.com/track/9",
    "deezer": "https://www.deezer.com/track/2",
    "youtube": "https://music.youtube.com/search?q=bad%20guy",
}


class _FakeResolver:
    def __init__(self, *, result: SongIdentity | None = None, error: Exception | None = None):
        self._result = result
        self._error = error

    async def resolve(self, url: str) -> SongIdentity:
        if self._error:
            raise self._error
        assert self._result is not None
        return self._result


class _FakeAssembler:
    def __init__(self, platforms: dict[str, str]):
        self._platforms = platforms

    async def assemble(
        self, title, artist=None, isrc=None, *, youtube_video_id=None, fuzzy=True
    ) -> dict[str, str]:
        # Return a copy: assemble_source_links mutates the dict (bandcamp override).
        return dict(self._platforms)


class _FakeDeezer:
    def __init__(self, *, result: SongSearchResult | None = None, error: Exception | None = None):
        self._result = result
        self._error = error

    async def search(self, title: str, artist: str | None = None) -> SongSearchResult:
        if self._error:
            raise self._error
        assert self._result is not None
        return self._result


async def _seed_user(db_session) -> User:
    user = User(email="dj@example.com", display_name="DJ")
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


def _auth_header(user_id: uuid.UUID) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(user_id)}"}


class _FakeYouTube:
    """Records lookups so tests can assert /songs/resolve makes exactly one, and
    that a source-only paste makes none (MysteryMixClub-0rkm)."""

    def __init__(self, video_id: str | None = None):
        self._video_id = video_id
        self.calls: list[tuple[str, str | None]] = []

    async def video_id_for(self, title, artist=None) -> str | None:
        self.calls.append((title, artist))
        return self._video_id


def _build_client(
    session_factory, *, resolver=None, deezer=None, assembler=None, youtube=None
) -> AsyncClient:
    app = create_app()

    async def override_db() -> AsyncGenerator[AsyncSession, None]:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    if resolver is not None:
        app.dependency_overrides[get_link_resolver] = lambda: resolver
    if deezer is not None:
        app.dependency_overrides[get_deezer_client] = lambda: deezer
    if assembler is not None:
        app.dependency_overrides[get_link_assembler] = lambda: assembler
    # Always overridden, never optional: /songs/resolve resolves the video id
    # itself now, so without this the suite would make live YouTube Data API
    # calls against whatever key happens to be in the ambient .env.
    app.dependency_overrides[get_youtube_resolver] = lambda: youtube or _FakeYouTube()

    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


_SONG = SongIdentity(
    title="bad guy",
    artist="Billie Eilish",
    album=None,
    thumbnail_url="https://img/x.jpg",
    isrc="USUM71900764",
)


# --------------------------------------------------------------------------- #
# Auth gate
# --------------------------------------------------------------------------- #


async def test_resolve_requires_auth(session_factory):
    async with _build_client(session_factory, resolver=_FakeResolver(result=_SONG)) as client:
        resp = await client.post(RESOLVE_URL, json={"url": "https://x/y"})
    assert resp.status_code == 401


async def test_search_requires_auth(session_factory):
    async with _build_client(
        session_factory, deezer=_FakeDeezer(result=SongSearchResult(results=[]))
    ) as client:
        resp = await client.get(SEARCH_URL, params={"q": "x"})
    assert resp.status_code == 401


# --------------------------------------------------------------------------- #
# POST /api/v1/songs/resolve
# --------------------------------------------------------------------------- #


async def test_resolve_by_pasted_url(session_factory, db_session):
    # Paste flow: the resolver identifies the song, the assembler builds links.
    user = await _seed_user(db_session)
    async with _build_client(
        session_factory, resolver=_FakeResolver(result=_SONG), assembler=_FakeAssembler(_ASSEMBLED)
    ) as client:
        resp = await client.post(
            RESOLVE_URL,
            json={"url": "https://open.spotify.com/track/2"},
            headers=_auth_header(user.id),
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["title"] == "bad guy"
    assert body["isrc"] == "USUM71900764"
    assert set(body["platforms"]) == {"spotify", "appleMusic", "deezer", "youtube"}


async def test_resolve_by_identity_skips_resolver(session_factory, db_session):
    # Search-selected flow: identity provided, so the resolver is never called.
    user = await _seed_user(db_session)
    boom = _FakeResolver(
        error=AssertionError("resolver must not be called for an identity resolve")
    )
    async with _build_client(
        session_factory, resolver=boom, assembler=_FakeAssembler(_ASSEMBLED)
    ) as client:
        resp = await client.post(
            RESOLVE_URL,
            json={"title": "bad guy", "artist": "Billie Eilish", "isrc": "USUM71900764"},
            headers=_auth_header(user.id),
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["title"] == "bad guy"
    assert set(body["platforms"]) == {"spotify", "appleMusic", "deezer", "youtube"}


async def test_resolve_without_url_or_title_is_422(session_factory, db_session):
    user = await _seed_user(db_session)
    async with _build_client(session_factory, resolver=_FakeResolver(result=_SONG)) as client:
        resp = await client.post(RESOLVE_URL, json={}, headers=_auth_header(user.id))
    assert resp.status_code == 422


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (SongNotFoundError(), 404),
        (ResolverRateLimitError(), 429),
        (ResolverTimeoutError(), 504),
        (ResolverUnavailableError(), 502),
    ],
)
async def test_resolve_maps_service_errors(session_factory, db_session, error, expected):
    user = await _seed_user(db_session)
    async with _build_client(session_factory, resolver=_FakeResolver(error=error)) as client:
        resp = await client.post(
            RESOLVE_URL, json={"url": "https://x/y"}, headers=_auth_header(user.id)
        )
    assert resp.status_code == expected


async def test_resolve_bandcamp_custom_domain_gets_specific_detail(session_factory, db_session):
    # A tagged SongNotFoundError (MYS-212) surfaces its own message instead of
    # the generic "song not found", so the frontend can show an accurate reason.
    user = await _seed_user(db_session)
    error = SongNotFoundError(
        "this bandcamp link redirects to a custom domain, which isn't supported "
        "yet. try a link that stays on bandcamp.com",
        code="bandcamp_custom_domain",
    )
    async with _build_client(session_factory, resolver=_FakeResolver(error=error)) as client:
        resp = await client.post(
            RESOLVE_URL,
            json={"url": "https://wrwtfww.bandcamp.com/track/1224-live"},
            headers=_auth_header(user.id),
        )
    assert resp.status_code == 404
    assert "custom domain" in resp.json()["detail"]


async def test_resolve_untagged_not_found_stays_generic(session_factory, db_session):
    user = await _seed_user(db_session)
    async with _build_client(
        session_factory, resolver=_FakeResolver(error=SongNotFoundError("no match"))
    ) as client:
        resp = await client.post(
            RESOLVE_URL, json={"url": "https://x/y"}, headers=_auth_header(user.id)
        )
    assert resp.status_code == 404
    assert resp.json()["detail"] == "song not found"


# --------------------------------------------------------------------------- #
# POST /api/v1/songs/resolve — source-only opt-in (MYS-201)
# --------------------------------------------------------------------------- #

_SOURCE_SONG = SongIdentity(
    title="Bedroom Demo",
    artist="Cool Band",
    album=None,
    thumbnail_url="https://img/bc.jpg",
    isrc=None,
    source="bandcamp",
    source_key="bandcamp:coolband/bedroom-demo",
    source_url="https://coolband.bandcamp.com/track/bedroom-demo",
)


async def test_resolve_source_only_without_flag_is_404(session_factory, db_session):
    # Back-compat: an existing client (no allow_source_only) gets the same 404 a
    # catalog miss always produced, so nothing about the old contract changes.
    user = await _seed_user(db_session)
    async with _build_client(
        session_factory,
        resolver=_FakeResolver(result=_SOURCE_SONG),
        assembler=_FakeAssembler(_ASSEMBLED),
    ) as client:
        resp = await client.post(
            RESOLVE_URL,
            json={"url": "https://coolband.bandcamp.com/track/bedroom-demo"},
            headers=_auth_header(user.id),
        )
    assert resp.status_code == 404, resp.text


async def test_resolve_source_only_with_flag_returns_source_metadata(session_factory, db_session):
    user = await _seed_user(db_session)
    async with _build_client(
        session_factory,
        resolver=_FakeResolver(result=_SOURCE_SONG),
        assembler=_FakeAssembler(_ASSEMBLED),
    ) as client:
        resp = await client.post(
            RESOLVE_URL,
            json={
                "url": "https://coolband.bandcamp.com/track/bedroom-demo",
                "allow_source_only": True,
            },
            headers=_auth_header(user.id),
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["isrc"] is None
    assert body["source"] == "bandcamp"
    assert body["source_key"] == "bandcamp:coolband/bedroom-demo"
    assert body["source_url"] == "https://coolband.bandcamp.com/track/bedroom-demo"
    assert body["platforms"]  # cross-service links are assembled


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ResolverRateLimitError(), 429),
        (ResolverTimeoutError(), 504),
        (ResolverUnavailableError(), 502),
    ],
)
async def test_resolve_upstream_errors_map_even_with_source_flag(
    session_factory, db_session, error, expected
):
    # The flag only affects a genuine catalog miss; an upstream failure still maps
    # to the same status regardless of allow_source_only.
    user = await _seed_user(db_session)
    async with _build_client(session_factory, resolver=_FakeResolver(error=error)) as client:
        resp = await client.post(
            RESOLVE_URL,
            json={"url": "https://x/y", "allow_source_only": True},
            headers=_auth_header(user.id),
        )
    assert resp.status_code == expected


# --------------------------------------------------------------------------- #
# GET /api/v1/songs/search
# --------------------------------------------------------------------------- #


async def test_search_happy_path(session_factory, db_session):
    user = await _seed_user(db_session)
    result = SongSearchResult(
        results=[
            SongTrack(
                id="id0",
                title="Song 0",
                artist="Artist A",
                album="Album X",
                thumbnail_url="https://img/s.jpg",
                isrc="USUM71900764",
                resolve_url="https://www.deezer.com/track/id0",
            )
        ],
        too_many_results=False,
    )
    async with _build_client(session_factory, deezer=_FakeDeezer(result=result)) as client:
        resp = await client.get(SEARCH_URL, params={"q": "song"}, headers=_auth_header(user.id))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["too_many_results"] is False
    assert body["results"][0]["id"] == "id0"
    assert body["results"][0]["isrc"] == "USUM71900764"
    assert body["results"][0]["resolve_url"] == "https://www.deezer.com/track/id0"


async def test_search_surfaces_too_many_results(session_factory, db_session):
    user = await _seed_user(db_session)
    result = SongSearchResult(results=[], too_many_results=True)
    async with _build_client(session_factory, deezer=_FakeDeezer(result=result)) as client:
        resp = await client.get(SEARCH_URL, params={"q": "love"}, headers=_auth_header(user.id))
    assert resp.status_code == 200
    assert resp.json()["too_many_results"] is True


async def test_search_empty_q_is_422(session_factory, db_session):
    user = await _seed_user(db_session)
    async with _build_client(
        session_factory, deezer=_FakeDeezer(result=SongSearchResult(results=[]))
    ) as client:
        resp = await client.get(SEARCH_URL, params={"q": ""}, headers=_auth_header(user.id))
    assert resp.status_code == 422


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (DeezerRateLimitError(), 429),
        (DeezerTimeoutError(), 504),
        (DeezerUnavailableError(), 502),
    ],
)
async def test_search_maps_service_errors(session_factory, db_session, error, expected):
    user = await _seed_user(db_session)
    async with _build_client(session_factory, deezer=_FakeDeezer(error=error)) as client:
        resp = await client.get(SEARCH_URL, params={"q": "x"}, headers=_auth_header(user.id))
    assert resp.status_code == expected


async def test_search_uses_apple_isrcs_enriched_by_deezer_when_apple_is_active(
    session_factory, db_session, monkeypatch
):
    """The route hands the query to the provider-selecting service (ADR 0039):
    Apple supplies the ISRC, Deezer supplies everything in the response."""
    from app.services.apple_music_client import AppleCatalogSong
    from app.services.song_search import SongSearchService

    class _Apple:
        is_configured = True

        def with_storefront(self, storefront):
            return self

        async def search_songs(self, term):
            return [AppleCatalogSong("a1", "Pepper", "Butthole Surfers", "USCA29600428")]

    class _DeezerByIsrc(_FakeDeezer):
        async def lookup_isrc(self, isrc):
            return SongTrack(
                id="3643236",
                title="Pepper",
                artist="Butthole Surfers",
                album="Electriclarryland",
                thumbnail_url="https://deezer.img/pepper.jpg",
                isrc=isrc,
                resolve_url="https://www.deezer.com/track/3643236",
            )

    deezer = _DeezerByIsrc(result=SongSearchResult(results=[]))
    service = SongSearchService(deezer=deezer, apple=_Apple(), provider="apple")
    monkeypatch.setattr("app.routers.songs.song_search_for", lambda _deezer: service)

    user = await _seed_user(db_session)
    async with _build_client(session_factory, deezer=deezer) as client:
        resp = await client.get(
            SEARCH_URL,
            params={"q": "Pepper", "artist": "Butthole Surfers"},
            headers=_auth_header(user.id),
        )

    assert resp.status_code == 200, resp.text
    row = resp.json()["results"][0]
    assert row["id"] == "3643236"
    assert row["isrc"] == "USCA29600428"
    assert row["thumbnail_url"] == "https://deezer.img/pepper.jpg"
    assert row["resolve_url"] == "https://www.deezer.com/track/3643236"


# --------------------------------------------------------------------------- #
# youtube_video_id passthrough (MysteryMixClub-0rkm)
# --------------------------------------------------------------------------- #


async def test_resolve_returns_the_resolved_video_id(session_factory, db_session):
    """The id must come back so submit can reuse it instead of re-resolving.

    Without this, one song costs two search.list calls against a dedicated
    100-calls/day bucket — halving the platform's ceiling for no benefit.
    """
    user = await _seed_user(db_session)
    youtube = _FakeYouTube(video_id="dQw4w9WgXcQ")

    async with _build_client(
        session_factory, assembler=_FakeAssembler(_ASSEMBLED), youtube=youtube
    ) as client:
        resp = await client.post(
            RESOLVE_URL,
            json={"title": "bad guy", "artist": "Billie Eilish", "isrc": "USUM71900764"},
            headers=_auth_header(user.id),
        )

    assert resp.status_code == 200, resp.text
    assert resp.json()["youtube_video_id"] == "dQw4w9WgXcQ"
    assert youtube.calls == [("bad guy", "Billie Eilish")]  # resolved exactly once


async def test_resolve_returns_null_video_id_when_nothing_matches(session_factory, db_session):
    user = await _seed_user(db_session)

    async with _build_client(
        session_factory, assembler=_FakeAssembler(_ASSEMBLED), youtube=_FakeYouTube(None)
    ) as client:
        resp = await client.post(
            RESOLVE_URL, json={"title": "bad guy"}, headers=_auth_header(user.id)
        )

    assert resp.status_code == 200, resp.text
    assert resp.json()["youtube_video_id"] is None


# --------------------------------------------------------------------------- #
# Pasted YouTube video is the track's YouTube video (MysteryMixClub-vmlf, ADR 0044)
# --------------------------------------------------------------------------- #

_PASTED_ID = "PRpiBpDy7MQ"


class _BoomYouTube:
    """A pasted YouTube catalog hit must never spend a search.list call."""

    async def video_id_for(self, title, artist=None) -> str | None:  # pragma: no cover
        raise AssertionError("search.list must not run for a pasted YouTube video")


class _RecordingAssembler(_FakeAssembler):
    def __init__(self, platforms: dict[str, str]):
        super().__init__(platforms)
        self.video_ids: list[str | None] = []

    async def assemble(
        self, title, artist=None, isrc=None, *, youtube_video_id=None, fuzzy=True
    ) -> dict[str, str]:
        self.video_ids.append(youtube_video_id)
        return dict(self._platforms)


_PASTED_HIT = SongIdentity(
    title="bad guy",
    artist="Billie Eilish",
    album=None,
    thumbnail_url="https://img/x.jpg",
    isrc="USUM71900764",
    pasted_youtube_video_id=_PASTED_ID,
    pasted_video_title="Billie Eilish - bad guy (Live at Glastonbury)",
    catalog_match_uncertain=False,
)


async def test_resolve_pasted_youtube_hit_uses_the_pasted_video(session_factory, db_session):
    user = await _seed_user(db_session)
    assembler = _RecordingAssembler(_ASSEMBLED)
    async with _build_client(
        session_factory,
        resolver=_FakeResolver(result=_PASTED_HIT),
        assembler=assembler,
        youtube=_BoomYouTube(),
    ) as client:
        resp = await client.post(
            RESOLVE_URL,
            json={"url": f"https://www.youtube.com/watch?v={_PASTED_ID}"},
            headers=_auth_header(user.id),
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["youtube_video_id"] == _PASTED_ID
    assert body["youtube_video_id_origin"] == "pasted"
    assert body["isrc"] == "USUM71900764"  # catalog identity still drives the rest
    assert body["pasted_video_title"] == "Billie Eilish - bad guy (Live at Glastonbury)"
    assert body["catalog_match_uncertain"] is False
    # The pasted id, not a guess, is what the links are built from.
    assert assembler.video_ids == [_PASTED_ID]


async def test_resolve_passes_the_mismatch_fields_through(session_factory, db_session):
    user = await _seed_user(db_session)
    cover = _PASTED_HIT.model_copy(
        update={
            "pasted_video_title": "Some Band - bad guy (cover)",
            "catalog_match_uncertain": True,
        }
    )
    async with _build_client(
        session_factory,
        resolver=_FakeResolver(result=cover),
        assembler=_FakeAssembler(_ASSEMBLED),
        youtube=_BoomYouTube(),
    ) as client:
        resp = await client.post(
            RESOLVE_URL,
            json={"url": f"https://youtu.be/{_PASTED_ID}"},
            headers=_auth_header(user.id),
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["pasted_video_title"] == "Some Band - bad guy (cover)"
    assert body["catalog_match_uncertain"] is True
    assert body["youtube_video_id"] == _PASTED_ID
    assert body["youtube_video_id_origin"] == "pasted"


async def test_resolve_search_pick_reports_api_origin(session_factory, db_session):
    user = await _seed_user(db_session)
    youtube = _FakeYouTube(video_id="dQw4w9WgXcQ")
    async with _build_client(
        session_factory, assembler=_FakeAssembler(_ASSEMBLED), youtube=youtube
    ) as client:
        resp = await client.post(
            RESOLVE_URL,
            json={"title": "bad guy", "artist": "Billie Eilish", "isrc": "USUM71900764"},
            headers=_auth_header(user.id),
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["youtube_video_id"] == "dQw4w9WgXcQ"
    assert body["youtube_video_id_origin"] == "api"
    assert body["pasted_video_title"] is None
    assert body["catalog_match_uncertain"] is False
    assert youtube.calls == [("bad guy", "Billie Eilish")]


async def test_resolve_search_pick_with_no_video_has_no_origin(session_factory, db_session):
    user = await _seed_user(db_session)
    async with _build_client(
        session_factory, assembler=_FakeAssembler(_ASSEMBLED), youtube=_FakeYouTube(None)
    ) as client:
        resp = await client.post(
            RESOLVE_URL, json={"title": "bad guy"}, headers=_auth_header(user.id)
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["youtube_video_id"] is None
    assert body["youtube_video_id_origin"] is None


async def test_resolve_non_youtube_paste_reports_api_origin(session_factory, db_session):
    # A Spotify/Deezer/Apple paste has no pasted video, so search.list still runs.
    user = await _seed_user(db_session)
    youtube = _FakeYouTube(video_id="dQw4w9WgXcQ")
    async with _build_client(
        session_factory,
        resolver=_FakeResolver(result=_SONG),
        assembler=_FakeAssembler(_ASSEMBLED),
        youtube=youtube,
    ) as client:
        resp = await client.post(
            RESOLVE_URL,
            json={"url": "https://open.spotify.com/track/2"},
            headers=_auth_header(user.id),
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["youtube_video_id_origin"] == "api"
    assert len(youtube.calls) == 1


async def test_resolve_youtube_source_only_reports_pasted_origin(session_factory, db_session):
    user = await _seed_user(db_session)
    source = SongIdentity(
        title="Bedroom Demo",
        artist="Nobody",
        album=None,
        thumbnail_url=None,
        isrc=None,
        source="youtube",
        source_key=f"youtube:{_PASTED_ID}",
        source_url=f"https://www.youtube.com/watch?v={_PASTED_ID}",
    )
    async with _build_client(
        session_factory,
        resolver=_FakeResolver(result=source),
        assembler=_FakeAssembler(_ASSEMBLED),
        youtube=_BoomYouTube(),
    ) as client:
        resp = await client.post(
            RESOLVE_URL,
            json={"url": source.source_url, "allow_source_only": True},
            headers=_auth_header(user.id),
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["youtube_video_id"] == _PASTED_ID
    assert body["youtube_video_id_origin"] == "pasted"


async def test_resolve_bandcamp_source_only_has_no_origin(session_factory, db_session):
    user = await _seed_user(db_session)
    async with _build_client(
        session_factory,
        resolver=_FakeResolver(result=_SOURCE_SONG),
        assembler=_FakeAssembler(_ASSEMBLED),
        youtube=_BoomYouTube(),
    ) as client:
        resp = await client.post(
            RESOLVE_URL,
            json={"url": _SOURCE_SONG.source_url, "allow_source_only": True},
            headers=_auth_header(user.id),
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["youtube_video_id"] is None
    assert body["youtube_video_id_origin"] is None


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/playlist?list=PL1234567890abcdef",
        "https://www.youtube.com/@somehandle",
        "https://www.youtube.com/channel/UC1234567890abcdefghij",
    ],
)
async def test_resolve_youtube_url_with_no_video_is_400(session_factory, db_session, url):
    # The real resolver, behind a transport that fails the test on any request:
    # the URL is rejected before oEmbed is ever asked.
    import httpx

    from app.services.link_resolver import LinkResolver

    def handler(_request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no HTTP should be made for a YouTube URL with no video")

    resolver = LinkResolver(
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    user = await _seed_user(db_session)
    async with _build_client(
        session_factory, resolver=resolver, assembler=_FakeAssembler(_ASSEMBLED)
    ) as client:
        resp = await client.post(RESOLVE_URL, json={"url": url}, headers=_auth_header(user.id))
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "not a YouTube video URL"
