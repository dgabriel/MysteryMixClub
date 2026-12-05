#!/usr/bin/env python3
"""Visual roadmap board over bd (MysteryMixClub-jzbp, ADR 0040).

The board lives in one self-contained page, roadmap/roadmap.html. bd stays the
source of truth: a bd issue is on the board when it carries exactly one
`roadmap:<column>` label, and its column is that label. Nothing about the
roadmap is stored anywhere bd can't see.

Usage:
  python3 scripts/roadmap.py sync            # bd -> data block inside roadmap.html
  python3 scripts/roadmap.py sync --if-bd    # same, but exit 0 quietly when bd is absent
  python3 scripts/roadmap.py serve [--port 4455] [--open]

`sync` rewrites the JSON snapshot embedded in roadmap.html between the
ROADMAP-DATA markers, so the checked-in page opens read-only from disk and its
git diff shows exactly which cards moved. The pre-commit hook (lint-staged)
runs it whenever roadmap.html is staged.

`serve` binds 127.0.0.1 only. It serves the page live from bd and applies the
page's edits back to bd through the bd CLI (never by touching bd's storage),
then re-syncs the snapshot. Allowed writes, and only these:
  move      swap the issue's roadmap:* label (or remove it to take a card off)
  priority  bd update --priority
  create    bd create a new epic already labeled for a column
  link      make an existing parentless issue a child of a card
  edit      bd update --title / --description
  close     bd close --reason (open children are left open)
  reopen    bd reopen, the undo for close
Every bd call is an argv list (no shell). Requests must come from the page's
own origin (Host/Origin checked) so another site can't drive bd from a browser.
"""

from __future__ import annotations

import argparse
import http.server
import json
import re
import shutil
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path
from urllib.parse import parse_qs, urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
PAGE = REPO_ROOT / "roadmap" / "roadmap.html"

LABEL_PREFIX = "roadmap:"
COLUMNS = ("now", "next", "later")
# Closed cards stay visible this long as "shipped" so a finished bet is seen
# landing before it drops off. Older ones are history, which is git's job.
SHIPPED_LIMIT = 8

DATA_START = '<script id="roadmap-data" type="application/json">'
DATA_END = "</script><!-- /ROADMAP-DATA -->"

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
DEFAULT_PORT = 4455
MAX_BODY = 16_384

_bd_lock = threading.Lock()


class BdError(RuntimeError):
    pass


def bd(*args: str) -> str:
    """Run one bd command. Serialised: bd's Dolt store is not ours to race."""
    with _bd_lock:
        proc = subprocess.run(
            ["bd", *args],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
    if proc.returncode != 0:
        raise BdError((proc.stderr or proc.stdout).strip() or f"bd {args[0]} failed")
    return proc.stdout


def load_issues() -> list[dict]:
    return json.loads(bd("list", "--all", "-n", "0", "--json") or "[]")


def column_of(issue: dict) -> str | None:
    cols = [
        label[len(LABEL_PREFIX) :]
        for label in issue.get("labels") or []
        if label.startswith(LABEL_PREFIX) and label[len(LABEL_PREFIX) :] in COLUMNS
    ]
    # Two roadmap labels is a hand-edit mistake; the earliest column wins so the
    # card shows somewhere, and the next move through the board cleans it up.
    return min(cols, key=COLUMNS.index) if cols else None


def _summary(text: str | None, limit: int = 280) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def build_board(issues: list[dict]) -> dict:
    children: dict[str, list[dict]] = {}
    for issue in issues:
        if issue.get("parent"):
            children.setdefault(issue["parent"], []).append(issue)

    cards = []
    shipped = []
    for issue in issues:
        col = column_of(issue)
        if col is None:
            continue
        kids = children.get(issue["id"], [])
        card = {
            "id": issue["id"],
            "title": issue["title"],
            "summary": _summary(issue.get("description")),
            "type": issue.get("issue_type"),
            "priority": issue.get("priority"),
            "status": issue.get("status"),
            "column": col,
            "children_total": len(kids),
            "children_closed": sum(1 for k in kids if k.get("status") == "closed"),
            "children_open": sorted(
                (
                    {"id": k["id"], "title": k["title"], "status": k.get("status")}
                    for k in kids
                    if k.get("status") != "closed"
                ),
                key=lambda k: k["id"],
            ),
        }
        if issue.get("status") == "closed":
            card["closed_at"] = issue.get("closed_at")
            shipped.append(card)
        else:
            cards.append(card)

    cards.sort(
        key=lambda c: (
            COLUMNS.index(c["column"]),
            c["priority"] or 0,
            c["title"].lower(),
        )
    )
    shipped.sort(key=lambda c: c.get("closed_at") or "", reverse=True)
    on_board = {c["id"] for c in cards} | {c["id"] for c in shipped}
    stamps = [
        i.get("updated_at") or ""
        for i in issues
        if i["id"] in on_board or i.get("parent") in on_board
    ]
    return {
        # Shown at the top of the page; the repo folder is the project's name.
        "project": REPO_ROOT.name,
        "columns": list(COLUMNS),
        "cards": cards,
        "shipped": shipped[:SHIPPED_LIMIT],
        # The newest change to anything on the board, not wall-clock time and
        # not the whole tracker: re-syncing must give a byte-identical page
        # unless the roadmap itself changed, or every commit diffs.
        "as_of": max(stamps) if stamps else None,
    }


def unplaced(issues: list[dict]) -> list[dict]:
    """Open epics and features not yet on the board. Served live only, never
    written into the checked-in page: the repo is public and these are not
    roadmap decisions yet."""
    rows = [
        {
            "id": i["id"],
            "title": i["title"],
            "type": i.get("issue_type"),
            "priority": i.get("priority"),
        }
        for i in issues
        if i.get("status") != "closed"
        and i.get("issue_type") in ("epic", "feature")
        and column_of(i) is None
    ]
    rows.sort(
        key=lambda r: (r["type"] != "epic", r["priority"] or 0, r["title"].lower())
    )
    return rows


def render_snapshot(board: dict) -> str:
    # One card per line keeps git diffs readable: a moved card is a one-line change.
    lines = ["{"]
    lines.append(f'  "project": {json.dumps(board["project"], ensure_ascii=False)},')
    lines.append(f'  "as_of": {json.dumps(board["as_of"])},')
    lines.append(f'  "columns": {json.dumps(board["columns"])},')
    for key in ("cards", "shipped"):
        items = board[key]
        lines.append(f'  "{key}": [')
        for n, item in enumerate(items):
            comma = "," if n < len(items) - 1 else ""
            lines.append(
                "    " + json.dumps(item, ensure_ascii=False, sort_keys=True) + comma
            )
        lines.append("  ]" + ("," if key == "cards" else ""))
    lines.append("}")
    # "</" inside a JSON string would close the <script> element early.
    return "\n".join(lines).replace("</", "<\\/")


def write_snapshot(board: dict) -> bool:
    html = PAGE.read_text(encoding="utf-8")
    start = html.find(DATA_START)
    end = html.find(DATA_END)
    if start == -1 or end == -1 or end < start:
        raise SystemExit(
            f"error: data markers missing from {PAGE.relative_to(REPO_ROOT)}"
        )
    new = (
        html[: start + len(DATA_START)]
        + "\n"
        + render_snapshot(board)
        + "\n"
        + html[end:]
    )
    if new == html:
        return False
    PAGE.write_text(new, encoding="utf-8")
    return True


def sync() -> dict:
    board = build_board(load_issues())
    changed = write_snapshot(board)
    print(
        f"roadmap: {len(board['cards'])} cards, {len(board['shipped'])} shipped"
        + ("" if changed else " (unchanged)")
    )
    return board


# --- writes -----------------------------------------------------------------


def _issue(issues: list[dict], issue_id: str) -> dict:
    if not ID_RE.match(issue_id or ""):
        raise BdError("invalid issue id")
    for issue in issues:
        if issue["id"] == issue_id:
            return issue
    raise BdError(f"no bd issue {issue_id}")


def do_move(payload: dict) -> None:
    issues = load_issues()
    issue = _issue(issues, str(payload.get("id", "")))
    target = payload.get("column")
    if target is not None and target not in COLUMNS:
        raise BdError("column must be now, next, later or null")
    current = [
        label for label in issue.get("labels") or [] if label.startswith(LABEL_PREFIX)
    ]
    stale = [label for label in current if label != f"{LABEL_PREFIX}{target}"]
    for label in stale:  # `bd label remove` takes one label per call
        bd("label", "remove", issue["id"], label)
    if target is not None and f"{LABEL_PREFIX}{target}" not in current:
        bd("label", "add", issue["id"], f"{LABEL_PREFIX}{target}")


def do_priority(payload: dict) -> None:
    issue = _issue(load_issues(), str(payload.get("id", "")))
    priority = payload.get("priority")
    if priority not in (0, 1, 2, 3, 4):
        raise BdError("priority must be 0-4")
    bd("update", issue["id"], "--priority", str(priority))


def do_create(payload: dict) -> str:
    title = " ".join(str(payload.get("title", "")).split())
    description = str(payload.get("description", "")).strip()
    column = payload.get("column")
    if not 3 <= len(title) <= 200:
        raise BdError("title must be 3-200 characters")
    if len(description) > 4000:
        raise BdError("description is too long")
    if column not in COLUMNS:
        raise BdError("column must be now, next or later")
    args = [
        "create",
        "--type=epic",
        "--priority=2",
        f"--title={title}",
        f"--labels={LABEL_PREFIX}{column}",
        "--json",
    ]
    if description:
        args.append(f"--description={description}")
    return json.loads(bd(*args))["id"]


def do_link(payload: dict) -> None:
    issues = load_issues()
    parent = _issue(issues, str(payload.get("parent", "")))
    child = _issue(issues, str(payload.get("child", "")).strip())
    if child["id"] == parent["id"]:
        raise BdError("an issue can't be its own child")
    # Never silently re-home an issue that already belongs to another epic.
    if child.get("parent") and child["parent"] != parent["id"]:
        raise BdError(
            f"{child['id']} already belongs to {child['parent']}; move it in bd if that's intended"
        )
    if child.get("parent") != parent["id"]:
        bd("update", child["id"], f"--parent={parent['id']}")


MAX_DESCRIPTION = 20_000


def read_issue(issue_id: str) -> dict:
    """Full title and description for the edit form. The board only carries a
    truncated summary, and saving that back would cut the description short."""
    if not ID_RE.match(issue_id or ""):
        raise BdError("invalid issue id")
    issue = json.loads(bd("show", issue_id, "--json"))[0]
    return {
        "id": issue["id"],
        "title": issue["title"],
        "description": issue.get("description") or "",
    }


DETAIL_FIELDS = (
    "id",
    "title",
    "status",
    "issue_type",
    "priority",
    "parent",
    "labels",
    "created_at",
    "updated_at",
    "closed_at",
    "close_reason",
    "description",
    "design",
    "acceptance_criteria",
    "notes",
)


def issue_detail(issue_id: str) -> dict:
    """Everything the detail panel shows: the bead's own text fields, plus its
    children, which `bd show` doesn't list. Read-only."""
    if not ID_RE.match(issue_id or ""):
        raise BdError("invalid issue id")
    issue = json.loads(bd("show", issue_id, "--json"))[0]
    detail = {k: issue[k] for k in DETAIL_FIELDS if issue.get(k) not in (None, "", [])}
    detail["children"] = sorted(
        (
            {"id": i["id"], "title": i["title"], "status": i.get("status")}
            for i in load_issues()
            if i.get("parent") == issue["id"]
        ),
        key=lambda c: (c["status"] == "closed", c["id"]),
    )
    return detail


def do_edit(payload: dict) -> None:
    current = read_issue(str(payload.get("id", "")))
    title = " ".join(str(payload.get("title", "")).split())
    description = str(payload.get("description", "")).strip()
    if not 3 <= len(title) <= 200:
        raise BdError("title must be 3-200 characters")
    if len(description) > MAX_DESCRIPTION:
        raise BdError("description is too long")
    args = []
    if title != current["title"]:
        args.append(f"--title={title}")
    if description != current["description"].strip():
        args.append(f"--description={description}")
    if args:
        bd("update", current["id"], *args)


def do_close(payload: dict) -> None:
    issue = _issue(load_issues(), str(payload.get("id", "")))
    reason = " ".join(str(payload.get("reason", "")).split())
    if issue.get("status") == "closed":
        raise BdError(f"{issue['id']} is already closed")
    if not 3 <= len(reason) <= 500:
        raise BdError("give a reason of 3-500 characters")
    # Open children stay open on purpose: closing a theme doesn't mean its
    # leftover tickets are done, and the page says so before it asks.
    bd("close", issue["id"], f"--reason={reason}")


def do_reopen(payload: dict) -> None:
    """The undo for close, offered on the Shipped list."""
    issue = _issue(load_issues(), str(payload.get("id", "")))
    if issue.get("status") != "closed":
        raise BdError(f"{issue['id']} is not closed")
    bd("reopen", issue["id"])


WRITES = {
    "move": do_move,
    "priority": do_priority,
    "create": do_create,
    "link": do_link,
    "edit": do_edit,
    "close": do_close,
    "reopen": do_reopen,
}


# --- server -----------------------------------------------------------------


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "roadmap/1"

    def log_message(self, fmt: str, *args) -> None:  # quieter than the default
        sys.stderr.write("roadmap: " + (fmt % args) + "\n")

    def _same_origin(self) -> bool:
        port = self.server.server_address[1]
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if self.headers.get("Host") not in allowed:
            return False  # DNS rebinding
        origin = self.headers.get("Origin")
        return origin is None or urlparse(origin).netloc in allowed

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, obj: dict) -> None:
        self._send(status, json.dumps(obj).encode(), "application/json")

    def do_GET(self) -> None:
        if not self._same_origin():
            return self._send(403, b"forbidden", "text/plain")
        path = urlparse(self.path).path
        if path in ("/", "/roadmap", "/roadmap/"):
            self.send_response(302)
            self.send_header("Location", "/roadmap/roadmap.html")
            self.end_headers()
            return
        if path == "/roadmap/roadmap.html":
            return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        if path == "/api/board":
            try:
                issues = load_issues()
            except BdError as exc:
                return self._json(502, {"error": str(exc)})
            board = build_board(issues)
            board["unplaced"] = unplaced(issues)
            board["live"] = True
            return self._json(200, board)
        if path in ("/api/issue", "/api/detail"):
            issue_id = (parse_qs(urlparse(self.path).query).get("id") or [""])[0]
            reader = read_issue if path == "/api/issue" else issue_detail
            try:
                return self._json(200, reader(issue_id))
            except (BdError, ValueError, IndexError, KeyError) as exc:
                return self._json(400, {"error": str(exc) or "no such issue"})
        return self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:
        if not self._same_origin() or self.headers.get("Origin") is None:
            return self._send(403, b"forbidden", "text/plain")
        action = urlparse(self.path).path.removeprefix("/api/")
        handler = WRITES.get(action)
        if handler is None:
            return self._send(404, b"not found", "text/plain")
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            return self._json(415, {"error": "send JSON"})
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length <= MAX_BODY:
            return self._json(413, {"error": "bad request size"})
        try:
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError
        except ValueError:
            return self._json(400, {"error": "invalid JSON"})
        try:
            result = handler(payload)
            sync()
        except BdError as exc:
            return self._json(400, {"error": str(exc)})
        return self._json(200, {"ok": True, "id": result} if result else {"ok": True})


def serve(port: int, open_browser: bool) -> None:
    sync()
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}/roadmap/roadmap.html"
    print(f"roadmap: serving {url}  (Ctrl-C to stop)")
    if open_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nroadmap: stopped")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_sync = sub.add_parser("sync", help="write bd's roadmap into roadmap.html")
    p_sync.add_argument(
        "--if-bd", action="store_true", help="exit 0 quietly when bd is not installed"
    )
    p_serve = sub.add_parser("serve", help="serve the board and write edits back to bd")
    p_serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_serve.add_argument(
        "--open", action="store_true", help="open the board in a browser"
    )
    args = parser.parse_args()

    if shutil.which("bd") is None:
        if args.cmd == "sync" and args.if_bd:
            return
        raise SystemExit("error: bd is not on PATH")
    try:
        if args.cmd == "sync":
            sync()
        else:
            serve(args.port, args.open)
    except BdError as exc:
        raise SystemExit(f"error: {exc}") from exc


if __name__ == "__main__":
    main()
