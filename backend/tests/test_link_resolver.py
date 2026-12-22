"""Unit tests for app.services.link_resolver (MYS-81).

Every upstream (Deezer track + search, iTunes lookup, Spotify/YouTube oEmbed) is
mocked via httpx.MockTransport injected through the resolver's client_factory —
no network is touched. A single routing handler dispatches by host/path so the
Apple/Spotify/YouTube funnel-through-Deezer-search paths can be exercised
end-to-end. Covers each platform, URL cleaning, invalid-url / not-found, and the
rate-limit / timeout / unavailable error mapping.
"""

import httpx
import pytest

from app.services.link_resolver import (
    InvalidSongURLError,
    LinkResolver,
    ResolverRateLimitError,
    ResolverTimeoutError,
    ResolverUnavailableError,
    SongNotFoundError,
    _bandcamp_track_id,
    _match_key,
    _youtube_video_id_from_url,
    catalog_match_uncertain,
)

# Canonical Deezer search hit used by the Apple/Spotify/YouTube funnel.
_DEEZER_SEARCH_HIT = {
    "data": [
        {
            "id": 3156285,
            "title": "American Pie",
            "isrc": "USEM38600088",
            "artist": {"name": "Don McLean"},
            "album": {
                "title": "American Pie",
                "cover_medium": "https://img/deezer-med.jpg",
            },
            "link": "https://www.deezer.com/track/3156285",
        }
    ],
    "total": 1,
}

# Direct Deezer track lookup payload.
_DEEZER_TRACK = {
    "id": 3156285,
    "title": "American Pie",
    "isrc": "USEM38600088",
    "artist": {"name": "Don McLean"},
    "album": {
        "title": "American Pie",
        "cover_big": "https://img/deezer-big.jpg",
    },
}


def _router(*, search=None, track=None, itunes=None, spotify=None, youtube=None, bandcamp=None):
    """Build a MockTransport handler routing by host/path, with per-host overrides
    (a callable taking the request and returning an httpx.Response)."""

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        path = request.url.path
        if host == "api.deezer.com" and path.startswith("/search"):
            return (search or (lambda r: httpx.Response(200, json=_DEEZER_SEARCH_HIT)))(request)
        if host == "api.deezer.com" and path.startswith("/track/"):
            return (track or (lambda r: httpx.Response(200, json=_DEEZER_TRACK)))(request)
        if host == "itunes.apple.com" and path.startswith("/lookup"):
            return (itunes or (lambda r: httpx.Response(200, json={"results": []})))(request)
        if host == "open.spotify.com" and path.startswith("/oembed"):
            return (spotify or (lambda r: httpx.Response(200, json={})))(request)
        if host == "www.youtube.com" and path.startswith("/oembed"):
            return (youtube or (lambda r: httpx.Response(200, json={})))(request)
        if host == "bandcamp.com" or host.endswith(".bandcamp.com"):
            return (bandcamp or (lambda r: httpx.Response(404)))(request)
        raise AssertionError(f"unexpected request to {host}{path}")

    return handler


def _resolver(handler) -> LinkResolver:
    def factory() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0)

    return LinkResolver(client_factory=factory)


class _FakeSpotify:
    """Stands in for SpotifyClient.track_identity_by_id (exact Spotify-link path)."""

    def __init__(self, track):
        self._track = track
        self.looked_up: str | None = None

    async def track_identity_by_id(self, track_id):
        self.looked_up = track_id
        return self._track


def _resolver_with_spotify(handler, spotify) -> LinkResolver:
    def factory() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0)

    return LinkResolver(client_factory=factory, spotify=spotify)


# --------------------------------------------------------------------------- #
# Deezer — direct track lookup
# --------------------------------------------------------------------------- #


async def test_deezer_direct_track():
    song = await _resolver(_router()).resolve("https://www.deezer.com/track/3156285")
    assert song.title == "American Pie"
    assert song.artist == "Don McLean"
    assert song.isrc == "USEM38600088"
    assert song.album == "American Pie"
    assert song.thumbnail_url == "https://img/deezer-big.jpg"


async def test_deezer_localized_path_track():
    # Localized form /en/track/{id} must still parse the id.
    song = await _resolver(_router()).resolve("https://www.deezer.com/en/track/3156285")
    assert song.isrc == "USEM38600088"


async def test_deezer_non_track_url_is_invalid():
    with pytest.raises(InvalidSongURLError):
        await _resolver(_router()).resolve("https://www.deezer.com/album/123")


async def test_deezer_track_error_body_is_not_found():
    handler = _router(track=lambda r: httpx.Response(200, json={"error": {"code": 800}}))
    with pytest.raises(SongNotFoundError):
        await _resolver(handler).resolve("https://www.deezer.com/track/999")


# --------------------------------------------------------------------------- #
# Apple Music — iTunes lookup -> Deezer search
# --------------------------------------------------------------------------- #


async def test_apple_funnels_through_deezer_search():
    seen: dict[str, str] = {}

    def itunes(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(
            200,
            json={"results": [{"trackName": "American Pie", "artistName": "Don McLean"}]},
        )

    handler = _router(itunes=itunes)
    url = "https://music.apple.com/us/album/american-pie/1440834532?i=1440834619"
    song = await _resolver(handler).resolve(url)
    assert seen["id"] == "1440834619"  # the ?i= track id is looked up
    assert song.title == "American Pie"
    assert song.artist == "Don McLean"
    assert song.isrc == "USEM38600088"  # recovered from Deezer


async def test_apple_without_track_id_is_invalid():
    url = "https://music.apple.com/us/album/american-pie/1440834532"
    with pytest.raises(InvalidSongURLError):
        await _resolver(_router()).resolve(url)


async def test_apple_lookup_empty_is_not_found():
    handler = _router(itunes=lambda r: httpx.Response(200, json={"results": []}))
    url = "https://music.apple.com/us/album/x/1?i=2"
    with pytest.raises(SongNotFoundError):
        await _resolver(handler).resolve(url)


async def test_apple_version_suffix_is_cleaned_before_search():
    # iTunes returns "American Pie (Full Length Version)"; the suffix must be
    # stripped or the strict Deezer query misses the canonical track.
    seen: dict[str, str] = {}

    def itunes(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {"trackName": "American Pie (Full Length Version)", "artistName": "Don McLean"}
                ]
            },
        )

    handler = _router(search=_search_spy(seen), itunes=itunes)
    url = "https://music.apple.com/us/album/x/1?i=2"
    song = await _resolver(handler).resolve(url)
    assert 'track:"American Pie"' in seen["q"]
    assert seen["q"].endswith(" Don McLean") and "artist:" not in seen["q"]
    assert song.isrc == "USEM38600088"


# --------------------------------------------------------------------------- #
# Spotify — oEmbed (title only) -> Deezer search
# --------------------------------------------------------------------------- #


async def test_spotify_funnels_through_deezer_search():
    handler = _router(spotify=lambda r: httpx.Response(200, json={"title": "American Pie"}))
    url = "https://open.spotify.com/track/3PfIrDoz19wz7qK7tYeu62"
    song = await _resolver(handler).resolve(url)
    assert song.title == "American Pie"
    assert song.isrc == "USEM38600088"


async def test_spotify_uses_exact_api_identity_when_configured():
    # With Spotify configured we resolve the track id exactly (artist + ISRC) and
    # never touch the lossy oEmbed-title -> Deezer search that mis-matched
    # "Serpents" -> "Serpentskirt" (MYS-100).
    from app.services.spotify_client import SpotifyTrack

    fake = _FakeSpotify(
        SpotifyTrack(
            title="Serpents",
            artist="Sharon Van Etten",
            album="Epic",
            thumbnail_url="https://img/cover.jpg",
            isrc="US38Y1220103",
        )
    )

    def boom(_r):  # pragma: no cover - must not be hit on the exact path
        raise AssertionError("oEmbed/Deezer must not be called when the API resolves it")

    handler = _router(spotify=boom, search=boom)
    song = await _resolver_with_spotify(handler, fake).resolve(
        "https://open.spotify.com/track/2v05RhwIQx3zbN8O72Ff69"
    )
    assert (song.title, song.artist, song.isrc) == ("Serpents", "Sharon Van Etten", "US38Y1220103")
    assert fake.looked_up == "2v05RhwIQx3zbN8O72Ff69"


async def test_spotify_without_isrc_falls_back_to_deezer_with_artist():
    # If the Spotify record lacks an ISRC (rare), use its exact title+artist for an
    # accurate Deezer match — not a title-only search.
    from app.services.spotify_client import SpotifyTrack

    fake = _FakeSpotify(
        SpotifyTrack(
            title="American Pie", artist="Don McLean", album=None, thumbnail_url=None, isrc=None
        )
    )
    seen: dict = {}

    def search(request):
        seen["q"] = request.url.params.get("q", "")
        return httpx.Response(200, json=_DEEZER_SEARCH_HIT)

    handler = _router(search=search)
    song = await _resolver_with_spotify(handler, fake).resolve(
        "https://open.spotify.com/track/abc123"
    )
    assert song.title == "American Pie"
    assert song.isrc == "USEM38600088"
    assert "Don McLean" in seen["q"]  # artist included, not a title-only search


async def test_spotify_non_track_url_is_invalid():
    with pytest.raises(InvalidSongURLError):
        await _resolver(_router()).resolve("https://open.spotify.com/album/abc")


# --------------------------------------------------------------------------- #
# YouTube — oEmbed (noisy title) cleaned -> Deezer search
# --------------------------------------------------------------------------- #


def _search_spy(seen: dict[str, str]):
    def search(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(200, json=_DEEZER_SEARCH_HIT)

    return search


@pytest.mark.parametrize(
    "raw_title",
    [
        "American Pie [HD]",
        "American Pie (Audio) (HD)",
        "American Pie | Official Music Video",
        "American Pie (Remastered 2022)",
        "American Pie (Official Video)",
    ],
)
async def test_youtube_bare_title_is_cleaned_and_searched(raw_title):
    # A bare song title with a non-Topic channel: the channel ("...VEVO") is an
    # unreliable artist hint and is ignored — search the cleaned title alone.
    seen: dict[str, str] = {}

    def youtube(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"title": raw_title, "author_name": "DonMcLeanVEVO"})

    handler = _router(search=_search_spy(seen), youtube=youtube)
    song = await _resolver(handler).resolve("https://www.youtube.com/watch?v=PRpiBpDy7MQ")
    assert seen["q"] == "American Pie"  # cleaned, no bogus artist filter
    assert song.isrc == "USEM38600088"


async def test_youtube_artist_dash_title_is_split():
    # VEVO/official "Artist - Title (noise)" -> split into a strict artist/track
    # query; the channel name is ignored.
    seen: dict[str, str] = {}

    def youtube(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "title": "Don McLean - American Pie (Lyric Video)",
                "author_name": "DonMcLeanVEVO",
            },
        )

    handler = _router(search=_search_spy(seen), youtube=youtube)
    song = await _resolver(handler).resolve("https://www.youtube.com/watch?v=PRpiBpDy7MQ")
    assert seen["q"].endswith(" Don McLean") and "artist:" not in seen["q"]
    assert 'track:"American Pie"' in seen["q"]
    assert song.isrc == "USEM38600088"


async def test_youtube_topic_channel_supplies_artist():
    # YouTube Music auto-channel: bare title + "Artist - Topic" author is reliable.
    seen: dict[str, str] = {}

    def youtube(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"title": "American Pie", "author_name": "Don McLean - Topic"}
        )

    handler = _router(search=_search_spy(seen), youtube=youtube)
    song = await _resolver(handler).resolve("https://music.youtube.com/watch?v=PRpiBpDy7MQ")
    assert seen["q"].endswith(" Don McLean") and "artist:" not in seen["q"]
    assert 'track:"American Pie"' in seen["q"]
    assert song.isrc == "USEM38600088"


async def test_youtu_be_short_url_resolves():
    handler = _router(youtube=lambda r: httpx.Response(200, json={"title": "American Pie"}))
    song = await _resolver(handler).resolve("https://youtu.be/PRpiBpDy7MQ")
    assert song.isrc == "USEM38600088"


# --------------------------------------------------------------------------- #
# Bandcamp (MYS-200) — track page og:title ("Title, by Artist") -> Deezer search
# --------------------------------------------------------------------------- #


def _bandcamp_page(meta: str) -> str:
    """A minimal Bandcamp-style track page embedding the given <meta> tag."""
    return (
        "<!DOCTYPE html><html><head>"
        '<meta property="og:site_name" content="Cool Band">'
        f"{meta}"
        '<meta property="og:type" content="song">'
        "<title>ignored | Cool Band</title>"
        "</head><body></body></html>"
    )


def _bandcamp_ok(meta: str):
    return lambda r: httpx.Response(200, text=_bandcamp_page(meta))


@pytest.mark.parametrize(
    "url",
    [
        "https://coolband.bandcamp.com/track/song-title",
        "https://bandcamp.com/track/song-title",
    ],
)
async def test_bandcamp_track_funnels_through_deezer_search(url):
    seen: dict[str, str] = {}
    handler = _router(
        search=_search_spy(seen),
        bandcamp=_bandcamp_ok('<meta property="og:title" content="Song Title, by Artist Name">'),
    )
    song = await _resolver(handler).resolve(url)
    assert 'track:"Song Title"' in seen["q"]
    assert seen["q"].endswith(" Artist Name") and "artist:" not in seen["q"]
    # Canonical identity comes from the Deezer hit, ISRC included.
    assert song.title == "American Pie"
    assert song.artist == "Don McLean"
    assert song.isrc == "USEM38600088"


async def test_bandcamp_content_first_attribute_order_and_entities():
    # Attribute order flipped (content before property) plus HTML entities in the
    # title — both must still parse and unescape before the split.
    seen: dict[str, str] = {}
    handler = _router(
        search=_search_spy(seen),
        bandcamp=_bandcamp_ok(
            '<meta content="Don&#39;t Stop, by Rock &amp; Roll Band" property="og:title">'
        ),
    )
    song = await _resolver(handler).resolve("https://x.bandcamp.com/track/dont-stop")
    assert 'track:"Don\'t Stop"' in seen["q"]
    assert seen["q"].endswith(" Rock & Roll Band") and "artist:" not in seen["q"]
    assert song.isrc == "USEM38600088"


async def test_bandcamp_title_containing_by_splits_on_last():
    # A title can itself contain ", by " — the split must take the LAST one.
    seen: dict[str, str] = {}
    handler = _router(
        search=_search_spy(seen),
        bandcamp=_bandcamp_ok(
            '<meta property="og:title" content="Standing, by the Sea, by Cool Band">'
        ),
    )
    await _resolver(handler).resolve("https://coolband.bandcamp.com/track/standing-by-the-sea")
    assert 'track:"Standing, by the Sea"' in seen["q"]
    assert seen["q"].endswith(" Cool Band") and "artist:" not in seen["q"]


async def test_bandcamp_title_without_by_searches_title_only():
    # No ", by " separator: the whole og:title is the title, artist None — so the
    # Deezer query is the bare title with no track:"" filter or artist term.
    seen: dict[str, str] = {}
    handler = _router(
        search=_search_spy(seen),
        bandcamp=_bandcamp_ok('<meta property="og:title" content="Untitled Track">'),
    )
    song = await _resolver(handler).resolve("https://x.bandcamp.com/track/untitled")
    assert seen["q"] == "Untitled Track"
    assert song.isrc == "USEM38600088"


async def test_bandcamp_follows_redirects_to_track_page():
    # Bandcamp artist pages occasionally 301; the fetch must follow through.
    def bandcamp(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/track/old-slug":
            return httpx.Response(
                301, headers={"Location": "https://coolband.bandcamp.com/track/new-slug"}
            )
        return httpx.Response(
            200,
            text=_bandcamp_page('<meta property="og:title" content="Song Title, by Artist Name">'),
        )

    handler = _router(bandcamp=bandcamp)
    song = await _resolver(handler).resolve("https://coolband.bandcamp.com/track/old-slug")
    assert song.isrc == "USEM38600088"


# --- Redirect hardening (SSRF) + body cap + attribute spoofing ---------------


def _recording_handler(route):
    """Wrap a request->Response callable, recording every request it serves."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return route(request)

    return handler, calls


@pytest.mark.parametrize(
    "location",
    [
        "https://evil.example.com/",
        "http://169.254.169.254/latest/meta-data/",
        "https://bandcamp.com.evil.com/track/x",  # suffix-spoofed host
        "ftp://coolband.bandcamp.com/track/x",  # right host, non-http scheme
    ],
)
async def test_bandcamp_hostile_redirect_is_rejected_and_never_fetched(location):
    # A redirect off the Bandcamp host family (or off http/https) must be
    # refused as not-found — and the hostile target must never be requested.
    def route(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": location})

    handler, calls = _recording_handler(route)
    with pytest.raises(SongNotFoundError):
        await _resolver(handler).resolve("https://coolband.bandcamp.com/track/x")
    # Only the original Bandcamp fetch happened; the redirect target was not.
    assert [c.url.host for c in calls] == ["coolband.bandcamp.com"]


async def test_bandcamp_custom_domain_redirect_is_tagged_and_never_fetched():
    # A legitimate Bandcamp Pro custom domain (e.g. a label's own site) is,
    # at the code level, indistinguishable from a hostile off-family
    # redirect — still refused (MYS-200 SSRF guard), but tagged with a code
    # (MYS-212) so the caller can give an accurate reason instead of the
    # generic "not found".
    def route(request: httpx.Request) -> httpx.Response:
        return httpx.Response(301, headers={"Location": "https://wrwtfww.com/track/1224-live"})

    handler, calls = _recording_handler(route)
    with pytest.raises(SongNotFoundError) as exc_info:
        await _resolver(handler).resolve("https://wrwtfww.bandcamp.com/track/1224-live")
    assert exc_info.value.code == "bandcamp_custom_domain"
    assert "custom domain" in str(exc_info.value)
    assert [c.url.host for c in calls] == ["wrwtfww.bandcamp.com"]


async def test_bandcamp_redirect_without_location_is_not_found():
    handler, calls = _recording_handler(lambda r: httpx.Response(301))
    with pytest.raises(SongNotFoundError):
        await _resolver(handler).resolve("https://coolband.bandcamp.com/track/x")
    assert len(calls) == 1


async def test_bandcamp_redirect_chain_within_hop_budget_resolves():
    # 3 hops (the max) then a 200 page: resolves, in exactly 4 Bandcamp fetches.
    chain = {
        "/track/a": "https://coolband.bandcamp.com/track/b",
        "/track/b": "https://bandcamp.com/track/c",
        "/track/c": "https://other.bandcamp.com/track/d",
    }

    def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.deezer.com":
            return httpx.Response(200, json=_DEEZER_SEARCH_HIT)
        target = chain.get(request.url.path)
        if target:
            return httpx.Response(302, headers={"Location": target})
        return httpx.Response(
            200,
            text=_bandcamp_page('<meta property="og:title" content="Song Title, by Artist Name">'),
        )

    handler, calls = _recording_handler(route)
    song = await _resolver(handler).resolve("https://coolband.bandcamp.com/track/a")
    assert song.isrc == "USEM38600088"
    bandcamp_calls = [c for c in calls if c.url.host.endswith("bandcamp.com")]
    assert len(bandcamp_calls) == 4  # _MAX_REDIRECT_HOPS (3) + the final page


async def test_bandcamp_redirect_loop_exhausts_hops_and_is_not_found():
    # Same-family redirects forever: give up after the hop budget, not-found.
    def route(request: httpx.Request) -> httpx.Response:
        return httpx.Response(301, headers={"Location": "https://coolband.bandcamp.com/track/x"})

    handler, calls = _recording_handler(route)
    with pytest.raises(SongNotFoundError):
        await _resolver(handler).resolve("https://coolband.bandcamp.com/track/x")
    assert len(calls) == 4  # _MAX_REDIRECT_HOPS (3) + 1 initial fetch, then stop


async def test_bandcamp_relative_redirect_location_resolves():
    # A relative Location resolves against the current URL and stays on-host.
    def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.deezer.com":
            return httpx.Response(200, json=_DEEZER_SEARCH_HIT)
        if request.url.path == "/track/old-slug":
            return httpx.Response(302, headers={"Location": "/track/new-slug"})
        return httpx.Response(
            200,
            text=_bandcamp_page('<meta property="og:title" content="Song Title, by Artist Name">'),
        )

    handler, calls = _recording_handler(route)
    song = await _resolver(handler).resolve("https://coolband.bandcamp.com/track/old-slug")
    assert song.isrc == "USEM38600088"
    assert calls[1].url.path == "/track/new-slug"
    assert calls[1].url.host == "coolband.bandcamp.com"


async def test_bandcamp_oversized_body_is_truncated_but_still_resolves():
    # og:title sits in <head>; a body padded past the 1 MiB cap must not break
    # resolution (the read is truncated, not buffered or failed).
    page = _bandcamp_page('<meta property="og:title" content="Song Title, by Artist Name">') + (
        "x" * (1 << 20)
    )
    handler = _router(bandcamp=lambda r: httpx.Response(200, text=page))
    song = await _resolver(handler).resolve("https://coolband.bandcamp.com/track/big")
    assert song.isrc == "USEM38600088"


async def test_bandcamp_data_property_meta_cannot_spoof_og_title():
    # data-property="og:title" is NOT property="og:title" — a decoy tag before
    # the real one must not win the extraction.
    seen: dict[str, str] = {}
    handler = _router(
        search=_search_spy(seen),
        bandcamp=_bandcamp_ok(
            '<meta data-property="og:title" content="Wrong Title, by Wrong Artist">'
            '<meta property="og:title" content="Song Title, by Artist Name">'
        ),
    )
    await _resolver(handler).resolve("https://coolband.bandcamp.com/track/x")
    assert 'track:"Song Title"' in seen["q"]
    assert seen["q"].endswith(" Artist Name") and "artist:" not in seen["q"]


async def test_bandcamp_data_content_attribute_cannot_spoof_content():
    # Inside the real og:title tag, data-content= must not shadow content=.
    seen: dict[str, str] = {}
    handler = _router(
        search=_search_spy(seen),
        bandcamp=_bandcamp_ok(
            '<meta data-content="Wrong Title, by Wrong Artist"'
            ' property="og:title" content="Song Title, by Artist Name">'
        ),
    )
    await _resolver(handler).resolve("https://coolband.bandcamp.com/track/x")
    assert 'track:"Song Title"' in seen["q"]
    assert seen["q"].endswith(" Artist Name") and "artist:" not in seen["q"]


async def test_bandcamp_page_without_og_title_is_not_found():
    handler = _router(bandcamp=lambda r: httpx.Response(200, text="<html><head></head></html>"))
    with pytest.raises(SongNotFoundError):
        await _resolver(handler).resolve("https://x.bandcamp.com/track/mystery")


async def test_bandcamp_empty_og_title_is_not_found():
    handler = _router(bandcamp=_bandcamp_ok('<meta property="og:title" content="">'))
    with pytest.raises(SongNotFoundError):
        await _resolver(handler).resolve("https://x.bandcamp.com/track/mystery")


async def test_bandcamp_non_track_url_is_invalid():
    with pytest.raises(InvalidSongURLError):
        await _resolver(_router()).resolve("https://artist.bandcamp.com/album/whatever")


async def test_bandcamp_page_404_is_not_found():
    handler = _router(bandcamp=lambda r: httpx.Response(404))
    with pytest.raises(SongNotFoundError):
        await _resolver(handler).resolve("https://x.bandcamp.com/track/gone")


async def test_bandcamp_timeout_maps_to_resolver_timeout():
    def bandcamp(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("slow", request=request)

    handler = _router(bandcamp=bandcamp)
    with pytest.raises(ResolverTimeoutError):
        await _resolver(handler).resolve("https://x.bandcamp.com/track/slow")


async def test_bandcamp_server_error_maps_to_unavailable():
    handler = _router(bandcamp=lambda r: httpx.Response(503))
    with pytest.raises(ResolverUnavailableError):
        await _resolver(handler).resolve("https://x.bandcamp.com/track/down")


async def test_bandcamp_rate_limit_maps_to_resolver_rate_limit():
    handler = _router(bandcamp=lambda r: httpx.Response(429))
    with pytest.raises(ResolverRateLimitError):
        await _resolver(handler).resolve("https://x.bandcamp.com/track/busy")


# --------------------------------------------------------------------------- #
# Bandcamp numeric track id (MYS-201, for the MYS-204 embedded player)
# --------------------------------------------------------------------------- #

# A representative EmbeddedPlayer URL Bandcamp puts in og:video / twitter:player.
_EMBED = "https://bandcamp.com/EmbeddedPlayer/v=2/track={id}/size=large/tracklist=false/"


def _tralbum(blob: str) -> str:
    """A data-tralbum element whose JSON is entity-escaped inside the (double-
    quoted) attribute, exactly as Bandcamp server-renders it."""
    escaped = blob.replace('"', "&quot;")
    return f'<div data-tralbum="{escaped}"></div>'


def test_bandcamp_track_id_from_og_video_embed_meta():
    page = _bandcamp_page(f'<meta property="og:video" content="{_EMBED.format(id="123456789")}">')
    assert _bandcamp_track_id(page) == "123456789"


def test_bandcamp_track_id_from_twitter_player_meta():
    page = _bandcamp_page(f'<meta name="twitter:player" content="{_EMBED.format(id="987654321")}">')
    assert _bandcamp_track_id(page) == "987654321"


def test_bandcamp_track_id_falls_back_to_tralbum_trackinfo_over_album_id():
    # No embed meta: read the FIRST trackinfo id, not the album_id that precedes it.
    page = _bandcamp_page(_tralbum('{"album_id":999,"trackinfo":[{"id":555444,"title":"x"}]}'))
    assert _bandcamp_track_id(page) == "555444"


def test_bandcamp_track_id_prefers_embed_over_tralbum():
    page = _bandcamp_page(
        f'<meta property="og:video" content="{_EMBED.format(id="111")}">'
        + _tralbum('{"trackinfo":[{"id":222}]}')
    )
    assert _bandcamp_track_id(page) == "111"


def test_bandcamp_track_id_none_when_neither_source_present():
    page = _bandcamp_page('<meta property="og:title" content="Song, by Artist">')
    assert _bandcamp_track_id(page) is None


def test_bandcamp_track_id_non_digit_embed_not_captured():
    # track=<non-digits>: the id regex requires digits, so nothing is captured.
    page = _bandcamp_page('<meta property="og:video" content="https://bandcamp.com/E/track=abc/">')
    assert _bandcamp_track_id(page) is None


def test_bandcamp_track_id_overlong_is_rejected():
    # A run longer than 20 digits fails the defensive length bound -> None.
    embed = _EMBED.format(id="1" * 21)
    page = _bandcamp_page(f'<meta property="og:video" content="{embed}">')
    assert _bandcamp_track_id(page) is None


async def test_bandcamp_catalog_hit_carries_track_id():
    # A catalog match keeps the canonical Deezer identity AND the Bandcamp id.
    handler = _router(
        bandcamp=_bandcamp_ok(
            '<meta property="og:title" content="Song Title, by Artist Name">'
            f'<meta property="og:video" content="{_EMBED.format(id="424242")}">'
        )
    )
    song = await _resolver(handler).resolve("https://coolband.bandcamp.com/track/song")
    assert song.isrc == "USEM38600088"  # canonical identity from Deezer
    assert song.bandcamp_track_id == "424242"


async def test_bandcamp_source_only_carries_track_id():
    handler = _router(
        search=_EMPTY_SEARCH,
        bandcamp=_bandcamp_ok(
            '<meta property="og:title" content="Bedroom Demo, by Cool Band">'
            f'<meta property="og:video" content="{_EMBED.format(id="7777")}">'
        ),
    )
    song = await _resolver(handler).resolve("https://coolband.bandcamp.com/track/bedroom-demo")
    assert song.source == "bandcamp"
    assert song.isrc is None
    assert song.bandcamp_track_id == "7777"


async def test_bandcamp_resolve_unaffected_when_no_track_id():
    # A page without an embed/tralbum id still resolves; the id is just None.
    handler = _router(
        bandcamp=_bandcamp_ok('<meta property="og:title" content="Song Title, by Artist Name">')
    )
    song = await _resolver(handler).resolve("https://coolband.bandcamp.com/track/song")
    assert song.isrc == "USEM38600088"
    assert song.bandcamp_track_id is None


async def test_non_bandcamp_resolves_have_no_track_id():
    # YouTube and direct Deezer paths never set a Bandcamp id.
    yt = await _resolver(
        _router(youtube=lambda r: httpx.Response(200, json={"title": "American Pie"}))
    ).resolve("https://youtu.be/PRpiBpDy7MQ")
    assert yt.bandcamp_track_id is None
    dz = await _resolver(_router()).resolve("https://www.deezer.com/track/3156285")
    assert dz.bandcamp_track_id is None


# --------------------------------------------------------------------------- #
# Dispatch + error mapping
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("bad", ["", "not a url", "ftp://x", "spotify:track:2"])
async def test_invalid_url_raises_before_any_request(bad):
    def handler(_request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no HTTP should be called for an invalid URL")

    with pytest.raises(InvalidSongURLError):
        await _resolver(handler).resolve(bad)


async def test_unknown_host_is_not_found():
    with pytest.raises(SongNotFoundError):
        await _resolver(_router()).resolve("https://example.com/track/1")


async def test_no_search_match_is_not_found():
    handler = _router(
        spotify=lambda r: httpx.Response(200, json={"title": "obscure"}),
        search=lambda r: httpx.Response(200, json={"data": [], "total": 0}),
    )
    with pytest.raises(SongNotFoundError):
        await _resolver(handler).resolve("https://open.spotify.com/track/abc")


async def test_rate_limit_maps_to_resolver_rate_limit():
    handler = _router(track=lambda r: httpx.Response(429))
    with pytest.raises(ResolverRateLimitError):
        await _resolver(handler).resolve("https://www.deezer.com/track/1")


async def test_timeout_maps_to_resolver_timeout():
    def track(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("slow", request=request)

    handler = _router(track=track)
    with pytest.raises(ResolverTimeoutError):
        await _resolver(handler).resolve("https://www.deezer.com/track/1")


async def test_server_error_maps_to_unavailable():
    handler = _router(track=lambda r: httpx.Response(503))
    with pytest.raises(ResolverUnavailableError):
        await _resolver(handler).resolve("https://www.deezer.com/track/1")


async def test_transport_error_maps_to_unavailable():
    def track(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    handler = _router(track=track)
    with pytest.raises(ResolverUnavailableError):
        await _resolver(handler).resolve("https://www.deezer.com/track/1")


# --------------------------------------------------------------------------- #
# Source-only fallback (MYS-201) — a genuine catalog miss returns a source
# identity keyed on the exact page; an upstream *error* still raises.
# --------------------------------------------------------------------------- #

_EMPTY_SEARCH = lambda r: httpx.Response(200, json={"data": [], "total": 0})  # noqa: E731


async def test_youtube_no_catalog_match_returns_source_identity():
    handler = _router(
        search=_EMPTY_SEARCH,
        youtube=lambda r: httpx.Response(
            200, json={"title": "Bedroom Demo", "author_name": "Nobody"}
        ),
    )
    song = await _resolver(handler).resolve("https://www.youtube.com/watch?v=PRpiBpDy7MQ")
    # No ISRC: identified by the exact video id instead, no fuzzy substitution.
    assert song.isrc is None
    assert song.source == "youtube"
    assert song.source_key == "youtube:PRpiBpDy7MQ"
    assert song.source_url == "https://www.youtube.com/watch?v=PRpiBpDy7MQ"
    # The channel is the display artist of last resort. Without it the artist is
    # null, and the submission schema rejects a null/empty artist outright — which
    # made exactly this kind of YouTube-only track unsubmittable (MysteryMixClub-2ps5).
    assert song.artist == "Nobody"


async def test_youtube_channel_artist_is_display_only_not_a_search_term():
    # The regression guard for the fix above: the channel supplies a *display*
    # artist only after catalog matching has already failed. It must never enter
    # the Deezer query, or a channel like "DonMcLeanVEVO" would turn today's
    # catalog hits into misses.
    seen: dict[str, str] = {}

    def search_miss(request: httpx.Request) -> httpx.Response:
        # Records the query like _search_spy, but misses so the fallback fires.
        seen.update(dict(request.url.params))
        return httpx.Response(200, json={"data": [], "total": 0})

    handler = _router(
        search=search_miss,
        youtube=lambda r: httpx.Response(
            200, json={"title": "Bedroom Demo", "author_name": "DonMcLeanVEVO"}
        ),
    )
    song = await _resolver(handler).resolve("https://www.youtube.com/watch?v=PRpiBpDy7MQ")
    assert seen["q"] == "Bedroom Demo"  # channel absent from the query
    assert song.artist == "DonMcLeanVEVO"  # but present for display
    assert song.isrc is None


async def test_youtube_source_identity_without_author_has_no_artist():
    # Residual gap, documented rather than papered over: oEmbed with no
    # author_name leaves the artist null, and such a track still cannot be
    # submitted. Rare (author_name is effectively always present) but real.
    handler = _router(
        search=_EMPTY_SEARCH,
        youtube=lambda r: httpx.Response(200, json={"title": "Bedroom Demo"}),
    )
    song = await _resolver(handler).resolve("https://www.youtube.com/watch?v=PRpiBpDy7MQ")
    assert song.source_key == "youtube:PRpiBpDy7MQ"
    assert song.artist is None


async def test_bandcamp_no_catalog_match_returns_source_identity():
    handler = _router(
        search=_EMPTY_SEARCH,
        bandcamp=_bandcamp_ok('<meta property="og:title" content="Bedroom Demo, by Cool Band">'),
    )
    song = await _resolver(handler).resolve("https://coolband.bandcamp.com/track/bedroom-demo")
    assert song.isrc is None
    assert song.source == "bandcamp"
    assert song.source_key == "bandcamp:coolband/bedroom-demo"
    assert song.source_url == "https://coolband.bandcamp.com/track/bedroom-demo"
    # The og:title still supplies display metadata, even without a catalog match.
    assert song.title == "Bedroom Demo"
    assert song.artist == "Cool Band"


async def test_bandcamp_no_by_separator_falls_back_to_slug_display_artist():
    # og:title has no ", by " separator: artist_name is None, so without a
    # display fallback the track would be unsubmittable (min_length=1 on the
    # submission schema) -- the exact defect from MysteryMixClub-ifxy.
    handler = _router(
        search=_EMPTY_SEARCH,
        bandcamp=_bandcamp_ok('<meta property="og:title" content="Untitled Track">'),
    )
    song = await _resolver(handler).resolve("https://cool-band.bandcamp.com/track/untitled")
    assert song.isrc is None
    assert song.source == "bandcamp"
    assert song.source_key == "bandcamp:cool-band/untitled"
    assert song.title == "Untitled Track"
    # The artist subdomain, de-slugified, is the display artist of last resort.
    assert song.artist == "Cool Band"


async def test_bandcamp_slug_display_artist_is_display_only_not_a_search_term():
    # Regression guard: the slug supplies a *display* artist only after catalog
    # matching has already failed -- it must never enter the Deezer query, or a
    # slug like "some-official-label" would turn today's catalog hits into misses.
    seen: dict[str, str] = {}

    def search_miss(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(200, json={"data": [], "total": 0})

    handler = _router(
        search=search_miss,
        bandcamp=_bandcamp_ok('<meta property="og:title" content="Untitled Track">'),
    )
    song = await _resolver(handler).resolve("https://cool-band.bandcamp.com/track/untitled")
    assert seen["q"] == "Untitled Track"  # slug absent from the query
    assert song.artist == "Cool Band"  # but present for display


async def test_bandcamp_apex_host_no_match_cannot_form_key_is_not_found():
    # bandcamp.com (no artist subdomain) can't reconstruct an {artist}/{track}
    # key, so a genuine miss there is simply not-found, never a bad guess.
    handler = _router(
        search=_EMPTY_SEARCH,
        bandcamp=_bandcamp_ok('<meta property="og:title" content="Bedroom Demo, by Cool Band">'),
    )
    with pytest.raises(SongNotFoundError):
        await _resolver(handler).resolve("https://bandcamp.com/track/bedroom-demo")


@pytest.mark.parametrize(
    ("search_response", "expected"),
    [
        # Deezer signals a quota/rate limit as HTTP 200 + error code 4.
        (
            lambda r: httpx.Response(200, json={"error": {"code": 4, "message": "quota"}}),
            ResolverRateLimitError,
        ),
        (lambda r: httpx.Response(503), ResolverUnavailableError),
    ],
)
async def test_youtube_source_fallback_not_triggered_on_upstream_error(search_response, expected):
    # A broken Deezer lookup must raise (mapped to 429/502), NOT be mistaken for a
    # catalog miss and silently downgraded to a source-only track.
    handler = _router(
        search=search_response,
        youtube=lambda r: httpx.Response(200, json={"title": "Bedroom Demo"}),
    )
    with pytest.raises(expected):
        await _resolver(handler).resolve("https://www.youtube.com/watch?v=PRpiBpDy7MQ")


async def test_youtube_source_fallback_not_triggered_on_search_timeout():
    def search(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("slow", request=request)

    handler = _router(
        search=search, youtube=lambda r: httpx.Response(200, json={"title": "Bedroom Demo"})
    )
    with pytest.raises(ResolverTimeoutError):
        await _resolver(handler).resolve("https://www.youtube.com/watch?v=PRpiBpDy7MQ")


# --------------------------------------------------------------------------- #
# _get_text pins follow_redirects=False per hop (SSRF guard, MYS-201 intent)
# --------------------------------------------------------------------------- #


def _redirect_recording_resolver(handler):
    """A resolver whose client records the ``follow_redirects`` value handed to
    every ``stream`` call, so a test can assert the manual redirect loop never
    delegates redirect-following to httpx."""
    seen: list[object] = []

    def factory() -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0)
        original_stream = client.stream

        def stream(method, url, **kwargs):
            seen.append(kwargs.get("follow_redirects"))
            return original_stream(method, url, **kwargs)

        client.stream = stream  # type: ignore[method-assign]
        return client

    return LinkResolver(client_factory=factory), seen


async def test_get_text_never_delegates_redirects_to_httpx():
    # A Bandcamp fetch that 301s to a valid on-family page must go through the
    # manual validated loop — every stream() call pins follow_redirects=False.
    def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.deezer.com":
            return httpx.Response(200, json=_DEEZER_SEARCH_HIT)
        if request.url.path == "/track/old-slug":
            return httpx.Response(
                301, headers={"Location": "https://coolband.bandcamp.com/track/new-slug"}
            )
        return httpx.Response(
            200,
            text=_bandcamp_page('<meta property="og:title" content="Song Title, by Artist Name">'),
        )

    resolver, seen = _redirect_recording_resolver(route)
    song = await resolver.resolve("https://coolband.bandcamp.com/track/old-slug")
    assert song.isrc == "USEM38600088"
    # Two Bandcamp hops (the 301 and the final page); Deezer search uses _get_json,
    # not stream, so only the page fetches are recorded here.
    assert seen == [False, False]


# --------------------------------------------------------------------------- #
# Apple Music catalog path (MysteryMixClub-etjx, ADR 0039)
# --------------------------------------------------------------------------- #


class _FakeSearch:
    """Stands in for SongSearchService inside the resolver: records what it was
    asked, answers ``identify_apple_song`` with a canned Deezer track (or None to
    mean "use the old path") and ``search`` with a canned result."""

    def __init__(self, *, track=None, results=None):
        from app.services.deezer_search import SongSearchResult

        self._track = track
        self._results = SongSearchResult(results=results or [])
        self.identified: list[tuple[str, str | None]] = []
        self.searched: list[tuple[str, str | None]] = []

    async def identify_apple_song(self, song_id, storefront=None):
        self.identified.append((song_id, storefront))
        return self._track

    async def search(self, title, artist=None):
        self.searched.append((title, artist))
        return self._results


def _deezer_track_model(**overrides):
    from app.services.deezer_search import SongTrack

    fields = {
        "id": "3643236",
        "title": "Pepper",
        "artist": "Butthole Surfers",
        "album": "Electriclarryland",
        "thumbnail_url": "https://deezer.img/pepper.jpg",
        "isrc": "USCA29600428",
        "resolve_url": "https://www.deezer.com/track/3643236",
    }
    return SongTrack(**{**fields, **overrides})


def _resolver_with_search(handler, search) -> LinkResolver:
    def factory() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0)

    return LinkResolver(client_factory=factory, search=search)


def _no_itunes_allowed(request: httpx.Request) -> httpx.Response:
    raise AssertionError("the iTunes fallback must not run when the catalog resolves")


async def test_apple_url_resolves_through_the_catalog_with_the_urls_storefront():
    search = _FakeSearch(track=_deezer_track_model())
    handler = _router(itunes=_no_itunes_allowed)
    song = await _resolver_with_search(handler, search).resolve(
        "https://music.apple.com/gb/album/pepper/1?i=724788539"
    )

    assert search.identified == [("724788539", "gb")]
    assert (song.title, song.artist, song.album) == (
        "Pepper",
        "Butthole Surfers",
        "Electriclarryland",
    )
    assert song.isrc == "USCA29600428"
    assert song.thumbnail_url == "https://deezer.img/pepper.jpg"


async def test_apple_direct_song_url_is_supported():
    search = _FakeSearch(track=_deezer_track_model())
    song = await _resolver_with_search(_router(itunes=_no_itunes_allowed), search).resolve(
        "https://music.apple.com/jp/song/pepper/724788539"
    )
    assert search.identified == [("724788539", "jp")]
    assert song.isrc == "USCA29600428"


async def test_apple_url_without_a_storefront_segment_passes_none():
    search = _FakeSearch(track=_deezer_track_model())
    await _resolver_with_search(_router(itunes=_no_itunes_allowed), search).resolve(
        "https://music.apple.com/song/pepper/724788539"
    )
    assert search.identified == [("724788539", None)]


async def test_apple_url_storefront_is_lowercased_and_junk_ignored():
    search = _FakeSearch(track=_deezer_track_model())
    resolver = _resolver_with_search(_router(itunes=_no_itunes_allowed), search)
    await resolver.resolve("https://music.apple.com/GB/song/pepper/1")
    await resolver.resolve("https://music.apple.com/usa/song/pepper/2")
    assert search.identified == [("1", "gb"), ("2", None)]


async def test_apple_catalog_miss_falls_back_to_the_itunes_path():
    # identify_apple_song -> None means Apple was unavailable, lacked the song, or
    # Deezer lacked its ISRC. The pre-existing path must then run unchanged.
    search = _FakeSearch(track=None, results=[_deezer_track_model(title="American Pie")])
    seen: dict[str, str] = {}

    def itunes(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(
            200, json={"results": [{"trackName": "American Pie", "artistName": "Don McLean"}]}
        )

    song = await _resolver_with_search(_router(itunes=itunes), search).resolve(
        "https://music.apple.com/us/album/x/1?i=2"
    )
    assert seen["id"] == "2"
    assert search.searched == [("American Pie", "Don McLean")]
    assert song.title == "American Pie"


async def test_apple_catalog_miss_and_empty_itunes_is_still_not_found():
    search = _FakeSearch(track=None)
    handler = _router(itunes=lambda r: httpx.Response(200, json={"results": []}))
    with pytest.raises(SongNotFoundError):
        await _resolver_with_search(handler, search).resolve(
            "https://music.apple.com/us/album/x/1?i=2"
        )


@pytest.mark.parametrize(
    "url",
    [
        "https://music.apple.com/us/album/american-pie/1440834532",  # album, no ?i=
        "https://music.apple.com/us/song/pepper/notanumber",
        "https://music.apple.com/us/song/pepper/",
        "https://music.apple.com/us/playlist/x/pl.abc123",
    ],
)
async def test_apple_urls_that_are_not_a_song_are_invalid(url):
    search = _FakeSearch(track=_deezer_track_model())
    with pytest.raises(InvalidSongURLError):
        await _resolver_with_search(_router(), search).resolve(url)
    assert search.identified == []


async def test_title_funnels_go_through_the_search_service_not_deezer_directly():
    # YouTube/Bandcamp/Spotify-title identification uses the same provider-selecting
    # search, so they get Apple-sourced ISRCs too. A raw Deezer search would raise
    # AssertionError here (no /search route is stubbed).
    search = _FakeSearch(results=[_deezer_track_model(title="American Pie", artist="Don McLean")])

    def youtube(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"title": "Don McLean - American Pie", "author_name": "DonMcLeanVEVO"}
        )

    def no_deezer_search(request: httpx.Request) -> httpx.Response:
        raise AssertionError("resolver must not call Deezer search directly")

    handler = _router(youtube=youtube, search=no_deezer_search)
    song = await _resolver_with_search(handler, search).resolve(
        "https://www.youtube.com/watch?v=PRpiBpDy7MQ"
    )
    assert search.searched == [("American Pie", "Don McLean")]
    assert song.isrc == "USCA29600428"


async def test_resolver_without_an_injected_search_is_plain_deezer_as_before():
    # Default construction must not need Apple credentials or touch Apple.
    song = await _resolver(
        _router(
            itunes=lambda r: httpx.Response(
                200, json={"results": [{"trackName": "American Pie", "artistName": "Don McLean"}]}
            )
        )
    ).resolve("https://music.apple.com/us/album/x/1?i=2")
    assert song.isrc == "USEM38600088"


# --------------------------------------------------------------------------- #
# Pasted YouTube link is the track's YouTube video (MysteryMixClub-vmlf, ADR 0044)
# --------------------------------------------------------------------------- #

_VID = "PRpiBpDy7MQ"


@pytest.mark.parametrize(
    "url",
    [
        f"https://www.youtube.com/watch?v={_VID}",
        f"https://youtube.com/watch?v={_VID}",
        f"https://m.youtube.com/watch?v={_VID}",
        f"https://youtu.be/{_VID}",
        f"https://youtu.be/{_VID}?si=abc123",
        f"https://www.youtube.com/shorts/{_VID}",
        f"https://www.youtube.com/live/{_VID}?feature=share",
        f"https://www.youtube.com/embed/{_VID}",
        f"https://www.youtube-nocookie.com/embed/{_VID}",
        f"https://music.youtube.com/watch?v={_VID}",
        f"https://www.youtube.com/watch?v={_VID}&list=PL1234567890abcdef",
        f"https://www.youtube.com/watch?list=PL1234567890abcdef&v={_VID}&index=3",
    ],
)
def test_youtube_video_id_extracted_from_every_video_form(url):
    assert _youtube_video_id_from_url(url) == _VID


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/playlist?list=PL1234567890abcdef",
        "https://music.youtube.com/playlist?list=OLAK5uy_abcdefghijk",
        "https://www.youtube.com/channel/UC1234567890abcdefghij",
        "https://www.youtube.com/@somehandle",
        "https://www.youtube.com/",
        "https://www.youtube.com",
        "https://www.youtube.com/watch?v=tooShort",
        "https://www.youtube.com/embed/videoseries?list=PL1234567890abcdef",
        "https://www.youtube-nocookie.com/embed/videoseries?list=PL1234567890abcdef",
        "https://www.youtube.com/watch?v=waaaaaaaytoolong",
        "https://www.youtube.com/watch?v=bad!chars!!",
        "https://www.youtube.com/watch",
        "https://youtu.be/",
        "https://www.youtube.com/shorts/",
        "https://www.youtube.com/embed/notvalid",
        f"https://www.youtube-nocookie.com/watch?v={_VID}",
        f"https://www.youtube-nocookie.com/{_VID}",
    ],
)
def test_youtube_urls_naming_no_video_give_none(url):
    assert _youtube_video_id_from_url(url) is None


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/playlist?list=PL1234567890abcdef",
        "https://www.youtube.com/channel/UC1234567890abcdefghij",
        "https://www.youtube.com/@somehandle",
        "https://www.youtube.com/",
        "https://music.youtube.com/playlist?list=OLAK5uy_abcdefghijk",
        "https://www.youtube.com/watch?v=tooShort",
        "https://www.youtube.com/embed/videoseries?list=PL1234567890abcdef",
        "https://www.youtube-nocookie.com/embed/videoseries?list=PL1234567890abcdef",
    ],
)
async def test_youtube_url_without_a_video_is_invalid_before_any_request(url):
    def handler(_request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no HTTP should be made for a YouTube URL with no video")

    with pytest.raises(InvalidSongURLError):
        await _resolver(handler).resolve(url)


async def test_youtube_catalog_hit_carries_the_pasted_video():
    seen_oembed: list[dict[str, str]] = []

    def youtube(request: httpx.Request) -> httpx.Response:
        seen_oembed.append(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "title": "Don McLean - American Pie (Rock &amp; Roll Edition)",
                "author_name": "DonMcLeanVEVO",
            },
        )

    song = await _resolver(_router(youtube=youtube)).resolve(
        f"https://www.youtube.com/watch?v={_VID}"
    )
    # Catalog identity is unchanged...
    assert song.isrc == "USEM38600088"
    assert song.title == "American Pie"
    assert song.artist == "Don McLean"
    assert song.source is None
    # ...plus the exact pasted video and its (unescaped) title.
    assert song.pasted_youtube_video_id == _VID
    assert song.pasted_video_title == "Don McLean - American Pie (Rock & Roll Edition)"
    assert song.catalog_match_uncertain is False
    assert len(seen_oembed) == 1


@pytest.mark.parametrize(
    "url",
    [
        f"https://www.youtube.com/shorts/{_VID}",
        f"https://www.youtube.com/live/{_VID}?feature=share",
        f"https://www.youtube.com/embed/{_VID}",
        f"https://www.youtube-nocookie.com/embed/{_VID}",
        f"https://youtu.be/{_VID}?si=tracking",
        f"https://music.youtube.com/watch?v={_VID}&list=RDAMVM{_VID}",
    ],
)
async def test_youtube_oembed_is_asked_about_the_canonical_watch_url(url):
    seen_oembed: list[dict[str, str]] = []

    def youtube(request: httpx.Request) -> httpx.Response:
        seen_oembed.append(dict(request.url.params))
        return httpx.Response(200, json={"title": "American Pie"})

    song = await _resolver(_router(youtube=youtube)).resolve(url)
    assert seen_oembed == [{"url": f"https://www.youtube.com/watch?v={_VID}", "format": "json"}]
    assert song.pasted_youtube_video_id == _VID


async def test_youtube_live_video_against_a_studio_catalog_title_is_uncertain():
    # Title cleanup strips "(Live)" before the search, so the catalog's studio
    # "American Pie" matches; the raw title's "live" marker is what flags it.
    def youtube(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"title": "Don McLean - American Pie (Live)"})

    song = await _resolver(_router(youtube=youtube)).resolve(
        f"https://www.youtube.com/watch?v={_VID}"
    )
    assert song.title == "American Pie"
    assert song.pasted_youtube_video_id == _VID
    assert song.pasted_video_title == "Don McLean - American Pie (Live)"
    assert song.catalog_match_uncertain is True


async def test_youtube_cover_by_a_different_artist_is_flagged_uncertain():
    def youtube(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"title": "Madonna - American Pie (Official Video)", "author_name": "x"}
        )

    song = await _resolver(_router(youtube=youtube)).resolve(
        f"https://www.youtube.com/watch?v={_VID}"
    )
    assert song.artist == "Don McLean"  # catalog's top hit
    assert song.pasted_youtube_video_id == _VID
    assert song.pasted_video_title == "Madonna - American Pie (Official Video)"
    assert song.catalog_match_uncertain is True


async def test_youtube_title_with_an_escaped_ampersand_is_not_uncertain():
    # oEmbed may hand back HTML entities; "&amp;" must not read as a mismatch
    # against a catalog title containing a literal "&".
    hit = {
        "data": [
            {
                **_DEEZER_SEARCH_HIT["data"][0],
                "title": "Rock & Roll",
                "artist": {"name": "Led Zeppelin"},
            }
        ],
        "total": 1,
    }

    def youtube(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"title": "Led Zeppelin - Rock &amp; Roll"})

    handler = _router(search=lambda r: httpx.Response(200, json=hit), youtube=youtube)
    song = await _resolver(handler).resolve(f"https://www.youtube.com/watch?v={_VID}")
    assert song.pasted_video_title == "Led Zeppelin - Rock & Roll"
    assert song.catalog_match_uncertain is False


async def test_youtube_source_only_carries_no_pasted_fields():
    # The source-only fallback keeps its id in source_key; the catalog-hit fields
    # stay empty so the router doesn't double-report it.
    handler = _router(
        search=_EMPTY_SEARCH,
        youtube=lambda r: httpx.Response(200, json={"title": "Bedroom Demo"}),
    )
    song = await _resolver(handler).resolve(f"https://www.youtube.com/watch?v={_VID}")
    assert song.source_key == f"youtube:{_VID}"
    assert song.pasted_youtube_video_id is None
    assert song.pasted_video_title is None
    assert song.catalog_match_uncertain is False


async def test_non_youtube_resolves_carry_no_pasted_fields():
    song = await _resolver(_router()).resolve("https://www.deezer.com/track/3156285")
    assert song.pasted_youtube_video_id is None
    assert song.pasted_video_title is None
    assert song.catalog_match_uncertain is False


@pytest.mark.parametrize(
    ("search_title", "search_artist", "catalog_title", "catalog_artist", "expected"),
    [
        pytest.param("American Pie", "Don McLean", "American Pie", "Don McLean", False, id="exact"),
        pytest.param(
            "don\u2019t stop believin\u2019!",
            "JOURNEY",
            "Don't Stop Believin'",
            "Journey",
            False,
            id="punctuation-case-curly-quotes",
        ),
        pytest.param(
            "Deja Vu", "Beyonce", "D\u00e9j\u00e0 Vu", "Beyonc\u00e9", False, id="accents"
        ),
        pytest.param(
            "Old Town Road (feat. Billy Ray Cyrus)",
            "Lil Nas X",
            "Old Town Road",
            "Lil Nas X",
            False,
            id="feat-in-title",
        ),
        pytest.param(
            "Lean On", "Major Lazer ft. MO", "Lean On", "Major Lazer", False, id="ft-in-artist"
        ),
        pytest.param(
            "Here Comes the Sun",
            "The Beatles",
            "Here Comes the Sun (Remastered 2009)",
            "The Beatles",
            False,
            id="remastered-suffix",
        ),
        pytest.param("American Pie", None, "American Pie", "Don McLean", False, id="no-artist"),
        pytest.param("Left Behind", "Slipknot", "Left Behind", "Slipknot", False, id="left-behind"),
        pytest.param(
            "Left Behind", "Slipknot", "Left Behind", "Lefty Behind", True, id="left-artist-differs"
        ),
        pytest.param(
            "Hurt", "Johnny Cash", "Hurt", "Nine Inch Nails", True, id="cover-different-artist"
        ),
        pytest.param(
            "Bohemian Rhapsody", "Queen", "Under Pressure", "Queen", True, id="different-song"
        ),
        pytest.param("Love", "Artist", "Glove", "Artist", True, id="love-vs-glove"),
        pytest.param("Love", None, "Glove", None, True, id="love-vs-glove-no-artist"),
        pytest.param("Hurt", "Johnny Cash", "Hurt", None, False, id="no-catalog-artist"),
        pytest.param("Hurt", "Johnny Cash", "Hurt", "", False, id="empty-catalog-artist"),
        pytest.param("!!!", None, "Anything", None, False, id="title-normalizes-empty"),
    ],
)
def test_catalog_match_uncertain(
    search_title, search_artist, catalog_title, catalog_artist, expected
):
    assert (
        catalog_match_uncertain(search_title, search_artist, catalog_title, catalog_artist)
        is expected
    )


@pytest.mark.parametrize(
    ("search_title", "search_artist", "catalog_title", "catalog_artist", "raw_title", "expected"),
    [
        pytest.param(
            "Hallelujah",
            None,
            "Hallelujah",
            "Leonard Cohen",
            "Hallelujah (Acoustic Cover)",
            True,
            id="acoustic-cover",
        ),
        pytest.param(
            "Levitating",
            "Dua Lipa",
            "Levitating",
            "Dua Lipa",
            "Dua Lipa - Levitating (The Blessed Madonna Remix)",
            True,
            id="remix",
        ),
        pytest.param(
            "Levitating",
            "Dua Lipa",
            "Levitating",
            "Dua Lipa",
            "Dua Lipa - Levitating (Sped Up)",
            True,
            id="sped-up",
        ),
        pytest.param(
            "Song (feat. Y)",
            "Artist",
            "Song (feat. Y)",
            "Artist",
            "Artist - Song (feat. Y) [Remix]",
            True,
            id="remix-after-feat",
        ),
        pytest.param(
            "Live Forever",
            "Oasis",
            "Live Forever",
            "Oasis",
            "Oasis - Live Forever",
            False,
            id="marker-word-in-catalog-title",
        ),
        pytest.param(
            "Wonderwall",
            "Oasis",
            "Wonderwall",
            "Oasis",
            "Oasis - Wonderwall (Official Video)",
            False,
            id="official-video",
        ),
        pytest.param(
            "Wonderwall",
            "Oasis",
            "Wonderwall",
            "Oasis",
            "Oasis - Wonderwall (Official Audio)",
            False,
            id="official-audio",
        ),
        pytest.param(
            "Wonderwall",
            "Oasis",
            "Wonderwall",
            "Oasis",
            "Oasis - Wonderwall (Lyrics)",
            False,
            id="lyrics",
        ),
        pytest.param(
            "Here Comes the Sun",
            "The Beatles",
            "Here Comes the Sun",
            "The Beatles",
            "The Beatles - Here Comes the Sun (Remastered 2011)",
            False,
            id="remastered",
        ),
        pytest.param(
            "Song", "Artist", "Song - Live", "Artist", "Artist - Song (Live)", False, id="live-both"
        ),
        pytest.param(
            "Special Delivery",
            "Artist",
            "Special Delivery",
            "Artist",
            "Artist - Special Delivery",
            False,
            id="no-partial-word-marker",
        ),
        pytest.param(
            "Hallelujah",
            None,
            "Hallelujah",
            "Leonard Cohen",
            None,
            False,
            id="raw-title-none-keeps-old-behaviour",
        ),
        pytest.param(
            "Hurt", "Johnny Cash", "Hurt", "Nine Inch Nails", None, True, id="raw-none-artist-check"
        ),
    ],
)
def test_catalog_match_uncertain_version_markers(
    search_title, search_artist, catalog_title, catalog_artist, raw_title, expected
):
    assert (
        catalog_match_uncertain(
            search_title, search_artist, catalog_title, catalog_artist, raw_title=raw_title
        )
        is expected
    )


@pytest.mark.parametrize(
    ("raw", "key"),
    [
        # A word that merely ends in "ft" is not a featured-artist marker.
        ("Left Behind", "left behind"),
        ("Drift Away", "drift away"),
        ("Song ft. Someone", "song"),
        ("Song (feat. Someone)", "song"),
        ("Song [Ft Someone]", "song"),
        ("Artist featuring Someone", "artist"),
        ("  Caf\u00e9   DEL   Mar ", "cafe del mar"),
    ],
)
def test_match_key_normalization(raw, key):
    assert _match_key(raw) == key
