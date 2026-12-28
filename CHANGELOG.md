# Changelog

## v0.2.0 (2026-12-28)

- Branch reviews: `/pair-review branch [base]` (`review.py init --base REF`) covers every commit
  since the checked-out branch left its base, plus uncommitted changes. Commands refuse while
  another branch is checked out, so a review can't be overwritten by the wrong diff.
- `init --base` now diffs from the merge base, not from the tip of the base.
- `refs.py` uses the base of the review in progress. It always used `HEAD` before.
- Long new files that are staged or committed are split into chunks, as untracked files already
  were.
- Rust: hunk labels, `--function`, splitting of long new files, and `refs.py` (definitions, reads,
  imports, string keys, shared constants) now understand `.rs` files, through a small scanner in
  `rust.py`. It matches names, not types, and does not expand macros.
- `refs.py --changed`: more than five plain-text matches for a name are counted instead of listed.
- `refs.py --changed`: constants that are read but not defined in the repo, such as a standard
  library's, are only named, and never flagged as shared.
- `refs.py --changed` reports a removed definition even if a changed line still reads the name.
- `show --function`: a hunk that starts outside any function lists the functions and classes it
  changes, and prints them if they are short enough.
- `info` prints what is under review (`mode:`).
- Skill: Claude pastes each hunk into its message, and again if something came between the code and
  its explanation. Tool output alone doesn't always reach the reviewer.
- README: the icon is shown at the top.

## v0.1.0 (2026-12-21)

- Workflow: Claude, as the author, proposes a tour of stops over the uncommitted changes, shows
  each stop's hunks verbatim, explains only after the reviewer predicts or says "go", and records
  the reviewer's mark (ok, question, change request). A final report lists change requests, open
  questions and skipped hunks.
- `review.py`: parses `git diff HEAD` and untracked files into hashed hunks, including pseudo-hunks
  for renames, mode changes, binary files, submodules and empty files. Re-reads the diff on every
  command, so a changed hunk goes back to unseen. `mark` refuses hunks not shown in their current
  form; `finish` refuses while any hunk is unseen, then deletes the state. State lives in
  `.git/pair-review/` and never holds notes or explanations.
- `refs.py`: references to a name across the repo (`ast` for Python, word grep elsewhere), the
  names a diff defines or touches, and shared-value flags for constants and config keys read in
  two or more places.
- Notes go to the chat or to an opt-in notes file, ignored through `.git/info/exclude`.
- Break signals: session length, three ok marks in a row, and stops marked faster than 1,500
  lines/hour (stops of 30+ lines only).
- Plugin and marketplace manifests, so it installs with `claude plugin install`.
- 62 tests on Python 3.9, building temporary git repos with real diffs.
