"""Tests for hunks.py: diff parsing, pseudo-hunks, chunking, hashes (steps 1a and 1b)."""

import subprocess

import hunks
from hunks import collect_hunks, render

PY_BEFORE = """\
import random


def make_train_data(n):
    rng = random.Random(0)
    return [rng.random() for _ in range(n)]


def make_test_data(n):
    rng = random.Random(1)
    return [rng.random() for _ in range(n)]
"""


def kinds(hs):
    return [(h.file, h.kind) for h in hs]


# ---- 1a: modified, deleted, renamed --------------------------------------------------


def test_modified_python_file_gets_ast_context_and_counts(make_repo):
    repo = make_repo()
    repo.write("gen.py", PY_BEFORE)
    repo.commit_all()
    repo.write("gen.py", PY_BEFORE.replace("random.Random(1)", "random.Random(0)"))

    [h] = collect_hunks(repo.root)
    assert (h.file, h.kind, h.status) == ("gen.py", "text", "M")
    assert h.context == "def make_test_data"
    assert (h.added, h.removed) == (1, 1)
    assert "-    rng = random.Random(1)" in h.lines
    assert "+    rng = random.Random(0)" in h.lines


def test_render_is_verbatim_git_hunk(make_repo):
    repo = make_repo()
    repo.write("gen.py", PY_BEFORE)
    repo.commit_all()
    repo.write("gen.py", PY_BEFORE.replace("random.Random(1)", "random.Random(0)"))

    [h] = collect_hunks(repo.root)
    git_hunk = repo.git("diff", "HEAD", "--no-color").split("\n@@", 1)[1]
    assert render(h).endswith(("@@" + git_hunk).rstrip("\n"))
    assert render(h).startswith("--- a/gen.py\n+++ b/gen.py\n")


def test_deleted_file_hunk_uses_old_source_for_context(make_repo):
    repo = make_repo()
    repo.write("gen.py", PY_BEFORE)
    repo.commit_all()
    (repo.root / "gen.py").unlink()

    [h] = collect_hunks(repo.root)
    assert (h.kind, h.status, h.added) == ("text", "D", 0)
    assert h.removed == PY_BEFORE.count("\n")
    assert h.context == "<module>"  # first removed line is `import random`
    assert "+++ /dev/null" in render(h)


def test_staged_rename_with_edit_keeps_old_path(make_repo):
    repo = make_repo()
    repo.write("old.py", PY_BEFORE)
    repo.commit_all()
    repo.git("mv", "old.py", "new.py")
    repo.write("new.py", PY_BEFORE.replace("Random(1)", "Random(2)"))

    hs = collect_hunks(repo.root)
    assert {h.file for h in hs} == {"new.py"}
    assert all(h.old_file == "old.py" and h.kind == "text" for h in hs)


def test_pure_rename_is_a_pseudo_hunk(make_repo):
    repo = make_repo()
    repo.write("old.py", PY_BEFORE)
    repo.commit_all()
    repo.git("mv", "old.py", "new.py")

    [h] = collect_hunks(repo.root)
    assert (h.file, h.kind, h.old_file) == ("new.py", "rename", "old.py")
    assert "renamed old.py → new.py" in h.note
    assert render(h).startswith("(rename)")


def test_identical_hunks_in_one_file_get_distinct_hashes(make_repo):
    repo = make_repo()
    block = "a = 1\n" + "".join(f"pad{i} = {i}\n" for i in range(10))
    repo.write("dup.py", block * 2)
    repo.commit_all()
    repo.write("dup.py", (block * 2).replace("a = 1\n", "a = 2\n"))

    hs = collect_hunks(repo.root)
    assert len(hs) == 2
    changes = [[line for line in h.lines if line[0] in "+-"] for h in hs]
    assert changes[0] == changes[1]
    assert hs[0].content_hash != hs[1].content_hash


def test_hash_ignores_line_shift_but_not_content(make_repo):
    repo = make_repo()
    body = "".join(f"line{i} = {i}\n" for i in range(40))
    repo.write("m.py", body)
    repo.commit_all()
    repo.write("m.py", body.replace("line30 = 30", "line30 = 300"))
    [before] = collect_hunks(repo.root)

    repo.write("m.py", "x = 0\n" + body.replace("line30 = 30", "line30 = 300"))
    shifted = [h for h in collect_hunks(repo.root) if "line30" in "".join(h.lines)]
    assert shifted[0].content_hash == before.content_hash
    assert shifted[0].new_start == before.new_start + 1

    repo.write("m.py", body.replace("line30 = 30", "line30 = 301"))
    [edited] = collect_hunks(repo.root)
    assert edited.content_hash != before.content_hash


def test_repo_with_no_commits_diffs_against_empty_tree(make_repo):
    repo = make_repo()
    repo.write("a.py", "x = 1\n")
    repo.git("add", "a.py")  # staged but never committed
    repo.write("b.txt", "hello\n")  # untracked

    assert hunks.resolve_base(repo.root) == (None, hunks.EMPTY_TREE)
    hs = collect_hunks(repo.root)
    assert kinds(hs) == [("a.py", "text"), ("b.txt", "untracked")]


def test_paths_with_spaces_and_quotes(make_repo):
    repo = make_repo()
    name = 'dir with space/we"ird.py'
    repo.write(name, "x = 1\n")
    repo.commit_all()
    repo.write(name, "x = 2\n")

    [h] = collect_hunks(repo.root)
    assert h.file == name
    assert h.added == 1


def test_hostile_git_config_does_not_change_parsing(make_repo):
    repo = make_repo()
    repo.write("a.py", "x = 1\n")
    repo.commit_all()
    repo.write("a.py", "x = 2\n")
    expected = collect_hunks(repo.root)
    for key, value in [
        ("diff.noprefix", "true"),
        ("diff.mnemonicPrefix", "true"),
        ("color.ui", "always"),
        ("diff.context", "10"),
        ("diff.relative", "true"),
    ]:
        repo.git("config", key, value)
    got = collect_hunks(repo.root)
    assert [h.content_hash for h in got] == [h.content_hash for h in expected]
    assert render(got[0]) == render(expected[0])


def test_output_is_deterministic_and_sorted(make_repo):
    repo = make_repo()
    for name in ("b.py", "a.py", "c/z.py"):
        repo.write(name, "x = 1\n")
    repo.commit_all()
    for name in ("b.py", "a.py", "c/z.py"):
        repo.write(name, "x = 2\n")
    repo.write("a_new.py", "y = 1\n")

    first = collect_hunks(repo.root)
    second = collect_hunks(repo.root)
    assert [h.file for h in first] == ["a.py", "a_new.py", "b.py", "c/z.py"]
    assert [h.content_hash for h in first] == [h.content_hash for h in second]


def test_excluded_path_is_left_out(make_repo):
    repo = make_repo()
    repo.write(".review/notes.md", "# notes\n")
    repo.write("a.py", "x = 1\n")
    assert kinds(collect_hunks(repo.root, exclude=[".review/notes.md"])) == [("a.py", "untracked")]


# ---- 1b: untracked, binary, mode, submodule, empty ------------------------------------


def long_module(n_funcs):
    return "".join(
        f"def f{i}(x):\n" + "".join(f"    x += {j}\n" for j in range(10)) + "    return x\n\n\n"
        for i in range(n_funcs)
    )


def test_long_untracked_python_file_splits_at_def_boundaries(make_repo):
    repo = make_repo()
    text = long_module(20)  # 14 lines per function, 280 lines
    repo.write("big.py", text)

    hs = collect_hunks(repo.root)
    assert len(hs) >= 3
    assert all(h.kind == "untracked" for h in hs)
    assert all(h.lines[0].startswith("+def ") for h in hs)
    assert all(hunks.CHUNK_MIN <= h.new_len <= hunks.CHUNK_MAX for h in hs[:-1])
    rebuilt = "".join(line[1:] + "\n" for h in hs for line in h.lines)
    assert rebuilt == text
    assert hs[1].context.startswith("def f")


def test_short_untracked_file_is_one_hunk_and_tracks_missing_newline(make_repo):
    repo = make_repo()
    repo.write("note.txt", "one\ntwo")

    [h] = collect_hunks(repo.root)
    assert h.lines == ["+one", "+two", "\\ No newline at end of file"]
    assert render(h).startswith("--- /dev/null\n+++ b/note.txt\n@@ -0,0 +1,2 @@")


def test_untracked_non_python_splits_at_blank_lines(make_repo):
    repo = make_repo()
    paragraphs = ["\n".join(f"p{i} l{j}" for j in range(9)) for i in range(30)]
    repo.write("doc.md", "\n\n".join(paragraphs) + "\n")

    hs = collect_hunks(repo.root)
    assert len(hs) > 1
    assert all(h.lines[0].startswith("+p") for h in hs)


def test_binary_files_tracked_and_untracked(make_repo):
    repo = make_repo()
    repo.write("img.bin", b"\x00\x01\x02")
    repo.commit_all()
    repo.write("img.bin", b"\x00\x01\x03")
    repo.write("new.bin", b"\x00\xff")

    hs = collect_hunks(repo.root)
    assert kinds(hs) == [("img.bin", "binary"), ("new.bin", "binary")]
    assert render(hs[0]).startswith("(binary)")
    old_hash = hs[0].content_hash
    repo.write("img.bin", b"\x00\x01\x04")
    assert collect_hunks(repo.root)[0].content_hash != old_hash


def test_mode_change_only(make_repo):
    repo = make_repo()
    repo.write("run.sh", "echo hi\n")
    repo.commit_all()
    (repo.root / "run.sh").chmod(0o755)

    [h] = collect_hunks(repo.root)
    assert h.kind == "mode"
    assert h.note == "mode 100644 → 100755"


def test_mode_change_with_edit_gives_both(make_repo):
    repo = make_repo()
    repo.write("run.sh", "echo hi\n")
    repo.commit_all()
    repo.write("run.sh", "echo bye\n")
    (repo.root / "run.sh").chmod(0o755)

    assert kinds(collect_hunks(repo.root)) == [("run.sh", "mode"), ("run.sh", "text")]


def test_empty_files_added(make_repo):
    repo = make_repo()
    repo.write("staged_empty.txt", "")
    repo.git("add", "staged_empty.txt")
    repo.write("untracked_empty.txt", "")

    hs = collect_hunks(repo.root)
    assert kinds(hs) == [("staged_empty.txt", "empty"), ("untracked_empty.txt", "empty")]
    assert hs[0].content_hash != hs[1].content_hash


def test_empty_file_deleted(make_repo):
    repo = make_repo()
    repo.write("gone.txt", "")
    repo.commit_all()
    (repo.root / "gone.txt").unlink()

    [h] = collect_hunks(repo.root)
    assert (h.kind, h.note) == ("empty", "empty file deleted")


def test_empty_file_moved_is_reported_as_rename(make_repo):
    """git pairs a deleted and an added empty file as a rename; that is still a hunk."""
    repo = make_repo()
    repo.write("gone.txt", "")
    repo.commit_all()
    repo.git("mv", "gone.txt", "here.txt")

    [h] = collect_hunks(repo.root)
    assert (h.file, h.kind, h.old_file) == ("here.txt", "rename", "gone.txt")


def test_submodule_bump(make_repo):
    sub = make_repo()
    sub.write("s.txt", "1\n")
    sub.commit_all()
    repo = make_repo()
    subprocess.run(
        ["git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub.root), "sub"],
        cwd=repo.root,
        check=True,
        capture_output=True,
    )
    repo.commit_all()
    sub_checkout = repo.root / "sub"
    (sub_checkout / "s.txt").write_text("2\n")
    subprocess.run(["git", "commit", "-qam", "bump"], cwd=sub_checkout, check=True)

    [h] = collect_hunks(repo.root)
    assert (h.file, h.kind) == ("sub", "submodule")
    assert any(line.startswith("+Subproject commit") for line in h.lines)


def test_every_changed_path_appears_in_a_hunk_inv1(make_repo):
    """INV-1: everything `git status` reports is covered, except the notes file."""
    repo = make_repo()
    repo.write("mod.py", "x = 1\n")
    repo.write("del.py", "y = 1\n")
    repo.write("mv_src.py", PY_BEFORE)
    repo.write("mode.sh", "echo\n")
    repo.write("bin.dat", b"\x00a")
    repo.commit_all()
    repo.write("mod.py", "x = 2\n")
    (repo.root / "del.py").unlink()
    repo.git("mv", "mv_src.py", "mv_dst.py")
    (repo.root / "mode.sh").chmod(0o755)
    repo.write("bin.dat", b"\x00b")
    repo.write("new.py", long_module(12))
    repo.write("empty.txt", "")
    repo.write(".review/notes.md", "notes\n")

    fields = repo.git("status", "--porcelain", "-uall", "-z").split("\0")
    changed = set()
    while fields and fields[0]:
        entry = fields.pop(0)
        changed.add(entry[3:])
        if entry[0] in "RC":
            fields.pop(0)  # the rename source; carried as old_file on the hunk
    changed.discard(".review/notes.md")

    hs = collect_hunks(repo.root, exclude=[".review/notes.md"])
    covered = {h.file for h in hs}
    assert changed <= covered, changed - covered
    assert ".review/notes.md" not in covered
    assert len({h.content_hash for h in hs}) == len(hs)


def test_touched_scopes_ignores_a_scope_that_starts_after_the_removed_line():
    scopes = [(3, 6, "def f"), (8, 9, "def g")]
    before_f = hunks.Hunk(
        "a.py", "text", lines=["-import x", " ", " def f():", "     a", "-    b", "     c"]
    )
    before_f.new_start = 2
    assert hunks.touched_scopes(scopes, before_f) == [(3, 6, "def f")]
    only_import = hunks.Hunk("a.py", "text", lines=["-import x", " def f():"], new_start=3)
    assert hunks.touched_scopes(scopes, only_import) == []


def test_touched_scopes_of_a_deleted_file_use_base_lines():
    h = hunks.Hunk("a.py", "text", status="D", lines=["-x"] * 5, old_start=1, old_len=5)
    assert hunks.touched_scopes([(1, 2, "def f"), (4, 5, "def g")], h) == [
        (1, 2, "def f"),
        (4, 5, "def g"),
    ]
