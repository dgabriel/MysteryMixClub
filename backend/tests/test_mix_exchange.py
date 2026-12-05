"""Person-to-person mystery mixes (MysteryMixClub-ucsmr6).

Scope and rules: docs/prd/mystery-mix-exchange.md.
"""

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from app.auth.jwt import create_access_token
from app.jobs.purge_accounts import purge_deleted_accounts
from app.models.exchange import DirectMix, DirectMixTrack, MixEmailUnsubscribe, MixThread
from app.models.invite import Invite
from app.models.user import User

PURGE_NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


def _auth(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(user.id)}"}


async def _user(db_session, email: str, *, name: str = "User", deleted_at=None) -> User:
    user = User(email=email, display_name=name, deleted_at=deleted_at)
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


def _pair(a: uuid.UUID, b: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    return (a, b) if a < b else (b, a)


async def _thread(db_session, a: User, b: User) -> MixThread:
    low, high = _pair(a.id, b.id)
    thread = MixThread(user_a_id=low, user_b_id=high)
    db_session.add(thread)
    await db_session.commit()
    await db_session.refresh(thread)
    return thread


async def _mix(
    db_session, sender: User, *, recipient: User | None, thread, email=None, invite=None
):
    mix = DirectMix(
        thread_id=thread.id if thread else None,
        sender_id=sender.id,
        recipient_id=recipient.id if recipient else None,
        recipient_email=email or (recipient.email if recipient else "nobody@example.com"),
        theme="rainy sunday",
        invite_id=invite.id if invite else None,
    )
    db_session.add(mix)
    await db_session.flush()
    for i in range(3):
        db_session.add(
            DirectMixTrack(direct_mix_id=mix.id, position=i, isrc=f"USX{i}", title="t", artist="a")
        )
    await db_session.commit()
    await db_session.refresh(mix)
    return mix


async def test_purge_removes_every_exchange_row_of_the_account(client, db_session):
    gone = await _user(db_session, "gone@example.com", deleted_at=PURGE_NOW - timedelta(days=40))
    friend = await _user(db_session, "friend@example.com")
    other_a = await _user(db_session, "a@example.com")
    other_b = await _user(db_session, "b@example.com")

    shared = await _thread(db_session, gone, friend)
    await _mix(db_session, friend, recipient=gone, thread=shared)
    await _mix(db_session, gone, recipient=friend, thread=shared)
    invite = Invite(token="tok-gone", created_by=gone.id, email="new@example.com")
    db_session.add(invite)
    await db_session.commit()
    await _mix(
        db_session, gone, recipient=None, thread=None, email="new@example.com", invite=invite
    )
    unrelated = await _thread(db_session, other_a, other_b)
    await _mix(db_session, other_a, recipient=other_b, thread=unrelated)
    db_session.add(MixEmailUnsubscribe(email="gone@example.com"))
    await db_session.commit()
    unrelated_id = unrelated.id

    assert await purge_deleted_accounts(db_session, now=PURGE_NOW) == 1

    db_session.expire_all()
    threads = (await db_session.scalars(select(MixThread.id))).all()
    assert threads == [unrelated_id]
    assert await db_session.scalar(select(func.count()).select_from(DirectMix)) == 1
    assert await db_session.scalar(select(func.count()).select_from(DirectMixTrack)) == 3
    # The opt-out is kept: it records a wish not to be emailed.
    assert await db_session.get(MixEmailUnsubscribe, "gone@example.com") is not None


async def test_profile_mirrors_the_flag(client, db_session):
    """Default off; the client reads it from /users/me."""
    user = await _user(db_session, "me@example.com", name="Me")
    res = await client.get("/api/v1/users/me", headers=_auth(user))
    assert res.status_code == 200
    assert res.json()["mix_exchange_enabled"] is False
