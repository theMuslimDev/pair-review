#!/usr/bin/env python3
"""pair-review: deterministic coverage tracking for an author-led code review.

Run `review.py --help` for the commands. State lives in
$(git rev-parse --git-dir)/pair-review/state.json: inside .git/, never committed,
deleted by `finish` (or `reset`). It holds only what the scripts need: IDs, paths,
counts, hashes, timestamps, statuses and stop titles. Never notes or explanations.

Every command except `info` and `reset` re-reads the live diff first and reconciles
it with the state: a hunk whose content hash changed goes back to unseen.

Exit codes: 0 ok, 1 refused (e.g. unseen hunks), 2 usage error, 3 environment error.
Standard library only; Python 3.9+.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

if sys.version_info < (3, 9):  # noqa: UP036  (the shebang may find an older python3)
    sys.exit("pair-review needs Python 3.9 or later")

import hunks as hk  # noqa: E402  (after the version check, on purpose)

SCHEMA_VERSION = 1
STALE_DAYS = 7
BREAK_MINUTES = 60
FAST_LINES_PER_HOUR = 1500
FAST_MIN_LINES = 30
OK_STREAK_BREAK = 3
DEFAULT_NOTES_PATH = ".review/notes.md"
STOP_STATUSES = ("pending", "ok", "question", "change_request")
STOP_FIELDS = {"stop", "title", "hunks", "diagram_box", "invariants", "predict_first"}
MAX_TITLE = 120
MAX_SCOPE_LINES = 120  # show --function prints the scopes a hunk touches up to this total


class ReviewError(Exception):
    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def minutes(seconds: float) -> str:
    return f"{int(seconds // 60)} min"


# ---- state file ----------------------------------------------------------------------


def state_dir(root: Path) -> Path:
    git_dir = hk.decode(hk.run_git(root, "rev-parse", "--absolute-git-dir")).strip()
    return Path(git_dir) / "pair-review"


def state_file(root: Path) -> Path:
    return state_dir(root) / "state.json"


def load_state(root: Path) -> dict:
    path = state_file(root)
    if not path.exists():
        raise ReviewError("no review in progress here; start one with `review.py init`", 3)
    state = json.loads(path.read_text(encoding="utf-8"))
    if state.get("schema_version") != SCHEMA_VERSION:
        raise ReviewError(
            f"state schema {state.get('schema_version')} is not {SCHEMA_VERSION}; "
            "run `review.py reset` and start again",
            3,
        )
    return state


def save_state(root: Path, state: dict) -> None:
    """Atomic write: never leaves a half-written state file."""
    path = state_file(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def state_notice(root: Path) -> str:
    return (
        f"Review state: {state_file(root)}\n"
        "  It is inside .git/, so it is never committed. `review.py finish` deletes it when\n"
        "  the review is complete; `review.py reset` clears it sooner. It holds no notes or\n"
        "  explanations: only hunk IDs, hashes, statuses, timestamps and stop titles."
    )


def notes_exclude(state: dict) -> list:
    notes = state.get("notes", {})
    return [notes["path"]] if notes.get("where") == "file" else []


def is_branch(state: dict) -> bool:
    return state["mode"] == "branch"


def diff_base(root: Path, state: dict) -> str:
    """What to diff the working tree against: HEAD, or the merge base in a branch review."""
    if is_branch(state):
        return hk.merge_base(root, state["base_ref"])
    return state["base_ref"]


def pin_base(root: Path, base: str) -> str:
    """Keep a branch or tag name; turn anything else (HEAD~3, a short sha) into its commit.

    HEAD~3 would otherwise slide forward with each new commit and drop hunks from the review.
    """
    if base in ("HEAD", "@"):
        return "HEAD"
    commit, _ = hk.resolve_base(root, base)
    name = hk.run_git(root, "rev-parse", "--symbolic-full-name", base, check=False)
    return base if name.strip() else commit


def branch_mismatch(root: Path, state: dict) -> str | None:
    """Why this checkout isn't the branch under review, or None if it is."""
    if not is_branch(state):
        return None
    now = hk.current_branch(root)
    if now == state["branch"]:
        return None
    return (
        f"this review is of {state['branch'] or 'a detached HEAD'}, "
        f"but {now or 'a detached HEAD'} is checked out"
    )


def check_branch(root: Path, state: dict) -> None:
    """Refuse on another branch: its diff would replace the reviewed hunks in the state."""
    mismatch = branch_mismatch(root, state)
    if mismatch:
        raise ReviewError(f"{mismatch}; switch back, or run `review.py reset`")


def active_scope(root: Path) -> tuple:
    """(base, excluded paths) of the review in progress, for refs.py; HEAD if there is none."""
    if not state_file(root).exists():
        return "HEAD", []
    state = load_state(root)
    check_branch(root, state)
    return diff_base(root, state), notes_exclude(state)


def open_session(state: dict):
    sessions = state["sessions"]
    return sessions[-1] if sessions and sessions[-1]["ended"] is None else None


def counts(state: dict) -> dict:
    result = {"seen": 0, "skipped_by_user": 0, "unseen": 0}
    for rec in state["hunks"].values():
        result[rec["status"]] += 1
    return result


def stop_of(state: dict) -> dict:
    return {hid: stop["stop"] for stop in state["tour"] for hid in stop["hunks"]}


# ---- reconcile: live diff -> state ---------------------------------------------------


def reconcile(state: dict, live: list) -> dict:
    """Bring state["hunks"] in line with the live diff. Returns what changed.

    Unchanged hunks (same content hash) keep their ID and status (INV-7). A changed
    hunk takes the ID of an unmatched old hunk in the same file, in position order,
    and is reset to unseen (INV-2). Any other new hunk gets the next free ID.
    A wrong pairing is harmless: the result is always unseen.
    """
    old = state["hunks"]
    by_hash = {rec["content_hash"]: hid for hid, rec in old.items()}
    ids = {}
    unmatched_new = []
    for i, h in enumerate(live):
        hid = by_hash.get(h.content_hash)
        if hid is None:
            unmatched_new.append(i)
        else:
            ids[i] = hid
    matched = set(ids.values())
    unmatched_old = sorted(
        (hid for hid in old if hid not in matched),
        key=lambda hid: (old[hid]["file"], old[hid]["pos"]),
    )
    report = {"reset": [], "new": [], "gone": []}
    for i in unmatched_new:
        same_file = [hid for hid in unmatched_old if old[hid]["file"] == live[i].file]
        if same_file:
            hid = same_file[0]
            unmatched_old.remove(hid)
            report["reset"].append(hid)
        else:
            hid = f"H{state['next_id']}"
            state["next_id"] += 1
            report["new"].append(hid)
        ids[i] = hid
    report["gone"] = unmatched_old

    fresh = {}
    for i, h in enumerate(live):
        hid = ids[i]
        rec = {
            "file": h.file,
            "old_file": h.old_file,
            "kind": h.kind,
            "context": h.context or h.note,
            "added": h.added,
            "removed": h.removed,
            "pos": h.new_start,
            "content_hash": h.content_hash,
            "status": "unseen",
            "shown_at": None,
            "shown_hash": None,
            "shown_lines": 0,
            "seen_at": None,
        }
        prev = old.get(hid)
        if prev is not None and prev["content_hash"] == h.content_hash:
            for key in ("status", "shown_at", "shown_hash", "shown_lines", "seen_at"):
                rec[key] = prev[key]
        fresh[hid] = rec
    state["hunks"] = fresh

    report["reopened"] = []
    for stop in state["tour"]:
        stop["hunks"] = [hid for hid in stop["hunks"] if hid in fresh]
        if stop["status"] != "pending" and any(hid in report["reset"] for hid in stop["hunks"]):
            stop["status"] = "pending"
            stop["marked_at"] = None
            report["reopened"].append(stop["stop"])
    return report


def describe_report(state: dict, report: dict, gone_files: dict) -> str:
    parts = []
    if report["reset"]:
        parts.append("changed, back to unseen: " + label_ids(state, report["reset"]))
    if report["new"]:
        parts.append("new: " + label_ids(state, report["new"]))
    if report["gone"]:
        parts.append(
            "gone from the diff: " + ", ".join(f"{h} ({gone_files[h]})" for h in report["gone"])
        )
    if report["reopened"]:
        parts.append("stops back to pending: " + ", ".join(map(str, report["reopened"])))
    return "; ".join(parts)


def label_ids(state: dict, ids: list) -> str:
    return ", ".join(f"{hid} ({state['hunks'][hid]['file']})" for hid in ids)


def open_review(root: Path, quiet: bool = False):
    """Load state, re-read the live diff, reconcile, and announce any drift.

    Returns (state, {id: Hunk}, report). The caller saves the state.
    """
    state = load_state(root)
    check_branch(root, state)
    live = hk.collect_hunks(root, base=diff_base(root, state), exclude=notes_exclude(state))
    gone_files = {hid: rec["file"] for hid, rec in state["hunks"].items()}
    report = reconcile(state, live)
    by_id = {}
    for hid, h in zip(state["hunks"], live):
        by_id[hid] = h
    text = describe_report(state, report, gone_files)
    if text and not quiet:
        print(f"NOTICE: the diff changed since the last command. {text}")
        print("        Tell the reviewer what changed before continuing.\n")
    state["last_activity"] = iso(utcnow())
    return state, by_id, report


# ---- notes ---------------------------------------------------------------------------


def configure_notes(root: Path, state: dict, args) -> None:
    if args.where == "chat":
        state["notes"] = {"where": "chat", "path": None}
        print("Notes: chat only. Nothing is written to disk.")
        return
    rel = args.path or DEFAULT_NOTES_PATH
    if Path(rel).is_absolute() or ".." in Path(rel).parts:
        raise ReviewError("the notes path must be relative to the repo root, inside it")
    ignored = (
        subprocess.run(
            ["git", "check-ignore", "-q", "--no-index", "--", rel], cwd=str(root)
        ).returncode
        == 0
    )
    if not ignored:
        if args.add_exclude:
            git_path = hk.run_git(root, "rev-parse", "--git-path", "info/exclude")
            exclude = Path(hk.decode(git_path).strip())
            exclude = exclude if exclude.is_absolute() else root / exclude
            exclude.parent.mkdir(parents=True, exist_ok=True)
            with exclude.open("a", encoding="utf-8") as fh:
                fh.write(f"\n# pair-review notes\n/{rel}\n")
            print(f"Added /{rel} to {exclude} (local to this clone, never committed).")
        elif not args.keep_unignored:
            raise ReviewError(
                f"{rel} is not ignored by git. Ask the reviewer, then re-run with "
                "--add-exclude (writes .git/info/exclude, not .gitignore) or --keep-unignored."
            )
    state["notes"] = {"where": "file", "path": rel}
    print(f"Notes: {rel} (left out of the reviewed diff).")


def append_notes(root: Path, state: dict, text: str) -> bool:
    """Append to the notes file if notes mode is file. The only working-tree write."""
    notes = state.get("notes", {})
    if notes.get("where") != "file":
        return False
    path = root / notes["path"]
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with path.open("a", encoding="utf-8") as fh:
        if new:
            fh.write(f"# pair-review notes\n\nBase: {state['base_commit'] or '(no commits)'}\n\n")
        fh.write(text if text.endswith("\n") else text + "\n")
    return True


# ---- commands: lifecycle -------------------------------------------------------------


def cmd_init(root: Path, args) -> int:
    if state_file(root).exists():
        raise ReviewError(
            "a review is already in progress; use `review.py resume`, or `review.py reset`"
        )
    base_ref = pin_base(root, args.base)
    now = iso(utcnow())
    state = {
        "schema_version": SCHEMA_VERSION,
        "mode": "worktree" if base_ref == "HEAD" else "branch",
        "base_ref": base_ref,
        "base_commit": None,
        "branch": hk.current_branch(root),
        "notes": {"where": "chat", "path": None},
        "sessions": [{"started": now, "ended": None}],
        "last_activity": now,
        "next_id": 1,
        "hunks": {},
        "tour": [],
        "current_stop": None,
    }
    base = diff_base(root, state)
    state["base_commit"], _ = hk.resolve_base(root, base)
    args.where, args.path = args.notes, args.notes_path
    configure_notes(root, state, args)
    live = hk.collect_hunks(root, base=base, exclude=notes_exclude(state))
    if not live:
        what = "no changes since the merge base with" if is_branch(state) else "no changes against"
        raise ReviewError(f"nothing to review: {what} {args.base}")
    reconcile(state, live)
    save_state(root, state)
    files = len({h.file for h in live})
    if is_branch(state):
        commits = f"{base}..HEAD"
        n = hk.decode(hk.run_git(root, "rev-list", "--count", commits)).strip()
        print(f"Branch review of {state['branch'] or 'a detached HEAD'} against {args.base}.")
        print(f"Commits: {n} (`git log {commits}`), plus any uncommitted changes.")
        print(f"Merge base: {base}")
    else:
        print(f"Review started against {state['base_commit'] or '(no commits yet: empty tree)'}.")
    print(f"{len(live)} hunks in {files} files.\n")
    print(state_notice(root))
    return 0


def cmd_info(root: Path, args) -> int:
    path = state_file(root)
    if not path.exists():
        print("state: none")
        return 0
    state = load_state(root)
    now_at, _ = hk.resolve_base(root, diff_base(root, state))
    base_name = f"merge base with {state['base_ref']}" if is_branch(state) else state["base_ref"]
    idle = utcnow() - parse_iso(state["last_activity"])
    reasons = []
    mismatch = branch_mismatch(root, state)
    if mismatch:
        reasons.append(mismatch)
    elif now_at != state["base_commit"]:
        reasons.append(f"base {state['base_commit']} no longer matches {base_name} {now_at}")
    if idle.days >= STALE_DAYS:
        reasons.append(f"no activity for {idle.days} days")
    c = counts(state)
    marked = sum(1 for s in state["tour"] if s["status"] != "pending")
    print(f"state: {path}")
    print(f"started: {state['sessions'][0]['started']}")
    if is_branch(state):
        print(f"mode: branch {state['branch'] or '(detached HEAD)'} against {state['base_ref']}")
    else:
        print("mode: uncommitted changes")
    print(f"base_commit: {state['base_commit']}  ({base_name} is now {now_at})")
    print(f"last_activity: {state['last_activity']}  ({idle.days} days ago)")
    print(f"hunks: {c['seen']} seen, {c['skipped_by_user']} skipped, {c['unseen']} unseen")
    print(f"stops: {marked} of {len(state['tour'])} marked")
    print("stale: " + ("yes: " + "; ".join(reasons) if reasons else "no"))
    return 0


def cmd_resume(root: Path, args) -> int:
    prior_activity = load_state(root)["last_activity"]
    state, _, _ = open_review(root)
    now_at, _ = hk.resolve_base(root, diff_base(root, state))
    current = open_session(state)
    if current is not None:  # never paused: the last session ended at its last activity
        current["ended"] = prior_activity
    state["sessions"].append({"started": iso(utcnow()), "ended": None})
    save_state(root, state)
    if now_at != state["base_commit"] and is_branch(state):
        print(
            f"WARNING: the merge base with {state['base_ref']} moved from {state['base_commit']} "
            f"to {now_at} (a merge or rebase). The diff is now against the new one.\n"
        )
    elif now_at != state["base_commit"]:
        print(
            f"WARNING: base {state['base_commit']} no longer matches {state['base_ref']} "
            f"({now_at}). Hunks committed since then have left the diff.\n"
        )
    c = counts(state)
    print(f"Resumed. {c['seen']} seen, {c['skipped_by_user']} skipped, {c['unseen']} unseen.")
    if state["current_stop"] is not None:
        print(f"Current stop: {state['current_stop']}")
    print()
    print(state_notice(root))
    return 0


def cmd_refresh(root: Path, args) -> int:
    state, _, report = open_review(root, quiet=True)
    save_state(root, state)
    gone = report["gone"]
    if not any(report[k] for k in ("reset", "new", "gone", "reopened")):
        print("No changes: the diff matches the review state.")
        return 0
    if report["reset"]:
        print("Changed, back to unseen: " + label_ids(state, report["reset"]))
    if report["new"]:
        print("New (unseen, in no stop yet): " + label_ids(state, report["new"]))
    if gone:
        print("Gone from the diff: " + ", ".join(gone))
    if report["reopened"]:
        print("Stops back to pending: " + ", ".join(map(str, report["reopened"])))
    return 0


def cmd_finish(root: Path, args) -> int:
    state, _, _ = open_review(root)
    unseen = [hid for hid, rec in state["hunks"].items() if rec["status"] == "unseen"]
    if unseen:
        save_state(root, state)
        print("Cannot finish: these hunks are unseen: " + label_ids(state, unseen))
        print("Continue the tour, or skip them with `review.py skip` if the reviewer says so.")
        return 1
    skipped = [hid for hid, rec in state["hunks"].items() if rec["status"] == "skipped_by_user"]
    shutil.rmtree(state_dir(root))
    c = counts(state)
    print(f"Coverage complete: {c['seen']} seen, {c['skipped_by_user']} skipped by the reviewer.")
    if skipped:
        print("Skipped: " + label_ids(state, skipped))
    print(f"Review state deleted ({state_dir(root)}).")
    return 0


def cmd_reset(root: Path, args) -> int:
    directory = state_dir(root)
    if not directory.exists():
        print("No review state to reset.")
        return 0
    if not args.yes:
        if not sys.stdin.isatty():
            raise ReviewError(
                "reset needs confirmation: re-run with --yes once the reviewer agrees"
            )
        answer = input(f"Delete the review state in {directory}? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("Kept.")
            return 1
    shutil.rmtree(directory)
    print(f"Review state deleted ({directory}).")
    return 0


# ---- commands: reading ---------------------------------------------------------------


def cmd_list(root: Path, args) -> int:
    state, _, _ = open_review(root)
    save_state(root, state)
    stops = stop_of(state)
    rows = []
    for hid, rec in sorted(state["hunks"].items(), key=lambda kv: (kv[1]["file"], kv[1]["pos"])):
        rows.append({"id": hid, "stop": stops.get(hid), **rec})
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    for r in rows:
        stop = f"stop {r['stop']}" if r["stop"] is not None else "no stop"
        name = f"{r['old_file']} → {r['file']}" if r["old_file"] else r["file"]
        print(
            f"{r['id']:<5} {r['status']:<15} {stop:<8} +{r['added']:<4} -{r['removed']:<4} "
            f"{name}  [{r['kind']}] {r['context']}"
        )
    return 0


def widened_hunks(root: Path, state: dict, h, n: int) -> list:
    """The same change re-diffed with n lines of context (may merge with neighbours)."""
    _, target = hk.resolve_base(root, diff_base(root, state))
    flags = [f"-U{n}" if flag == "-U3" else flag for flag in hk.DIFF_FLAGS]
    paths = [h.old_file, h.file] if h.old_file else [h.file]
    patch = hk.decode(hk.run_git(root, "diff", target, *flags, "--", *paths))
    end = h.new_start + max(h.new_len, 1)
    out = []
    for body in hk.parse_patch_sections(patch).values():
        for wide in hk.parse_section_hunks(h.file, body):
            if wide.new_start <= end and h.new_start <= wide.new_start + max(wide.new_len, 1):
                out.append("\n".join([wide.header, *wide.lines]))
    return out


def function_view(root: Path, state: dict, h, n: int) -> str:
    """The whole enclosing scope (Python, Rust) or ±n lines, with line numbers.

    A hunk that starts outside any scope (at the imports, say) also gets the scopes its
    changes touch: always named, and printed if they are short enough together.
    """
    if h.kind not in ("text", "untracked"):
        return f"(--function: not applicable to a {h.kind} hunk)"
    if h.status == "D":
        _, target = hk.resolve_base(root, diff_base(root, state))
        source = hk.old_source(root, target, h.old_file or h.file) or ""
        line, where = h.first_changed_old_line(), "base version; file deleted"
    else:
        source = hk.decode((root / h.file).read_bytes())
        line, where = h.first_changed_new_line(), "working tree"
    lines = source.split("\n")
    scopes = hk.source_scopes(h.file, source)
    scope = hk.innermost_scope(scopes, line) if scopes else None

    def numbered(title: str, start: int, end: int) -> list:
        body = [f"{i:>5} | {lines[i - 1]}" for i in range(start, end + 1) if i <= len(lines)]
        return [f"--- {title}", *body]

    if scope:
        start, end, label = scope
        out = numbered(f"{label}, lines {start}-{end} ({where})", start, end)
    else:
        start, end = max(1, line - n), min(len(lines), line + n)
        title = f"lines {start}-{end} (±{n} around line {line}, no enclosing function; {where})"
        out = numbered(title, start, end)
        touched = hk.touched_scopes(scopes, h) if scopes else []
        if touched:
            out.append("--- scopes this hunk changes:")
            out += [f"    {label}, lines {first}-{last}" for first, last, label in touched]
            outer = []
            for s in touched:  # sorted, so a scope comes after the one it is inside
                if not outer or s[0] > outer[-1][1]:
                    outer.append(s)
            total = sum(last - first + 1 for first, last, _ in outer)
            if total <= MAX_SCOPE_LINES:
                for first, last, label in outer:
                    out += numbered(f"{label}, lines {first}-{last} ({where})", first, last)
            else:
                out.append(f"    (not printed: {total} lines, over the limit of {MAX_SCOPE_LINES})")
    return "\n".join(out)


def cmd_show(root: Path, args) -> int:
    state, by_id, _ = open_review(root)
    unknown = [hid for hid in args.ids if hid not in by_id]
    if unknown:
        save_state(root, state)
        raise ReviewError("unknown hunk IDs: " + ", ".join(unknown) + " (see `review.py list`)")
    now = iso(utcnow())
    for hid in args.ids:
        h, rec = by_id[hid], state["hunks"][hid]
        print(
            f"=== {hid} · {h.file} · {rec['context']} · +{h.added} -{h.removed} · "
            f"{rec['status']} ==="
        )
        print(hk.render(h))
        if args.context is not None:
            if h.status == "A":
                print("(--context: not applicable to a new file, which has no other lines)")
            elif h.kind == "text":
                print(f"--- same change with {args.context} lines of context:")
                print("\n".join(widened_hunks(root, state, h, args.context)))
            else:
                print(f"(--context: not applicable to a {h.kind} hunk)")
        if args.function:
            print(function_view(root, state, h, args.context or 20))
        print()
        rec["shown_at"] = now
        rec["shown_hash"] = h.content_hash
        rec["shown_lines"] = max(len(h.lines), 1)
    save_state(root, state)
    return 0


def cmd_coverage(root: Path, args) -> int:
    state, _, _ = open_review(root)
    save_state(root, state)
    c = counts(state)
    total = len(state["hunks"])
    print(
        f"Coverage: {c['seen']} seen, {c['skipped_by_user']} skipped by the reviewer, "
        f"{c['unseen']} unseen (of {total})."
    )
    stops = stop_of(state)
    unseen = [hid for hid, rec in state["hunks"].items() if rec["status"] == "unseen"]
    for hid in unseen:
        rec = state["hunks"][hid]
        where = f"stop {stops[hid]}" if hid in stops else "in no stop"
        print(f"  unseen: {hid} {rec['file']} ({rec['context']}), {where}")
    return 1 if unseen else 0


def cmd_status(root: Path, args) -> int:
    state = load_state(root)
    idle = utcnow() - parse_iso(state["last_activity"])
    state, _, _ = open_review(root)
    save_state(root, state)
    now = utcnow()
    total = sum(
        ((parse_iso(s["ended"]) if s["ended"] else now) - parse_iso(s["started"])).total_seconds()
        for s in state["sessions"]
    )
    current = open_session(state)
    stops = state["tour"]
    by_status = {s: sum(1 for stop in stops if stop["status"] == s) for s in STOP_STATUSES}
    c = counts(state)
    if state["current_stop"] is not None:
        stop = next(s for s in stops if s["stop"] == state["current_stop"])
        print(f"Current stop: {stop['stop']} of {len(stops)}: {stop['title']}")
    else:
        print(f"Current stop: none ({len(stops)} stops planned)")
    print(
        "Stops: "
        + ", ".join(f"{by_status[s]} {s}" for s in STOP_STATUSES)
        + f". Hunks: {c['seen']} seen, {c['skipped_by_user']} skipped, {c['unseen']} unseen."
    )
    if current is None:
        print("Session: paused (run `review.py resume` to start a new session)")
    else:
        elapsed = (now - parse_iso(current["started"])).total_seconds()
        print(f"Session: {minutes(elapsed)} so far")
        if elapsed >= BREAK_MINUTES * 60:
            print(f"BREAK SIGNAL: this session has run {minutes(elapsed)} (over {BREAK_MINUTES}).")
    print(f"Total review time: {minutes(total)} over {len(state['sessions'])} session(s)")
    print(f"Since last activity: {minutes(idle.total_seconds())}")
    marked = sorted((s for s in stops if s.get("marked_at")), key=lambda s: s["marked_at"])
    streak = 0
    for s in reversed(marked):
        if s["status"] != "ok":
            break
        streak += 1
    if streak >= OK_STREAK_BREAK:
        print(f"BREAK SIGNAL: the last {streak} stops were all marked ok.")
    return 0


# ---- commands: tour and marking ------------------------------------------------------


def validate_tour(state: dict, data) -> list:
    stops = data.get("stops") if isinstance(data, dict) else data
    if not isinstance(stops, list) or not stops:
        raise ReviewError('tour must be a non-empty JSON list of stops (or {"stops": [...]})')
    seen_ids = {}
    clean = []
    for n, stop in enumerate(stops, start=1):
        if not isinstance(stop, dict):
            raise ReviewError(f"stop {n} is not an object")
        extra = set(stop) - STOP_FIELDS
        if extra:
            raise ReviewError(
                f"stop {n}: unknown fields {sorted(extra)}; the state holds no explanations "
                f"(allowed: {sorted(STOP_FIELDS)})"
            )
        title = stop.get("title")
        if not isinstance(title, str) or not title.strip() or len(title) > MAX_TITLE:
            raise ReviewError(f"stop {n}: title must be a non-empty string of ≤{MAX_TITLE} chars")
        ids = stop.get("hunks")
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise ReviewError(f"stop {n}: hunks must be a list of hunk IDs")
        unknown = [i for i in ids if i not in state["hunks"]]
        if unknown:
            raise ReviewError(f"stop {n}: unknown hunk IDs {unknown}")
        for i in ids:
            if i in seen_ids:
                raise ReviewError(f"{i} is in both stop {seen_ids[i]} and stop {n}")
            seen_ids[i] = n
        invariants = stop.get("invariants", [])
        if not isinstance(invariants, list) or not all(isinstance(i, str) for i in invariants):
            raise ReviewError(f"stop {n}: invariants must be a list of IDs")
        box = stop.get("diagram_box")
        if box is not None and not isinstance(box, str):
            raise ReviewError(f"stop {n}: diagram_box must be a string or null")
        clean.append(
            {
                "stop": n,
                "title": title.strip(),
                "diagram_box": box,
                "invariants": invariants,
                "hunks": ids,
                "predict_first": bool(stop.get("predict_first", False)),
                "status": "pending",
                "marked_at": None,
            }
        )
    return clean


def print_tour(state: dict) -> None:
    for s in state["tour"]:
        extras = []
        if s["diagram_box"]:
            extras.append(f"box {s['diagram_box']}")
        if s["invariants"]:
            extras.append(", ".join(s["invariants"]))
        if s["predict_first"]:
            extras.append("predict first")
        marker = "→" if s["stop"] == state["current_stop"] else " "
        tail = f"  ({'; '.join(extras)})" if extras else ""
        hunk_list = " ".join(s["hunks"]) or "(no hunks left)"
        print(f"{marker} {s['stop']}. [{s['status']}] {s['title']}  {hunk_list}{tail}")
    unassigned = [hid for hid in state["hunks"] if hid not in stop_of(state)]
    if unassigned:
        print("Hunks in no stop: " + ", ".join(unassigned))


def next_pending(state: dict, after: int = 0):
    pending = [s["stop"] for s in state["tour"] if s["status"] == "pending"]
    later = [n for n in pending if n > after]
    return (later or pending or [None])[0]


def cmd_tour(root: Path, args) -> int:
    state, _, _ = open_review(root)
    if args.tour_cmd == "set":
        raw = sys.stdin.read() if args.source == "-" else Path(args.source).read_text("utf-8")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ReviewError(f"tour is not valid JSON: {exc}") from exc
        new_tour = validate_tour(state, data)
        previous = {(s["title"], tuple(s["hunks"])): s for s in state["tour"]}
        for s in new_tour:
            old = previous.get((s["title"], tuple(s["hunks"])))
            if old is not None:
                s["status"], s["marked_at"] = old["status"], old.get("marked_at")
        state["tour"] = new_tour
        state["current_stop"] = next_pending(state)
        print(f"Tour saved: {len(new_tour)} stops.")
    save_state(root, state)
    print_tour(state)
    return 0


def cmd_mark(root: Path, args) -> int:
    state, by_id, _ = open_review(root)
    stop = next((s for s in state["tour"] if s["stop"] == args.stop), None)
    if stop is None:
        save_state(root, state)
        raise ReviewError(f"no stop {args.stop} in the tour (see `review.py tour show`)")
    to_see = [hid for hid in stop["hunks"] if state["hunks"][hid]["status"] != "skipped_by_user"]
    not_shown = [
        hid
        for hid in to_see
        if state["hunks"][hid]["shown_hash"] != state["hunks"][hid]["content_hash"]
    ]
    if not_shown:
        save_state(root, state)
        raise ReviewError(
            "not shown in their current form, so they can't be marked seen: "
            + ", ".join(not_shown)
            + f". Run `review.py show {' '.join(not_shown)}` first."
        )
    now = utcnow()
    for hid in to_see:
        state["hunks"][hid]["status"] = "seen"
        state["hunks"][hid]["seen_at"] = iso(now)
    stop["status"] = args.outcome
    stop["marked_at"] = iso(now)
    state["current_stop"] = next_pending(state, after=stop["stop"])
    save_state(root, state)

    print(f"Stop {stop['stop']} marked {args.outcome}. Hunks seen: {' '.join(to_see) or 'none'}.")
    shown_times = [parse_iso(state["hunks"][hid]["shown_at"]) for hid in to_see]
    if shown_times:
        lines = sum(state["hunks"][hid]["shown_lines"] for hid in to_see)
        seconds = max((now - min(shown_times)).total_seconds(), 1.0)
        rate = lines / (seconds / 3600)
        print(
            f"Timing: {lines} lines shown, {minutes(seconds)} {int(seconds % 60)} s from first "
            f"show to mark, {rate:.0f} lines/hour (includes explanation and Q&A time)."
        )
        if lines >= FAST_MIN_LINES and rate > FAST_LINES_PER_HOUR:
            print(
                f"BREAK SIGNAL: faster than {FAST_LINES_PER_HOUR} lines/hour for a stop of "
                f"{lines} lines. Suggest slowing down or a break."
            )
    hunk_list = ", ".join(stop["hunks"])
    entry = f"- Stop {stop['stop']}: {stop['title']} [{hunk_list}]: {args.outcome}"
    if args.note:
        entry += f": {args.note}"
    if append_notes(root, state, entry):
        print(f"Written to {state['notes']['path']}.")
    elif args.note:
        print("Notes mode is chat: the note was not written anywhere; it stays in the chat.")
    if state["current_stop"] is not None:
        print(f"Next stop: {state['current_stop']}")
    else:
        print("No pending stops left. Run `review.py coverage`.")
    return 0


def cmd_skip(root: Path, args) -> int:
    state, by_id, _ = open_review(root)
    unknown = [hid for hid in args.ids if hid not in by_id]
    if unknown:
        save_state(root, state)
        raise ReviewError("unknown hunk IDs: " + ", ".join(unknown))
    for hid in args.ids:
        rec = state["hunks"][hid]
        if rec["status"] == "seen":
            print(f"{hid} is already seen; left as seen.")
        else:
            rec["status"] = "skipped_by_user"
            print(f"{hid} ({rec['file']}) skipped by the reviewer. It will be in the final report.")
    save_state(root, state)
    return 0


def cmd_pause(root: Path, args) -> int:
    state, _, _ = open_review(root)
    current = open_session(state)
    if current is None:
        print("Already paused.")
    else:
        current["ended"] = iso(utcnow())
        elapsed = (parse_iso(current["ended"]) - parse_iso(current["started"])).total_seconds()
        print(f"Paused after {minutes(elapsed)}.")
    save_state(root, state)
    c = counts(state)
    done = sum(1 for s in state["tour"] if s["status"] != "pending")
    print(f"Stops marked: {done} of {len(state['tour'])}. Unseen hunks: {c['unseen']}.")
    print("Run `review.py resume` to continue.")
    return 0


def cmd_notes(root: Path, args) -> int:
    state = load_state(root)
    configure_notes(root, state, args)
    save_state(root, state)
    state, _, _ = open_review(root)
    save_state(root, state)
    return 0


def cmd_report(root: Path, args) -> int:
    state, _, _ = open_review(root)
    save_state(root, state)
    text = sys.stdin.read()
    stamp = iso(utcnow())
    if append_notes(root, state, f"\n## Final report ({stamp})\n\n{text.strip()}\n"):
        print(f"Final report appended to {state['notes']['path']}.")
    else:
        print("Notes mode is chat: nothing written. Give the report in the chat.")
    return 0


# ---- CLI -----------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="review.py", description="Coverage tracking for pair-review. No AI, no edits."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="parse the diff, create the state, start a session")
    p.add_argument(
        "--base",
        default="HEAD",
        metavar="REF",
        help="review the checked-out branch since it left REF (default: uncommitted changes only)",
    )
    p.add_argument("--notes", choices=("chat", "file"), default="chat")
    p.add_argument("--notes-path", default=None)
    p.add_argument("--add-exclude", action="store_true")
    p.add_argument("--keep-unignored", action="store_true")

    sub.add_parser("resume", help="start a new session on the existing state")
    sub.add_parser("refresh", help="re-read the diff; changed hunks go back to unseen")
    sub.add_parser("info", help="does state exist, and is it stale?")

    p = sub.add_parser("list", help="list hunks")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("show", help="print hunks verbatim and record them as shown")
    p.add_argument("ids", nargs="+")
    p.add_argument("--context", type=int, default=None)
    p.add_argument("--function", action="store_true")

    p = sub.add_parser("tour", help="save or print the planned stops")
    tour = p.add_subparsers(dest="tour_cmd", required=True)
    t = tour.add_parser("set")
    t.add_argument("source", help="JSON file, or - for stdin")
    tour.add_parser("show")

    p = sub.add_parser("mark", help="record the reviewer's outcome for a stop")
    p.add_argument("stop", type=int)
    p.add_argument("outcome", choices=STOP_STATUSES[1:])
    p.add_argument("--note", default=None, help="goes to the notes file only, never the state")

    p = sub.add_parser("skip", help="mark hunks skipped_by_user (reviewer's explicit choice)")
    p.add_argument("ids", nargs="+")

    sub.add_parser("coverage", help="seen / skipped / unseen; exit 1 if any unseen")
    sub.add_parser("status", help="current stop, elapsed time, break signals")
    sub.add_parser("pause", help="end the current session")
    sub.add_parser("finish", help="delete the state once every hunk is seen or skipped")

    p = sub.add_parser("reset", help="delete the state regardless of coverage")
    p.add_argument("--yes", action="store_true")

    p = sub.add_parser("notes", help="where notes go")
    notes = p.add_subparsers(dest="notes_cmd", required=True)
    n = notes.add_parser("set")
    n.add_argument("where", choices=("chat", "file"))
    n.add_argument("--path", default=None)
    n.add_argument("--add-exclude", action="store_true")
    n.add_argument("--keep-unignored", action="store_true")

    sub.add_parser("report", help="append the final report (stdin) to the notes file")
    return parser


COMMANDS = {
    "init": cmd_init,
    "resume": cmd_resume,
    "refresh": cmd_refresh,
    "info": cmd_info,
    "list": cmd_list,
    "show": cmd_show,
    "tour": cmd_tour,
    "mark": cmd_mark,
    "skip": cmd_skip,
    "coverage": cmd_coverage,
    "status": cmd_status,
    "pause": cmd_pause,
    "finish": cmd_finish,
    "reset": cmd_reset,
    "notes": cmd_notes,
    "report": cmd_report,
}


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        root = hk.repo_root(Path.cwd())
        return COMMANDS[args.cmd](root, args)
    except ReviewError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.code
    except hk.GitError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
