"""Person-to-person mystery mixes (MysteryMixClub-ucsmr6).

A member sends one person a themed mix of 3-10 songs ("X sent you a mystery
mix!"). Each pair of people shares one ongoing thread. Scope and rules:
docs/prd/mystery-mix-exchange.md. Named "direct mix" internally so it stays
clearly apart from a club's ``mixes`` (a round), which has a deadline, voting
and a club; a direct mix has none of those.

A mix to someone without an account travels with an email-locked invite and has
no thread or recipient user yet; it is attached to both once that person signs
up with the invited address (see app.services.exchange.claim_pending_mixes).

Every user reference cascades: interpersonal state has no meaning once either
person's account is purged, same reasoning as blocks (ADR 0035). The purge job
also deletes these rows explicitly (app.jobs.purge_accounts).
"""

import uuid
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class MixThread(Base):
    """One ongoing exchange between two people. The pair is stored ordered
    (``user_a_id < user_b_id``) so each pair has exactly one row whichever of
    them sends first."""

    __tablename__ = "mix_threads"
    __table_args__ = (
        UniqueConstraint("user_a_id", "user_b_id", name="uq_mix_threads_pair"),
        CheckConstraint("user_a_id < user_b_id", name="ck_mix_threads_ordered_pair"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_a_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_b_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # Bumped on every new mix so the inbox can sort by recent activity.
    last_activity_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class DirectMix(Base):
    """One themed mix from one person to one person."""

    __tablename__ = "direct_mixes"
    __table_args__ = (
        # A mix to a member has its thread and recipient; a mix still waiting
        # for a non-member to sign up has neither, and travels with an invite.
        CheckConstraint(
            "(thread_id IS NULL) = (recipient_id IS NULL)",
            name="ck_direct_mixes_thread_iff_recipient",
        ),
        Index("ix_direct_mixes_sender_created", "sender_id", "created_at"),
        Index(
            "ix_direct_mixes_pending_email",
            "recipient_email",
            postgresql_where=text("recipient_id IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    thread_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("mix_threads.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    sender_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    recipient_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    # Always set, lowercased: the address the sender typed. For a member it is
    # informational; for a pending mix it is how the mix finds its recipient.
    recipient_email: Mapped[str] = mapped_column(String, nullable=False)
    theme: Mapped[str] = mapped_column(String, nullable=False)
    note: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # The invite a pending mix travels with; SET NULL so purging the inviter's
    # invites can never fail on this reference.
    invite_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("invites.id", ondelete="SET NULL"), nullable=True
    )
    # "Seen" = opened in the app (the listening itself happens on a streaming
    # service and is not tracked).
    opened_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class DirectMixTrack(Base):
    """A song in a direct mix: the same identity and metadata shape as a club
    submission (exactly one of ISRC or source key, MYS-201), plus its order and
    an optional "why this one" note."""

    __tablename__ = "direct_mix_tracks"
    __table_args__ = (
        CheckConstraint(
            "isrc IS NOT NULL OR source_key IS NOT NULL",
            name="ck_direct_mix_tracks_isrc_or_source",
        ),
        UniqueConstraint("direct_mix_id", "position", name="uq_direct_mix_tracks_position"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    direct_mix_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("direct_mixes.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    isrc: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    source_key: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    title: Mapped[str] = mapped_column(String, nullable=False)
    artist: Mapped[str] = mapped_column(String, nullable=False)
    album: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    album_art_url: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    platform_links: Mapped[Optional[dict[str, Any]]] = mapped_column(JSONB, nullable=True)
    youtube_video_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    note: Mapped[Optional[str]] = mapped_column(String, nullable=True)


class MixEmailUnsubscribe(Base):
    """An address that opted out of all mystery-mix email. Keyed by address,
    not account, so someone with no account can opt out from the email itself.
    A member who opts out still sees mixes in the app."""

    __tablename__ = "mix_email_unsubscribes"

    email: Mapped[str] = mapped_column(String, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class SpotifyDirectMixPlaylist(Base):
    """The unlisted Spotify playlist built for a direct mix on the shared
    playlist account (MysteryMixClub-ucsmr6.8.2). Non-public: it isn't on the
    account's profile or in search, but the link opens for anyone who has it.
    Named by theme only, never a person's name."""

    __tablename__ = "spotify_direct_mix_playlists"

    direct_mix_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("direct_mixes.id", ondelete="CASCADE"), primary_key=True
    )
    playlist_id: Mapped[str] = mapped_column(String(255), nullable=False)
    # How many of the mix's songs Spotify carries, for "2 of 3 songs".
    track_count: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class AppleDirectMixPlaylist(Base):
    """A direct mix built into one person's own Apple Music library
    (MysteryMixClub-ucsmr6.8.3). Apple library playlists can't be shared
    (MYS-107), so each person who wants one builds their own copy, as with a
    club mix. Stores the playlist id, never a credential."""

    __tablename__ = "apple_direct_mix_playlists"

    direct_mix_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("direct_mixes.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    playlist_id: Mapped[str] = mapped_column(String(255), nullable=False)
    # As created in Apple, so the person can find it in their library on
    # mobile, where a library playlist link doesn't open (MysteryMixClub-ap25).
    playlist_name: Mapped[str] = mapped_column(String(500), nullable=False)
    # How many of the mix's songs Apple carried in this person's storefront,
    # stored so a later visit can still say "2 of 3 songs".
    track_count: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
