"""spotify playlists for person-to-person mystery mixes

Revision ID: d4b9e2f6a1c8
Revises: c5e8a1d3f7b2
Create Date: 2026-12-05 00:00:00.000000

MysteryMixClub-ucsmr6.8.2. Lets a playlist job point at a direct mix instead
of a club mix, and stores the unlisted Spotify playlist built for one.

Additive for running code: ``playlist_jobs.mix_id`` only loses NOT NULL (every
existing writer still sets it), plus a new nullable column, a new index and a
new table. Safe to deploy ahead of the code that uses them.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "d4b9e2f6a1c8"
down_revision: Union[str, Sequence[str], None] = "c5e8a1d3f7b2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column("playlist_jobs", "mix_id", existing_type=postgresql.UUID(), nullable=True)
    op.add_column(
        "playlist_jobs",
        sa.Column(
            "direct_mix_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("direct_mixes.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    op.create_index("ix_playlist_jobs_direct_mix_id", "playlist_jobs", ["direct_mix_id"])
    op.create_check_constraint(
        "ck_playlist_jobs_one_target",
        "playlist_jobs",
        "(mix_id IS NULL) <> (direct_mix_id IS NULL)",
    )
    op.create_index(
        "uq_playlist_jobs_active_direct_mix_provider",
        "playlist_jobs",
        ["direct_mix_id", "provider"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )

    op.create_table(
        "spotify_direct_mix_playlists",
        sa.Column(
            "direct_mix_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("direct_mixes.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("playlist_id", sa.String(255), nullable=False),
        sa.Column("track_count", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )


def downgrade() -> None:
    op.drop_table("spotify_direct_mix_playlists")
    op.execute("DELETE FROM playlist_jobs WHERE direct_mix_id IS NOT NULL")
    op.drop_index("uq_playlist_jobs_active_direct_mix_provider", table_name="playlist_jobs")
    op.drop_constraint("ck_playlist_jobs_one_target", "playlist_jobs", type_="check")
    op.drop_index("ix_playlist_jobs_direct_mix_id", table_name="playlist_jobs")
    op.drop_column("playlist_jobs", "direct_mix_id")
    op.alter_column("playlist_jobs", "mix_id", existing_type=postgresql.UUID(), nullable=False)
