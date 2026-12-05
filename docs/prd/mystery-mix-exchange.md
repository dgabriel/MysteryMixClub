# Mystery Mix Exchange — Scope

**Document type:** Feature scope (PRD addendum)
**Status:** Draft for owner review
**Bead:** MysteryMixClub-ucsmr6
**Decided with the owner:** 2026-12-05
**Related:** `docs/prd/prd.md` (principles), `docs/technical/technical-design.md` §6–7 (data model, moderation), ADR 0035 (blocks), ADR 0036 (content filter)

---

## 1. What it is

A member sends one person a **mystery mix**: a themed set of songs with
optional notes. The recipient is told **"X sent you a mystery mix!"**, opens it
in the app, builds it as a playlist on their own streaming service, and can
send one back. Each pair of people shares **one ongoing thread**, like a chat
where every message is a mix, with a running list of every song either person
has sent.

It is not a gift and not a club round. It sits beside clubs as a
person-to-person way to trade music.

## 2. Decisions

| Topic | Decision |
| --- | --- |
| Recipients | One recipient per mix. |
| Theme | Every mix has a theme/title. A response may reuse the theme it answers or set its own. |
| Cover art | v1: every mix gets a generated SVG cassette tape cover (never album art), pushed to Spotify playlists. Custom uploaded covers are a separate epic shared with club mixes and clubs (`MysteryMixClub-tqkx`), see §5. |
| Size | 3 to 10 songs per mix. |
| Thread | One ongoing thread per pair of people, holding every mix in both directions. |
| Shared songs | Each thread keeps a list of every song exchanged, filterable by who sent it and searchable. |
| Sender identity | Always shown. Email subject: "X sent you a mystery mix!" The app shows the sender too. No anonymous sending. |
| Who can receive | Anyone, by email address. A member receives in the app; a non-member receives an email invite. |
| Accounts | Required to open a mix. |
| Non-member invites | Email-locked invite that never expires until used, skips the waitlist, and counts against the user cap. |
| "Seen" | Opening the mix in the app. Listening happens on the streaming service and is not tracked. |
| Turn-taking | You can send a new mix or a response to someone only after you have opened their latest mix to you. Two mixes in a row to someone is allowed if they are already a member. A non-member can hold one unused invite mix from each sender: different members may each send to the same address, but one sender cannot send a second until the first is used. |
| Limits | Two mixes per sender per day in total, and at most one per recipient per day. Days are UTC. |
| Abuse controls | Unsubscribe link in every mystery-mix email; block and report in the app. No AI screening of user content (see §6). |

## 3. User journeys

**Send (member to member).** Start a mix from the home screen or an existing
thread. Enter a theme, an optional note, and songs through the same search and
paste-a-link flow as club submissions, each with an optional "why this one"
note. Choose the recipient (an existing thread, or type an email). Send. The
recipient gets an email and, on iOS, a push notification.

**Send (to a non-member).** Same, but the email carries an invite. Following it
signs them up (skipping the waitlist, if the user cap allows) and lands them on
the mix. Until they join, the sender cannot send that address another mix.

**Receive.** An inbox lists threads with unopened mixes first. Opening a mix
marks it seen, shows the theme, note and songs, and offers playlist creation on
the recipient's connected service, exactly as club playlists work today.

**Respond.** From an opened mix, "send one back" starts a new mix in the same
thread, prefilled with the theme (editable).

**Look back.** A thread shows its mixes newest first and a "shared songs" tab
listing every song exchanged, with who sent it and when.

**Block or report.** From any received mix or thread: block the sender (they
can no longer send you mixes; the thread is hidden from you) or report the mix
or a song note. From any mystery-mix email: unsubscribe from all mystery-mix
email, with no account needed.

## 4. Rules in detail

1. **Sending is allowed** when all of these hold:
   - the sender has sent fewer than 2 mixes today (UTC day), and none to this
     recipient today;
   - the sender has opened the recipient's latest mix to them, if any;
   - the recipient is a member, or this sender has no unredeemed invite mix to
     this address;
   - neither person has blocked the other, and the address has not unsubscribed;
   - the user cap allows a new account, for a non-member recipient.
2. **A response** is any mix sent in a thread after receiving one; it follows
   the same rules.
3. **Unsubscribed addresses** receive no mystery-mix email. A member who
   unsubscribed still sees mixes in the app; a non-member's invite is not sent
   (the sender is told the person can't receive mixes, without saying why).
4. **Blocking** is quiet, as today: the blocked person is not told, and their
   attempts to send are refused with the same neutral message as an
   unsubscribed address.
5. **Free text** (theme, mix note, song notes) runs through the existing content
   filter (ADR 0036).

## 5. Cover art

**v1: a generated cassette.** Every mix shows a generated SVG cassette tape as
its cover, for example with the theme written on the label. Album art is never
used as a default. It shows on the mix, in the inbox and thread, and in the
email, and Spotify playlists built from the mix carry it (Spotify's API can set
a playlist cover; Apple Music and YouTube playlists keep their defaults).

**Custom covers are a separate epic** (`MysteryMixClub-tqkx`, on the board
under Later), because covers are wanted for club mystery mixes and clubs too,
and every user-uploaded image needs the same foundation and the same legal
handling:

1. Legal review of image-hosting obligations (`tqkx.1`): US 18 U.S.C. 2258A
   reporting to NCMEC on actual knowledge and one-year preservation after a
   report; a UK illegal-content risk assessment if the app has UK users.
2. NCMEC electronic-service-provider registration and a Microsoft PhotoDNA
   Cloud application (`tqkx.2`), both vetted and slow, so started early.
3. An upload foundation (`tqkx.3`) that hash-matches every image against known
   CSAM at upload time, before it is visible, then resizes it and strips
   metadata.
4. Match handling (`tqkx.4`): refuse neutrally, preserve for a year in
   restricted storage, suspend uploads and sending, report, never tip off.
5. Reportable images and block filtering for images (`tqkx.5`).
6. The covers themselves: person-to-person mixes (`tqkx.6`), club mystery mixes
   (`tqkx.7`), clubs (`tqkx.8`), and pushing custom covers to Spotify
   (`tqkx.9`). Profile photos (`b45qtw`) and club images (`ub468m`) moved under
   the same epic.

Shipping v1 with the generated cassette only means the exchange carries no
user-uploaded images, so none of the above blocks it.

## 6. Moderation

**Decided 2026-12-05: no AI screening of user content.** Moderation is the
existing word-list content filter (ADR 0036) on every free-text field, plus
reporting, blocking and human review. AI classification (an LLM classifier was
considered) is out, in keeping with the PRD's "never an opt-out AI feature"
principle.

What the exchange adds:

- **Reports** cover a received mix and each song note in it (`reports` changes
  in §7), routed to the existing admin queue and moderation-contact email.
- **Blocks** extend from clubmates to anyone you have exchanged mixes with, and
  a report offers "block them too" as the notes flow already does.
- **Unsubscribe** protects people without an account.
- **Limits** (two a day, one per recipient, open-before-reply) slow abuse down
  by construction.

Proposed, not yet decided:

- **Enforcement between "mark reviewed" and "delete the account":** take down a
  single mix, suspend an account's sending, and an automatic brake (sending
  paused after reports from several different people until an admin reviews).
  Apple expects reports on user content to be acted on promptly, so review is a
  staffing commitment as well as a feature.
- **A separate sending subdomain for mystery-mix email,** so spam complaints
  from unsolicited mixes cannot hurt delivery of login magic links, which share
  the current domain.

## 7. Data (sketch, for technical design)

New tables, names provisional ("direct mix" internally to keep clear of club
`mixes`):

- `mix_threads` — one row per unordered pair of users.
- `direct_mixes` — thread, sender, recipient, theme, note, created_at,
  opened_at, and for a non-member recipient the invite it travels with. (A
  custom cover reference arrives with `tqkx.6`; v1 covers are generated.)
- `direct_mix_tracks` — the song identity and metadata shape of `submissions`
  (ISRC or source key, title, artist, album art, cached platform links) plus
  the optional note.

Changes to existing tables:

- `invites`: no schema change (club, expiry and email are already optional). A
  mix invite has no club, no expiry and a locked email.
- `reports`: allow `content_type` values for a direct mix and a direct-mix
  track note, and make `club_id` optional for them.
- `blocks`: allow blocking someone you have exchanged mixes with, not only
  clubmates.
- A per-address unsubscribe record for mystery-mix email.

Account deletion removes the person's threads, mixes and tracks, consistent
with the right-to-be-forgotten rule (PRD principle 3, technical design §10).

## 8. Dependencies and coordination

- **Moderation work in flight** (`MysteryMixClub-4vii.46`, App Store Guideline
  1.2, being done separately): the `reports` and `blocks` changes above should
  land after it, or be agreed with it, to avoid colliding.
- **Playlist generation** is reused unchanged in shape; it needs to accept a
  direct mix as its source of tracks.
- **Email** uses the existing sender and `List-Unsubscribe` headers.
- **iOS push** reuses the existing notification triggers and preferences.

## 9. Out of scope (now on the board under Later)

- Custom uploaded cover art, for this and for club mixes and clubs
  (`MysteryMixClub-tqkx`).
- Alerting admins as signups approach the user cap (`MysteryMixClub-rb77`).
- A paid tier for more than two mixes a day (`MysteryMixClub-54ry`).
- Friend mechanisms beyond typing an email address (`MysteryMixClub-vzxg`).
- Sending one mix to several people.

## 10. Open questions

Resolved 2026-12-05: UTC days; one unused invite mix per sender per address;
optional cover with an SVG cassette default, pushed to Spotify; 3 to 10 songs;
muting/archiving a thread backlogged (`MysteryMixClub-9t35`).

Also resolved: no AI screening; custom covers split into
`MysteryMixClub-tqkx`, v1 ships the generated cassette only.

- Enforcement tools: which of take-down, send suspension and an automatic
  report brake ship with v1?
- Separate sending subdomain for mystery-mix email: yes or no?
