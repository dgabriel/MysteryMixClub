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
| Cover art | Optional custom cover art. Without one, the mix gets a generated SVG cassette tape (never album art). Covers go onto Spotify playlists by default (details in §5). |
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
| Abuse controls | Unsubscribe link in every mystery-mix email; block and report in the app. |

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

## 5. Custom cover art

A sender can attach an image as the mix's cover. It shows on the mix, in the
inbox and thread, and in the email. Without one, the mix shows a generated SVG
cassette tape (for example with the theme written on its label); album art is
never used as a default.

- **Upload foundation.** The app has no image upload or storage yet. The same
  foundation is needed by profile photos (`MysteryMixClub-b45qtw`) and club
  header images (`MysteryMixClub-ub468m`), so it should be built once and
  shared: object storage, size and type limits, server-side resizing, and
  stripping image metadata (EXIF location) before storing.
- **Moderation.** The text content filter cannot screen images, so a cover is
  reportable like any other content (a report type for it), and a blocked
  sender's covers are never shown. This adds to the Guideline 1.2 coordination
  in §7.
- **Playlists.** Spotify's API can set a playlist's cover image, so a mix built
  on Spotify carries its cover by default (custom or cassette). Apple Music and YouTube playlists cannot; they
  keep their defaults.
- **Privacy.** Covers are deleted with the mix and with the account.

## 6. Data (sketch, for technical design)

New tables, names provisional ("direct mix" internally to keep clear of club
`mixes`):

- `mix_threads` — one row per unordered pair of users.
- `direct_mixes` — thread, sender, recipient, theme, note, cover image
  reference (optional), created_at, opened_at, and for a non-member recipient
  the invite it travels with.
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

## 7. Dependencies and coordination

- **Moderation work in flight** (`MysteryMixClub-4vii.46`, App Store Guideline
  1.2, being done separately): the `reports` and `blocks` changes above should
  land after it, or be agreed with it, to avoid colliding.
- **Playlist generation** is reused unchanged in shape; it needs to accept a
  direct mix as its source of tracks.
- **Email** uses the existing sender and `List-Unsubscribe` headers.
- **iOS push** reuses the existing notification triggers and preferences.

## 8. Out of scope (now on the board under Later)

- Alerting admins as signups approach the user cap (`MysteryMixClub-rb77`).
- A paid tier for more than two mixes a day (`MysteryMixClub-54ry`).
- Friend mechanisms beyond typing an email address (`MysteryMixClub-vzxg`).
- Sending one mix to several people.

## 9. Open questions

Resolved 2026-12-05: UTC days; one unused invite mix per sender per address;
optional cover with an SVG cassette default, pushed to Spotify; 3 to 10 songs;
muting/archiving a thread backlogged (`MysteryMixClub-9t35`).

- Moderation design for this feature (images, enforcement actions, email
  reputation): under discussion.
