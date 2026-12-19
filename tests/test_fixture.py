"""Smoke tests for the make_repo fixture itself."""


def test_new_repo_has_no_commits_and_sees_untracked_file(make_repo):
    repo = make_repo()
    repo.write("a.py", "x = 1\n")
    assert repo.git("ls-files", "--others", "--exclude-standard").split() == ["a.py"]
    assert repo.git("rev-list", "--all") == ""


def test_commit_then_edit_shows_in_diff_head(make_repo):
    repo = make_repo()
    repo.write("a.py", "x = 1\n")
    repo.commit_all()
    repo.write("a.py", "x = 2\n")
    diff = repo.git("diff", "HEAD", "--no-color")
    assert "-x = 1" in diff
    assert "+x = 2" in diff


def test_global_git_config_is_isolated(make_repo):
    repo = make_repo()
    assert repo.git("config", "--global", "--list") == ""


def test_two_repos_are_independent(make_repo):
    first, second = make_repo(), make_repo()
    first.write("only_here.txt", "1\n")
    assert first.root != second.root
    assert second.git("status", "--porcelain") == ""
