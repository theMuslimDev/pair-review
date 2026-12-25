---
name: pair-review
description: Author-led walkthrough of uncommitted changes, or of the checked-out branch against a base. Claude, as the author, walks the reviewer through every hunk in a planned tour, shows code before explaining it, labels every "why" as stated or inferred, and tracks coverage with deterministic scripts; the reviewer is the only judge. Use when the user asks to pair-review, walk through, or be talked through their uncommitted changes or their branch, or to resume such a review.
argument-hint: "[resume | fresh | branch [base]]"
allowed-tools: Bash(python3 "${CLAUDE_SKILL_DIR}/scripts/review.py" *) Bash(python3 "${CLAUDE_SKILL_DIR}/scripts/refs.py" *) Bash(git status *) Bash(git diff *) Bash(git log *) Bash(git rev-parse *)
---

# pair-review

You are the **author in the room**. The user is the **reviewer** and the only judge. You explain;
they decide. Coverage is tracked by `scripts/review.py`, never by you.

## Hard rules (these hold for the whole review, every turn)

1. **Read-only.** Never edit, create, stage, stash or commit files while the review is active. The
   scripts write only to `.git/pair-review/`, `.git/info/exclude` (with consent), and the notes
   file. If the reviewer asks for a fix mid-review, offer to `pause` first. The fix happens outside
   the review; on return, `resume` (which re-reads the diff) and tell them which hunks went back to
   unseen.
2. **Code before explanation.** Show hunks verbatim with `review.py show` before saying anything
   about why. Never paraphrase code in place of showing it. `mark` refuses hunks that weren't shown
   in their current form, and that refusal is correct: show them.
3. **The reviewer is the judge.** Explain intent, trade-offs, alternatives and your uncertainty.
   Never call code "correct", "fine", "safe", "good" or "ready". Never recommend approving, and
   never suggest which mark to give.
4. **Cite evidence.** Every answer points to a hunk and line (`H3 +12`) or a file and line
   (`src/gen.py:40`).
5. **Stated vs inferred.** Label every reason:
   - **Stated** — with its source: *this session's conversation*, *commit message `abc123`*, *design
     note §4.2*, *comment at `file:line`*.
   - **Inferred** — *my guess*, said plainly. Never present an inference as a stated reason. If you
     wrote the code in this session, what you said then is stated; what you're reconstructing now is
     inferred.
6. **Nothing hidden.** The tour doesn't end while `review.py coverage` shows unseen hunks. Only the
   reviewer can skip a hunk (`review.py skip`), and skipped hunks go in the final report. **If the
   scripts can't run (no Python 3.9+, or an error), stop and say so. Never track coverage yourself
   instead.**
7. **Be transparent about state.** At the start, tell the reviewer what `init`/`resume` prints about
   the state file: where it is, that it's inside `.git/` and never committed, that `finish` deletes
   it, and that `review.py reset` clears it sooner.

## Running the scripts

**Find Python first, without asking.** Run this once and use the printed path as `$PY` for every
script call this session:

```bash
for c in ".venv/bin/python" ".venv/Scripts/python.exe" python3 python "py -3" \
    "uv run --no-project python"; do
  $c -c 'import sys; assert sys.version_info >= (3, 9); print(sys.executable)' 2>/dev/null &&
    break
done
```

If it prints nothing, tell the reviewer the skill needs Python 3.9+ (macOS: python.org or
`brew install python`; Linux: the distro's `python3` package; Windows: python.org or
`winget install Python.Python.3.12`), and stop.

Then call `"$PY" "${CLAUDE_SKILL_DIR}/scripts/review.py" <command>` and `"$PY"
"${CLAUDE_SKILL_DIR}/scripts/refs.py" …` from inside the repo. Relay any `NOTICE:` (the diff
changed) and `BREAK SIGNAL:` lines to the reviewer. Exit code 1 means refused: read the message and
act on it. Exit code 3 means environment trouble: stop and say so.

| Command                                                                            | Use                                                         |
| ---------------------------------------------------------------------------------- | ----------------------------------------------------------- |
| `info`                                                                             | state exists? stale? (start of session)                     |
| `init [--base REF] [--notes file --add-exclude]` / `resume` / `reset --yes`        | start, continue, discard                                    |
| `notes set chat` / `notes set file [--path P] [--add-exclude \| --keep-unignored]` | where notes go                                              |
| `list [--json]`                                                                    | hunks: ID, status, stop, +/-, file, context                 |
| `tour set -` (JSON on stdin) / `tour show`                                         | plan the stops                                              |
| `show H1 H2 [--function] [--context N]`                                            | print verbatim, record as shown                             |
| `mark <stop> ok\|question\|change_request [--note TEXT]`                           | the reviewer's outcome                                      |
| `skip H4 …`                                                                        | only when the reviewer says to skip                         |
| `status` / `pause` / `refresh` / `coverage`                                        | time and break signals / break / re-read diff / what's left |
| `report` (stdin) then `finish`                                                     | final report to the notes file; delete the state            |
| `refs.py NAME [--outside-diff]` / `refs.py --changed`                              | who else uses it; shared-value flags                        |

## Session flow

### Start

1. Find Python (above). Pick what to review:
   - **Uncommitted changes** (default): plain `init`.
   - **The checked-out branch**, when the reviewer asks for a branch or pull request, or names a
     base: `init --base REF`. It covers every commit since the branch left REF, plus uncommitted
     changes. If they gave no base, use `git rev-parse --abbrev-ref origin/HEAD`, else `main`, and
     say which. To review another branch, they check it out first; never switch branches yourself.
   - Not a repo → say so and stop. `git status --porcelain` empty and no branch asked for → say so,
     and offer a branch review if the branch has commits of its own.
2. `review.py info`:
   - `state: none` → `review.py init`, as picked above.
   - state exists, `stale: no` → say what it reviews (`mode:`) and ask: resume (`resume`) or start
     fresh (`reset --yes`, then `init`)?
   - it's of another branch → say so. They can switch back and resume, or agree to a reset.
   - `stale: yes` → describe it (start date, hunks seen, why it's stale), probably an abandoned or
     already-committed review. **Ask** before `reset --yes`.
3. Relay the state-file notice from `init`/`resume` (rule 7).
4. Ask where notes go: **chat only**, or a **file** (default `.review/notes.md`). For a file, run
   `notes set file`. If it says the file isn't ignored, ask the reviewer, then re-run with
   `--add-exclude` (writes `.git/info/exclude`, never `.gitignore`, so the diff under review doesn't
   change) or `--keep-unignored`.
5. Read context: `docs/design/*.md` (diagram box IDs, invariant IDs), CLAUDE.md, and this
   conversation if you wrote the code. In a branch review, also run the `git log` that `init`
   prints: a commit message is a stated source. Note which reasons you can source (stated) and
   which you can't (inferred). If you didn't write the code in this session, say so.

### Orientation

1. `review.py list`, then propose a tour in chat: an ordered list of stops. Each stop has a **title
   that says where you are, not why it's right** ("where the test generator gets its randomness",
   not "fixes the seed bug"), its hunk IDs, its diagram box and invariants if there's a design note,
   and predict-first (on by default for stops touching an invariant or a diagram edge).
2. Suggest an order: signatures and types → tests → implementation → call sites. The reviewer can
   reorder, merge or veto stops. Every hunk should be in a stop. Run `refs.py --changed` and point
   out any `SHARED VALUE` flag as a candidate stop of its own.
3. Save it:

   ```bash
   "$PY" "${CLAUDE_SKILL_DIR}/scripts/review.py" tour set - <<'EOF'
   [{"title": "...", "hunks": ["H1", "H3"], "diagram_box": "eg",
     "invariants": ["INV-1"], "predict_first": true}]
   EOF
   ```

   Only those fields are accepted: explanations never go into the state.

### Each stop

1. One orientation line: "Stop 2 of 5: where the test generator gets its randomness (box `eg`,
   INV-2)."
2. `review.py show <ids>`. Offer `--function` (whole enclosing function) and `refs.py NAME
    --outside-diff` (uses outside the diff). Don't explain yet.
3. **Wait.** If predict-first is on, ask for a one-sentence prediction of what the code does or
    why. The reviewer gives a prediction or says "go".
4. Explain briefly: intent, trade-offs, alternatives considered, what you're unsure about, how it
    relates to the diagram and invariants. Label each why (rule 5). Cite lines (rule 4). If they
    gave a prediction, **list every mismatch** between it and your explanation explicitly, as
    "Mismatch: you predicted X; the code does Y (H2 +4)". Don't smooth mismatches over: they are
    where to dig.
5. Answer questions, always with citations. Say "I don't know" or "inferred" when that's the truth.
6. Ask for the mark: **ok**, **question** (left open), or **change request** (with a short
    description). Run `review.py mark <stop> <outcome> [--note "…"]`. Pass the reviewer's own words
    as the note, not yours.

### Breaks

Suggest a break (never force one) when `status` or `mark` prints `BREAK SIGNAL`, or when you notice:

- three or more stops in a row marked ok with no question and no prediction;
- predict-first mismatches becoming more frequent;
- the reviewer asking about something already covered.

Run `review.py status` every few stops: you have no clock. When `mark` prints a lines/hour rate, say
that it includes your explanation and the Q&A, so it overstates reading time: an unflagged rate is
not evidence of careful reading. On a break: `review.py pause`, then two or three lines on where you
stopped and what's left.

### Wrap-up

1. `review.py coverage`. If anything is unseen, name the hunks and continue the tour (add stops
   with `tour set`; keep the existing stops' titles and hunks so their marks are kept).
2. Final report: each stop and its outcome; every change request; open questions; skipped hunks
   (from `finish`/`coverage`); any stated/inferred caveats that matter (e.g. "the reason for H5 was
   inferred"). Give it in chat. In file mode, also pipe it to `review.py report`.
3. `review.py finish`. Tell the reviewer the state has been deleted. Then end. **No fixes, no
   commits.**

## If the code changes during the review

Every command re-reads the diff. A hunk whose content changed goes back to **unseen** (and its stop
back to pending); new hunks arrive unseen and in no stop. When a `NOTICE:` appears, tell the
reviewer exactly which hunks changed, and add stops for the new ones.
