"""create the person-to-person mystery mix exchange tables

Revision ID: c5e8a1d3f7b2
Revises: b7d2e4f19c3a
Create Date: 2026-12-05 00:00:00.000000

MysteryMixClub-ucsmr6.1. Additive only: four new tables, nothing existing is
altered, so it is safe to deploy ahead of the code that uses them (the feature
ships behind MIX_EXCHANGE_ENABLED, off by default).
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "c5e8a1d3f7b2"
down_revision: Union[str, Sequence[str], None] = "b7d2e4f19c3a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "mix_threads",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_a_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_b_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "last_activity_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("user_a_id", "user_b_id", name="uq_mix_threads_pair"),
        sa.CheckConstraint("user_a_id < user_b_id", name="ck_mix_threads_ordered_pair"),
    )
    op.create_index("ix_mix_threads_user_a_id", "mix_threads", ["user_a_id"])
    op.create_index("ix_mix_threads_user_b_id", "mix_threads", ["user_b_id"])

    op.create_table(
        "direct_mixes",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "thread_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("mix_threads.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "sender_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "recipient_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("recipient_email", sa.String(), nullable=False),
        sa.Column("theme", sa.String(), nullable=False),
        sa.Column("note", sa.String(), nullable=True),
        sa.Column(
            "invite_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("invites.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "(thread_id IS NULL) = (recipient_id IS NULL)",
            name="ck_direct_mixes_thread_iff_recipient",
        ),
    )
    op.create_index("ix_direct_mixes_thread_id", "direct_mixes", ["thread_id"])
    op.create_index("ix_direct_mixes_recipient_id", "direct_mixes", ["recipient_id"])
    op.create_index("ix_direct_mixes_sender_created", "direct_mixes", ["sender_id", "created_at"])
    op.create_index(
        "ix_direct_mixes_pending_email",
        "direct_mixes",
        ["recipient_email"],
        postgresql_where=sa.text("recipient_id IS NULL"),
    )

    op.create_table(
        "direct_mix_tracks",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "direct_mix_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("direct_mixes.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("isrc", sa.String(), nullable=True),
        sa.Column("source_key", sa.String(), nullable=True),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("artist", sa.String(), nullable=False),
        sa.Column("album", sa.String(), nullable=True),
        sa.Column("album_art_url", sa.String(), nullable=True),
        sa.Column("platform_links", postgresql.JSONB(), nullable=True),
        sa.Column("youtube_video_id", sa.String(), nullable=True),
        sa.Column("note", sa.String(), nullable=True),
        sa.CheckConstraint(
            "isrc IS NOT NULL OR source_key IS NOT NULL",
            name="ck_direct_mix_tracks_isrc_or_source",
        ),
        sa.UniqueConstraint("direct_mix_id", "position", name="uq_direct_mix_tracks_position"),
    )
    op.create_index("ix_direct_mix_tracks_direct_mix_id", "direct_mix_tracks", ["direct_mix_id"])

    op.create_table(
        "mix_email_unsubscribes",
        sa.Column("email", sa.String(), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )


def downgrade() -> None:
    op.drop_table("mix_email_unsubscribes")
    op.drop_index("ix_direct_mix_tracks_direct_mix_id", table_name="direct_mix_tracks")
    op.drop_table("direct_mix_tracks")
    op.drop_index("ix_direct_mixes_pending_email", table_name="direct_mixes")
    op.drop_index("ix_direct_mixes_sender_created", table_name="direct_mixes")
    op.drop_index("ix_direct_mixes_recipient_id", table_name="direct_mixes")
    op.drop_index("ix_direct_mixes_thread_id", table_name="direct_mixes")
    op.drop_table("direct_mixes")
    op.drop_index("ix_mix_threads_user_b_id", table_name="mix_threads")
    op.drop_index("ix_mix_threads_user_a_id", table_name="mix_threads")
    op.drop_table("mix_threads")
