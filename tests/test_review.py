"""Tests for review.py: state lifecycle, reading commands, tour and marking (steps 2-4)."""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import review

T0 = datetime(2026, 12, 15, 14, 0, 0, tzinfo=timezone.utc)

GEN = """\
import random

SEED = 0


def make_train_data(n):
    rng = random.Random(SEED)
    return [rng.random() for _ in range(n)]


def unrelated_one():
    return 1


def unrelated_two():
    return 2


def make_test_data(n):
    rng = random.Random(SEED + 1)
    return [rng.random() for _ in range(n)]
"""


class Clock:
    def __init__(self, monkeypatch):
        self.now = T0
        monkeypatch.setattr(review, "utcnow", lambda: self.now)

    def advance(self, **kwargs):
        self.now += timedelta(**kwargs)


@pytest.fixture
def clock(monkeypatch):
    return Clock(monkeypatch)


@pytest.fixture
def cli(capsys, monkeypatch):
    def run(*argv, stdin=None):
        if stdin is not None:
            monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        code = review.main(list(argv))
        captured = capsys.readouterr()
        return code, captured.out + captured.err

    return run


@pytest.fixture
def repo(make_repo, monkeypatch, clock):
    """A repo with one commit, a modified gen.py (two hunks) and a new untracked file."""
    r = make_repo()
    r.write("gen.py", GEN)
    r.commit_all()
    changed = GEN.replace("Random(SEED)", "Random(SEED + 7)").replace(
        "Random(SEED + 1)", "Random(SEED)"
    )
    r.write("gen.py", changed)
    r.write("util.py", "def helper():\n    return 1\n")
    monkeypatch.chdir(r.root)
    return r


def state_of(r) -> dict:
    return json.loads((r.root / ".git" / "pair-review" / "state.json").read_text())


def set_tour(cli, stops):
    return cli("tour", "set", "-", stdin=json.dumps(stops))


def worktree_snapshot(root: Path) -> dict:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file() and ".git" not in p.relative_to(root).parts
    }


# ---- step 2: lifecycle -------------------------------------------------------------


def test_init_creates_state_inside_git_dir_and_explains_it(repo, cli):
    code, out = cli("init")
    assert code == 0
    assert "3 hunks in 2 files" in out
    assert str(repo.root / ".git" / "pair-review" / "state.json") in out
    assert "never committed" in out and "review.py reset" in out
    state = state_of(repo)
    assert list(state["hunks"]) == ["H1", "H2", "H3"]
    assert state["base_commit"] == repo.git("rev-parse", "HEAD").strip()
    assert state["sessions"] == [{"started": "2026-12-15T14:00:00Z", "ended": None}]


def test_init_twice_refuses_and_nothing_to_review_refuses(repo, cli, make_repo, monkeypatch):
    cli("init")
    assert cli("init")[0] == 1
    clean = make_repo()
    clean.write("a.py", "x = 1\n")
    clean.commit_all()
    monkeypatch.chdir(clean.root)
    code, out = cli("init")
    assert code == 1 and "nothing to review" in out


def test_not_a_git_repo_is_an_environment_error(tmp_path, monkeypatch, cli):
    monkeypatch.chdir(tmp_path)
    code, out = cli("info")
    assert code == 3 and "not inside a git repository" in out


def test_info_reports_none_fresh_and_stale(repo, cli, clock):
    assert cli("info")[1].strip() == "state: none"
    cli("init")
    assert "stale: no" in cli("info")[1]
    clock.advance(days=7)
    assert "stale: yes: no activity for 7 days" in cli("info")[1]


def test_info_flags_moved_base_as_stale(repo, cli):
    cli("init")
    repo.commit_all("reviewer committed")
    _, out = cli("info")
    assert "stale: yes: base" in out and "no longer matches" in out


def test_refresh_resets_changed_hunk_keeps_others_and_adds_new(repo, cli):
    """INV-2 and INV-7."""
    cli("init")
    set_tour(cli, [{"title": "generators", "hunks": ["H1", "H2"]}, {"title": "u", "hunks": ["H3"]}])
    cli("show", "H1", "H2")
    cli("mark", "1", "ok")
    before = state_of(repo)["hunks"]

    text = (repo.root / "gen.py").read_text().replace("Random(SEED)", "Random(SEED + 2)")
    repo.write("gen.py", text)  # edits the H2 hunk only
    repo.write("extra.py", "z = 3\n")
    code, out = cli("refresh")
    assert code == 0
    assert "Changed, back to unseen: H2 (gen.py)" in out
    assert "New (unseen, in no stop yet): H4 (extra.py)" in out
    assert "Stops back to pending: 1" in out

    after = state_of(repo)
    assert after["hunks"]["H1"]["status"] == "seen"
    assert after["hunks"]["H1"]["content_hash"] == before["H1"]["content_hash"]
    assert after["hunks"]["H2"]["status"] == "unseen"
    assert after["hunks"]["H2"]["shown_hash"] is None
    assert after["tour"][0]["status"] == "pending"


def test_every_command_reconciles_and_announces_drift(repo, cli):
    """INV-6: coverage sees an edit made after marking, without an explicit refresh."""
    cli("init")
    set_tour(cli, [{"title": "all", "hunks": ["H1", "H2", "H3"]}])
    cli("show", "H1", "H2", "H3")
    cli("mark", "1", "ok")
    assert cli("coverage")[0] == 0
    repo.write("util.py", "def helper():\n    return 2\n")
    code, out = cli("coverage")
    assert code == 1
    assert "NOTICE: the diff changed" in out
    assert "unseen: H3 util.py" in out


def test_finish_refuses_with_unseen_then_deletes_state(repo, cli):
    cli("init")
    code, out = cli("finish")
    assert code == 1 and "H1" in out
    assert (repo.root / ".git" / "pair-review" / "state.json").exists()

    set_tour(cli, [{"title": "gen", "hunks": ["H1", "H2"]}])
    cli("show", "H1", "H2")
    cli("mark", "1", "ok")
    cli("skip", "H3")
    code, out = cli("finish")
    assert code == 0
    assert "Skipped: H3 (util.py)" in out
    assert not (repo.root / ".git" / "pair-review").exists()


def test_reset_needs_yes_when_not_interactive(repo, cli, monkeypatch):
    cli("init")
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    code, out = cli("reset")
    assert code == 1 and "--yes" in out
    assert cli("reset", "--yes")[0] == 0
    assert not (repo.root / ".git" / "pair-review").exists()
    assert "No review state" in cli("reset", "--yes")[1]


def test_schema_mismatch_is_refused(repo, cli):
    cli("init")
    path = repo.root / ".git" / "pair-review" / "state.json"
    state = json.loads(path.read_text())
    state["schema_version"] = 99
    path.write_text(json.dumps(state))
    code, out = cli("list")
    assert code == 3 and "schema 99" in out


# ---- step 3: list, show, coverage, status -------------------------------------------


def test_list_json_and_text(repo, cli):
    cli("init")
    _, out = cli("list", "--json")
    rows = json.loads(out)
    assert [(r["id"], r["file"], r["context"]) for r in rows] == [
        ("H1", "gen.py", "def make_train_data"),
        ("H2", "gen.py", "def make_test_data"),
        ("H3", "util.py", "def helper"),
    ]
    _, out = cli("list")
    assert out.splitlines()[0].startswith("H1    unseen          no stop  +1    -1")


def test_show_prints_verbatim_and_records_shown(repo, cli, clock):
    cli("init")
    _, out = cli("show", "H2")
    assert "=== H2 · gen.py · def make_test_data · +1 -1 · unseen ===" in out
    assert "-    rng = random.Random(SEED + 1)\n+    rng = random.Random(SEED)" in out
    rec = state_of(repo)["hunks"]["H2"]
    assert rec["shown_at"] == "2026-12-15T14:00:00Z"
    assert rec["shown_hash"] == rec["content_hash"]
    assert rec["status"] == "unseen"  # shown is not seen


def test_show_unknown_id(repo, cli):
    cli("init")
    code, out = cli("show", "H99")
    assert code == 1 and "unknown hunk IDs: H99" in out


def test_show_function_uses_ast_and_context_widens(repo, cli):
    cli("init")
    _, out = cli("show", "H2", "--function")
    assert "--- def make_test_data, lines 19-21 (working tree)" in out
    assert "   21 |     return [rng.random() for _ in range(n)]" in out
    _, out = cli("show", "H2", "--context", "6")
    assert "--- same change with 6 lines of context:" in out
    assert " def unrelated_two():" in out.split("same change")[1]


def test_show_function_falls_back_to_line_window_for_non_python(repo, cli):
    repo.write("notes.txt", "".join(f"line {i}\n" for i in range(1, 51)))
    cli("init")
    hid = next(r["id"] for r in json.loads(cli("list", "--json")[1]) if r["file"] == "notes.txt")
    _, out = cli("show", hid, "--function", "--context", "2")
    assert "no enclosing function" in out


def test_coverage_exit_codes(repo, cli):
    cli("init")
    code, out = cli("coverage")
    assert code == 1
    assert "0 seen, 0 skipped by the reviewer, 3 unseen (of 3)" in out
    assert "unseen: H1 gen.py (def make_train_data), in no stop" in out
    cli("skip", "H1", "H2", "H3")
    assert cli("coverage")[0] == 0


def test_status_reports_time_and_break_signals(repo, cli, clock):
    cli("init")
    set_tour(
        cli,
        [{"title": t, "hunks": [h]} for t, h in (("a", "H1"), ("b", "H2"), ("c", "H3"))],
    )
    for n, hid in enumerate(("H1", "H2", "H3"), start=1):
        cli("show", hid)
        clock.advance(minutes=21)
        cli("mark", str(n), "ok")
    _, out = cli("status")
    assert "Session: 63 min so far" in out
    assert "BREAK SIGNAL: this session has run 63 min" in out
    assert "BREAK SIGNAL: the last 3 stops were all marked ok." in out


def test_pause_and_resume_track_sessions(repo, cli, clock):
    cli("init")
    clock.advance(minutes=30)
    cli("pause")
    clock.advance(hours=2)
    _, out = cli("resume")
    assert "Resumed." in out and "never committed" in out
    clock.advance(minutes=10)
    _, out = cli("status")
    assert "Total review time: 40 min over 2 session(s)" in out
    sessions = state_of(repo)["sessions"]
    assert sessions[0]["ended"] == "2026-12-15T14:30:00Z"


def test_resume_without_pause_closes_session_at_last_activity(repo, cli, clock):
    cli("init")
    clock.advance(minutes=5)
    cli("list")
    clock.advance(days=1)
    cli("resume")
    sessions = state_of(repo)["sessions"]
    assert sessions[0]["ended"] == "2026-12-15T14:05:00Z"
    assert sessions[1]["ended"] is None


# ---- step 4: tour, mark, skip, notes -------------------------------------------------


def test_tour_rejects_unknown_fields_duplicates_and_unknown_ids(repo, cli):
    """INV-3: no explanation text can be smuggled into the state through the tour."""
    cli("init")
    code, out = set_tour(cli, [{"title": "x", "hunks": ["H1"], "why": "because it's right"}])
    assert code == 1 and "unknown fields ['why']" in out
    code, out = set_tour(cli, [{"title": "a", "hunks": ["H1"]}, {"title": "b", "hunks": ["H1"]}])
    assert code == 1 and "H1 is in both stop 1 and stop 2" in out
    code, out = set_tour(cli, [{"title": "a", "hunks": ["H7"]}])
    assert code == 1 and "unknown hunk IDs ['H7']" in out
    assert state_of(repo)["tour"] == []


def test_tour_set_shows_unassigned_and_keeps_marked_status(repo, cli):
    cli("init")
    stops = [
        {"title": "train gen", "hunks": ["H1"], "diagram_box": "eg", "invariants": ["INV-1"]},
        {"title": "test gen", "hunks": ["H2"], "predict_first": True},
    ]
    code, out = set_tour(cli, stops)
    assert code == 0
    assert "→ 1. [pending] train gen  H1  (box eg; INV-1)" in out
    assert "2. [pending] test gen  H2  (predict first)" in out
    assert "Hunks in no stop: H3" in out
    cli("show", "H1")
    cli("mark", "1", "question")
    _, out = set_tour(cli, stops + [{"title": "util", "hunks": ["H3"]}])
    assert "1. [question] train gen" in out
    assert "→ 2. [pending] test gen" in out


def test_mark_requires_hunks_shown_in_current_form(repo, cli):
    """INV-5: shown before seen."""
    cli("init")
    set_tour(cli, [{"title": "gen", "hunks": ["H1", "H2"]}])
    cli("show", "H1")
    code, out = cli("mark", "1", "ok")
    assert code == 1 and "not shown in their current form" in out and "H2" in out
    assert state_of(repo)["hunks"]["H1"]["status"] == "unseen"

    cli("show", "H2")
    repo.write("gen.py", (repo.root / "gen.py").read_text().replace("SEED + 7", "SEED + 8"))
    code, out = cli("mark", "1", "ok")
    assert code == 1 and "H1" in out  # H1 changed after it was shown

    cli("show", "H1")
    assert cli("mark", "1", "ok")[0] == 0
    assert state_of(repo)["hunks"]["H1"]["status"] == "seen"


def test_mark_reports_timing_and_flags_fast_large_stops(repo, cli, clock):
    repo.write("big.py", "".join(f"v{i} = {i}\n" for i in range(40)))
    cli("init")
    hid = next(r["id"] for r in json.loads(cli("list", "--json")[1]) if r["file"] == "big.py")
    small = next(r["id"] for r in json.loads(cli("list", "--json")[1]) if r["file"] == "gen.py")
    set_tour(cli, [{"title": "big", "hunks": [hid]}, {"title": "small", "hunks": [small]}])
    cli("show", hid)
    clock.advance(seconds=60)
    _, out = cli("mark", "1", "ok")
    assert "40 lines shown, 1 min 0 s" in out and "2400 lines/hour" in out
    assert "includes explanation and Q&A time" in out
    assert "BREAK SIGNAL: faster than 1500 lines/hour" in out

    cli("show", small)
    clock.advance(seconds=5)
    _, out = cli("mark", "2", "ok")
    assert "BREAK SIGNAL" not in out  # under 30 lines: no flag


def test_notes_file_mode_requires_ignore_and_keeps_text_out_of_state(repo, cli):
    """INV-3 and the .git/info/exclude decision."""
    cli("init")
    code, out = cli("notes", "set", "file")
    assert code == 1 and "not ignored by git" in out and "--add-exclude" in out

    assert cli("notes", "set", "file", "--add-exclude")[0] == 0
    exclude = (repo.root / ".git" / "info" / "exclude").read_text()
    assert "/.review/notes.md" in exclude
    assert not (repo.root / ".gitignore").exists()

    set_tour(cli, [{"title": "gen", "hunks": ["H1", "H2"]}])
    cli("show", "H1", "H2")
    secret = "seed reused between train and test; split them"
    cli("mark", "1", "change_request", "--note", secret)
    cli("report", stdin="Stop 1: change request.\n")

    notes = (repo.root / ".review" / "notes.md").read_text()
    assert f"- Stop 1: gen [H1, H2]: change_request: {secret}" in notes
    assert "## Final report (2026-12-15T14:00:00Z)" in notes
    raw_state = (repo.root / ".git" / "pair-review" / "state.json").read_text()
    assert "seed reused" not in raw_state
    assert "Final report" not in raw_state
    _, out = cli("list")
    assert "notes.md" not in out  # the notes file is never part of the reviewed diff


def test_chat_mode_note_is_not_written(repo, cli):
    cli("init")
    set_tour(cli, [{"title": "gen", "hunks": ["H1"]}])
    cli("show", "H1")
    _, out = cli("mark", "1", "question", "--note", "why +7?")
    assert "not written anywhere" in out
    assert "why +7?" not in json.dumps(state_of(repo))
    assert not (repo.root / ".review").exists()


def test_skip_leaves_seen_hunks_alone(repo, cli):
    cli("init")
    set_tour(cli, [{"title": "gen", "hunks": ["H1"]}])
    cli("show", "H1")
    cli("mark", "1", "ok")
    _, out = cli("skip", "H1", "H2")
    assert "H1 is already seen" in out
    hunks = state_of(repo)["hunks"]
    assert (hunks["H1"]["status"], hunks["H2"]["status"]) == ("seen", "skipped_by_user")


def test_scripts_never_write_to_the_work_tree_except_notes(repo, cli):
    """INV-4: a full review touches nothing in the work tree but the notes file."""
    before = worktree_snapshot(repo.root)
    index_before = (repo.root / ".git" / "index").read_bytes()
    cli("init", "--notes", "file", "--add-exclude")
    cli("info")
    cli("list")
    set_tour(cli, [{"title": "all", "hunks": ["H1", "H2", "H3"]}])
    cli("tour", "show")
    cli("show", "H1", "H2", "H3", "--function", "--context", "5")
    cli("status")
    cli("mark", "1", "ok", "--note", "fine by me")
    cli("refresh")
    cli("coverage")
    cli("pause")
    cli("resume")
    cli("report", stdin="done")
    cli("finish")
    after = worktree_snapshot(repo.root)
    assert set(after) - set(before) == {".review/notes.md"}
    assert {k: v for k, v in after.items() if k != ".review/notes.md"} == before
    assert (repo.root / ".git" / "index").read_bytes() == index_before


def scope_repo(make_repo, monkeypatch, body_lines):
    """lib.py with two functions and a class; the diff changes the imports, one and C.m."""
    body = "    x = 0\n" * body_lines
    before = f"import os\n\n\ndef one():\n{body}\n\ndef two():\n    pass\n\n\n"
    before += "class C:\n    def m(self):\n        return 1\n"
    r = make_repo()
    r.write("lib.py", before)
    r.commit_all()
    after = before.replace("import os", "import sys").replace("x = 0", "x = 1")
    r.write("lib.py", after.replace("return 1", "return 2").replace("pass", "return"))
    monkeypatch.chdir(r.root)
    return r


def test_show_function_prints_touched_scopes_when_hunk_starts_at_imports(
    make_repo, monkeypatch, cli
):
    scope_repo(make_repo, monkeypatch, 3)
    cli("init")
    _, out = cli("show", "H1", "--function", "--context", "1")
    assert "--- lines 1-2 (±1 around line 1, no enclosing function; working tree)" in out
    listed = "    def one, lines 4-7\n    def two, lines 10-11\n    def C.m, lines 15-16\n"
    assert "--- scopes this hunk changes:\n" + listed in out
    assert "--- def one, lines 4-7 (working tree)\n    4 | def one():" in out
    assert "--- def C.m, lines 15-16 (working tree)" in out


def test_show_function_only_names_touched_scopes_over_the_limit(make_repo, monkeypatch, cli):
    scope_repo(make_repo, monkeypatch, 120)
    cli("init")
    _, out = cli("show", "H1", "--function", "--context", "1")
    assert "    def one, lines 4-124\n" in out
    assert "(not printed: 125 lines, over the limit of 120)" in out
    assert "--- def one" not in out
