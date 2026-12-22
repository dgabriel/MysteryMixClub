"""Hard-purge soft-deleted accounts (right to be forgotten, TD 10).

DELETE /users/me soft-deletes an account: it sets ``users.deleted_at`` and
tombstones the email, but leaves submissions/votes/notes/memberships intact so
the 30-day window keeps mix history readable. This job finishes the job — it
hard-deletes every account whose ``deleted_at`` is older than the retention
window, cascading to all personal data in FK-safe order.

It is invoked by an external scheduler (cron/systemd timer) as a standalone
process:

    python -m app.jobs.purge_accounts

It opens its own AsyncSession, runs in a single transaction, prints the number
of accounts purged, and exits.
"""

import asyncio
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import async_session_factory
from app.models.auth_identity import AuthIdentity
from app.models.block import Block
from app.models.club import Club
from app.models.club_member import ClubMember
from app.models.device_push_token import DevicePushToken
from app.models.exchange import DirectMix, DirectMixTrack, MixThread
from app.models.invite import Invite
from app.models.login_attempt import LoginAttempt
from app.models.magic_link_token import MagicLinkToken
from app.models.note import Note
from app.models.password_reset_token import PasswordResetToken
from app.models.session import Session
from app.models.submission import Submission
from app.models.user import User
from app.models.vote import Vote

_RETENTION_DAYS = 30


async def hard_delete_users(
    db: AsyncSession, user_ids: Sequence[uuid.UUID], emails: Sequence[str]
) -> None:
    """Hard-delete the given accounts and all their personal data, FK-safe.

    Shared by the scheduled purge (right to be forgotten, TD 10) and the
    platform-admin eject endpoint (MYS-128). Does NOT commit — the caller owns
    the transaction boundary.

    Concurrency: the scheduled purge only ever touches soft-deleted accounts,
    which cannot sign in, so nothing races it. The admin eject of a LIVE account
    can race that user's own in-flight request and fail one of the two (an FK
    error, or a deadlock victim); retrying succeeds. That is not new and is not
    made a guarantee here (MysteryMixClub-4vii.36 only ordered sessions before
    devices so it cannot deadlock with logout).
    """
    if not user_ids:
        return

    # FK-safe order: children before parents. Notes/votes reference submissions,
    # so they go first; submissions/memberships/sessions/invites reference users
    # next; then the email-keyed auth tables (magic-link tokens, password-reset
    # tokens, login attempts) keyed by the tombstoned email; then the organizer
    # FK on clubs is nulled (purged accounts never organize active clubs);
    # finally the users themselves. invites.created_by is a NOT NULL FK with no
    # ON DELETE, so these must go before the user delete to avoid both an
    # IntegrityError and an orphaned PII record.
    await db.execute(delete(Note).where(Note.author_id.in_(user_ids)))
    # Blocks reference users on both sides (blocker and blocked), so a purge
    # drops the row whichever side the purged account was on -- interpersonal
    # state has no orphan meaning (the block table's own FKs also CASCADE).
    await db.execute(
        delete(Block).where(or_(Block.blocker_id.in_(user_ids), Block.blocked_id.in_(user_ids)))
    )
    await db.execute(delete(Vote).where(Vote.voter_id.in_(user_ids)))
    await db.execute(delete(Submission).where(Submission.user_id.in_(user_ids)))
    await db.execute(delete(ClubMember).where(ClubMember.user_id.in_(user_ids)))
    # Person-to-person mystery mixes (MysteryMixClub-ucsmr6): every thread the
    # account is in, and every mix it sent or received (including mixes still
    # waiting for a non-member), with their tracks. Before invites, which a
    # pending mix references. The FKs cascade too; this keeps the purge explicit
    # like the rest. mix_email_unsubscribes is keyed by address and kept: it
    # records a wish not to be emailed.
    thread_ids = select(MixThread.id).where(
        or_(MixThread.user_a_id.in_(user_ids), MixThread.user_b_id.in_(user_ids))
    )
    mix_ids = select(DirectMix.id).where(
        or_(
            DirectMix.sender_id.in_(user_ids),
            DirectMix.recipient_id.in_(user_ids),
            DirectMix.thread_id.in_(thread_ids),
        )
    )
    await db.execute(delete(DirectMixTrack).where(DirectMixTrack.direct_mix_id.in_(mix_ids)))
    await db.execute(delete(DirectMix).where(DirectMix.id.in_(mix_ids)))
    await db.execute(delete(MixThread).where(MixThread.id.in_(thread_ids)))
    await db.execute(delete(Invite).where(Invite.created_by.in_(user_ids)))
    await db.execute(delete(Session).where(Session.user_id.in_(user_ids)))
    # Devices and linked identities have no ON DELETE on their users FK, so a LIVE
    # account (the admin eject) that still has either would fail the user delete
    # with an IntegrityError (the purge of a soft-deleted account never hit this:
    # `delete_me` already removed them). Devices come after the sessions, the same
    # session-then-device order as logout and push registration; deleting the
    # sessions also nulls their session_id (ON DELETE SET NULL)
    # (MysteryMixClub-4vii.36).
    await db.execute(delete(DevicePushToken).where(DevicePushToken.user_id.in_(user_ids)))
    await db.execute(delete(AuthIdentity).where(AuthIdentity.user_id.in_(user_ids)))
    await db.execute(delete(MagicLinkToken).where(MagicLinkToken.email.in_(emails)))
    await db.execute(delete(PasswordResetToken).where(PasswordResetToken.email.in_(emails)))
    await db.execute(delete(LoginAttempt).where(LoginAttempt.email.in_(emails)))
    await db.execute(update(Club).where(Club.organizer_id.in_(user_ids)).values(organizer_id=None))
    await db.execute(delete(User).where(User.id.in_(user_ids)))


async def purge_deleted_accounts(
    db: AsyncSession, *, now: datetime | None = None, retention_days: int = _RETENTION_DAYS
) -> int:
    """Hard-delete accounts soft-deleted more than ``retention_days`` ago.

    Runs in a single transaction and returns the number of accounts purged.
    """
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=retention_days)

    rows = (
        await db.execute(
            select(User.id, User.email).where(
                User.deleted_at.is_not(None), User.deleted_at <= cutoff
            )
        )
    ).all()
    if not rows:
        return 0

    user_ids = [row.id for row in rows]
    emails = [row.email for row in rows]

    await hard_delete_users(db, user_ids, emails)

    await db.commit()
    return len(user_ids)


async def _run() -> None:
    async with async_session_factory() as db:
        count = await purge_deleted_accounts(db)
    print(f"purged {count} account(s)")


if __name__ == "__main__":
    asyncio.run(_run())
