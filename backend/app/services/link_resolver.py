"""Keyless paste-a-link resolver (MYS-81).

Replaces the retired Odesli public API for the *paste a link* path of
``POST /api/v1/songs/resolve``. Given a pasted platform URL, it returns a small
song identity (title/artist/isrc/album/thumbnail). Cross-service playback links
are assembled separately by :mod:`app.services.song_links`, exactly as before —
this module only identifies the song.

The linchpin: a submission REQUIRES an ISRC, and only Deezer returns one
keyless. So every path funnels through Deezer:

* Deezer  (``deezer.com/.../track/{id}``) — direct ``GET /track/{id}`` gives
  title/artist/isrc/album/cover. Exact, no search needed.
* Apple   (``music.apple.com`` with ``?i={trackId}``) — iTunes lookup gives
  trackName + artistName (no ISRC) → Deezer-search for the canonical identity.
* Spotify (``open.spotify.com/track/{id}``) — oEmbed gives the track title only
  (no artist) → Deezer-search the title. Weakest path; expected.
* YouTube (``youtube.com/watch``, ``/shorts/``, ``/live/``, ``/embed/``,
  ``youtu.be``, ``music.youtube.com``, ``youtube-nocookie.com/embed/``) — oEmbed
  gives a noisy "Artist - Title (Official Video)" string + author → cleaned →
  Deezer-search. The catalog hit supplies the identity, but the pasted video id
  rides along as the track's YouTube video (ADR 0044). A URL with no video id
  (playlist, channel, handle) is rejected before any lookup.
* Bandcamp (``{artist}.bandcamp.com/track/{slug}``) — no oEmbed and no public
  API, but track pages carry OpenGraph meta: ``og:title`` is reliably
  "Track Title, by Artist Name" → split → Deezer-search.

``ResolvedSong`` (the endpoint's response model, including assembled platform
links) also lives here now that Odesli is gone; the resolver itself returns the
leaner :class:`SongIdentity`.
"""

from __future__ import annotations

import html
import re
import unicodedata
from collections.abc import Callable
from typing import Literal
from urllib.parse import parse_qs, quote, urljoin, urlparse

import httpx
from pydantic import BaseModel

from app.services.deezer_search import (
    DeezerError,
    DeezerRateLimitError,
    DeezerSearchClient,
    DeezerTimeoutError,
    DeezerUnavailableError,
    get_deezer_client,
)
from app.services.song_search import (
    SongSearchService,
    get_default_song_search_service,
    normalize_storefront,
)
from app.services.source_tracks import source_url_for
from app.services.spotify_client import SpotifyClient, get_spotify_client

_DEEZER_TRACK = "https://api.deezer.com/track/{id}"
_ITUNES_LOOKUP = "https://itunes.apple.com/lookup"
_SPOTIFY_OEMBED = "https://open.spotify.com/oembed"
_YOUTUBE_OEMBED = "https://www.youtube.com/oembed"
_DEFAULT_TIMEOUT = 10.0


class ResolvedSong(BaseModel):
    """Normalized, platform-agnostic song identity returned to callers.

    Kept stable across the Odesli -> keyless migration (MYS-81) so the API
    contract and the frontend are unchanged.
    """

    title: str
    artist: str | None = None
    album: str | None = None
    thumbnail_url: str | None = None
    isrc: str | None = None
    # Set only for a source-only result (MYS-201): a Bandcamp/YouTube track with
    # no catalog ISRC, identified by the exact source_key the client submits back.
    source: Literal["youtube", "bandcamp"] | None = None
    source_key: str | None = None
    source_url: str | None = None
    # Bandcamp's numeric track id when the resolved link was a Bandcamp page, for
    # the future embedded player (MYS-204); None otherwise. Best-effort.
    bandcamp_track_id: str | None = None
    # Only platforms that actually have a link for this song are present.
    # Keys are a subset of {"spotify", "appleMusic", "deezer", "youtube",
    # "youtubeMusic", "bandcamp"}.
    platforms: dict[str, str]
    # The exact YouTube video id behind the `youtube` link above, when one was
    # resolved. Echoed back on submit so the server doesn't spend a second
    # search.list call re-resolving the song the client just picked
    # (MysteryMixClub-0rkm) — search.list has its own 100-calls/day bucket, so
    # halving calls per song doubles the ceiling. None when nothing resolved
    # (the youtube link is then a search deep link, not a watch URL).
    youtube_video_id: str | None = None
    # Where youtube_video_id came from (ADR 0044): "pasted" when it is the exact
    # video in the URL the user pasted (a catalog hit or a source-only YouTube
    # track), "api" when the YouTube Data API's search.list found it, None when
    # there is no id. Echoed back on submit so a pasted id is stored as
    # user-supplied, outside ADR 0016's 30-day window for API Data.
    youtube_video_id_origin: Literal["pasted", "api"] | None = None
    # Display only, never persisted or sent on submit (ADR 0044). Set on a pasted
    # YouTube link that matched a catalog track: the video's own title, and
    # whether that video and the catalog match clearly disagree (a cover, remix
    # or different song), so the UI can say what it matched on Spotify/Apple.
    pasted_video_title: str | None = None
    catalog_match_uncertain: bool = False


class SongIdentity(BaseModel):
    """Bare song identity produced by the resolver (no platform links).

    Normally ISRC-backed. When the Deezer funnel finds no catalog match for a
    YouTube/Bandcamp link, the resolver instead returns a *source-only* identity
    (MYS-201): ``isrc`` stays ``None`` and ``source``/``source_key``/``source_url``
    carry the exact source reference so the caller can link it without guessing.
    """

    title: str
    artist: str | None = None
    album: str | None = None
    thumbnail_url: str | None = None
    isrc: str | None = None
    # Set only for a source-only identity; None for a normal catalog track.
    source: Literal["youtube", "bandcamp"] | None = None
    source_key: str | None = None
    source_url: str | None = None
    # Bandcamp's numeric track id, when the link was a Bandcamp page — set for
    # both catalog-hit and source-only Bandcamp resolves, for the embedded player
    # (MYS-204). None for every non-Bandcamp resolve. Best-effort.
    bandcamp_track_id: str | None = None
    # The exact video id from a pasted YouTube URL whose catalog search hit
    # (ADR 0044). The catalog identity still drives Spotify/Apple, but this, not a
    # search.list guess, is the track's YouTube video. None for every other
    # resolve, including a source-only YouTube one (its id is in source_key).
    pasted_youtube_video_id: str | None = None
    # Display only, alongside pasted_youtube_video_id (ADR 0044): the pasted
    # video's raw oEmbed title, and whether it clearly disagrees with the catalog
    # match (see :func:`catalog_match_uncertain`).
    pasted_video_title: str | None = None
    catalog_match_uncertain: bool = False


# --------------------------------------------------------------------------- #
# Errors — a resolver-agnostic hierarchy the router maps to HTTP status codes.
# Callers catch these, never httpx exceptions, so the upstreams stay sealed.
# --------------------------------------------------------------------------- #
class ResolverError(Exception):
    """Base class for all paste-a-link resolution failures."""


class InvalidSongURLError(ResolverError):
    """The supplied URL is malformed or not a resolvable music link (-> 400)."""


class SongNotFoundError(ResolverError):
    """The URL could not be matched to a song (-> 404).

    ``code`` is an optional stable tag for a specific, known failure reason
    (e.g. ``"bandcamp_custom_domain"``) that the router uses to show the
    exception's own message instead of the generic fallback — unset for the
    ordinary "no match" case, which stays generic.
    """

    def __init__(self, message: str = "song not found", *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class ResolverRateLimitError(ResolverError):
    """An upstream returned a rate limit (-> 429)."""


class ResolverTimeoutError(ResolverError):
    """A request to an upstream timed out (-> 504)."""


class ResolverUnavailableError(ResolverError):
    """An upstream returned an unexpected error or was unreachable (-> 502)."""


def _looks_like_url(value: str) -> bool:
    candidate = value.strip().lower()
    return candidate.startswith("http://") or candidate.startswith("https://")


# Bandcamp page fetch hardening (server-side fetch of a user-supplied URL):
# redirects are followed manually, only within the Bandcamp host family, and
# capped; the body read is capped because og:title always sits in <head>.
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_MAX_REDIRECT_HOPS = 3
_MAX_PAGE_BYTES = 1 << 20  # 1 MiB


def _is_bandcamp_host(host: str) -> bool:
    return host == "bandcamp.com" or host.endswith(".bandcamp.com")


def _bandcamp_redirect_target(current: str, location: str | None) -> str:
    """Absolute redirect target, validated to stay on the Bandcamp host family.

    Custom artist domains are out of scope (MYS-200), so an off-family (or
    missing/non-http) target is treated as an unsupported link — the same
    :class:`SongNotFoundError` the user would get pasting it directly. Blindly
    following would let a hostile redirect aim this server-side fetch at
    internal targets (SSRF)."""
    if not location:
        raise SongNotFoundError("could not resolve that link")
    target = urljoin(current, location)
    if not _looks_like_url(target):
        raise SongNotFoundError("could not resolve that link")
    host = (urlparse(target).hostname or "").lower()
    if not _is_bandcamp_host(host):
        # A legitimate Bandcamp Pro custom domain looks identical, at this
        # point, to a hostile redirect target — both are just "not
        # *.bandcamp.com" — so this still refuses to follow it (MYS-200's
        # SSRF guard). Tagged with a code so the router can give the user an
        # accurate reason instead of the generic "not found" (MYS-212 backlog
        # tracks properly supporting custom domains via a resolved-IP check).
        raise SongNotFoundError(
            "this bandcamp link redirects to a custom domain, which isn't "
            "supported yet. try a link that stays on bandcamp.com",
            code="bandcamp_custom_domain",
        )
    return target


# Trailing decorations to strip from a title before a Deezer search: a bracketed
# group ("(Official Video)", "(Full Length Version)", "(Remastered 2022)", "[HD]")
# that YouTube uploaders and the iTunes catalog append, or a trailing "| ..."
# segment. Stripped repeatedly because they stack (e.g. "(Audio) (HD)").
_TITLE_NOISE = re.compile(r"\s*(?:[\(\[][^)\]]*[\)\]]|\|.*)\s*$")


def _clean_title(title: str) -> str:
    """Strip trailing bracket/pipe decorations so a noisy store/upload title
    matches a canonical track (e.g. "American Pie (Full Length Version)" ->
    "American Pie", "Song - Title (Lyric Video)" -> "Song - Title")."""
    cleaned = title.strip()
    while True:
        stripped = _TITLE_NOISE.sub("", cleaned).strip()
        if stripped == cleaned or not stripped:
            break
        cleaned = stripped
    return cleaned or title.strip()


# OpenGraph title extraction, in two steps so the content capture can never
# cross a tag boundary: first isolate the og:title ``<meta>`` tag as a unit
# (``[^>]*`` keeps the match inside one tag, in either attribute order), then
# pull ``content`` out of that tag alone. A one-shot regex with the property
# check *after* a free content capture would instead latch onto an earlier
# meta's ``content=`` (og:site_name, og:type — every real Bandcamp page) and
# swallow across tags. Tradeoff of ``[^>]*``: a literal unescaped ``>`` inside
# a quoted attribute value would break the tag match — acceptable, since
# server-rendered og tags entity-escape those.
# The (?<![\w-]) lookbehinds keep hyphenated attributes like data-property= or
# data-content= from matching (a plain \b would let them through).
_OG_TITLE_META = re.compile(
    r"""<meta\b[^>]*(?<![\w-])property=(["'])og:title\1[^>]*>""",
    re.IGNORECASE,
)
# The quote around ``content`` is captured and backreferenced so a title
# containing the *other* quote character (e.g. an apostrophe inside double
# quotes) doesn't truncate the match.
_META_CONTENT = re.compile(
    r"""(?<![\w-])content=(["'])(?P<content>.*?)\1""",
    re.IGNORECASE,
)


def _og_title(page: str) -> str | None:
    """Extract a page's ``og:title`` meta content, unescaped, or None."""
    tag = _OG_TITLE_META.search(page)
    if not tag:
        return None
    match = _META_CONTENT.search(tag.group(0))
    if not match:
        return None
    content = html.unescape(match.group("content")).strip()
    return content or None


# Bandcamp numeric track id (MYS-201, for the future MYS-204 embedded player).
# Preferred source: the EmbeddedPlayer URL Bandcamp puts in its og:video /
# twitter:player meta tag — ``.../EmbeddedPlayer/v=2/track=<digits>/...``. The
# tag is isolated first, then ``content`` pulled from that tag alone, the same
# tag-first / content-second hygiene and lookbehinds as _OG_TITLE_META so a
# neighbouring meta's content can't bleed in.
_EMBED_PLAYER_META = re.compile(
    r"""<meta\b[^>]*(?<![\w-])(?:property=(["'])og:video\1|name=(["'])twitter:player\2)[^>]*>""",
    re.IGNORECASE,
)
_EMBED_TRACK_ID = re.compile(r"/track=(\d+)")
# Fallback: the data-tralbum JSON blob. Isolate the attribute value (its JSON is
# entity-escaped inside the double-quoted attribute, so ``.*?\1`` captures the
# whole blob), unescape it, then read the id off the FIRST trackinfo entry — the
# track's own id on a /track/ page — anchored so a stray ``"id"`` can't match.
_DATA_TRALBUM_ATTR = re.compile(
    r"""data-tralbum=(["'])(?P<blob>.*?)\1""",
    re.IGNORECASE | re.DOTALL,
)
_TRALBUM_TRACK_ID = re.compile(r'"trackinfo"\s*:\s*\[\s*\{\s*"id"\s*:\s*(\d+)')
# A well-formed Bandcamp track id is bare digits; bound the length defensively.
_BANDCAMP_TRACK_ID = re.compile(r"^\d{1,20}$")


def _bandcamp_track_id(page: str) -> str | None:
    """Best-effort numeric Bandcamp track id from a fetched track page, or None.

    Tries the EmbeddedPlayer meta tag first (exact), then the data-tralbum blob.
    Returns None when neither yields a clean id — a resolve never fails over it,
    and a wrong id is never guessed (both sources are exact references)."""
    tag = _EMBED_PLAYER_META.search(page)
    if tag:
        content = _META_CONTENT.search(tag.group(0))
        if content:
            embed = html.unescape(content.group("content"))
            match = _EMBED_TRACK_ID.search(embed)
            if match and _BANDCAMP_TRACK_ID.match(match.group(1)):
                return match.group(1)
    attr = _DATA_TRALBUM_ATTR.search(page)
    if attr:
        blob = html.unescape(attr.group("blob"))
        match = _TRALBUM_TRACK_ID.search(blob)
        if match and _BANDCAMP_TRACK_ID.match(match.group(1)):
            return match.group(1)
    return None


def _topic_artist(author: str | None) -> str | None:
    """Artist behind a YouTube Music auto-generated "Artist - Topic" channel,
    else None. Other channel names (e.g. "DonMcLeanVEVO") are unreliable artist
    hints, so we don't guess from them."""
    if not author:
        return None
    text = author.strip()
    if text.lower().endswith("- topic"):
        return text[: -len("- topic")].rstrip(" -").strip() or None
    return None


def _channel_artist(author: str | None) -> str | None:
    """The uploading channel as a *display* artist of last resort, else None.

    Deliberately separate from :func:`_topic_artist`, and used only where that
    one has already declined. The channel is a poor identity signal — it is the
    uploader, not necessarily the performer — so this value is for display only
    and is never fed to catalog search (see ``_resolve_youtube``).
    """
    if not author:
        return None
    return author.strip() or None


# A trailing featured-artist segment, bracketed or bare: "Song (feat. X)",
# "Song ft. X", "Artist featuring X". Needs whitespace or a bracket before it so
# a word merely ending in "ft" ("Left") is untouched.
_FEATURING = re.compile(r"(?:^|[\s(\[])(?:feat\.?|ft\.?|featuring)\s.*$", re.IGNORECASE)


# Words that mark a video as a different version of a song. Matched as whole
# words in the raw video title, and only when the catalog title lacks them, so
# "Live Forever" against the catalog's "Live Forever" stays quiet. Cleanup words
# like "official", "video", "lyrics" and "remastered" are deliberately absent.
_VERSION_MARKERS = (
    "cover",
    "remix",
    "live",
    "acoustic",
    "sped up",
    "slowed",
    "instrumental",
    "karaoke",
    "nightcore",
    "reverb",
    "mashup",
    "bootleg",
    "demo",
)


def _match_key(text: str, *, drop_featuring: bool = True) -> str:
    """Normalize a title or artist for a loose agreement check: drop a trailing
    featured-artist segment (unless ``drop_featuring`` is False), strip accents
    (NFKD), casefold, keep only letters, digits and spaces, and collapse
    whitespace."""
    if drop_featuring:
        text = _FEATURING.sub("", text)
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()
    kept = "".join(ch if ch.isalnum() or ch.isspace() else " " for ch in stripped)
    return " ".join(kept.split())


def _loosely_agree(a: str, b: str) -> bool:
    """Whether one normalized value contains the other, on whole words, so
    "Love" doesn't agree with "Glove". An empty side gives no signal and agrees."""
    left, right = _match_key(a), _match_key(b)
    if not left or not right:
        return True
    return f" {left} " in f" {right} " or f" {right} " in f" {left} "


def _version_markers(text: str) -> set[str]:
    """The version-marker words present in ``text``, as whole words. The
    featured-artist segment is kept, so a "[Remix]" after a "(feat. X)" still
    counts."""
    padded = f" {_match_key(text, drop_featuring=False)} "
    return {marker for marker in _VERSION_MARKERS if f" {marker} " in padded}


def catalog_match_uncertain(
    search_title: str,
    search_artist: str | None,
    catalog_title: str,
    catalog_artist: str | None,
    *,
    raw_title: str | None = None,
) -> bool:
    """Whether a pasted YouTube video and its catalog match clearly disagree.

    Pure, for display only (ADR 0044). True when any of these holds:

    * the cleaned search title and the catalog title don't contain one another
      on whole words, after normalizing case, accents, punctuation and a
      trailing "feat." segment;
    * an artist was parsed from the video and it and the catalog artist don't
      contain one another, normalized the same way;
    * ``raw_title``, the video's unescaped title before cleanup, carries a
      version-marker word (cover, remix, live, acoustic, sped up, slowed,
      instrumental, karaoke, nightcore, reverb, mashup, bootleg, demo) that the
      catalog title lacks. This catches the bracketed "(Acoustic Cover)" or
      "(X Remix)" that title cleanup strips before the search.

    "(Official Video)", "(Lyrics)" and "(Remastered)" are not markers and never
    trip it. A same-artist alternate version whose title carries no marker word
    is not caught.
    """
    if not _loosely_agree(search_title, catalog_title):
        return True
    if raw_title is not None and _version_markers(raw_title) - _version_markers(catalog_title):
        return True
    if search_artist is None or not catalog_artist:
        return False
    return not _loosely_agree(search_artist, catalog_artist)


class LinkResolver:
    """Identifies the song behind a pasted platform URL, keyless.

    ``client_factory`` lets tests inject an ``httpx.AsyncClient`` backed by a
    mock transport; in production it defaults to a real client with a timeout.
    The same factory backs the internal Deezer search funnel so tests stay
    fully offline.
    """

    def __init__(
        self,
        *,
        timeout: float = _DEFAULT_TIMEOUT,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
        deezer: DeezerSearchClient | None = None,
        spotify: SpotifyClient | None = None,
        search: SongSearchService | None = None,
    ) -> None:
        self._timeout = timeout
        self._client_factory = client_factory or (lambda: httpx.AsyncClient(timeout=timeout))
        # Reuse the keyless Deezer search for the apple/spotify/youtube funnel.
        self._deezer = deezer or DeezerSearchClient(
            timeout=timeout, client_factory=self._client_factory
        )
        # Title/artist -> identity goes through the provider-selecting search
        # (Apple ISRCs enriched by Deezer, ADR 0039). Without one injected it is
        # plain Deezer, exactly as before.
        self._search = search or SongSearchService(deezer=self._deezer, provider="deezer")
        # Optional: when Spotify is configured, resolve Spotify track ids exactly
        # via its API instead of the lossy oEmbed-title -> Deezer-search path.
        self._spotify = spotify

    # ----------------------------------------------------------------- #
    # HTTP helper — maps httpx/status failures onto the resolver hierarchy.
    # ----------------------------------------------------------------- #
    async def _get_json(self, url: str, params: dict | None = None) -> dict:
        try:
            async with self._client_factory() as client:
                response = await client.get(url, params=params)
        except httpx.TimeoutException as exc:
            raise ResolverTimeoutError("song lookup timed out") from exc
        except httpx.HTTPError as exc:
            raise ResolverUnavailableError("could not reach upstream") from exc

        if response.status_code == 429:
            raise ResolverRateLimitError("upstream rate limit exceeded")
        if response.status_code in (400, 404):
            raise SongNotFoundError("could not resolve that link")
        if response.status_code >= 500:
            raise ResolverUnavailableError(f"upstream returned {response.status_code}")
        if response.status_code != 200:
            raise ResolverUnavailableError(f"unexpected upstream status {response.status_code}")

        try:
            payload = response.json()
        except ValueError as exc:
            raise ResolverUnavailableError("upstream returned a non-JSON body") from exc
        if not isinstance(payload, dict):
            raise SongNotFoundError("unexpected upstream response shape")
        return payload

    async def _get_text(self, url: str) -> str:
        """Like :meth:`_get_json`, for HTML pages, hardened for a server-side
        fetch of a user-supplied URL:

        * Redirects (Bandcamp artist pages occasionally 301) are followed
          manually — only within the Bandcamp host family, capped at
          ``_MAX_REDIRECT_HOPS`` — instead of ``follow_redirects=True``, which
          would follow a hostile redirect anywhere (SSRF).
        * The body read is capped at ``_MAX_PAGE_BYTES``; og:title sits in
          ``<head>``, so anything bigger is truncated, not buffered.
        """
        current = url
        for _ in range(_MAX_REDIRECT_HOPS + 1):
            try:
                async with self._client_factory() as client:
                    # follow_redirects MUST stay False: the SSRF guard hinges on
                    # this loop vetting each Location against the Bandcamp host
                    # family, which httpx's own redirect-following would bypass.
                    async with client.stream("GET", current, follow_redirects=False) as response:
                        if response.status_code in _REDIRECT_STATUSES:
                            current = _bandcamp_redirect_target(
                                current, response.headers.get("location")
                            )
                            continue
                        if response.status_code == 429:
                            raise ResolverRateLimitError("upstream rate limit exceeded")
                        if response.status_code in (400, 404):
                            raise SongNotFoundError("could not resolve that link")
                        if response.status_code >= 500:
                            raise ResolverUnavailableError(
                                f"upstream returned {response.status_code}"
                            )
                        if response.status_code != 200:
                            raise ResolverUnavailableError(
                                f"unexpected upstream status {response.status_code}"
                            )
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            body.extend(chunk)
                            if len(body) >= _MAX_PAGE_BYTES:
                                break
                        return bytes(body[:_MAX_PAGE_BYTES]).decode("utf-8", errors="replace")
            except httpx.TimeoutException as exc:
                raise ResolverTimeoutError("song lookup timed out") from exc
            except httpx.HTTPError as exc:
                raise ResolverUnavailableError("could not reach upstream") from exc
        raise SongNotFoundError("could not resolve that link")

    # ----------------------------------------------------------------- #
    # Deezer search funnel — title (+ optional artist) -> canonical identity.
    # ----------------------------------------------------------------- #
    async def _search_deezer_identity(self, title: str, artist: str | None) -> SongIdentity | None:
        """Deezer search funnel → canonical identity, or ``None`` on a genuine
        miss (Deezer returned no results). Upstream failures (rate limit, timeout,
        unavailable) still raise; only an empty result set is a miss, so the
        source-only callers can distinguish "not in the catalog" from "lookup
        broke" and fall back only in the former case (MYS-201)."""
        try:
            result = await self._search.search(title, artist)
        except DeezerRateLimitError as exc:
            raise ResolverRateLimitError("rate limited, try again shortly") from exc
        except DeezerTimeoutError as exc:
            raise ResolverTimeoutError("song lookup timed out") from exc
        except DeezerUnavailableError as exc:
            raise ResolverUnavailableError("song lookup is unavailable") from exc
        except DeezerError as exc:
            raise SongNotFoundError("could not resolve that link") from exc

        if not result.results:
            return None
        top = result.results[0]
        return SongIdentity(
            title=top.title,
            artist=top.artist,
            album=top.album,
            thumbnail_url=top.thumbnail_url,
            isrc=top.isrc,
        )

    async def _identify_via_deezer_search(self, title: str, artist: str | None) -> SongIdentity:
        identity = await self._search_deezer_identity(title, artist)
        if identity is None:
            raise SongNotFoundError("no matching track found")
        return identity

    # ----------------------------------------------------------------- #
    # Per-platform identification.
    # ----------------------------------------------------------------- #
    async def _resolve_deezer(self, track_id: str) -> SongIdentity:
        data = await self._get_json(_DEEZER_TRACK.format(id=quote(track_id)))
        if data.get("error") or not data.get("title"):
            raise SongNotFoundError("Deezer could not resolve that track")
        album = data.get("album") or {}
        artist = data.get("artist") or {}
        return SongIdentity(
            title=data["title"],
            artist=artist.get("name") or None,
            album=album.get("title") or None,
            thumbnail_url=album.get("cover_big") or album.get("cover") or None,
            isrc=data.get("isrc") or None,
        )

    async def _resolve_apple(self, track_id: str, storefront: str | None = None) -> SongIdentity:
        # Exact path: the catalog resolves the pasted song id in the URL's own
        # storefront straight to its ISRC, and Deezer supplies the identity for
        # it (ADR 0039). Any miss or failure, including Deezer lacking that ISRC,
        # drops to the title-based path below rather than guessing.
        track = await self._search.identify_apple_song(track_id, storefront)
        if track is not None:
            return SongIdentity(
                title=track.title,
                artist=track.artist,
                album=track.album,
                thumbnail_url=track.thumbnail_url,
                isrc=track.isrc,
            )
        data = await self._get_json(_ITUNES_LOOKUP, {"id": track_id})
        results = data.get("results") or []
        if not results:
            raise SongNotFoundError("Apple Music track not found")
        item = results[0]
        name = item.get("trackName")
        if not name:
            raise SongNotFoundError("Apple Music track had no title")
        # iTunes carries no ISRC; funnel through Deezer for canonical identity.
        # Clean version suffixes ("(Full Length Version)") so the search matches.
        return await self._identify_via_deezer_search(
            _clean_title(name), item.get("artistName") or None
        )

    async def _resolve_spotify(self, url: str) -> SongIdentity:
        # Exact path: when Spotify is configured, look the track up by id via its
        # API — gives the real artist + ISRC, fixing the oEmbed-title mis-match
        # where "Serpents" fuzzy-searched to "Serpentskirt" (MYS-100).
        track_id = _spotify_track_id(urlparse(url).path)
        if track_id and self._spotify is not None:
            track = await self._spotify.track_identity_by_id(track_id)
            if track is not None:
                if track.isrc:
                    return SongIdentity(
                        title=track.title,
                        artist=track.artist,
                        album=track.album,
                        thumbnail_url=track.thumbnail_url,
                        isrc=track.isrc,
                    )
                # No ISRC on the Spotify record (rare): still use its exact
                # title+artist for an accurate Deezer match (gets the ISRC).
                return await self._identify_via_deezer_search(track.title, track.artist)

        # Fallback (Spotify unconfigured / lookup failed): oEmbed gives only the
        # track name (no artist), so search on the title alone. Weakest path.
        data = await self._get_json(_SPOTIFY_OEMBED, {"url": url})
        title = data.get("title")
        if not title:
            raise SongNotFoundError("Spotify track not found")
        return await self._identify_via_deezer_search(title, None)

    async def _resolve_youtube(self, url: str, video_id: str) -> SongIdentity:
        # oEmbed is asked about the canonical watch URL rather than the pasted one,
        # so a shorts/live/embed or youtube-nocookie paste is identified the same
        # way as a plain watch link.
        data = await self._get_json(
            _YOUTUBE_OEMBED,
            {"url": f"https://www.youtube.com/watch?v={video_id}", "format": "json"},
        )
        # oEmbed can return HTML entities ("Rock &amp; Roll"). Unescape once, up
        # front, so the catalog search, the mismatch check and every display title
        # see the real characters rather than a stray "amp" word.
        title = html.unescape(data.get("title") or "").strip()
        if not title:
            raise SongNotFoundError("YouTube video not found")
        author_name = html.unescape(data.get("author_name") or "").strip() or None
        cleaned = _clean_title(title)
        # VEVO/official uploads title as "Artist - Title" — split that, since the
        # channel name is an unreliable artist hint. "Artist - Topic" auto-channels
        # instead carry the artist in the channel name (and a bare song title).
        if " - " in cleaned:
            artist_part, title_part = (p.strip() for p in cleaned.split(" - ", 1))
            search_title = title_part
            search_artist: str | None = artist_part or None
        else:
            search_title = cleaned
            search_artist = _topic_artist(author_name)
        identity = await self._search_deezer_identity(search_title, search_artist)
        if identity is not None:
            # Catalog hit keeps the canonical identity, plus the video the user
            # actually pasted: the top search hit may be a different upload, and
            # the track's YouTube link must never be a guess (ADR 0044).
            return identity.model_copy(
                update={
                    "pasted_youtube_video_id": video_id,
                    "pasted_video_title": title,
                    "catalog_match_uncertain": catalog_match_uncertain(
                        search_title,
                        search_artist,
                        identity.title,
                        identity.artist,
                        raw_title=title,
                    ),
                }
            )
        # No catalog match: fall back to a source-only identity keyed on the exact
        # video id — the link is exact, so no fuzzy guess is ever substituted.
        #
        # The uploading channel is the display artist of last resort here: with no
        # " - " in the title and no "- Topic" channel there is nothing else to show,
        # and a null artist made the track unsubmittable outright (the submission
        # schema requires a non-empty artist). It is applied *after* the Deezer
        # lookup above and never passed into it — searching the catalog for
        # artist="DonMcLeanVEVO" would turn today's catalog hits into misses, which
        # is why `_topic_artist` refuses to guess from channel names in the first
        # place. Display only, and only once catalog matching has already failed.
        display_artist = search_artist or _channel_artist(author_name)
        return self._youtube_source_identity(
            url, search_title, display_artist, data.get("thumbnail_url")
        )

    async def _resolve_bandcamp(self, url: str) -> SongIdentity:
        # No oEmbed and no public API — the track page's OpenGraph og:title
        # ("Track Title, by Artist Name") is the only keyless identity source.
        page = await self._get_text(url)
        og_title = _og_title(page)
        if not og_title:
            raise SongNotFoundError("Bandcamp track not found")
        # Split on the LAST ", by " — a title can itself contain ", by ", but
        # an artist name essentially never does.
        title, separator, artist = og_title.rpartition(", by ")
        if not separator:
            title, artist = og_title, ""
        clean_title = _clean_title(title)
        artist_name = artist.strip() or None
        # Grab the numeric track id off the page we already fetched — carried on
        # every Bandcamp resolve (catalog-hit and source-only) since a Bandcamp
        # paste is embeddable either way (MYS-204). Best-effort: may be None.
        bandcamp_track_id = _bandcamp_track_id(page)
        identity = await self._search_deezer_identity(clean_title, artist_name)
        if identity is not None:
            # Catalog hit keeps the canonical identity, plus the Bandcamp id.
            return identity.model_copy(update={"bandcamp_track_id": bandcamp_track_id})
        # No catalog match: fall back to a source-only identity keyed on the exact
        # Bandcamp track page (Bandcamp-only releases are the whole point here).
        #
        # The artist subdomain is the display artist of last resort when og:title
        # had no ", by " separator: with no other artist signal, a null artist
        # made the track unsubmittable outright (the submission schema requires a
        # non-empty artist). Applied *after* the Deezer lookup above and never
        # passed into it — searching the catalog for a slug like "some-label"
        # would turn today's catalog hits into misses, the same reason
        # _resolve_youtube's channel-name fallback is display-only.
        display_artist = artist_name or _bandcamp_slug_display_artist(url)
        return self._bandcamp_source_identity(url, clean_title, display_artist, bandcamp_track_id)

    def _youtube_source_identity(
        self, url: str, title: str, artist: str | None, thumbnail_url: str | None
    ) -> SongIdentity:
        video_id = _youtube_video_id_from_url(url)
        if not video_id:
            raise SongNotFoundError("YouTube video not found")
        source_key = f"youtube:{video_id}"
        source, source_url = source_url_for(source_key)
        return SongIdentity(
            title=title,
            artist=artist,
            thumbnail_url=thumbnail_url,
            source=source,
            source_key=source_key,
            source_url=source_url,
        )

    def _bandcamp_source_identity(
        self, url: str, title: str, artist: str | None, bandcamp_track_id: str | None
    ) -> SongIdentity:
        parts = _bandcamp_source_parts(url)
        if parts is None:
            raise SongNotFoundError("Bandcamp track not found")
        artist_slug, track_slug = parts
        source_key = f"bandcamp:{artist_slug}/{track_slug}"
        source, source_url = source_url_for(source_key)
        return SongIdentity(
            title=title,
            artist=artist,
            source=source,
            source_key=source_key,
            source_url=source_url,
            bandcamp_track_id=bandcamp_track_id,
        )

    # ----------------------------------------------------------------- #
    # Dispatch.
    # ----------------------------------------------------------------- #
    async def resolve(self, url: str) -> SongIdentity:
        """Identify the song behind ``url``. Raises a :class:`ResolverError`
        subclass on any failure (the router maps these to HTTP statuses)."""
        if not isinstance(url, str) or not _looks_like_url(url):
            raise InvalidSongURLError("a valid http(s) URL is required")

        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        host = host.removeprefix("www.")
        path = parsed.path

        if host == "deezer.com" or host.endswith(".deezer.com"):
            track_id = _deezer_track_id(path)
            if track_id is None:
                raise InvalidSongURLError("not a Deezer track URL")
            return await self._resolve_deezer(track_id)

        if host == "music.apple.com":
            apple_ref = _apple_song_ref(parsed.path, parsed.query)
            if apple_ref is None:
                raise InvalidSongURLError("Apple Music URL must reference a track (?i=)")
            return await self._resolve_apple(*apple_ref)

        if host == "open.spotify.com":
            if "/track/" not in path:
                raise InvalidSongURLError("not a Spotify track URL")
            return await self._resolve_spotify(url)

        if host in _YOUTUBE_HOSTS:
            video_id = _youtube_video_id_from_url(url)
            if video_id is None:
                # A playlist, channel, @handle or bare home page names no single
                # video. Rejected before oEmbed so a playlist's title is never
                # searched as though it were a song (ADR 0044).
                raise InvalidSongURLError("not a YouTube video URL")
            return await self._resolve_youtube(url, video_id)

        if _is_bandcamp_host(host):
            if "/track/" not in path:
                raise InvalidSongURLError("not a Bandcamp track URL")
            return await self._resolve_bandcamp(url)

        raise SongNotFoundError("unsupported or unrecognized music link")


def _apple_song_ref(path: str, query: str) -> tuple[str, str | None] | None:
    """``(song_id, storefront)`` from a music.apple.com song URL, or None.

    Two shapes carry a song: an album link with the track in ``?i=`` and a direct
    ``/{storefront}/song/{slug}/{id}`` link. The storefront is the first path
    segment when it is a two-letter code, else None (the caller's default applies).
    """
    front_match = re.match(r"^/([A-Za-z]{2})/", path)
    storefront = normalize_storefront(front_match.group(1)) if front_match else None
    from_query = (parse_qs(query).get("i") or [""])[0]
    if from_query:
        return from_query, storefront
    direct = re.search(r"/song/[^/]+/(\d+)/?$", path)
    if direct:
        return direct.group(1), storefront
    return None


def _deezer_track_id(path: str) -> str | None:
    """Extract a Deezer numeric track id from a URL path, or None.

    Handles both ``/track/{id}`` and localized ``/en/track/{id}`` forms."""
    match = re.search(r"/track/(\d+)", path)
    return match.group(1) if match else None


def _spotify_track_id(path: str) -> str | None:
    """Extract a Spotify base-62 track id from a ``/track/{id}`` path, or None."""
    match = re.search(r"/track/([A-Za-z0-9]+)", path)
    return match.group(1) if match else None


# YouTube ids are exactly 11 URL-safe-base64 chars; anything else is not a video
# id we can build a stable source_key from.
_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YOUTUBE_HOSTS = frozenset(
    {"youtube.com", "music.youtube.com", "m.youtube.com", "youtu.be", "youtube-nocookie.com"}
)
# Path forms that carry the id as the segment after the prefix, rather than in ?v=.
_YOUTUBE_ID_PATH_PREFIXES = ("shorts", "live", "embed")
# Bandcamp source-only slugs: lowercase alphanumerics + hyphens, no leading
# hyphen — matching the subdomain and track-path forms and the source_key regex.
_BANDCAMP_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def _youtube_video_id_from_url(url: str) -> str | None:
    """Extract the 11-char video id from a YouTube URL, or None.

    Handles ``youtu.be/<id>``, the ``watch?v=<id>`` form, and the
    ``/shorts/<id>``, ``/live/<id>`` and ``/embed/<id>`` paths on youtube.com /
    music.youtube.com / m.youtube.com, plus ``youtube-nocookie.com/embed/<id>``.
    Anything else (a playlist, ``/embed/videoseries``, channel, @handle) names
    no single video."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    segments = [part for part in parsed.path.split("/") if part]
    if host == "youtu.be":
        candidate = segments[0] if segments else ""
    elif host == "youtube-nocookie.com":
        candidate = segments[1] if len(segments) >= 2 and segments[0] == "embed" else ""
    elif len(segments) >= 2 and segments[0] in _YOUTUBE_ID_PATH_PREFIXES:
        candidate = segments[1]
    else:
        candidate = (parse_qs(parsed.query).get("v") or [""])[0]
    # "/embed/videoseries?list=..." embeds a playlist; the segment happens to be
    # 11 id-safe characters, so it would otherwise pass for a video id.
    if candidate == "videoseries":
        return None
    return candidate if _YOUTUBE_ID_RE.match(candidate) else None


def _bandcamp_source_parts(url: str) -> tuple[str, str] | None:
    """Extract ``(artist_slug, track_slug)`` from a ``{artist}.bandcamp.com/
    track/{slug}`` URL, or None. Custom artist domains are out of scope
    (MYS-200), so only the ``*.bandcamp.com`` subdomain form yields a key."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if not host.endswith(".bandcamp.com"):
        return None
    artist_slug = host[: -len(".bandcamp.com")]
    match = re.search(r"/track/([^/?#]+)", parsed.path)
    if not match:
        return None
    track_slug = match.group(1)
    if not _BANDCAMP_SLUG_RE.match(artist_slug) or not _BANDCAMP_SLUG_RE.match(track_slug):
        return None
    return artist_slug, track_slug


def _bandcamp_slug_display_artist(url: str) -> str | None:
    """De-slugify the Bandcamp artist subdomain into a display name (e.g.
    "some-band" -> "Some Band"), or None if ``url`` isn't a ``*.bandcamp.com``
    track URL. Display only — see the fallback's use in ``_resolve_bandcamp``
    for why it's never fed into catalog search."""
    parts = _bandcamp_source_parts(url)
    if parts is None:
        return None
    artist_slug, _track_slug = parts
    words = [word for word in artist_slug.split("-") if word]
    return " ".join(word.capitalize() for word in words) or None


def build_link_resolver() -> LinkResolver:
    # Share one keyless Deezer client (its in-process cache) across resolves, and
    # the configured Spotify client for exact Spotify-link resolution (MYS-100).
    return LinkResolver(
        deezer=get_deezer_client(),
        spotify=get_spotify_client(),
        search=get_default_song_search_service(),
    )


_RESOLVER: LinkResolver | None = None


def get_link_resolver() -> LinkResolver:
    """FastAPI dependency providing the paste-a-link resolver. Cached so the
    Deezer search cache survives across requests."""
    global _RESOLVER
    if _RESOLVER is None:
        _RESOLVER = build_link_resolver()
    return _RESOLVER
