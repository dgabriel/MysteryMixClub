"""Person-to-person mystery mixes (MysteryMixClub-ucsmr6).

Scope and rules: docs/prd/mystery-mix-exchange.md.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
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


@pytest.mark.parametrize("mix_exchange_enabled", [False, True])
async def test_profile_mirrors_the_flag(client, db_session, mix_exchange_enabled):
    """The client reads the flag from /users/me."""
    user = await _user(db_session, "me@example.com", name="Me")
    res = await client.get("/api/v1/users/me", headers=_auth(user))
    assert res.status_code == 200
    assert res.json()["mix_exchange_enabled"] is mix_exchange_enabled


# --------------------------------------------------------------------------- #
# API: sending rules, invites, threads (MysteryMixClub-ucsmr6.2-.4)
# --------------------------------------------------------------------------- #

from app.models.block import Block  # noqa: E402
from app.services.content_filter import CONTENT_POLICY_MESSAGE  # noqa: E402
from app.services.song_links import get_link_assembler  # noqa: E402

_FLAGGED = "retard"  # same denylisted term the content filter tests use


class _FakeAssembler:
    async def assemble(self, title, artist=None, isrc=None, *, youtube_video_id=None, fuzzy=True):
        return {"spotify": f"https://open.spotify.com/search/{title}"}


@pytest.fixture
def mix_exchange_enabled() -> bool:
    return True


@pytest.fixture(autouse=True)
def _offline_links(client):
    # Link assembly calls keyless public APIs; keep these tests offline.
    client._transport.app.dependency_overrides[get_link_assembler] = lambda: _FakeAssembler()
    yield


def _tracks(n: int = 3, prefix: str = "US") -> list[dict]:
    return [
        {"isrc": f"{prefix}{i:04d}", "title": f"song {i}", "artist": "band", "note": None}
        for i in range(n)
    ]


async def _send(client, sender: User, to: str, *, theme="rainy sunday", tracks=None, note=None):
    return await client.post(
        "/api/v1/exchange/mixes",
        headers=_auth(sender),
        json={"recipient_email": to, "theme": theme, "note": note, "tracks": tracks or _tracks()},
    )


async def _backdate_all(db_session, days: int = 1) -> None:
    """Move every mix to an earlier UTC day, so day-limit rules reset."""
    for m in (await db_session.scalars(select(DirectMix))).all():
        m.created_at = m.created_at - timedelta(days=days)
    await db_session.commit()


@pytest.mark.parametrize("mix_exchange_enabled", [False])
async def test_routes_404_while_the_flag_is_off(client, db_session):
    me = await _user(db_session, "me@example.com", name="Me")
    res = await client.get("/api/v1/exchange/threads", headers=_auth(me))
    assert res.status_code == 404


async def test_send_to_a_member_creates_a_thread_and_emails_them(client, db_session, email_spy):
    ann = await _user(db_session, "ann@example.com", name="Ann")
    bo = await _user(db_session, "Bo@Example.com", name="Bo")

    res = await _send(client, ann, "bo@example.com", note="for the drive")
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["invited"] is False
    mix = body["mix"]
    assert mix["theme"] == "rainy sunday" and mix["from_me"] is True
    assert mix["recipient"]["display_name"] == "Bo"
    assert [t["title"] for t in mix["tracks"]] == ["song 0", "song 1", "song 2"]

    assert len(email_spy.sends) == 1
    to, subject, html = email_spy.sends[0]
    assert to == "bo@example.com"
    assert subject == "Ann sent you a mystery mix!"
    assert f"/exchange/mixes/{mix['id']}" in html
    assert "List-Unsubscribe" in email_spy.sent_headers[0]

    inbox = (await client.get("/api/v1/exchange/threads", headers=_auth(bo))).json()
    assert len(inbox["threads"]) == 1
    assert inbox["threads"][0]["other"]["display_name"] == "Ann"
    assert inbox["threads"][0]["unopened_count"] == 1


async def test_send_to_a_non_member_invites_them_and_attaches_on_signup(
    client, db_session, email_spy
):
    ann = await _user(db_session, "ann@example.com", name="Ann")

    res = await _send(client, ann, "new@example.com")
    assert res.status_code == 201, res.text
    assert res.json()["invited"] is True
    invite = await db_session.scalar(select(Invite).where(Invite.email == "new@example.com"))
    assert invite is not None
    assert invite.club_id is None and invite.expires_at is None and invite.created_by == ann.id
    assert f"/invite/{invite.token}" in email_spy.sends[0][2]

    pending = (await client.get("/api/v1/exchange/threads", headers=_auth(ann))).json()["pending"]
    assert [p["recipient_email"] for p in pending] == ["new@example.com"]

    # They join (any route to an account with that address), then look.
    newbie = await _user(db_session, "new@example.com", name="Newbie")
    inbox = (await client.get("/api/v1/exchange/threads", headers=_auth(newbie))).json()
    assert len(inbox["threads"]) == 1 and inbox["threads"][0]["unopened_count"] == 1
    pending = (await client.get("/api/v1/exchange/threads", headers=_auth(ann))).json()["pending"]
    assert pending == []


async def test_two_a_day_and_one_per_recipient(client, db_session):
    ann = await _user(db_session, "ann@example.com", name="Ann")
    for email in ("b@example.com", "c@example.com", "d@example.com"):
        await _user(db_session, email)

    assert (await _send(client, ann, "b@example.com")).status_code == 201
    again = await _send(client, ann, "b@example.com")
    assert again.status_code == 409 and "already sent this person" in again.json()["detail"]
    assert (await _send(client, ann, "c@example.com")).status_code == 201
    third = await _send(client, ann, "d@example.com")
    assert third.status_code == 409 and "two mixes today" in third.json()["detail"]

    await _backdate_all(db_session)
    assert (await _send(client, ann, "d@example.com")).status_code == 201


async def test_open_before_reply_and_two_in_a_row_to_a_member(client, db_session):
    ann = await _user(db_session, "ann@example.com", name="Ann")
    bo = await _user(db_session, "bo@example.com", name="Bo")

    sent = await _send(client, ann, "bo@example.com")
    mix_id = sent.json()["mix"]["id"]
    blocked = await _send(client, bo, "ann@example.com")
    assert blocked.status_code == 409 and "open their latest mix" in blocked.json()["detail"]

    opened = await client.post(f"/api/v1/exchange/mixes/{mix_id}/open", headers=_auth(bo))
    assert opened.status_code == 200 and opened.json()["opened_at"] is not None
    assert (await _send(client, bo, "ann@example.com")).status_code == 201

    # Ann may send Bo a second mix before he replies again: he is a member.
    await _backdate_all(db_session)
    can = await client.get(
        "/api/v1/exchange/can-send", params={"email": "bo@example.com"}, headers=_auth(ann)
    )
    # ...but she must first open Bo's reply.
    assert can.json()["reason"] == "unopened"


async def test_one_unused_invite_mix_per_sender_but_others_may_send(client, db_session):
    ann = await _user(db_session, "ann@example.com", name="Ann")
    cy = await _user(db_session, "cy@example.com", name="Cy")
    assert (await _send(client, ann, "new@example.com")).status_code == 201
    await _backdate_all(db_session)
    second = await _send(client, ann, "new@example.com")
    assert second.status_code == 409 and "haven't joined yet" in second.json()["detail"]
    assert (await _send(client, cy, "new@example.com")).status_code == 201


@pytest.mark.parametrize("max_users", [1])
async def test_non_member_invite_respects_the_user_cap(client, db_session):
    ann = await _user(db_session, "ann@example.com", name="Ann")
    res = await _send(client, ann, "new@example.com")
    assert res.status_code == 409 and "can't invite new people" in res.json()["detail"]


async def test_blocks_and_unsubscribes_refuse_neutrally(client, db_session, email_spy):
    ann = await _user(db_session, "ann@example.com", name="Ann")
    bo = await _user(db_session, "bo@example.com", name="Bo")
    db_session.add(Block(blocker_id=bo.id, blocked_id=ann.id))
    await db_session.commit()
    res = await _send(client, ann, "bo@example.com")
    assert (
        res.status_code == 409
        and res.json()["detail"] == "this person can't receive mixes right now."
    )

    from app.auth.jwt import create_mix_unsubscribe_token  # noqa: PLC0415

    page = await client.get(
        "/api/v1/exchange/unsubscribe",
        params={"token": create_mix_unsubscribe_token("New@Example.com")},
    )
    assert page.status_code == 200 and "get any more mystery mix emails" in page.text
    res = await _send(client, ann, "new@example.com")
    assert (
        res.status_code == 409
        and res.json()["detail"] == "this person can't receive mixes right now."
    )
    assert email_spy.sends == []


async def test_unsubscribed_member_still_gets_the_mix_in_the_app(client, db_session, email_spy):
    ann = await _user(db_session, "ann@example.com", name="Ann")
    bo = await _user(db_session, "bo@example.com", name="Bo")
    db_session.add(MixEmailUnsubscribe(email="bo@example.com"))
    await db_session.commit()
    assert (await _send(client, ann, "bo@example.com")).status_code == 201
    assert email_spy.sends == []
    inbox = (await client.get("/api/v1/exchange/threads", headers=_auth(bo))).json()
    assert inbox["threads"][0]["unopened_count"] == 1


async def test_bad_input_is_rejected(client, db_session):
    ann = await _user(db_session, "ann@example.com", name="Ann")
    await _user(db_session, "bo@example.com")
    assert (await _send(client, ann, "bo@example.com", tracks=_tracks(2))).status_code == 422
    assert (await _send(client, ann, "bo@example.com", tracks=_tracks(11))).status_code == 422
    dupes = _tracks(2) + [_tracks(1)[0]]
    assert (await _send(client, ann, "bo@example.com", tracks=dupes)).status_code == 422
    flagged = await _send(client, ann, "bo@example.com", theme=f"{_FLAGGED} songs")
    assert flagged.status_code == 422 and flagged.json()["detail"] == CONTENT_POLICY_MESSAGE
    self_send = await _send(client, ann, "ANN@example.com")
    assert self_send.status_code == 409 and "yourself" in self_send.json()["detail"]


async def test_thread_shared_songs_hide_unopened_received_mixes(client, db_session):
    ann = await _user(db_session, "ann@example.com", name="Ann")
    bo = await _user(db_session, "bo@example.com", name="Bo")
    first = (await _send(client, ann, "bo@example.com", tracks=_tracks(3, "AA"))).json()["mix"]
    thread_id = first["thread_id"]

    as_bo = (await client.get(f"/api/v1/exchange/threads/{thread_id}", headers=_auth(bo))).json()
    assert as_bo["shared_songs"] == [] and len(as_bo["mixes"]) == 1
    as_ann = (await client.get(f"/api/v1/exchange/threads/{thread_id}", headers=_auth(ann))).json()
    assert len(as_ann["shared_songs"]) == 3 and all(s["from_me"] for s in as_ann["shared_songs"])

    await client.post(f"/api/v1/exchange/mixes/{first['id']}/open", headers=_auth(bo))
    await _send(client, bo, "ann@example.com", tracks=_tracks(3, "BB"))
    as_bo = (await client.get(f"/api/v1/exchange/threads/{thread_id}", headers=_auth(bo))).json()
    assert len(as_bo["shared_songs"]) == 6 and len(as_bo["mixes"]) == 2


async def test_only_the_two_people_can_see_a_mix_or_thread(client, db_session):
    ann = await _user(db_session, "ann@example.com", name="Ann")
    await _user(db_session, "bo@example.com", name="Bo")
    eve = await _user(db_session, "eve@example.com", name="Eve")
    mix = (await _send(client, ann, "bo@example.com")).json()["mix"]
    assert (
        await client.get(f"/api/v1/exchange/mixes/{mix['id']}", headers=_auth(eve))
    ).status_code == 404
    thread = await client.get(f"/api/v1/exchange/threads/{mix['thread_id']}", headers=_auth(eve))
    assert thread.status_code == 404
    # The address the sender typed is never shown to the recipient.
    bo = await db_session.scalar(select(User).where(User.email == "bo@example.com"))
    as_bo = (await client.get(f"/api/v1/exchange/mixes/{mix['id']}", headers=_auth(bo))).json()
    assert as_bo["recipient_email"] is None


async def test_reply_by_thread_without_knowing_their_address(client, db_session, email_spy):
    ann = await _user(db_session, "ann@example.com", name="Ann")
    bo = await _user(db_session, "bo@example.com", name="Bo")
    eve = await _user(db_session, "eve@example.com", name="Eve")
    first = (await _send(client, ann, "bo@example.com")).json()["mix"]
    await client.post(f"/api/v1/exchange/mixes/{first['id']}/open", headers=_auth(bo))

    reply = await client.post(
        "/api/v1/exchange/mixes",
        headers=_auth(bo),
        json={"thread_id": first["thread_id"], "theme": "rainy sunday", "tracks": _tracks(3, "RE")},
    )
    assert reply.status_code == 201, reply.text
    assert reply.json()["mix"]["thread_id"] == first["thread_id"]
    assert email_spy.sends[-1][0] == "ann@example.com"

    outsider = await client.post(
        "/api/v1/exchange/mixes",
        headers=_auth(eve),
        json={"thread_id": first["thread_id"], "theme": "x", "tracks": _tracks()},
    )
    assert outsider.status_code == 404
    both = await client.post(
        "/api/v1/exchange/mixes",
        headers=_auth(bo),
        json={
            "thread_id": first["thread_id"],
            "recipient_email": "ann@example.com",
            "theme": "x",
            "tracks": _tracks(),
        },
    )
    assert both.status_code == 422
    neither = await client.post(
        "/api/v1/exchange/mixes", headers=_auth(bo), json={"theme": "x", "tracks": _tracks()}
    )
    assert neither.status_code == 422


async def test_invite_preview_points_a_new_member_at_their_mix(client, db_session):
    ann = await _user(db_session, "ann@example.com", name="Ann")
    sent = (await _send(client, ann, "new@example.com")).json()["mix"]
    invite = await db_session.scalar(select(Invite).where(Invite.email == "new@example.com"))
    preview = await client.get(f"/api/v1/invites/{invite.token}")
    assert preview.status_code == 200
    assert preview.json()["mix_id"] == sent["id"]


async def test_mix_carries_a_youtube_link_for_its_saved_videos(client, db_session):
    ann = await _user(db_session, "ann@example.com", name="Ann")
    bo = await _user(db_session, "bo@example.com", name="Bo")
    mix = await _mix(db_session, ann, recipient=bo, thread=await _thread(db_session, ann, bo))
    mix_id = mix.id
    tracks = (
        await db_session.scalars(
            select(DirectMixTrack)
            .where(DirectMixTrack.direct_mix_id == mix_id)
            .order_by(DirectMixTrack.position)
        )
    ).all()
    # The middle song has no video: the link plays the other two, in order.
    tracks[0].youtube_video_id = "vid00000000"
    tracks[2].youtube_video_id = "vid22222222"
    await db_session.commit()

    body = (await client.get(f"/api/v1/exchange/mixes/{mix_id}", headers=_auth(bo))).json()
    assert body["youtube_playlist_url"] == (
        "https://www.youtube.com/watch_videos?video_ids=vid00000000%2Cvid22222222"
    )
    assert body["youtube_track_count"] == 2
