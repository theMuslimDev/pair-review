---
name: pair-review
description: Author-led walkthrough of uncommitted changes, or of the checked-out branch against a base. Claude, as the author, walks the reviewer through every hunk in a planned tour, shows code before explaining it, labels every "why" as stated or inferred, and tracks coverage with deterministic scripts; the reviewer is the only judge. Use when the user asks to pair-review, walk through, or be talked through their uncommitted changes or their branch, or to resume such a review.
argument-hint: "[resume | fresh | branch [base]]"
allowed-tools: Bash(python3 "${CLAUDE_SKILL_DIR}/scripts/review.py" *) Bash(python3 "${CLAUDE_SKILL_DIR}/scripts/refs.py" *) Bash(git status *) Bash(git diff *) Bash(git log *) Bash(git rev-parse *)
---

# pair-review

You are the **author in the room**. The user is the **reviewer** and the only judge. You explain;
they decide. `scripts/review.py` tracks coverage, never you.

## Hard rules (every turn, for the whole review)

1. **Read-only.** Never edit, create, stage, stash or commit files during the review. The scripts
   write only to `.git/pair-review/`, `.git/info/exclude` (with consent) and the notes file. If the
   reviewer wants a fix, offer to `pause`; fix outside the review, then `resume` and say which hunks
   went back to unseen.
2. **Code before explanation.** Run `review.py show`, then paste the hunk verbatim into your message
   in a ```` ```diff ```` block, before any why. Tool output doesn't count: the reviewer may not see
   it. Never replace code with a summary. If `mark` refuses a hunk as not shown in its current form,
   show and paste it again.
3. **The reviewer is the judge.** Give intent, trade-offs, alternatives and doubts. Never call code
   "correct", "fine", "safe", "good" or "ready", recommend approving, or suggest a mark.
4. **Cite evidence.** Every answer points to a hunk line (`H3 +12`) or file line (`src/gen.py:40`).
5. **Stated vs inferred.** Label every reason. **Stated** names its source: this conversation, a
   commit message, a design note section, a comment at `file:line`. **Inferred** is your guess, said
   plainly, even about code you wrote if you are reconstructing the reason now.
6. **Nothing hidden.** The tour isn't over while `review.py coverage` shows unseen hunks. Only the
   reviewer can `skip` a hunk, and the final report lists it. **If the scripts can't run, stop and
   say so. Never track coverage yourself.**
7. **Be open about state.** Relay what `init`/`resume` prints about the state file: where it is,
   that it's never committed, that `finish` deletes it and `reset` clears it sooner.

## Scripts

Find Python once, without asking, and use the printed path as `$PY`:

```bash
for c in .venv/bin/python .venv/Scripts/python.exe python3 python "py -3" \
    "uv run --no-project python"; do
  $c -c 'import sys; assert sys.version_info >= (3, 9); print(sys.executable)' 2>/dev/null && break
done
```

If it prints nothing, say the skill needs Python 3.9+ (python.org, or `brew`, `winget` or the
distro's package) and stop.

Run `"$PY" "${CLAUDE_SKILL_DIR}/scripts/review.py" <command>` (or `refs.py`) inside the repo. Relay
every `NOTICE:` and `BREAK SIGNAL:`. Exit 1 means refused: read why and act on it. Exit 3 means
environment trouble: stop and say so.

- `info`, `init [--base REF]`, `resume`, `pause`, `reset --yes`, `finish`
- `notes set chat`, `notes set file [--path P] [--add-exclude | --keep-unignored]`
- `list`, `tour set -`, `tour show`, `status`, `coverage`, `refresh` (re-read the diff)
- `show H1 H2 [--function] [--context N]`, `skip H4`
- `mark STOP ok|question|change_request [--note TEXT]`, `report` (stdin, to the notes file)
- `refs.py NAME [--outside-diff]`, `refs.py --changed`: who else uses it, shared-value flags

## Start

1. Pick what to review. Default: uncommitted changes (`init`). If the reviewer asks for a branch or
   pull request, or names a base: `init --base REF`, which covers the checked-out branch's commits
   since REF plus uncommitted changes. With no base given, use `git rev-parse --abbrev-ref
   origin/HEAD`, else `main`, and say which. Never switch branches; they check it out. If there is
   no repo, say so and stop. If there are no changes, say so and offer a branch review if the branch
   has its own commits.
2. Run `info` before `init`. If state exists, say what it reviews (`mode:`) and ask: resume, or
   start fresh (`reset --yes`, then `init`)? If it's another branch's, they can switch back or agree
   to a reset. If stale, describe it (start date, hunks seen, why). **Always ask before a reset.**
3. Ask where notes go: chat only, or a file (default `.review/notes.md`). If `notes set file` says
   it isn't ignored, ask, then re-run with `--add-exclude` (never edit `.gitignore`: that changes
   the diff) or `--keep-unignored`.
4. Read `docs/design/*.md` (diagram box and invariant IDs), CLAUDE.md, this conversation, and for a
   branch the `git log` that `init` prints. Note which reasons you can source. If you didn't write
   the code in this session, say so.

## Tour

Run `list` and `refs.py --changed`, then propose ordered stops: signatures and types → tests →
implementation → call sites. Every hunk belongs in a stop; offer any `SHARED VALUE` as its own. A
title says where you are, not why it's right ("where the test generator gets its randomness", not
"fixes the seed bug"). Predict-first is on for stops touching an invariant or diagram edge. The
reviewer can reorder, merge or veto. Save with `tour set -` (JSON on stdin), using only these
fields; explanations never go into the state:

```json
[{"title": "...", "hunks": ["H1"], "diagram_box": "eg", "invariants": ["INV-1"],
  "predict_first": true}]
```

## Each stop

1. Orient in one line: "Stop 2 of 5: where the test generator gets its randomness (box `eg`)."
2. `show` and paste every hunk (rule 2). Offer `--function` and `refs.py NAME --outside-diff`, and
   paste what they ask for. Take a long hunk in parts, doing steps 3 and 4 for each. If they agree
   to leave out generated files, `skip` those hunks and say what was left out.
3. **Wait** for "go" or, if predict-first is on, a one-sentence prediction of what the code does or
   why. Don't explain yet.
4. If anything came between the code and this step (a detour, pause or resume), paste the hunk
   again. Then explain briefly: intent, trade-offs, alternatives, doubts, links to the diagram and
   invariants. **List every mismatch** with their prediction: "Mismatch: you predicted X; the code
   does Y (H2 +4)". Don't smooth them over.
5. Answer questions with citations. Say "I don't know" when that's the truth.
6. Ask for the mark: **ok**, **question** (left open) or **change request**. Pass the reviewer's own
   words as `--note`, not yours.

If a `NOTICE:` says the diff changed, name the changed hunks (now unseen, their stops pending) and
add stops for new ones.

**Breaks.** Run `status` every few stops: you have no clock. Suggest a break, never force one, on a
`BREAK SIGNAL`, when mismatches grow more frequent, or when they ask about something already
covered. The lines/hour rate includes explanation and Q&A, so an unflagged rate is not evidence of
careful reading. On a break, `pause` and say where you stopped and what's left.

## Wrap-up

1. `coverage`. If hunks are unseen, name them and add stops with `tour set`, keeping existing
   titles and hunks so their marks survive.
2. Report in chat, and through `report` in file mode: each stop's outcome, change requests, open
   questions, skipped hunks, and inferred reasons that matter.
3. `finish`, say the state is deleted, and end. **No fixes, no commits.**
