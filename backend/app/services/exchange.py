"""Rules for person-to-person mystery mixes (MysteryMixClub-ucsmr6).

The rules (docs/prd/mystery-mix-exchange.md §4) live here, not in the route,
so the "can I send?" check the client shows and the check the send enforces are
the same code.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, time, timezone

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models.block import Block
from app.models.exchange import DirectMix, MixEmailUnsubscribe, MixThread
from app.models.user import User

DAILY_LIMIT = 2
MIN_TRACKS = 3
MAX_TRACKS = 10

# User-facing reasons (lowercase, no em dashes, matching the app's copy). Codes
# are stable for the client; messages can change freely.
REASONS: dict[str, str] = {
    "self": "you can't send a mix to yourself.",
    "daily_limit": "you've sent two mixes today. you can send more tomorrow.",
    "recipient_today": "you've already sent this person a mix today. try again tomorrow.",
    "unopened": "open their latest mix to you before sending another.",
    "pending_invite": (
        "they haven't joined yet. you can send them another once they open your first mix."
    ),
    "unavailable": "this person can't receive mixes right now.",
    "at_capacity": "we can't invite new people right now. try again later.",
}


def normalize_email(email: str) -> str:
    return email.strip().lower()


def utc_day_start(now: datetime) -> datetime:
    return datetime.combine(now.astimezone(timezone.utc).date(), time.min, tzinfo=timezone.utc)


def ordered_pair(a: uuid.UUID, b: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    return (a, b) if a < b else (b, a)


async def find_member(db: AsyncSession, email: str) -> User | None:
    """An active account for this address (case-insensitive), if any."""
    return await db.scalar(
        select(User).where(
            func.lower(User.email) == normalize_email(email), User.deleted_at.is_(None)
        )
    )


async def get_or_create_thread(db: AsyncSession, a: uuid.UUID, b: uuid.UUID) -> MixThread:
    """The one thread for this pair, created race-free if it doesn't exist."""
    low, high = ordered_pair(a, b)
    await db.execute(
        pg_insert(MixThread)
        .values(id=uuid.uuid4(), user_a_id=low, user_b_id=high)
        .on_conflict_do_nothing(constraint="uq_mix_threads_pair")
    )
    thread = await db.scalar(
        select(MixThread).where(MixThread.user_a_id == low, MixThread.user_b_id == high)
    )
    assert thread is not None
    return thread


async def claim_pending_mixes(db: AsyncSession, user: User) -> int:
    """Attach mixes that were sent to this person's address before they had an
    account (or before this address was theirs) to them and to the right
    thread. Called at the top of every authenticated exchange read, so a new
    member sees their mixes the first time they look. Returns how many."""
    pending = (
        await db.scalars(
            select(DirectMix).where(
                DirectMix.recipient_id.is_(None),
                DirectMix.recipient_email == normalize_email(user.email),
                DirectMix.sender_id != user.id,
            )
        )
    ).all()
    for mix in pending:
        thread = await get_or_create_thread(db, mix.sender_id, user.id)
        mix.thread_id = thread.id
        mix.recipient_id = user.id
        thread.last_activity_at = max(thread.last_activity_at, mix.created_at)
    if pending:
        await db.commit()
    return len(pending)


@dataclass
class SendCheck:
    allowed: bool
    reason: str | None
    recipient: User | None

    @property
    def message(self) -> str | None:
        return REASONS.get(self.reason) if self.reason else None


async def check_can_send(
    db: AsyncSession, sender: User, recipient_email: str, settings: Settings, now: datetime
) -> SendCheck:
    """Apply every sending rule, in the order a person would most want to hear
    about. ``recipient`` is the member account for the address, or None."""
    email = normalize_email(recipient_email)
    recipient = await find_member(db, email)

    def no(reason: str) -> SendCheck:
        return SendCheck(False, reason, recipient)

    if email == normalize_email(sender.email) or (recipient and recipient.id == sender.id):
        return no("self")

    day_start = utc_day_start(now)
    sent_today = await db.scalar(
        select(func.count())
        .select_from(DirectMix)
        .where(DirectMix.sender_id == sender.id, DirectMix.created_at >= day_start)
    )
    if (sent_today or 0) >= DAILY_LIMIT:
        return no("daily_limit")
    to_them = DirectMix.recipient_email == email
    if recipient is not None:
        to_them = or_(to_them, DirectMix.recipient_id == recipient.id)
    to_them_today = await db.scalar(
        select(func.count())
        .select_from(DirectMix)
        .where(DirectMix.sender_id == sender.id, DirectMix.created_at >= day_start, to_them)
    )
    if (to_them_today or 0) >= 1:
        return no("recipient_today")

    if recipient is not None:
        blocked = await db.scalar(
            select(func.count())
            .select_from(Block)
            .where(
                or_(
                    and_(Block.blocker_id == recipient.id, Block.blocked_id == sender.id),
                    and_(Block.blocker_id == sender.id, Block.blocked_id == recipient.id),
                )
            )
        )
        if blocked:
            return no("unavailable")
        # Open-before-reply: the sender must have opened the latest mix this
        # person sent them, if there is one. Two in a row to a member is fine.
        latest_from_them = await db.scalar(
            select(DirectMix)
            .where(DirectMix.sender_id == recipient.id, DirectMix.recipient_id == sender.id)
            .order_by(DirectMix.created_at.desc())
            .limit(1)
        )
        if latest_from_them is not None and latest_from_them.opened_at is None:
            return no("unopened")
        return SendCheck(True, None, recipient)

    # Not a member: their one mix from this sender is also their invite.
    if await db.get(MixEmailUnsubscribe, email) is not None:
        return no("unavailable")
    pending_from_me = await db.scalar(
        select(func.count())
        .select_from(DirectMix)
        .where(
            DirectMix.sender_id == sender.id,
            DirectMix.recipient_email == email,
            DirectMix.recipient_id.is_(None),
        )
    )
    if pending_from_me:
        return no("pending_invite")
    if settings.max_users:
        total = await db.scalar(
            select(func.count()).select_from(User).where(User.deleted_at.is_(None))
        )
        if (total or 0) >= settings.max_users:
            return no("at_capacity")
    return SendCheck(True, None, None)


def display_name(user: User) -> str:
    """What to call a person in the exchange: their display name, else the part
    of their address before the @."""
    return user.display_name.strip() or user.email.split("@", 1)[0]
