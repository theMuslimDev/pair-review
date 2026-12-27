<p align="center"><img src="docs/design/icon.svg" alt="pair-review icon" width="128"></p>

# pair-review

A Claude Code skill for **author-led code review**. Claude wrote the change, so Claude walks you
through it. You are the reviewer, and the only judge.

It revives the walk-through, as defined in IEEE Std 1028[^ieee1028], and the over-the-shoulder
review, without their old weaknesses:

| Weakness                    | Safeguard                                                                                                                                                            |
| --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The author sets the pace    | You say "go"; the skill suggests breaks based on time, pace and streaks                                                                                              |
| Easy to skip a changed file | A script tracks every hunk; the review can't finish with unseen hunks unless you skip them explicitly                                                                |
| A persuasive author         | Code is shown verbatim before any explanation; you can predict first; every "why" is labelled *stated* (with its source) or *inferred*; Claude never gives a verdict |

The skill is read-only: it never edits, stages or commits. Fixes happen after the review.

See [docs/design/pair-review.md](docs/design/pair-review.md) for the design, the data flow and the
invariants.

> **Status: experimental.** The scripts are covered by their own test suite, but the skill has not
> yet been used for a full real review. Expect rough edges; see [CHANGELOG.md](CHANGELOG.md) and
> the known limits below.

This skill and its scripts were written with Claude (Anthropic's AI model) in Claude Code. The
coverage tracking is plain Python with no model involved, which is why it can hold Claude to
showing every hunk.

## Example

This is real script output for a small repo where the test-data generator was changed to read the
same `SEED` as the training-data generator. Every line of the diff looks fine on its own.

Claude can't mark a stop as seen before it has shown the code:

```text
$ review.py mark 1 ok
error: not shown in their current form, so they can't be marked seen: H1. Run `review.py show H1` first.
```

The hunk, shown verbatim:

```text
$ review.py show H1
=== H1 · data/test_gen.py · <module> · +3 -1 · unseen ===
--- a/data/test_gen.py
+++ b/data/test_gen.py
@@ -1,6 +1,8 @@
 import random

+from config import SEED
+

 def make_test_data(n):
-    rng = random.Random(12345)
+    rng = random.Random(SEED)
     return [rng.random() for _ in range(n)]
```

Who else reads what the diff touched:

```text
$ refs.py --changed
SEED  (constant read in the diff (data/test_gen.py))
    config.py:1  assign  <module>  | SEED = 0
    data/train_gen.py:3  import  <module>  | from config import SEED
    data/train_gen.py:7  read  def make_train_data  | rng = random.Random(SEED)
  SHARED VALUE: SEED is read in 2 places across 2 file(s):
      data/test_gen.py · def make_test_data
      data/train_gen.py · def make_train_data
      Every reader gets the same value. Does any of them need it to differ,
      or to be independent of the others?
```

The script asks the question; it doesn't answer it. Whether sharing the seed is a bug is the
reviewer's call.

## Install

Needs Claude Code, git, and Python 3.9 or later (standard library only). The skill finds an
interpreter itself: the project `.venv`, then `python3`, `python`, `py -3`, then
`uv run --no-project python`.

Clone the repository and link the skill into your Claude Code skills folder:

```bash
git clone https://github.com/theMuslimDev/pair-review.git ~/src/pair-review
ln -s ~/src/pair-review/skills/pair-review ~/.claude/skills/pair-review
```

### As a plugin (experimental)

```bash
claude plugin marketplace add theMuslimDev/pair-review
claude plugin install pair-review@pair-review-marketplace
```

Or in one step, inside a Claude Code session (2.1.275 or later):

```text
/plugin install pair-review --marketplace theMuslimDev/pair-review
```

The skill lives in `skills/pair-review/`, so a plugin install and a manual clone give the same skill.
As a plugin it runs as `/pair-review:pair-review`.

### Versions

Installs from the plugin marketplace follow the pinned release (the `ref` in
`.claude-plugin/marketplace.json`) and stay on it until the next release ships. Cloning the
repository follows `main`, which moves ahead of the last release. Releases are listed in
[CHANGELOG.md](CHANGELOG.md).

### Fewer permission prompts (optional)

The skill's `allowed-tools` pre-approves its scripts only for the turn that starts the skill. A
review lasts many turns, so you'll be asked to approve script calls after that. To allow them for
good, add rules like these to `~/.claude/settings.json` under `permissions.allow`, with the path you
installed to and the interpreter the skill reports:

```json
"Bash(python3 /Users/you/.claude/skills/pair-review/scripts/review.py *)",
"Bash(python3 /Users/you/.claude/skills/pair-review/scripts/refs.py *)"
```

## Quick start

With uncommitted changes in a git repo, run:

```text
/pair-review
```

(`/pair-review:pair-review` as a plugin), or just ask: "walk me through these changes".

To review the branch you have checked out, for example before opening a pull request, name its base:

```text
/pair-review branch main
```

That covers every commit since the branch left `main`, plus anything uncommitted. Newer commits on
`main` stay out of the diff.

1. **Start.** Claude checks for an earlier review, tells you where the state lives, and asks whether
   notes go in the chat or in a file (`.review/notes.md`, ignored through `.git/info/exclude`).
2. **Tour.** Claude proposes ordered stops (signatures → tests → implementation → call sites). You
   can reorder, merge or veto them.
3. **Each stop.** The hunks are pasted into the chat verbatim. You either predict what the code
   does or say "go". Claude explains, lists any mismatches with your prediction, and answers
   questions with line citations. You mark the stop **ok**, **question** or **change request**.
4. **Wrap-up.** Coverage must be complete. You get a final report with change requests, open
   questions and skipped hunks. The state is then deleted.

You can stop at any time. Say "pause", and resume in a later session with `/pair-review resume`.

## How it works

1. **Parse** the diff against `HEAD` (or, for a branch, the commit where it left its base), plus
   untracked files, into hunks with a content hash.
   Renames, mode changes, binary files, submodules and empty files become hunks too, so nothing is
   dropped.
2. **Reconcile** on every command: the diff is re-read, and a hunk whose content changed goes back
   to unseen, even if it was already marked.
3. **Show before seen:** `review.py mark` refuses any hunk that `review.py show` hasn't printed in
   its current form.
4. **Track time:** `mark` and `status` report pace and session length, so Claude (which has no
   clock) can suggest breaks.
5. **Finish** only when every hunk is seen or skipped by you; then the state is deleted.

The state lives in `$(git rev-parse --git-dir)/pair-review/state.json`. Because it is inside
`.git/`, it is never committed. It holds hunk IDs, content hashes, statuses, timestamps and stop
titles, and never notes, predictions or explanations. To clear it sooner:

```bash
python3 ~/.claude/skills/pair-review/scripts/review.py reset --yes
```

You can also run the scripts by hand from inside a repo:

- `scripts/review.py`: `init`, `info`, `resume`, `refresh`, `list`, `show`, `tour set|show`, `mark`,
  `skip`, `coverage`, `status`, `pause`, `notes set`, `report`, `finish`, `reset`. Run
  `review.py --help` for details.
- `scripts/refs.py NAME [--outside-diff]` finds where a name is used. `refs.py --changed` lists
  every name the diff defines or touches, with its references outside the diff, and flags
  **shared values**: a constant or config key read by two or more functions or modules. A name with
  more than five plain-text matches gets a count instead of a list, and constants the repo doesn't
  define are only named.

Hard rules: Claude never edits, stages or commits during a review; code comes before explanation;
every answer cites a hunk or file line; every reason is labelled stated or inferred; Claude never
says code is correct and never recommends approving.

## Known limits

- Read-only is a rule in the skill's instructions, not something Claude Code enforces: the
  scripts write only to `.git/` and the notes file, but nothing stops Claude editing files if it
  ignores its instructions.
- Reviews work in any language. `--function`, hunk labels and `refs.py` also need to know where a
  function ends and what is a definition or a read: Python uses `ast`, Rust a small scanner, and
  other languages fall back to a line window and a word-boundary grep.
- `refs.py` matches names, not types, so a common method name such as `new` lists every `new`. Rust
  macros are not expanded.
- A hunk's "context" is the scope of its first changed line, so a hunk that starts with an import
  is labelled `<module>` even if it also changes a function. For such a hunk, `--function` lists
  every function and class the hunk changes, and prints them if they total 120 lines or fewer.
- Only new files are split into chunks. A long rewrite of an existing file can be a single hunk, with
  one label and one mark for all of it.
- When a hunk changes mid-review, the script pairs it with an old hunk in the same file by order.
  A wrong pairing is harmless (the hunk is unseen either way), but its ID may move.
- The pace figure runs from `show` to `mark`, so it includes Claude's explanation and your
  questions. It can flag a stop as too fast, never prove one was read carefully.
- "Shown" means the script printed the hunk, not that you saw it. Claude is told to paste each hunk
  into its message, because some apps hide or shorten tool output, but the script can't check that.
  If you're asked to mark code you haven't seen, ask for it.
- Untested on Windows. Merge conflicts are refused: resolve them before reviewing.
- A branch review covers the branch you have checked out. It can't review a range between two other
  commits, or fetch a pull request: check the branch out first.
- A branch review shows the combined diff, not one commit at a time.
- Claude may not have written an older branch in the current session, so more reasons will be
  labelled *inferred*.

## Tests

```bash
uv sync --python 3.9
uv run pytest
```

76 tests, none needing a model. They build temporary git repos with real diffs: modified files,
renames, deletions, binary files, mode changes, submodules, untracked files, mid-review edits, and
branches that have diverged from their base.
Lint with `uv run ruff format . && uv run ruff check .`, and check the plugin with
`claude plugin validate . --strict`.

## Uninstall

```bash
rm ~/.claude/skills/pair-review
```

As a plugin: `claude plugin uninstall pair-review@pair-review-marketplace`. Any in-progress review
state is in that repo's `.git/pair-review/`; delete it with `review.py reset --yes`, or remove the
folder.

## Licence

See [LICENSE](LICENSE).

[^ieee1028]: IEEE Std 1028-2008, *IEEE Standard for Software Reviews and Audits*, IEEE, 2008,
    clause 7 "Walk-throughs", pp. 25–30. <https://ieeexplore.ieee.org/document/4601584>.
    Paywalled: read it on IEEE Xplore through an institutional (e.g. university) subscription.
    IEEE lists this edition as inactive-reserved.
