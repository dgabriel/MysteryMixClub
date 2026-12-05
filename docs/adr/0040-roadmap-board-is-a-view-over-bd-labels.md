# ADR 0040: The roadmap board is a view over bd labels, stored in one checked-in HTML page

**Status:** Accepted
**Date:** 2026-12-05

## Context

`MysteryMixClub-jzbp`. Dawn wanted a visual roadmap (upcoming themes, arranged
Now / Next / Later) that she can rearrange herself instead of dictating changes
to Claude. bd is the only tracker (Linear retired 2026-07-26) and stays that
way; the question was how to get a roadmap layer without a second source of
truth.

Alternatives weighed on 2026-12-05:

- **GitHub Issues + Projects.** Real boards, but a second tracker to keep in
  sync with bd, and the repo is public, so every item would be public.
- **Bring back Linear or Jira.** Reverses the bd migration for one view.
- **Community bd UIs** (beads-ui, beadscope, bds, beads-kanban and others).
  Their boards are status columns (Ready / In progress / Closed), not planning
  horizons. The closest roadmap tool, beadsmap, is view-only and reads a JSONL
  export that this repo no longer refreshes automatically.
- **A Miro bridge.** Possible through bd's JSON output and Miro's API, but a
  project of its own, with sync and drift problems.
- **A Claude Docs page.** Editable text, but its diagram can't be rearranged.

## Decision

The roadmap is a view over bd, not data of its own:

- A bd issue is on the board when it carries a `roadmap:now`, `roadmap:next`
  or `roadmap:later` label; the label is its column. Progress is its children.
- `roadmap/roadmap.html` is one self-contained page, committed to git. A JSON
  snapshot of the board is embedded in it, so it opens read-only from disk and
  its diff shows which cards moved.
- `scripts/roadmap.py serve` serves the page on 127.0.0.1 and applies edits
  back to bd through the bd CLI only (label swap, priority, create an epic,
  attach a parentless child). It checks Host and Origin so another site can't
  drive bd from the browser.
- `scripts/roadmap.py sync` rewrites the snapshot; lint-staged runs it whenever
  the page is staged, and skips quietly where bd isn't installed.

## Consequences

- No new service, account or datastore, and nothing to keep in sync: moving a
  card is a bd label change, visible to every bd client and agent.
- Card order within a column is priority, then title. There is no manual
  ordering, because bd has no rank field and inventing one in labels would be
  fragile.
- Roadmap cards' titles and description openings become public when the page
  is committed. Security-sensitive work stays off the board.
- The snapshot is only as fresh as the last sync; committing the page refreshes
  it, but GitHub's copy lags bd between commits.
- Editing needs Python 3 and bd locally. The page itself has no build step and
  no dependencies. It is a dev tool, so it deliberately uses plain system
  styling (system fonts, OS light/dark) rather than the app's design system;
  that also keeps it portable to other bd projects.
- Planned follow-up: generalize this into a reusable skill in
  `skills-to-pay-the-bills` once it has been used here.

## Revisit if

The roadmap needs dates or manual ordering, more than one person edits it
concurrently, or bd ships a native roadmap view.
