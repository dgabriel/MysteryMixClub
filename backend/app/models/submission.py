import uuid
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

# A submission's participation mode (technical-design §6 / personas §4).
PARTICIPATION_MODES = ("playing", "vibing")


class Submission(Base):
    __tablename__ = "submissions"
    # A player may submit up to the club's songs_per_submission cap per mix
    # (MYS-116), so (mix_id, user_id) is no longer unique. The per-column
    # indexes below cover the lookups; the cap is enforced in the endpoint.
    #
    # A submission is identified by EITHER an ISRC (catalog track) OR a
    # source_key (source-only track, Bandcamp/YouTube — MYS-201). Exactly one is
    # always present; the CHECK guarantees at least one, and the endpoint's
    # model validator enforces exactly one.
    __table_args__ = (
        CheckConstraint(
            "isrc IS NOT NULL OR source_key IS NOT NULL",
            name="ck_submissions_isrc_or_source",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    mix_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("mixes.id"), nullable=False, index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True
    )
    # Nullable since MYS-201: a source-only track has no ISRC and is identified
    # by source_key instead (exactly one of the two is set — see __table_args__).
    isrc: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # Exact source-only identity for a Bandcamp/YouTube track with no catalog
    # ISRC: ``youtube:<video id>`` or ``bandcamp:<artist>/<track>`` (MYS-201).
    source_key: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    title: Mapped[str] = mapped_column(String, nullable=False)
    artist: Mapped[str] = mapped_column(String, nullable=False)
    album: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    album_art_url: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # Assembled cross-service links {platform: url} for playback (best-effort).
    platform_links: Mapped[Optional[dict[str, Any]]] = mapped_column(JSONB, nullable=True)
    # Cached YouTube video id for the mix playlist link (MYS-78). The stored
    # YouTube platform_link is only a search deep-link with no video id, so this
    # is resolved via the YouTube Data API at submit time, then cached to avoid
    # repeat calls. Pre-existing rows are backfilled by the playlist worker's
    # "youtube" job, never on a read (ADR 0015).
    youtube_video_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # Where youtube_video_id came from (ADR 0044). "pasted" means it is the exact
    # video in a YouTube URL the submitter pasted: user-supplied, not YouTube API
    # Data, so the 30-day retention sweep (ADR 0016) leaves it alone. NULL means
    # it came from the YouTube Data API (or predates this column) and expires.
    youtube_video_id_origin: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # When a YouTube resolve was last *attempted*, set on success and on miss
    # alike (ADR 0015). Without this a miss is indistinguishable from "never
    # tried", so every read re-ran the lookup forever. NULL means never
    # attempted; a timestamp with a NULL youtube_video_id means "tried, no
    # match" and is not retried automatically. Deliberately a timestamp rather
    # than a boolean so a retry-after-N-days policy needs no second migration.
    youtube_lookup_attempted_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Cached Spotify track URI (spotify:track:...) resolved from the ISRC via the
    # Spotify search API, for building a saved playlist (MYS-83). Resolved lazily
    # at playlist-create time and cached; nullable when no match is found.
    spotify_track_uri: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    note: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    participation_mode: Mapped[str] = mapped_column(
        String, nullable=False, default="playing", server_default=text("'playing'")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
