# Roadmap board

`roadmap.html` is a Now / Next / Later board drawn from bd. bd stays the
source of truth: a bd issue is on the board when it has a `roadmap:now`,
`roadmap:next` or `roadmap:later` label, and the label is its column. Why it
works this way: [ADR 0040](../docs/adr/0040-roadmap-board-is-a-view-over-bd-labels.md).

## Edit it

```
python3 scripts/roadmap.py serve --open
```

This opens the board at `http://127.0.0.1:4455/roadmap/roadmap.html`. Every
change goes straight into bd through the bd CLI:

| On the page | In bd |
| --- | --- |
| Drag a card to another column, or use its column menu | swaps its `roadmap:*` label |
| Drag an item from "Not on the roadmap" into a column | adds a `roadmap:*` label |
| Edit (on the card) | `bd update --title / --description` |
| Close (on the card), with a reason | `bd close --reason`; the card moves to Shipped. Open children stay open |
| Reopen (in Shipped) | `bd reopen`; the card returns to its column |
| Remove (on the card) | removes the `roadmap:*` label; the bead itself stays in bd |

There is no delete on the page on purpose: `bd delete` can't be undone. Run it
in a terminal for a duplicate or a mistake (`bd delete <id> --dry-run` first).
| Priority menu | `bd update --priority` |
| + New roadmap item | `bd create --type=epic` with the column's label |
| Add bead (in a card's details) | makes that bead a child of the card, only if it has no parent yet |

Two read-only helpers for a bead you don't recognise:

- **Click any id** (cards, child lists, sidebar) to copy the full bead id,
  ready to paste into a question for Claude or a `bd show`.
- **info** on a card, or a title in the sidebar or a child list, opens a side
  panel with the whole bead: description, design, acceptance criteria, notes
  and every child. Children and the parent open in the same panel; Esc closes.

Each card's progress bar counts its children in bd. After each change the
server also rewrites the snapshot inside `roadmap.html`, so `git diff` shows
what moved.

## Commit it

Commit `roadmap.html` when you want GitHub's copy to catch up, for example
`docs(roadmap): move crowd-sourced themes to Next`. The pre-commit hook re-syncs
the snapshot from bd whenever the page is staged, so the committed board always
matches bd. Without the server, `python3 scripts/roadmap.py sync` does the same.

Opened straight from disk, the page shows that snapshot read-only.

## What belongs on it

Themes and bets, not tickets. Put an epic on the board and hang the tickets off
it as children. The repo is public, so a card's title and the start of its
description are public once committed. Keep security-sensitive work off the
board. The "Not on the roadmap" list is served live and never written to the
file.
