"""Mix-lifecycle email notifications (MYS-109) and club-join welcome email (MYS-148).

Generalizes the magic-link mailer into per-event notifications fired when a
mix changes state. Recipients are the club's current members who have email
notifications enabled; sending is best-effort so a slow or failing mail provider
never blocks (or fails) the caller.

Two dispatch paths share the same body-building code:
- the API path (:func:`queue_mix_event` / :func:`queue_club_joined`) runs each
  send in a FastAPI background task, off the request; and
- the job path (:func:`send_mix_event` / :func:`send_deadline_warning` /
  :func:`send_empty_mix_notice`) sends synchronously, for the deadline
  force-advance job (MYS-145/162), which has no request or ``BackgroundTasks``.
"""

from __future__ import annotations

import html as _html
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from fastapi import BackgroundTasks
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.jwt import create_mix_unsubscribe_token, create_unsubscribe_token
from app.config import Settings
from app.models.club import Club
from app.models.club_member import ClubMember
from app.models.mix import Mix
from app.models.user import User
from app.services.email import EmailSender

logger = logging.getLogger("app.services.notifications")

# The lifecycle moments worth an email. Kept distinct from the raw mix states
# so "the next mix auto-opened" and "this mix opened" can both map to a
# submission_open notification for their respective mixes.
MixEvent = Literal[
    "submission_open",
    "voting_open",
    "mix_closed",
    "club_complete",
    "voting_extended",
    "submission_extended",
    # The mix that would auto-open next (on a close) has no theme (MYS-211) —
    # organizer-only, never sent to the whole club. See organizer_recipient().
    "needs_theme",
]

# The two deadline phases a mix can be warned about (MYS-162).
DeadlinePhase = Literal["submission", "voting"]

# Brand tokens (docs/design/style-guide.md). Email clients can't load the
# real webfonts, so the display/body roles fall back to a close system stack
# rather than naming DM Serif Display / DM Mono alone.
_INK = "#2E2B27"
_RUST = "#AD4F39"
_MUTED = "#6D6A66"
_BORDER = "#D6D2CA"
_CREAM = "#F0EDE6"
_FONT_BODY = "'DM Mono', ui-monospace, 'SF Mono', Menlo, Consolas, monospace"
_FONT_DISPLAY = "'DM Serif Display', Georgia, 'Times New Roman', serif"


@dataclass(frozen=True)
class Recipient:
    user_id: uuid.UUID
    email: str
    display_name: str


async def gather_recipients(db: AsyncSession, league_id: uuid.UUID) -> list[Recipient]:
    """Current members of the club eligible for email: still a member
    (``removed_at`` null), account live (``deleted_at`` null), and notifications
    enabled. Returns plain data so callers can dispatch outside the DB session."""
    rows = await db.execute(
        select(User.id, User.email, User.display_name)
        .join(ClubMember, ClubMember.user_id == User.id)
        .where(
            ClubMember.club_id == league_id,
            ClubMember.removed_at.is_(None),
            User.deleted_at.is_(None),
            User.email_notifications.is_(True),
        )
    )
    return [Recipient(user_id=r[0], email=r[1], display_name=r[2]) for r in rows.all()]


async def organizer_recipient(db: AsyncSession, club: Club) -> list[Recipient]:
    """The organizer as a recipient, or empty if the club has no organizer
    (hard-purged) or the organizer has email notifications off. Shared by the
    API path and the deadline job — anything that must reach only the
    organizer, never the whole club (e.g. an empty-mix nudge, MYS-145; a
    themeless-next-mix nudge, MYS-211)."""
    if club.organizer_id is None:
        return []
    recipients = await gather_recipients(db, club.id)
    return [r for r in recipients if r.user_id == club.organizer_id]


def _mix_label(mix_: Mix) -> str:
    """A human label for the mystery mix: theme if set, else 'Mystery Mix N'."""
    if mix_.theme:
        return f"Mystery Mix {mix_.mix_number}: {mix_.theme}"
    return f"Mystery Mix {mix_.mix_number}"


def _format_deadline(deadline: datetime) -> str:
    """A compact absolute-UTC deadline for email copy, e.g. 'Jul 5, 21:00 UTC'.
    Avoids the platform-specific ``%-d`` so it formats identically everywhere."""
    d = deadline.astimezone(timezone.utc)
    return f"{d.strftime('%b')} {d.day}, {d.strftime('%H:%M')} UTC"


def _link_html(url: str, text: str) -> str:
    """A Rust-accent text link (style-guide "Accent" type role) — the one
    Rust use in the email, matching the one-accent-per-screen rule."""
    return (
        f'<a href="{url}" style="color:{_RUST};text-decoration:underline;'
        f'text-underline-offset:3px">{text}</a>'
    )


def _cta_link(club: Club, club_url: str) -> str:
    return _link_html(club_url, f"Go to {club.name} →")


def _subject_and_body(event: MixEvent, club: Club, mix_: Mix, club_url: str) -> tuple[str, str]:
    """Return (subject, body_html_fragment) for an event, sans the unsubscribe
    footer (added per-recipient)."""
    label = _mix_label(mix_)
    link = _cta_link(club, club_url)
    if event == "submission_open":
        # MYS-162: include the concrete deadline when the mix has one stamped.
        by = (
            f" Submit by {_format_deadline(mix_.submission_deadline)}."
            if mix_.submission_deadline is not None
            else ""
        )
        return (
            f"{club.name}: {label} is open for submissions",
            f"<p><strong>{label}</strong> just opened in <strong>{club.name}</strong>. "
            f"Time to pick a song and get it in before everyone else hears it.{by}</p>"
            f"<p>{link}</p>",
        )
    if event == "voting_open":
        # MYS-162: include the concrete voting deadline when stamped.
        by = (
            f" Vote by {_format_deadline(mix_.voting_deadline)}."
            if mix_.voting_deadline is not None
            else ""
        )
        return (
            f"{club.name}: voting is open for {label}",
            f"<p>All the submissions are in for <strong>{label}</strong> in "
            f"<strong>{club.name}</strong>. Settle in, listen to the mix, and cast "
            f"your votes.{by}</p><p>{link}</p>",
        )
    if event == "mix_closed":
        return (
            f"{club.name}: {label} results are in",
            f"<p><strong>{label}</strong> in <strong>{club.name}</strong> has closed. "
            f"The results are in and the reveal is ready, see who picked what.</p>"
            f"<p>{link}</p>",
        )
    if event == "voting_extended":
        # MYS-180: mix_.voting_deadline is always set by the time this fires —
        # the caller only reaches here from an already-open_voting mix.
        by = _format_deadline(mix_.voting_deadline) if mix_.voting_deadline else ""
        return (
            f"{club.name}: voting extended for {label}",
            f"<p>Voting for <strong>{label}</strong> in <strong>{club.name}</strong> has "
            f"been extended, there's a bit more time. New deadline: {by}.</p>"
            f"<p>{link}</p>",
        )
    if event == "submission_extended":
        # MysteryMixClub-ef7m: only sent from an open_submission mix, which
        # always has a deadline once extended.
        by = _format_deadline(mix_.submission_deadline) if mix_.submission_deadline else ""
        return (
            f"{club.name}: submissions extended for {label}",
            f"<p>Submissions for <strong>{label}</strong> in <strong>{club.name}</strong> "
            f"have been extended, there's a bit more time to pick your songs. "
            f"New deadline: {by}.</p><p>{link}</p>",
        )
    if event == "needs_theme":
        return (
            f"{club.name}: {label} needs a theme before it can open",
            f"<p><strong>{label}</strong> in <strong>{club.name}</strong> was next up, "
            f"but it still needs a theme before it can open. Set one whenever you're "
            f"ready, then open the mix yourself.</p><p>{link}</p>",
        )
    # club_complete
    return (
        f"{club.name}: that's a wrap",
        f"<p><strong>{club.name}</strong> has wrapped after its final mystery mix. "
        f"Thanks for playing, check the standings for the final results.</p>"
        f"<p>{link}</p>",
    )


def _club_url(settings: Settings, league_id: uuid.UUID) -> str:
    return f"{settings.app_base_url.rstrip('/')}/clubs/{league_id}"


def _unsubscribe_url(settings: Settings, user_id: uuid.UUID) -> str:
    base = (settings.api_base_url or settings.app_base_url).rstrip("/")
    token = create_unsubscribe_token(user_id)
    return f"{base}/api/v1/notifications/unsubscribe?token={token}"


def _wrap_html(
    body: str,
    unsubscribe_url: str,
    footer: str = "You're receiving this because you're in this club on MysteryMixClub. ",
    unsubscribe_text: str = "Unsubscribe from these emails",
) -> str:
    """Wrap a message body in the brand shell (wordmark + card surface) plus
    the unsubscribe footer. One shell for every dispatch path so mix events,
    deadline warnings, and the welcome email all read as the same product."""
    return (
        f'<div style="background:{_CREAM};padding:32px 16px;font-family:{_FONT_BODY};'
        f'color:{_INK};font-size:14px;line-height:1.6">'
        f'<div style="max-width:480px;margin:0 auto;background:#ffffff;'
        f'border:1px solid {_BORDER};border-radius:3px;padding:20px 24px">'
        f'<div style="font-family:{_FONT_DISPLAY};font-size:22px;color:{_INK};'
        f'padding-bottom:16px;margin-bottom:16px;border-bottom:1px solid {_BORDER}">'
        f"MysteryMixClub</div>"
        f"{body}"
        f'<p style="color:{_MUTED};font-size:12px;margin-top:24px">'
        f"{footer}"
        f'<a href="{unsubscribe_url}" style="color:{_MUTED}">{unsubscribe_text}</a>.'
        f"</p></div></div>"
    )


def _html_and_headers(
    settings: Settings, user_id: uuid.UUID, body: str
) -> tuple[str, dict[str, str]]:
    """Wrap a body with a per-recipient unsubscribe footer + one-click headers.

    List-Unsubscribe(+Post) surface Gmail/Yahoo's native one-click unsubscribe and
    are part of their bulk-sender deliverability rules. Shared by every dispatch
    path so the API and job emails are byte-for-byte consistent."""
    url = _unsubscribe_url(settings, user_id)
    html = _wrap_html(body, url)
    headers = {
        "List-Unsubscribe": f"<{url}>",
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
    }
    return html, headers


def _send_direct(
    sender: EmailSender,
    settings: Settings,
    recipients: list[Recipient],
    subject: str,
    body: str,
) -> None:
    """Synchronously send one email per recipient (job path — no BackgroundTasks).

    Best-effort: :func:`_safe_send` swallows per-recipient failures so one bad
    address can't stop the rest. No-ops on an empty recipient list."""
    for r in recipients:
        html, headers = _html_and_headers(settings, r.user_id, body)
        _safe_send(sender, r.email, subject, html, headers)


def queue_mix_event(
    background_tasks: BackgroundTasks,
    sender: EmailSender,
    settings: Settings,
    recipients: list[Recipient],
    club: Club,
    mix_: Mix,
    event: MixEvent,
) -> None:
    """Schedule one notification email per recipient for ``event``.

    Best-effort: each send runs as its own background task wrapped so one failure
    can't take down the others or the request. No-ops when there are no
    recipients (e.g. everyone unsubscribed)."""
    if not recipients:
        return
    club_url = _club_url(settings, club.id)
    subject, body = _subject_and_body(event, club, mix_, club_url)
    for r in recipients:
        html, headers = _html_and_headers(settings, r.user_id, body)
        background_tasks.add_task(_safe_send, sender, r.email, subject, html, headers)


def send_mix_event(
    sender: EmailSender,
    settings: Settings,
    recipients: list[Recipient],
    club: Club,
    mix_: Mix,
    event: MixEvent,
) -> None:
    """Synchronous twin of :func:`queue_mix_event` for the deadline job.

    Same subject/body as the API path; sends inline instead of via a background
    task. No-ops when there are no recipients."""
    if not recipients:
        return
    club_url = _club_url(settings, club.id)
    subject, body = _subject_and_body(event, club, mix_, club_url)
    _send_direct(sender, settings, recipients, subject, body)


def send_deadline_warning(
    sender: EmailSender,
    settings: Settings,
    recipients: list[Recipient],
    club: Club,
    mix_: Mix,
    phase: DeadlinePhase,
) -> None:
    """Send the "about 12 hours left" warning to the outstanding actors (MYS-162).

    The caller (deadline job) has already filtered ``recipients`` to exactly those
    who still need to act this phase. No-ops on an empty list."""
    if not recipients:
        return
    club_url = _club_url(settings, club.id)
    label = _mix_label(mix_)
    link = _cta_link(club, club_url)
    if phase == "submission":
        subject = f"{club.name}: about 12 hours left to submit"
        action = f"submit to <strong>{label}</strong>"
    else:
        subject = f"{club.name}: about 12 hours left to vote"
        action = f"vote in <strong>{label}</strong>"
    body = (
        f"<p>About 12 hours left to {action} in <strong>{club.name}</strong>. "
        f"Whatever's in by the deadline counts, so don't wait too long.</p><p>{link}</p>"
    )
    _send_direct(sender, settings, recipients, subject, body)


def send_empty_mix_notice(
    sender: EmailSender,
    settings: Settings,
    recipients: list[Recipient],
    club: Club,
    mix_: Mix,
) -> None:
    """Tell the organizer a submission deadline passed with zero songs (MYS-145).

    The mix is left open (it never auto-advances empty); the organizer can
    extend the deadline or advance it manually. ``recipients`` is the organizer
    only, already filtered for the email-notifications preference. No-ops when the
    organizer has notifications off (empty list)."""
    if not recipients:
        return
    club_url = _club_url(settings, club.id)
    label = _mix_label(mix_)
    link = _cta_link(club, club_url)
    subject = f"{club.name}: {label} closed with no submissions"
    body = (
        f"<p>The submission deadline for <strong>{label}</strong> in "
        f"<strong>{club.name}</strong> passed with no songs in. You can extend the "
        f"deadline to give people more time, or advance the mix manually.</p>"
        f"<p>{link}</p>"
    )
    _send_direct(sender, settings, recipients, subject, body)


def send_waitlist_invite(
    sender: EmailSender, settings: Settings, email: str, signin_url: str
) -> None:
    """Tell a waitlist entry their invite is ready (MYS-215, temporary).

    ``signin_url`` is a direct /auth/verify link (pre-minted magic-link token
    + invite token), not the /invite/:token preview page — one click and the
    recipient is signed in, same as any other first-time magic link.

    Sent to an address with no User row yet — unlike every other notification
    here, there's no notification preference to check and no unsubscribe
    footer to attach (same reasoning as the magic-link email). Unlike those
    other notifications, this is NOT routed through _safe_send: the email is
    the only way the recipient learns their invite link exists, so a delivery
    failure must surface to the caller (admin.py) rather than be silently
    swallowed — same reasoning as auth.py's magic-link send."""
    subject = "you're off the mysterymixclub waitlist"
    body = (
        "<p>a spot opened up, and you're in. here's your sign-in link:</p>"
        f'<p><a href="{signin_url}">join mysterymixclub →</a></p>'
        "<p>it expires in 48 hours.</p>"
    )
    sender.send(email, subject, body)


def send_report_filed_notice(
    sender: EmailSender,
    settings: Settings,
    *,
    club_name: str,
    reporter_name: str,
    reported_name: str,
    reason: str,
    detail: str | None,
    note_body: str,
    song_label: str,
    mix_label: str,
) -> None:
    """Email the moderation contact that a member content report landed
    (MysteryMixClub-4vii.48 — Guideline 1.2's contact + timely-response prong;
    the report is only *available* on /admin, this makes it *seen*).

    Operator mail, not member mail: no preference check, no unsubscribe
    footer (same reasoning as the waitlist invite). Every interpolated value
    is member-controlled text (display names, club name, the note itself),
    so it's HTML-escaped — this email exists to quote content that was just
    flagged as objectionable.

    Best-effort by construction: the route queues this as a BackgroundTask
    after the report is committed, and a delivery failure is logged here
    rather than raised, so email trouble can never un-file or delay the
    report itself."""
    esc = _html.escape
    display_reason = reason.replace("_", " ")
    subject = f"[content report] {display_reason} in {club_name}"
    body = (
        f"<p><strong>{esc(reported_name)}</strong>'s note in <strong>{esc(club_name)}</strong> "
        f"({esc(mix_label)}) was reported for <strong>{esc(display_reason)}</strong> "
        f"by {esc(reporter_name)}.</p>"
        f'<blockquote style="margin:12px 0;padding-left:12px;border-left:3px solid #ddd">'
        f"{esc(note_body)}</blockquote>"
        f"<p>{esc(song_label)}</p>"
        + (
            f"<p><strong>what the reporter added:</strong> &ldquo;{esc(detail)}&rdquo;</p>"
            if detail
            else ""
        )
        + "<p>review the queue on the /admin screen and mark it handled.</p>"
    )
    try:
        sender.send(settings.moderation_contact_email, subject, body)
    except Exception:  # best-effort: log loudly, never surface to the reporter
        logger.exception("failed to email the moderation contact about report in %s", club_name)


def queue_club_joined(
    background_tasks: BackgroundTasks,
    sender: EmailSender,
    settings: Settings,
    email: str,
    user_id: uuid.UUID,
    league_id: uuid.UUID,
    league_name: str,
) -> None:
    """Schedule a welcome email for a user who just joined (or rejoined) a club."""
    url = _club_url(settings, league_id)
    subject = f"You've joined {league_name}"
    body = (
        f"<p>You're in. You've joined <strong>{league_name}</strong>, welcome to "
        f"the club.</p><p>{_link_html(url, f'View {league_name} →')}</p>"
    )
    html, headers = _html_and_headers(settings, user_id, body)
    background_tasks.add_task(_safe_send, sender, email, subject, html, headers)


def _safe_send(
    sender: EmailSender, email: str, subject: str, html: str, headers: dict[str, str] | None = None
) -> None:
    try:
        sender.send(email, subject, html, headers)
    except Exception:  # noqa: BLE001 — never let a mail failure escape the task
        logger.exception("failed to send notification email to %s", email)


# --------------------------------------------------------------------------- #
# Person-to-person mystery mixes (MysteryMixClub-ucsmr6)
# --------------------------------------------------------------------------- #


def mix_unsubscribe_url(settings: Settings, email: str) -> str:
    """One-click opt-out of all mystery-mix email for an ADDRESS (it may have
    no account yet)."""
    base = (settings.api_base_url or settings.app_base_url).rstrip("/")
    return f"{base}/api/v1/exchange/unsubscribe?token={create_mix_unsubscribe_token(email)}"


def mystery_mix_email(
    settings: Settings,
    *,
    to_email: str,
    sender_name: str,
    theme: str,
    note: str | None,
    open_url: str,
    invited: bool,
) -> tuple[str, str, dict[str, str]]:
    """Subject, HTML and headers for "X sent you a mystery mix!". The sender is
    named in the subject on purpose: the recipient always knows who it is from
    (abuse prevention, docs/prd/mystery-mix-exchange.md). ``invited`` is for an
    address with no account: the link is their invite."""
    name = " ".join(sender_name.split())  # no line breaks can reach a header
    subject = f"{name} sent you a mystery mix!"
    safe_name, safe_theme = _html.escape(name), _html.escape(theme)
    parts = [
        f"<p><strong>{safe_name}</strong> made you a mystery mix.</p>",
        f'<p style="font-family:{_FONT_DISPLAY};font-size:20px;margin:16px 0">{safe_theme}</p>',
    ]
    if note:
        parts.append(
            f'<p style="border-left:2px solid {_BORDER};padding-left:12px;color:{_MUTED}">'
            f"{_html.escape(note)}</p>"
        )
    if invited:
        parts.append(
            "<p>MysteryMixClub is where friends trade music. "
            "Join with this email address to hear it and send one back.</p>"
        )
        parts.append(f"<p>{_link_html(open_url, 'join and listen')}</p>")
    else:
        parts.append(f"<p>{_link_html(open_url, 'open your mystery mix')}</p>")
    url = mix_unsubscribe_url(settings, to_email)
    html = _wrap_html(
        "".join(parts),
        url,
        footer="You're receiving this because someone sent a mystery mix to this address. ",
        unsubscribe_text="Stop all mystery mix emails",
    )
    headers = {
        "List-Unsubscribe": f"<{url}>",
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
    }
    return subject, html, headers


def queue_mystery_mix_email(
    background_tasks: BackgroundTasks,
    sender: EmailSender,
    settings: Settings,
    **kwargs,
) -> None:
    """Best-effort background send, like every other notification here: a
    delivery failure is logged and never fails the request (the mix is already
    in the recipient's inbox, or waiting on their invite)."""
    subject, html, headers = mystery_mix_email(settings, **kwargs)
    background_tasks.add_task(_safe_send, sender, kwargs["to_email"], subject, html, headers)
