"""apple music library playlists for person-to-person mystery mixes

Revision ID: e7c3a9f1b5d2
Revises: d4b9e2f6a1c8
Create Date: 2026-12-05 00:00:00.000000

MysteryMixClub-ucsmr6.8.3. One row per (direct mix, person) who built the mix
into their own Apple Music library. A new table only, so safe to deploy ahead
of the code that uses it.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "e7c3a9f1b5d2"
down_revision: Union[str, Sequence[str], None] = "d4b9e2f6a1c8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "apple_direct_mix_playlists",
        sa.Column(
            "direct_mix_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("direct_mixes.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("playlist_id", sa.String(length=255), nullable=False),
        sa.Column("playlist_name", sa.String(length=500), nullable=False),
        sa.Column("track_count", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_apple_direct_mix_playlists_user_id", "apple_direct_mix_playlists", ["user_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_apple_direct_mix_playlists_user_id", table_name="apple_direct_mix_playlists")
    op.drop_table("apple_direct_mix_playlists")
