"""add submissions.youtube_video_id_origin

Revision ID: b3e7d1a9c5f4
Revises: e7c3a9f1b5d2
Create Date: 2026-12-22 00:00:00.000000

MysteryMixClub-vmlf / ADR 0044. Records where ``youtube_video_id`` came from:
``'pasted'`` when it is the exact video in a YouTube URL the submitter pasted,
which is user-supplied rather than YouTube API Data and so is exempt from the
30-day retention sweep (ADR 0016). NULL means API-sourced or legacy, which is
how every existing row is treated, so there is no backfill. A nullable column
only, so safe to deploy ahead of the code that writes it.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b3e7d1a9c5f4"
down_revision: Union[str, Sequence[str], None] = "e7c3a9f1b5d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("submissions", sa.Column("youtube_video_id_origin", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("submissions", "youtube_video_id_origin")
