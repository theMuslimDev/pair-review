"""Tests for refs.py (step 5): references, changed names, and shared-value flags."""

import pytest
import refs

CONFIG = "SEED = 0\nN_SAMPLES = 100\n"

TRAIN_GEN = """\
import random

from config import SEED


def make_train_data(n):
    rng = random.Random(SEED)
    return [rng.random() for _ in range(n)]
"""

TEST_GEN_BEFORE = """\
import random


def make_test_data(n):
    rng = random.Random(12345)
    return [rng.random() for _ in range(n)]
"""

TEST_GEN_AFTER = """\
import random

from config import SEED


def make_test_data(n):
    rng = random.Random(SEED)
    return [rng.random() for _ in range(n)]
"""


@pytest.fixture
def cli(capsys):
    def run(*argv):
        code = refs.main(list(argv))
        return code, capsys.readouterr().out

    return run


@pytest.fixture
def seed_repo(make_repo, monkeypatch):
    """A value that becomes shared through the diff: two modules now read the same SEED."""
    r = make_repo()
    r.write("config.py", CONFIG)
    r.write("data/train_gen.py", TRAIN_GEN)
    r.write("data/test_gen.py", TEST_GEN_BEFORE)
    r.write("README.md", "Set SEED in config.py.\n")
    r.commit_all()
    r.write("data/test_gen.py", TEST_GEN_AFTER)
    monkeypatch.chdir(r.root)
    return r


def test_changed_flags_a_constant_now_read_by_two_modules(seed_repo, cli):
    code, out = cli("--changed")
    assert code == 0
    section = out.split("SEED  (")[1].split("\n\n")[0]
    assert "constant read in the diff (data/test_gen.py)" in section
    assert "data/train_gen.py:7  read  def make_train_data" in section
    assert "config.py:1  assign  <module>" in section
    assert "SHARED VALUE: SEED is read in 2 places across 2 file(s)" in section
    assert "    data/test_gen.py · def make_test_data\n" in section
    assert "    data/train_gen.py · def make_train_data\n" in section
    assert "Does any of them need it to differ" in section


def test_changed_lists_function_whose_body_changed_and_its_callers(make_repo, monkeypatch, cli):
    r = make_repo()
    r.write("lib.py", "def area(w, h):\n    return w * h\n")
    r.write("app.py", "from lib import area\n\nprint(area(2, 3))\n")
    r.commit_all()
    r.write("lib.py", "def area(w, h):\n    return w * h * 1.0\n")
    monkeypatch.chdir(r.root)
    _, out = cli("--changed")
    assert "area  (body changed in the diff (lib.py))" in out
    assert "app.py:1  import" in out
    assert "app.py:3  read  <module>  | print(area(2, 3))" in out


def test_changed_reports_removed_definitions(make_repo, monkeypatch, cli):
    r = make_repo()
    r.write("lib.py", "def old_api():\n    return 1\n\n\ndef keep():\n    return 2\n")
    r.write("app.py", "from lib import old_api\n")
    r.commit_all()
    r.write("lib.py", "def keep():\n    return 2\n")
    monkeypatch.chdir(r.root)
    _, out = cli("--changed")
    assert "old_api  (removed in the diff (lib.py))" in out
    assert "app.py:1  import" in out


def test_name_lookup_uses_ast_for_python_and_grep_elsewhere(seed_repo, cli):
    _, out = cli("SEED")
    assert "References to SEED: " in out
    assert "README.md:1  text  | Set SEED in config.py." in out
    assert "data/train_gen.py:3  import" in out
    assert "SHARED VALUE" in out


def test_outside_diff_drops_references_inside_hunks(seed_repo, cli):
    _, out = cli("SEED", "--outside-diff")
    listing = out.split("SHARED VALUE")[0]
    assert "data/test_gen.py" not in listing
    assert "data/train_gen.py:7" in listing
    assert "data/test_gen.py · def make_test_data" in out  # the flag counts every reader


def test_config_keys_are_found_and_shared_flagged(make_repo, monkeypatch, cli):
    r = make_repo()
    r.write("cfg.yaml", "seed: 3\n")
    r.write("train.py", 'def fit(cfg):\n    return cfg["seed"]\n')
    r.write("evaluate.py", 'def score(cfg):\n    return cfg.get("seed")\n')
    r.commit_all()
    r.write("evaluate.py", 'def score(cfg):\n    return cfg.get("seed") + 0\n')
    monkeypatch.chdir(r.root)
    _, out = cli("--changed")
    section = out.split("seed  (")[1].split("\n\n")[0]
    assert "config key used in the diff (evaluate.py)" in section
    assert "train.py:2  key  def fit" in section
    assert "cfg.yaml:1  text" in section
    assert "evaluate.py · def score" in section and "train.py · def fit" in section


def test_single_reader_is_not_flagged(make_repo, monkeypatch, cli):
    r = make_repo()
    r.write("a.py", "LIMIT = 3\n\n\ndef f():\n    return LIMIT\n")
    r.commit_all()
    r.write("a.py", "LIMIT = 4\n\n\ndef f():\n    return LIMIT\n")
    monkeypatch.chdir(r.root)
    _, out = cli("--changed")
    assert "LIMIT  (assigned in the diff (a.py))" in out
    assert "SHARED VALUE" not in out


def test_needs_name_or_changed(seed_repo, cli):
    with pytest.raises(SystemExit):
        cli()
