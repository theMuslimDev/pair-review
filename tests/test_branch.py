"""Tests for branch reviews: `review.py init --base REF` on the checked-out branch."""

from __future__ import annotations

import json

import hunks
import pytest
import refs
import review

APP = "LIMIT = 10\n\n\ndef load(n):\n    return n\n\n\ndef save(n):\n    return n\n"


@pytest.fixture
def cli(capsys):
    def run(*argv, main=review.main):
        code = main(list(argv))
        captured = capsys.readouterr()
        return code, captured.out + captured.err

    return run


@pytest.fixture
def repo(make_repo, monkeypatch):
    """`feature` has two commits; `main` has moved on by one since they split."""
    r = make_repo()
    r.write("app.py", APP)
    r.write("other.py", "x = 1\n")
    r.commit_all("start")
    r.git("checkout", "-q", "-b", "feature")
    r.write("app.py", APP.replace("def load(n):\n    return n", "def load(n):\n    return LIMIT"))
    r.commit_all("limit load")
    r.write("new.py", "def added():\n    return 1\n")
    r.commit_all("add new.py")
    r.git("checkout", "-q", "main")
    r.write("other.py", "x = 2\n")
    r.commit_all("main moves on")
    r.git("checkout", "-q", "feature")
    monkeypatch.chdir(r.root)
    return r


def state_of(r) -> dict:
    return json.loads((r.root / ".git" / "pair-review" / "state.json").read_text())


def files_of(r) -> set:
    return {rec["file"] for rec in state_of(r)["hunks"].values()}


def see_everything(cli, r) -> None:
    ids = list(state_of(r)["hunks"])
    (r.root / ".git" / "tour.json").write_text(json.dumps([{"title": "all", "hunks": ids}]))
    assert cli("tour", "set", ".git/tour.json")[0] == 0
    assert cli("show", *ids)[0] == 0
    assert cli("mark", "1", "ok")[0] == 0


def test_branch_review_diffs_from_the_merge_base(repo, cli):
    code, out = cli("init", "--base", "main")
    assert code == 0
    fork = repo.git("merge-base", "main", "feature").strip()
    assert "Branch review of feature against main." in out
    assert f"Commits: 2 (`git log {fork}..HEAD`)" in out
    state = state_of(repo)
    assert (state["mode"], state["branch"], state["base_commit"]) == ("branch", "feature", fork)
    assert files_of(repo) == {"app.py", "new.py"}  # not other.py, which only main changed


def test_default_review_still_ignores_commits(repo, cli):
    code, out = cli("init")
    assert code == 1 and "nothing to review: no changes against HEAD" in out
    repo.write("other.py", "x = 3\n")
    assert cli("init")[0] == 0
    assert state_of(repo)["mode"] == "worktree"
    assert files_of(repo) == {"other.py"}


def test_branch_review_includes_uncommitted_and_untracked_changes(repo, cli):
    repo.write("other.py", "x = 3\n")
    repo.write("scratch.py", "y = 1\n")
    cli("init", "--base", "main")
    assert files_of(repo) == {"app.py", "new.py", "other.py", "scratch.py"}


def test_committing_mid_review_keeps_marks(repo, cli):
    """Also for a long new file, which is chunked the same way before and after the commit."""
    body = "".join(f"def f{i}():\n    a = {i}\n    b = a\n    return b\n\n\n" for i in range(50))
    repo.write("long.py", body)
    cli("init", "--base", "main")
    assert sum(rec["file"] == "long.py" for rec in state_of(repo)["hunks"].values()) > 1
    see_everything(cli, repo)
    repo.commit_all("add long.py")
    code, out = cli("coverage")
    assert code == 0 and "NOTICE" not in out
    assert "stale: no" in cli("info")[1]
    assert cli("finish")[0] == 0


def test_new_commit_that_changes_a_seen_hunk_resets_it(repo, cli):
    """INV-2 and INV-6 hold for committed changes too."""
    cli("init", "--base", "main")
    see_everything(cli, repo)
    repo.write("new.py", "def added():\n    return 2\n")
    repo.commit_all("change new.py")
    code, out = cli("finish")
    assert code == 1 and "back to unseen" in out and "new.py" in out


def test_base_moving_does_not_disturb_the_review(repo, cli):
    cli("init", "--base", "main")
    see_everything(cli, repo)
    repo.git("checkout", "-q", "main")
    repo.write("other.py", "x = 9\n")
    repo.commit_all("main moves again")
    repo.git("checkout", "-q", "feature")
    assert "stale: no" in cli("info")[1]
    code, out = cli("coverage")
    assert code == 0 and "NOTICE" not in out


def test_merging_the_base_moves_the_merge_base(repo, cli):
    cli("init", "--base", "main")
    see_everything(cli, repo)
    repo.git("merge", "-q", "-m", "merge main", "main")
    assert "no longer matches merge base with main" in cli("info")[1]
    code, out = cli("resume")
    assert code == 0 and "the merge base with main moved" in out
    assert files_of(repo) == {"app.py", "new.py"}  # main's own change stays out
    assert cli("coverage")[0] == 0


def test_another_branch_is_refused_and_the_state_is_kept(repo, cli):
    cli("init", "--base", "main")
    see_everything(cli, repo)
    before = state_of(repo)
    repo.git("checkout", "-q", "main")
    for command in ("coverage", "finish", "resume", "list"):
        code, out = cli(command)
        assert code == 1 and "this review is of feature, but main is checked out" in out
    code, out = cli("--changed", main=refs.main)
    assert code == 1 and "main is checked out" in out
    assert "stale: yes: this review is of feature" in cli("info")[1]
    assert state_of(repo) == before
    repo.git("checkout", "-q", "feature")
    assert cli("coverage")[0] == 0


def test_bad_bases_are_environment_errors_and_leave_no_state(repo, cli):
    code, out = cli("init", "--base", "nope")
    assert code == 3 and "'nope' is not a commit" in out
    repo.git("checkout", "-q", "--orphan", "island")
    repo.commit_all("unrelated")
    code, out = cli("init", "--base", "main")
    assert code == 3 and "share no commit" in out
    assert cli("info")[1].strip() == "state: none"


def test_show_uses_the_merge_base_for_context_and_deleted_files(repo, cli):
    repo.git("rm", "-q", "other.py")
    repo.commit_all("drop other.py")
    cli("init", "--base", "main")
    by_file = {rec["file"]: hid for hid, rec in state_of(repo)["hunks"].items()}
    _, out = cli("show", by_file["other.py"], "--function")
    assert "base version; file deleted" in out
    assert "    1 | x = 1" in out  # main's tip says x = 2
    _, out = cli("show", by_file["app.py"], "--context", "50")
    assert "+    return LIMIT" in out and " def save(n):" in out
    _, out = cli("show", by_file["new.py"], "--context", "5")
    assert "not applicable to a new file" in out


def test_refs_follow_the_review_in_progress(repo, cli):
    assert "No Python or Rust names" in cli("--changed", main=refs.main)[1]
    cli("init", "--base", "main")
    _, out = cli("--changed", main=refs.main)
    assert "load  (body changed in the diff (app.py))" in out
    assert "added  (defined in the diff (new.py))" in out
    _, out = cli("added", "--outside-diff", main=refs.main)
    assert "References to added outside the diff: 0" in out


def test_refs_report_names_removed_by_a_commit(repo, cli):
    repo.write("app.py", APP.replace("def save(n):\n    return n\n", ""))
    repo.commit_all("drop save")
    cli("init", "--base", "main")
    assert "save  (removed in the diff (app.py))" in cli("--changed", main=refs.main)[1]


def test_long_committed_file_is_split_like_an_untracked_one(repo):
    text = "".join(f"line {i}\n" + ("\n" if i % 9 == 0 else "") for i in range(300)) + "end"
    repo.write("doc.md", text)
    untracked = hunks.collect_hunks(repo.root)
    repo.commit_all("add doc")
    committed = hunks.collect_hunks(repo.root, "HEAD~1")
    assert len(committed) > 1
    assert {h.kind for h in committed} == {"text"}
    assert [h.content_hash for h in committed] == [h.content_hash for h in untracked]
    assert [h.header for h in committed] == [h.header for h in untracked]
    assert committed[-1].lines[-1] == "\\ No newline at end of file"


def test_relative_base_is_pinned_at_init(repo, cli):
    start = repo.git("rev-parse", "HEAD~2").strip()
    cli("init", "--base", "HEAD~2")
    assert state_of(repo)["base_ref"] == start
    see_everything(cli, repo)
    repo.write("later.py", "z = 1\n")
    repo.commit_all("add later.py")
    cli("refresh")
    assert files_of(repo) == {"app.py", "new.py", "later.py"}
    assert "stale: no" in cli("info")[1]
