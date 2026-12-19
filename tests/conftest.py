"""Shared test fixtures: throwaway git repos with real diffs.

Every test that touches git gets its own repo under tmp_path, isolated from the
developer's global and system git config, so results don't depend on the machine.
Tests that need a hostile config (e.g. diff.noprefix) set it on the repo explicitly.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "pair-review" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))


class Repo:
    """A temporary git repo. Paths passed to write/remove are relative to its root."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def git(self, *args: str) -> str:
        result = subprocess.run(
            ["git", *args], cwd=self.root, check=True, capture_output=True, text=True
        )
        return result.stdout

    def write(self, rel: str, content: str | bytes) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        return path

    def commit_all(self, message: str = "fixture commit") -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)


@pytest.fixture
def make_repo(tmp_path, monkeypatch):
    """Return a factory: make_repo() -> Repo with no commits yet."""
    empty_config = tmp_path / "empty-gitconfig"
    empty_config.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)

    counter = {"n": 0}

    def factory() -> Repo:
        counter["n"] += 1
        root = tmp_path / f"repo{counter['n']}"
        root.mkdir()
        repo = Repo(root)
        repo.git("init", "-q", "-b", "main")
        repo.git("config", "user.name", "Test")
        repo.git("config", "user.email", "test@example.invalid")
        repo.git("config", "commit.gpgsign", "false")
        return repo

    return factory
