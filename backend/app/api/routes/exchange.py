"""Person-to-person mystery mixes (MysteryMixClub-ucsmr6).

* ``GET  /api/v1/exchange/threads``              — your threads, plus invites still waiting
* ``GET  /api/v1/exchange/threads/:id``          — one thread: its mixes and shared songs
* ``GET  /api/v1/exchange/can-send?email=``      — would a mix to this address be allowed?
* ``POST /api/v1/exchange/mixes``                — send a mix (3-10 songs) to one address
* ``GET  /api/v1/exchange/mixes/:id``            — one mix, for its sender or recipient
* ``POST /api/v1/exchange/mixes/:id/open``       — the recipient opened it ("seen")
* ``GET  /api/v1/exchange/unsubscribe?token=``   — one-click opt-out of mystery-mix email

Everything but unsubscribe 404s while ``MIX_EXCHANGE_ENABLED`` is off.
Unsubscribe always works: an opt-out link in an old email must keep working.
Rules: app.services.exchange; scope: docs/prd/mystery-mix-exchange.md.
"""

from __future__ import annotations

import html
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from fastapi.responses import HTMLResponse
from jose import JWTError
from pydantic import EmailStr, Field, StringConstraints, model_validator
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes.submissions import (
    BANDCAMP_TRACK_ID_KEY,
    Album,
    AlbumArtUrl,
    BandcampTrackId,
    Isrc,
    Note,
    ShortText,
    SourceKey,
    SubmissionCreate,
    YouTubeVideoId,
    _assemble_track,
)
from app.api.wire import WireModel
from app.auth.deps import get_current_user
from app.auth.jwt import decode_mix_unsubscribe_token
from app.config import Settings, get_settings
from app.db.session import get_db
from app.models.exchange import (
    AppleDirectMixPlaylist,
    DirectMix,
    DirectMixTrack,
    MixEmailUnsubscribe,
    MixThread,
    SpotifyDirectMixPlaylist,
)
from app.models.playlist_job import PlaylistJob
from app.models.invite import Invite
from app.models.user import User
from app.services import exchange as rules
from app.services.apple_music_client import (
    AppleMusicApiError,
    AppleMusicAuthError,
    AppleMusicClient,
    get_apple_music_client,
    library_playlist_url,
)
from app.services.content_filter import reject_if_flagged
from app.services.email import EmailSender, get_email_sender
from app.services.notifications import queue_mystery_mix_email
from app.services.song_links import SongLinkAssembler, get_link_assembler
from app.services.source_tracks import source_fields
from app.services.exchange_playlist import generate_direct_mix_apple_playlist
from app.services.playlist_jobs import enqueue_direct_mix_playlist_job
from app.services.spotify_playlist_generation import playlist_account_user_id
from app.services.youtube_playlist import build_watch_videos_url, normalize_video_ids
from app.services.youtube_resolver import YouTubeResolver, get_youtube_resolver

router = APIRouter(prefix="/exchange", tags=["exchange"])

_INVITE_TOKEN_BYTES = 32

Theme = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
MixNote = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]


def require_enabled(settings: Settings = Depends(get_settings)) -> None:
    if not settings.mix_exchange_enabled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


# --------------------------------------------------------------------------- #
# Wire models
# --------------------------------------------------------------------------- #


class TrackIn(WireModel):
    """A picked song, same shape as a club submission (MYS-201 identity rules)."""

    isrc: Isrc | None = None
    source_key: SourceKey | None = None
    title: ShortText
    artist: ShortText
    album: Album | None = None
    album_art_url: AlbumArtUrl | None = None
    bandcamp_track_id: BandcampTrackId | None = None
    youtube_video_id: YouTubeVideoId | None = None
    note: Note | None = None

    @model_validator(mode="after")
    def _exactly_one_identity(self) -> "TrackIn":
        if bool(self.isrc) == bool(self.source_key):
            raise ValueError("provide exactly one of isrc or source_key")
        return self


class SendMixRequest(WireModel):
    # Exactly one: an address (a new person, or anyone by email), or a thread
    # you are in (a reply), so the client never needs the other person's
    # address, which the thread API deliberately does not expose.
    recipient_email: EmailStr | None = None
    thread_id: uuid.UUID | None = None
    theme: Theme
    note: MixNote | None = None
    tracks: list[TrackIn] = Field(min_length=rules.MIN_TRACKS, max_length=rules.MAX_TRACKS)

    @model_validator(mode="after")
    def _exactly_one_recipient(self) -> "SendMixRequest":
        if (self.recipient_email is None) == (self.thread_id is None):
            raise ValueError("provide exactly one of recipient_email or thread_id")
        return self


class Person(WireModel):
    id: str
    display_name: str


class TrackOut(WireModel):
    position: int
    isrc: str | None
    source: str | None
    source_url: str | None
    title: str
    artist: str
    album: str | None
    album_art_url: str | None
    platform_links: dict[str, Any]
    note: str | None


class ApplePlaylistOut(WireModel):
    # The exact playlist. Opens on desktop only; mobile can't resolve a library
    # playlist link (MysteryMixClub-ap25), so the page names it there instead.
    url: str
    name: str
    track_count: int


class BuildApplePlaylistRequest(WireModel):
    music_user_token: str = Field(min_length=1, max_length=4096)


class MixOut(WireModel):
    id: str
    thread_id: str | None
    theme: str
    note: str | None
    sender: Person
    recipient: Person | None
    recipient_email: str | None
    from_me: bool
    opened_at: datetime | None
    created_at: datetime
    tracks: list[TrackOut]
    # One ad-hoc link that plays the whole mix in order on YouTube, no account
    # needed (MysteryMixClub-ucsmr6.8.1, same builder as a club mix's playlist).
    # None when no track has a saved video; the count lets the page say
    # "N of M on youtube" when some are missing.
    youtube_playlist_url: str | None
    youtube_track_count: int
    # The unlisted Spotify playlist on the shared account
    # (MysteryMixClub-ucsmr6.8.2). Status is "building" while the worker has
    # it, "ready" with a url, "failed" if the last try broke, or None when
    # there's nothing to show (no shared account here, or Spotify carries none
    # of the songs).
    spotify_status: Literal["building", "ready", "failed"] | None
    spotify_playlist_url: str | None
    spotify_track_count: int
    # The viewer's own copy in their Apple Music library
    # (MysteryMixClub-ucsmr6.8.3), or None if they haven't built one. Personal:
    # the other person never sees it, and the link opens only for its owner.
    apple_playlist: ApplePlaylistOut | None


class MixSummary(WireModel):
    id: str
    theme: str
    note: str | None
    from_me: bool
    opened_at: datetime | None
    created_at: datetime
    track_count: int


class SendState(WireModel):
    can_send: bool
    reason: str | None
    message: str | None


class ThreadSummary(WireModel):
    id: str
    other: Person
    last_activity_at: datetime
    latest_theme: str | None
    unopened_count: int
    send: SendState


class PendingInvite(WireModel):
    mix_id: str
    recipient_email: str
    theme: str
    created_at: datetime


class InboxOut(WireModel):
    threads: list[ThreadSummary]
    pending: list[PendingInvite]


class SharedSong(WireModel):
    mix_id: str
    mix_theme: str
    from_me: bool
    sent_at: datetime
    track: TrackOut


class ThreadOut(WireModel):
    id: str
    other: Person
    mixes: list[MixSummary]
    shared_songs: list[SharedSong]
    send: SendState


class CanSendOut(WireModel):
    can_send: bool
    reason: str | None
    message: str | None
    is_member: bool
    display_name: str | None


class SendMixOut(WireModel):
    mix: MixOut
    invited: bool


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _person(user: User) -> Person:
    return Person(id=str(user.id), display_name=rules.display_name(user))


def _track_out(t: DirectMixTrack) -> TrackOut:
    source, source_url = source_fields(t.source_key)
    links = {k: v for k, v in (t.platform_links or {}).items() if k != BANDCAMP_TRACK_ID_KEY}
    return TrackOut(
        position=t.position,
        isrc=t.isrc,
        source=source,
        source_url=source_url,
        title=t.title,
        artist=t.artist,
        album=t.album,
        album_art_url=t.album_art_url,
        platform_links=links,
        note=t.note,
    )


async def _users(db: AsyncSession, ids: set[uuid.UUID]) -> dict[uuid.UUID, User]:
    if not ids:
        return {}
    rows = await db.scalars(select(User).where(User.id.in_(ids)))
    return {u.id: u for u in rows}


# A failed Spotify build is retried when the mix is next opened, but no sooner
# than this, so a lasting outage can't turn every page load into a new job.
_SPOTIFY_RETRY_AFTER = timedelta(hours=1)


async def _latest_spotify_job(db: AsyncSession, mix_id: uuid.UUID) -> PlaylistJob | None:
    return await db.scalar(
        select(PlaylistJob)
        .where(PlaylistJob.direct_mix_id == mix_id, PlaylistJob.provider == "spotify")
        .order_by(PlaylistJob.created_at.desc())
        .limit(1)
    )


async def _ensure_spotify_job(db: AsyncSession, mix_id: uuid.UUID, settings: Settings) -> None:
    """Queue the mix's Spotify playlist when it has none and nothing is in
    flight: covers mixes sent before playlists existed, and retries a failure
    once it is old enough. Caller commits."""
    if playlist_account_user_id(settings) is None:
        return
    if await db.get(SpotifyDirectMixPlaylist, mix_id) is not None:
        return
    job = await _latest_spotify_job(db, mix_id)
    stale_failure = (
        job is not None
        and job.status == "failed"
        and (job.finished_at or job.created_at) < datetime.now(timezone.utc) - _SPOTIFY_RETRY_AFTER
    )
    if job is None or stale_failure:
        await enqueue_direct_mix_playlist_job(db, mix_id)


async def _spotify_state(
    db: AsyncSession, mix_id: uuid.UUID
) -> tuple[Literal["building", "ready", "failed"] | None, str | None, int]:
    row = await db.get(SpotifyDirectMixPlaylist, mix_id)
    if row is not None:
        return "ready", f"https://open.spotify.com/playlist/{row.playlist_id}", row.track_count
    job = await _latest_spotify_job(db, mix_id)
    if job is None or job.status == "complete":
        return None, None, 0
    return ("failed" if job.status == "failed" else "building"), None, 0


async def _mix_out(db: AsyncSession, mix: DirectMix, me: User) -> MixOut:
    people = await _users(db, {mix.sender_id} | ({mix.recipient_id} if mix.recipient_id else set()))
    tracks = (
        await db.scalars(
            select(DirectMixTrack)
            .where(DirectMixTrack.direct_mix_id == mix.id)
            .order_by(DirectMixTrack.position)
        )
    ).all()
    from_me = mix.sender_id == me.id
    video_ids = normalize_video_ids([t.youtube_video_id for t in tracks if t.youtube_video_id])
    recipient = people.get(mix.recipient_id) if mix.recipient_id else None
    spotify_status, spotify_url, spotify_count = await _spotify_state(db, mix.id)
    apple = await db.get(AppleDirectMixPlaylist, (mix.id, me.id))
    return MixOut(
        id=str(mix.id),
        thread_id=str(mix.thread_id) if mix.thread_id else None,
        theme=mix.theme,
        note=mix.note,
        sender=_person(people[mix.sender_id]),
        recipient=_person(recipient) if recipient else None,
        # The typed address is only ever shown back to the person who typed it.
        recipient_email=mix.recipient_email if from_me else None,
        from_me=from_me,
        opened_at=mix.opened_at,
        created_at=mix.created_at,
        tracks=[_track_out(t) for t in tracks],
        youtube_playlist_url=build_watch_videos_url(video_ids),
        youtube_track_count=len(video_ids),
        spotify_status=spotify_status,
        spotify_playlist_url=spotify_url,
        spotify_track_count=spotify_count,
        apple_playlist=_apple_out(apple) if apple else None,
    )


def _apple_out(row: AppleDirectMixPlaylist) -> ApplePlaylistOut:
    return ApplePlaylistOut(
        url=library_playlist_url(row.playlist_id),
        name=row.playlist_name,
        track_count=row.track_count,
    )


def _send_state(check: rules.SendCheck) -> SendState:
    return SendState(can_send=check.allowed, reason=check.reason, message=check.message)


async def _load_thread_for(db: AsyncSession, thread_id: uuid.UUID, me: User) -> MixThread:
    thread = await db.get(MixThread, thread_id)
    if thread is None or me.id not in (thread.user_a_id, thread.user_b_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="thread not found")
    return thread


async def _load_mix_for(db: AsyncSession, mix_id: uuid.UUID, me: User) -> DirectMix:
    mix = await db.get(DirectMix, mix_id)
    if mix is None or me.id not in (mix.sender_id, mix.recipient_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="mix not found")
    return mix


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #


@router.get("/threads", response_model=InboxOut, dependencies=[Depends(require_enabled)])
async def list_threads(
    me: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> InboxOut:
    await rules.claim_pending_mixes(db, me)
    threads = (
        await db.scalars(
            select(MixThread)
            .where(or_(MixThread.user_a_id == me.id, MixThread.user_b_id == me.id))
            .order_by(MixThread.last_activity_at.desc())
        )
    ).all()
    others = await _users(
        db, {t.user_b_id if t.user_a_id == me.id else t.user_a_id for t in threads}
    )
    now = datetime.now(timezone.utc)
    out: list[ThreadSummary] = []
    for t in threads:
        other = others[t.user_b_id if t.user_a_id == me.id else t.user_a_id]
        latest = await db.scalar(
            select(DirectMix.theme)
            .where(DirectMix.thread_id == t.id)
            .order_by(DirectMix.created_at.desc())
            .limit(1)
        )
        unopened = await db.scalar(
            select(func.count())
            .select_from(DirectMix)
            .where(
                DirectMix.thread_id == t.id,
                DirectMix.recipient_id == me.id,
                DirectMix.opened_at.is_(None),
            )
        )
        check = await rules.check_can_send(db, me, other.email, settings, now)
        out.append(
            ThreadSummary(
                id=str(t.id),
                other=_person(other),
                last_activity_at=t.last_activity_at,
                latest_theme=latest,
                unopened_count=unopened or 0,
                send=_send_state(check),
            )
        )
    # Unopened threads first, then by recent activity (already ordered).
    out.sort(key=lambda s: s.unopened_count == 0)
    pending = (
        await db.scalars(
            select(DirectMix)
            .where(DirectMix.sender_id == me.id, DirectMix.recipient_id.is_(None))
            .order_by(DirectMix.created_at.desc())
        )
    ).all()
    return InboxOut(
        threads=out,
        pending=[
            PendingInvite(
                mix_id=str(m.id),
                recipient_email=m.recipient_email,
                theme=m.theme,
                created_at=m.created_at,
            )
            for m in pending
        ],
    )


@router.get(
    "/threads/{thread_id}", response_model=ThreadOut, dependencies=[Depends(require_enabled)]
)
async def get_thread(
    thread_id: uuid.UUID,
    me: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> ThreadOut:
    await rules.claim_pending_mixes(db, me)
    thread = await _load_thread_for(db, thread_id, me)
    other_id = thread.user_b_id if thread.user_a_id == me.id else thread.user_a_id
    other = (await _users(db, {other_id}))[other_id]
    mixes = (
        await db.scalars(
            select(DirectMix)
            .where(DirectMix.thread_id == thread.id)
            .order_by(DirectMix.created_at.desc())
        )
    ).all()
    by_mix: dict[uuid.UUID, list[DirectMixTrack]] = {m.id: [] for m in mixes}
    if mixes:
        for t in await db.scalars(
            select(DirectMixTrack)
            .where(DirectMixTrack.direct_mix_id.in_(by_mix.keys()))
            .order_by(DirectMixTrack.position)
        ):
            by_mix[t.direct_mix_id].append(t)
    summaries: list[MixSummary] = []
    shared: list[SharedSong] = []
    for m in mixes:
        from_me = m.sender_id == me.id
        summaries.append(
            MixSummary(
                id=str(m.id),
                theme=m.theme,
                note=m.note,
                from_me=from_me,
                opened_at=m.opened_at,
                created_at=m.created_at,
                track_count=len(by_mix[m.id]),
            )
        )
        # A mix you received but haven't opened stays a surprise: its songs
        # join the shared list once it is opened.
        if not from_me and m.opened_at is None:
            continue
        for t in by_mix[m.id]:
            shared.append(
                SharedSong(
                    mix_id=str(m.id),
                    mix_theme=m.theme,
                    from_me=from_me,
                    sent_at=m.created_at,
                    track=_track_out(t),
                )
            )
    check = await rules.check_can_send(db, me, other.email, settings, datetime.now(timezone.utc))
    return ThreadOut(
        id=str(thread.id),
        other=_person(other),
        mixes=summaries,
        shared_songs=shared,
        send=_send_state(check),
    )


@router.get("/can-send", response_model=CanSendOut, dependencies=[Depends(require_enabled)])
async def can_send(
    email: EmailStr = Query(...),
    me: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> CanSendOut:
    check = await rules.check_can_send(db, me, email, settings, datetime.now(timezone.utc))
    return CanSendOut(
        can_send=check.allowed,
        reason=check.reason,
        message=check.message,
        is_member=check.recipient is not None,
        display_name=rules.display_name(check.recipient) if check.recipient else None,
    )


@router.post(
    "/mixes",
    response_model=SendMixOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_enabled)],
)
async def send_mix(
    payload: SendMixRequest,
    background_tasks: BackgroundTasks,
    me: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    sender: EmailSender = Depends(get_email_sender),
    assembler: SongLinkAssembler = Depends(get_link_assembler),
    youtube: YouTubeResolver = Depends(get_youtube_resolver),
) -> SendMixOut:
    reject_if_flagged(payload.theme)
    reject_if_flagged(payload.note)
    for t in payload.tracks:
        reject_if_flagged(t.note)
    identities = [t.isrc or t.source_key for t in payload.tracks]
    if len(set(identities)) != len(identities):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="each song can only be in a mix once.",
        )

    # Resolve links before taking the lock: it is the slow, network-bound part.
    resolved = [
        await _assemble_track(
            SubmissionCreate(**t.model_dump(exclude={"note"})), assembler, youtube
        )
        for t in payload.tracks
    ]

    if payload.thread_id is not None:
        replying_in = await _load_thread_for(db, payload.thread_id, me)
        other_id = (
            replying_in.user_b_id if replying_in.user_a_id == me.id else replying_in.user_a_id
        )
        other = await db.get(User, other_id)
        if other is None or other.deleted_at is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=rules.REASONS["unavailable"]
            )
        address = other.email
    else:
        assert payload.recipient_email is not None
        address = payload.recipient_email

    # Serialize this sender's sends so two at once can't both pass the daily
    # limit check.
    await db.scalar(select(User.id).where(User.id == me.id).with_for_update())
    now = datetime.now(timezone.utc)
    check = await rules.check_can_send(db, me, address, settings, now)
    if not check.allowed:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=check.message)

    email = rules.normalize_email(address)
    recipient = check.recipient
    invite: Invite | None = None
    thread: MixThread | None = None
    if recipient is not None:
        thread = await rules.get_or_create_thread(db, me.id, recipient.id)
        thread.last_activity_at = now
    else:
        # A club-less, single-use invite locked to this address that never
        # expires: it is how they join, past the waitlist, counted against the
        # user cap when they sign up (docs/prd/mystery-mix-exchange.md).
        invite = Invite(
            club_id=None,
            created_by=me.id,
            token=secrets.token_urlsafe(_INVITE_TOKEN_BYTES),
            email=email,
            expires_at=None,
        )
        db.add(invite)
        await db.flush()

    mix = DirectMix(
        thread_id=thread.id if thread else None,
        sender_id=me.id,
        recipient_id=recipient.id if recipient else None,
        recipient_email=email,
        theme=payload.theme,
        note=payload.note or None,
        invite_id=invite.id if invite else None,
        created_at=now,
    )
    db.add(mix)
    await db.flush()
    for i, (t, (links, video_id, _answered)) in enumerate(zip(payload.tracks, resolved)):
        if t.bandcamp_track_id:
            links = {**links, BANDCAMP_TRACK_ID_KEY: t.bandcamp_track_id}
        db.add(
            DirectMixTrack(
                direct_mix_id=mix.id,
                position=i,
                isrc=t.isrc,
                source_key=t.source_key,
                title=t.title,
                artist=t.artist,
                album=t.album,
                album_art_url=t.album_art_url,
                platform_links=links,
                youtube_video_id=video_id,
                note=t.note or None,
            )
        )
    # Build the Spotify playlist in the background so it's ready by the time
    # they open it (MysteryMixClub-ucsmr6.8.2); committed with the mix.
    if playlist_account_user_id(settings) is not None:
        await enqueue_direct_mix_playlist_job(db, mix.id)
    await db.commit()
    await db.refresh(mix)

    unsubscribed = await db.get(MixEmailUnsubscribe, email) is not None
    if not unsubscribed:
        base = settings.app_base_url.rstrip("/")
        open_url = f"{base}/invite/{invite.token}" if invite else f"{base}/exchange/mixes/{mix.id}"
        queue_mystery_mix_email(
            background_tasks,
            sender,
            settings,
            to_email=email,
            sender_name=rules.display_name(me),
            theme=mix.theme,
            note=mix.note,
            open_url=open_url,
            invited=invite is not None,
        )
    return SendMixOut(mix=await _mix_out(db, mix, me), invited=invite is not None)


@router.get("/mixes/{mix_id}", response_model=MixOut, dependencies=[Depends(require_enabled)])
async def get_mix(
    mix_id: uuid.UUID,
    me: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> MixOut:
    await rules.claim_pending_mixes(db, me)
    mix = await _load_mix_for(db, mix_id, me)
    await _ensure_spotify_job(db, mix.id, settings)
    await db.commit()
    return await _mix_out(db, mix, me)


@router.post("/mixes/{mix_id}/open", response_model=MixOut, dependencies=[Depends(require_enabled)])
async def open_mix(
    mix_id: uuid.UUID,
    me: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MixOut:
    """Mark a received mix as seen. Idempotent; a no-op for the sender."""
    await rules.claim_pending_mixes(db, me)
    mix = await _load_mix_for(db, mix_id, me)
    if mix.recipient_id == me.id and mix.opened_at is None:
        mix.opened_at = datetime.now(timezone.utc)
        await db.commit()
        await db.refresh(mix)
    return await _mix_out(db, mix, me)


@router.post(
    "/mixes/{mix_id}/apple-playlist",
    response_model=ApplePlaylistOut,
    dependencies=[Depends(require_enabled)],
)
async def build_apple_playlist(
    mix_id: uuid.UUID,
    payload: BuildApplePlaylistRequest,
    me: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    client: AppleMusicClient = Depends(get_apple_music_client),
) -> ApplePlaylistOut:
    """Build the mix into the caller's own Apple Music library.

    Either person on the mix may build their own copy. Synchronous, like a club
    mix's Apple playlist: the Music User Token is a per-request credential that
    is never stored, so it can't wait in the job queue.
    """
    if not client.is_configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="apple music is not configured",
        )
    await rules.claim_pending_mixes(db, me)
    mix = await _load_mix_for(db, mix_id, me)
    try:
        row = await generate_direct_mix_apple_playlist(
            mix, me.id, payload.music_user_token, db, client
        )
    except AppleMusicAuthError as exc:
        # 401 so the page re-runs Apple's sign-in; same structured body as the
        # club endpoint, so a client can tell it from a session expiry.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "message": "apple music authorization expired; reconnect and try again",
                "code": "apple_auth_expired",
            },
        ) from exc
    except AppleMusicApiError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail="apple music request failed"
        ) from exc
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="apple music doesn't have any of these songs.",
        )
    return _apple_out(row)


def _page(message: str) -> HTMLResponse:
    return HTMLResponse(
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        "<title>MysteryMixClub</title>"
        "<body style='font-family:system-ui;max-width:32rem;margin:4rem auto;padding:0 1rem'>"
        f"<p>{html.escape(message)}</p></body>"
    )


@router.get("/unsubscribe", response_class=HTMLResponse)
async def unsubscribe(token: str, db: AsyncSession = Depends(get_db)) -> HTMLResponse:
    """Opt an address out of all mystery-mix email. Unauthenticated (it works
    from the email, with or without an account), idempotent, always 200 so mail
    clients that pre-fetch links don't flag it, and independent of the feature
    flag so an old email's link always works."""
    try:
        email = decode_mix_unsubscribe_token(token)
    except JWTError:
        return _page("That unsubscribe link didn't work. Try the link from a more recent email.")
    await db.execute(pg_insert(MixEmailUnsubscribe).values(email=email).on_conflict_do_nothing())
    await db.commit()
    return _page("You won't get any more mystery mix emails at this address.")
