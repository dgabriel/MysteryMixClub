# ADR 0043: No AI classification of user content; moderation stays filter, reports, blocks and human review

**Status:** Accepted
**Date:** 2026-12-05

## Context

Scoping the person-to-person mystery mix exchange (`MysteryMixClub-ucsmr6`,
`docs/prd/mystery-mix-exchange.md`) widened who can send content to whom:
anyone can email a mix to anyone, with no club organizer in between. That
raised whether to screen user text (themes, notes) and later user images with
an AI classifier.

The option weighed was an LLM classifier (TypeSafe's Jev / System One), which
returns typed labels with confidence and documents a guardrails pattern for
exactly this. TypeSafe states it does not train on input; zero data retention
is offered to enterprise customers only, and its image input is explicitly not
production-ready. It would run over every member's text by default, through a
third party.

The PRD's privacy principle says user data is never used for AI training and
"there will never be an opt-out AI feature."

## Decision

No AI classification of user content, text or images. Moderation is:

- the word-list content filter on every member-visible free-text write
  (ADR 0036);
- reporting into the admin queue with a moderation-contact email;
- quiet, one-directional blocking (ADR 0035);
- human review.

Known child sexual abuse material is a separate, legal obligation, not
classification: when user image uploads arrive (`MysteryMixClub-tqkx`), images
are hash-matched against known-CSAM lists at upload time (planned: Microsoft
PhotoDNA Cloud), after legal review. Hash matching compares fingerprints of
known images and makes no judgment about new content, so it is consistent with
this decision.

## Consequences

- Harassment phrased without listed words passes the filter and relies on
  reports and blocks; review needs to be prompt, which is a staffing
  commitment.
- No new data processor for screening; the privacy policy is unchanged by this
  decision.
- The mix exchange leans on structural limits instead (two mixes a day, one per
  recipient, open-before-reply, unsubscribe). Enforcement for v1 is reporting
  into the existing admin queue with the existing admin actions; no new
  take-down, suspension or automatic-brake tools (agreed with the App Store
  moderation work). The report UI is to be revisited (`MysteryMixClub-t6pq`).
- New, never-before-seen abusive images are not detected automatically; v1 of
  the exchange avoids the question by shipping generated cassette covers only.

## Revisit if

Report volume outgrows prompt human review, or the owner decides that
safety screening is a different category from the AI features the privacy
principle rules out.
