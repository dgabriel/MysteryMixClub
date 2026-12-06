"""Playlists for person-to-person mystery mixes.

Spotify (MysteryMixClub-ucsmr6.8.2) is one unlisted playlist per mix on the
shared account. Apple Music (ucsmr6.8.3) is further down: each person builds
their own copy into their own library, as with a club mix.


Built by the playlist worker on the same shared playlist account as club
mixes, with three differences from :func:`generate_mix_playlist`:

* **Unlisted** (``public=False``): a private exchange stays off the account's
  profile and out of search, but the link opens for anyone who has it.
* **Named by theme only**: no sender or recipient name ever reaches Spotify.
* **The sender's order**: a direct mix is a sequence someone chose, so it is
  never shuffled.

A direct mix never changes after it is sent, so the playlist is built once; a
re-run only happens after a failure and then creates it if still missing.
"""

from __future__ import annotations

import logging
import uuid
from collections import Counter

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.exchange import (
    AppleDirectMixPlaylist,
    DirectMix,
    DirectMixTrack,
    SpotifyDirectMixPlaylist,
)
from app.models.spotify_connection import SpotifyConnection
from app.services.apple_music_client import AppleMusicClient
from app.services.spotify_client import SpotifyApiError, SpotifyClient
from app.services.spotify_playlist_generation import (
    _MAX_ERROR_SHARE,
    _failure_label,
    _lookup_isrc,
    _playlist_account_access_token,
)

logger = logging.getLogger("app.services.exchange_playlist")

_MAX_NAME = 100
_MAX_DESCRIPTION = 300


def direct_playlist_name(theme: str) -> str:
    return f"MysteryMixClub: {theme.strip()}"[:_MAX_NAME]


def direct_playlist_description() -> str:
    return "A mystery mix someone made for a friend on MysteryMixClub."[:_MAX_DESCRIPTION]


async def generate_direct_mix_playlist(
    direct_mix_id: uuid.UUID,
    connection: SpotifyConnection,
    db: AsyncSession,
    client: SpotifyClient,
) -> SpotifyDirectMixPlaylist | None:
    """Build the mix's unlisted playlist if it doesn't exist yet.

    Returns the stored row, or ``None`` when the mix is gone or Spotify carries
    none of its songs (nothing to make). Raises ``SpotifyTokenCryptoError`` /
    ``SpotifyAuthError`` / ``SpotifyApiError`` on failure, like the club engine,
    so the worker records the job as failed and a later open can re-queue it.
    """
    existing = await db.get(SpotifyDirectMixPlaylist, direct_mix_id)
    if existing is not None:
        return existing
    mix = await db.get(DirectMix, direct_mix_id)
    if mix is None:
        return None
    name = direct_playlist_name(mix.theme)
    isrcs = [
        t.isrc
        for t in await db.scalars(
            select(DirectMixTrack)
            .where(DirectMixTrack.direct_mix_id == direct_mix_id)
            .order_by(DirectMixTrack.position)
        )
    ]

    access_token = await _playlist_account_access_token(client, db, connection)
    app_token = await client.app_access_token()

    uris: list[str] = []
    attempted = errors = 0
    error_reasons: Counter[str] = Counter()
    for isrc in isrcs:
        # A source-only song (Bandcamp/YouTube, no ISRC) can't be on Spotify.
        if not isrc:
            continue
        attempted += 1
        if app_token is None:
            errors += 1
            error_reasons["no-app-token"] += 1
            continue
        result = await _lookup_isrc(client, isrc, app_token)
        if result.outcome == "hit" and result.uri:
            uris.append(result.uri)
        elif result.outcome != "miss":
            errors += 1
            error_reasons[_failure_label(result)] += 1
            if result.status == 429:
                # Still throttled after the retry. Fail the job rather than
                # publish a playlist missing the songs not yet looked up; the
                # next open of the mix queues it again.
                raise SpotifyApiError("spotify rate limited ISRC lookups (http-429)")

    logger.info(
        "spotify playlist for direct mix %s: %d songs, %d matched, %d lookup errors",
        direct_mix_id,
        len(isrcs),
        len(uris),
        errors,
    )
    if attempted and errors >= attempted * _MAX_ERROR_SHARE:
        # A broken integration, not a catalog gap: don't publish a truncated
        # playlist as if it were the whole mix.
        detail = ", ".join(f"{k} x{v}" for k, v in error_reasons.most_common())
        raise SpotifyApiError(
            f"spotify ISRC lookup failed for {errors} of {attempted} tracks ({detail})"
        )
    if not uris:
        return None

    playlist_id, _url = await client.create_playlist(
        access_token, name, direct_playlist_description(), public=False
    )
    await client.add_tracks(access_token, playlist_id, uris)
    row = SpotifyDirectMixPlaylist(
        direct_mix_id=direct_mix_id, playlist_id=playlist_id, track_count=len(uris)
    )
    db.add(row)
    await db.commit()
    return row


async def _tracks_in_order(db: AsyncSession, direct_mix_id: uuid.UUID) -> list[DirectMixTrack]:
    return list(
        await db.scalars(
            select(DirectMixTrack)
            .where(DirectMixTrack.direct_mix_id == direct_mix_id)
            .order_by(DirectMixTrack.position)
        )
    )


async def generate_direct_mix_apple_playlist(
    mix: DirectMix,
    user_id: uuid.UUID,
    music_user_token: str,
    db: AsyncSession,
    client: AppleMusicClient,
) -> AppleDirectMixPlaylist | None:
    """Build the mix into the caller's own Apple Music library.

    Same naming and order as the Spotify playlist. The Music User Token is used
    for this request only and never stored. Songs Apple doesn't carry in the
    caller's storefront are left out rather than failing the playlist; when it
    carries none of them, nothing is created and this returns None. Building
    again (say, after deleting it from the library) replaces the stored row.
    Raises ``AppleMusicAuthError`` / ``AppleMusicApiError``; the route maps them.
    """
    tracks = await _tracks_in_order(db, mix.id)
    # Apple's catalog is regional, so match in the caller's own storefront.
    resolver = client.with_storefront(await client.storefront_for_user(music_user_token))
    song_ids: list[str] = []
    for t in tracks:
        if not t.isrc:
            continue
        song_id = await resolver.catalog_song_id_for_isrc(t.isrc, t.title, t.artist)
        if song_id:
            song_ids.append(song_id)
    if not song_ids:
        return None

    name = direct_playlist_name(mix.theme)
    playlist_id = await client.create_library_playlist(
        music_user_token, name, direct_playlist_description(), song_ids
    )

    row = await db.get(AppleDirectMixPlaylist, (mix.id, user_id))
    if row is None:
        row = AppleDirectMixPlaylist(direct_mix_id=mix.id, user_id=user_id)
        db.add(row)
    row.playlist_id = playlist_id
    row.playlist_name = name
    row.track_count = len(song_ids)
    await db.commit()
    return row
