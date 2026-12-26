# pair-review: project instructions

A Claude Code skill and plugin for author-led code review: Claude, as the author, walks the reviewer
through uncommitted changes or a branch; the reviewer is the only judge. Public repo (MIT):
github.com/theMuslimDev/pair-review. Read README.md, `skills/pair-review/SKILL.md` and
`docs/design/pair-review.md` (data flow and invariants INV-1 to INV-8) first.

## Layout

- `skills/pair-review/SKILL.md`: the skill instructions (hard rules first; keep it about 2k tokens
  so it all survives compaction).
- `skills/pair-review/scripts/`: `hunks.py` (diff parsing, no state), `review.py` (state and CLI),
  `refs.py` (references and shared-value flags; gets the review's base from `review.py`),
  `rust.py` (Rust scanner: items, scopes, names). Python 3.9+, standard library only.
- `tests/`: pytest; each test builds a temporary git repo through the `make_repo` fixture.
- `.claude-plugin/`: plugin and marketplace manifests and the icon (the repo root is the plugin).
  `.claude/skills/pair-review` links to `skills/pair-review` for dogfooding here.

## Before every commit

```bash
uv run pytest
uv run ruff format . && uv run ruff check .
claude plugin validate . --strict
```

Markdown: markdownlint with `.markdownlint.jsonc` (100-character lines, aligned tables).

## Rules

- Never stage or commit; the maintainer reviews and commits. Commit messages are one lowercase
  subject line with a prefix (`add:`, `update:`, `chore:`), such as `add: log event reader`, with no
  trailers and no AI attribution.
- The skill's hard rules stay: read-only, code before explanation, no verdicts, every answer cites
  evidence, every reason labelled stated or inferred, coverage tracked by scripts only.
- `state.json` never holds notes, predictions or explanation text (INV-3).
- Dev dependencies resolve only from packages at least 30 days old (`exclude-newer = "30 days"` in
  `pyproject.toml`). Keep it; don't pin around it.
- Test plugin installs only in a throwaway config: `CLAUDE_CONFIG_DIR=$(mktemp -d) claude plugin
  ...`.

## Versioning

The marketplace entry in `.claude-plugin/marketplace.json` is pinned to the release tag
(`source.ref`, `v<version>`), and `plugin.json` and `pyproject.toml` hold the same version. To
release, move `## Unreleased` in CHANGELOG.md to `## vX.Y.Z (date)`, bump all three, and tag. Tag
and push only when asked.

## Open work

1. Reviewing any range `A..B`: branch reviews need the branch checked out, because the scripts read
   the new side from the working tree.
2. Languages other than Python and Rust for `--function` and `refs.py`: today they fall back to a
   line window and a word-boundary grep.
3. Windows: untested.
4. A first full real review with the skill, then fix what it shows.
