# Design: `pair-review`

`pair-review` is a Claude Code skill for author-led review: a walk-through in the sense of
IEEE Std 1028[^ieee1028]. Claude is the author in the room. The developer is the reviewer and the
only judge. Two deterministic Python scripts handle coverage, so the record of which hunks were seen
never depends on Claude's memory or judgement.

This is the reference for how it works: the data flow, the invariants the tests enforce, how
read-only is kept, and how it relates to IEEE 1028. Installing and using it are in the
[README](../../README.md).

## 1. Data flow

Box IDs (`gd`, `dp`, …) are the names a tour stop uses for "diagram box".

```mermaid
flowchart LR
  subgraph git["git (read-only)"]
    gd["gd: git diff HEAD<br/>(or the merge base)<br/>-M -U3 --no-color"]
    gu["gu: git ls-files<br/>--others --exclude-standard"]
    wt["wt: working-tree files<br/>(for --function, refs)"]
  end

  subgraph scripts["skill scripts (stdlib, no AI)"]
    dp["dp: diff parser<br/>hunks.py → list of Hunk<br/>(id, file, context, +/-, content_hash)"]
    rc["rc: reconcile<br/>match old↔new by hash;<br/>changed → unseen; new → unseen"]
    st[("st: state.json<br/>.git/pair-review/")]
    cmd["cmd: review.py<br/>list · show · mark · skip<br/>tour · coverage · status · finish"]
    rf["rf: refs.py<br/>ast, rust.py, or grep;<br/>shared-value flags"]
  end

  nf[/"nf: notes file<br/>.review/notes.md (opt-in)"/]

  gd --> dp
  gu --> dp
  dp --> rc
  st --> rc
  rc --> st
  st --> cmd
  wt --> cmd
  cmd -- "mark --note, report" --> nf
  dp --> rf
  st -- "which base" --> rf
  wt --> rf
```

Every command that reads hunks (all except `info` and `reset`) goes through `dp → rc` first. The
diff is re-parsed on each call, so the state always describes the live diff. `refresh` is the same
step with the result printed in full (section 3).

### The conversation loop

```mermaid
flowchart TD
  s0["Find Python ≥ 3.9<br/>(.venv → python3 → python → py -3 → uv)"]
  s0 -->|none found| stop1["Say how to install; stop"]
  s0 --> s1["git repo with changes?"] -->|no| stop2["Say so; stop"]
  s1 --> s2["review.py info"]
  s2 -->|no state| init["review.py init"]
  s2 -->|fresh state| ask1{"resume or fresh?"}
  s2 -->|stale state| ask2{"describe it; ask before reset"}
  tell["Say where the state lives, never committed,<br/>deleted on finish, how to reset"]
  init & ask1 & ask2 --> tell
  tell --> notes{"Notes: chat or file?"}
  notes --> ctx["Read the design note, CLAUDE.md, this conversation"]
  ctx --> plan["review.py list → propose tour → reviewer edits → tour set"]
  plan --> stop["Stop k of n: orientation line"]
  stop --> show["review.py show (verbatim)"]
  show --> wait{"Reviewer: prediction or 'go'"}
  wait -->|prediction| explainP["Explain + list every mismatch"]
  explain["Explain: intent, trade-offs,<br/>alternatives, uncertainty;<br/>why: stated/inferred"]
  wait -->|go| explain
  explainP & explain --> qa["Q&A, each answer cites hunk:line"]
  qa --> mark["review.py mark k ok|question|change_request"]
  mark --> brk{"Break signals?"}
  brk -->|yes, reviewer agrees| pause["review.py pause; 2–3 line summary"]
  brk -->|no| more{"stops left?"}
  more -->|yes| stop
  more -->|no| cov["review.py coverage"]
  cov -->|unseen hunks| stop
  cov -->|all seen/skipped| report["Final report (chat or notes file)"]
  report --> fin["review.py finish → state deleted → end"]
```

---

## 2. Invariants

Tests check each invariant by ID. The tour uses the same IDs.

| ID        | Invariant                                                                                                                                                                                                                                                      | Enforced by                                                                                                                                                                                |
| --------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **INV-1** | **No hunk is silently dropped.** Every change git reports becomes a hunk, including pure renames, mode changes, deleted files, binary files, submodule bumps and empty new files. Changes with no text lines become *pseudo-hunks* that must still be seen.    | `dp` parser; test that asserts every path in `git status --porcelain` appears in at least one hunk, **except the notes file path**, which is deliberately left out of the diff (section 3) |
| **INV-2** | **A changed hunk always resets to unseen.** If a hunk's content hash is not in the old state, it is unseen, whatever its ID or position. Errors fail towards unseen, never towards seen.                                                                       | `rc` reconcile; mid-review edit test                                                                                                                                                       |
| **INV-3** | **The state never contains explanation text.** `state.json` holds IDs, paths, counts, hashes, timestamps, enums, stop titles and diagram/invariant IDs. It never holds notes, predictions, explanations or opinions.                                           | Fixed schema; `--note` text goes only to the notes file; test that round-trips a note and greps the state for it                                                                           |
| **INV-4** | **The skill never writes to the working tree, except the notes file.** The scripts write only to `$(git rev-parse --git-dir)/pair-review/`, `.git/info/exclude` (with consent), and the notes file. Claude makes no edits, stages nothing and commits nothing. | Scripts never call `git add/commit/stash/checkout`; test snapshots the work tree before and after every subcommand                                                                         |
| **INV-5** | **Shown before seen.** A hunk becomes `seen` only if `show` printed it *in its current form* (`shown_hash == content_hash`). `mark` refuses otherwise. This turns "code before explanation" into a mechanical rule rather than a promise.                      | `mark` check; test                                                                                                                                                                         |
| **INV-6** | **Coverage is judged against the live diff.** `coverage` and `finish` re-parse the diff first, so a hunk changed after it was marked can never count as seen.                                                                                                  | auto-reconcile on every command                                                                                                                                                            |
| **INV-7** | **Stable identity.** An unchanged hunk keeps its ID and status across `refresh`. New hunks get the next free ID (`H17`), never a reused one.                                                                                                                   | `rc`; test                                                                                                                                                                                 |
| **INV-8** | **Determinism.** The same repo state and the same command produce the same output, apart from timestamps. Hunks are sorted by path, then by position.                                                                                                          | tests                                                                                                                                                                                      |

---

## 3. Design choices

- **Diff command:** `git diff HEAD` with pinned flags (`--no-color --no-ext-diff --no-textconv -M
  -U3 --src-prefix=a/ --dst-prefix=b/`, among others), so user config such as `diff.noprefix` or an
  external diff tool can't change the format. With no commits yet, it diffs against the empty tree.
- **Branch reviews** (`init --base REF`) use the same command against `git merge-base REF HEAD`.
  Diffing against the tip of REF would show its newer commits reversed. The new side is still the
  working tree, so uncommitted changes are included, and `--function` and `refs.py` read the right
  files. The merge base is worked out again on every command: new commits on REF don't move it, but
  merging or rebasing onto REF does, and the diff follows. A relative REF such as `HEAD~3` is stored
  as the commit it names at `init`, so it doesn't slide forward with each new commit.
- **The state records the branch.** In a branch review, every command that reads hunks refuses while
  another branch is checked out. Otherwise the other branch's diff would replace the reviewed hunks,
  and `finish` could pass on an empty diff.
- **`refs.py` takes its base from the review in progress**, so it can't quietly answer for a
  different diff. With no review, it uses `HEAD`.
- **Content hash:** sha256 over the path and each `+`/`-` line. Context lines and `@@` offsets are
  left out, so a hunk keeps its hash when an edit elsewhere shifts its line numbers. Identical hunks
  in one file are told apart by their order.
- **New files**, untracked or committed, are split into chunks of about 80 lines at top-level
  `def`/`class` boundaries (`ast` for `.py`), at item starts (`rust.py` for `.rs`), otherwise at a
  blank line near 80. A new line near the top can shift every boundary and reset the chunks to
  unseen; that is the safe direction (INV-2). Both kinds get the same chunks and hashes, so
  committing a new file during a branch review keeps its marks.
- **Reconcile on every command** except `info` and `reset`. If anything changed, the command prints
  a one-line notice (`2 hunks changed → unseen: H3, H5; 1 new: H9`), and a stop that contains a
  reset hunk goes back to `pending`. `refresh` prints the full detail.
- **The notes file** is ignored through `.git/info/exclude`, not `.gitignore`. Editing
  `.gitignore` would change a tracked file mid-review and add a hunk. The notes file is also left
  out of the diff, so the review never reviews its own notes, and every write to it goes through
  `review.py` (`mark --note`, `report`), the one place that touches the working tree.
- **Pace:** `mark` reports lines shown, seconds from `show` to `mark`, and lines per hour. A stop
  of 30 or more lines read faster than 1,500 lines/hour is flagged as fast. That time includes
  Claude's explanation and the questions, so the flag under-reports: a flagged stop was fast, an
  unflagged one was not necessarily read slowly.
- **State writes** are atomic (`state.json.tmp`, then `os.replace`). A different `schema_version`
  is refused rather than guessed at.

## 4. Read-only enforcement

From the Claude Code skills docs (read 2026-12-15):

- `${CLAUDE_SKILL_DIR}` is the folder that holds SKILL.md. It is substituted in the skill body and
  in `allowed-tools` Bash rules. **Confirmed.**
- `allowed-tools` *pre-approves*; it doesn't restrict. "In the main conversation, the grant clears
  when you send a message after the turn that invokes the skill ends."
- `disallowed-tools` likewise "applies during the turn in which you or Claude invoke the skill"
  only.
- SKILL.md stays in the conversation after it is invoked. After compaction, only its first 5,000
  tokens are re-attached.

**Decision:** a review lasts many turns, so `disallowed-tools` can't enforce read-only, and it isn't
used. Read-only stays a **prompt-level hard rule**, listed first in SKILL.md. The scripts enforce
their own share mechanically (INV-4, tested). `allowed-tools` pre-approves the script calls for the
first turn, and the README shows how to add permanent allow rules. SKILL.md is kept at about 2k
tokens, with the hard rules at the top, so the whole skill survives compaction.

## 5. Relation to IEEE 1028

The skill follows the walk-through in IEEE Std 1028-2008, clause 7[^ieee1028], where:

- the author presents the product in detail, "describing every portion of it" (§7.5.5, p. 28).
  Coverage tracking (INV-1, INV-6) is how the skill holds itself to that;
- the author or leader chooses the order of evaluation, e.g. data flow or top-down (§7.5.4, p. 28).
  That is the tour;
- the leader may be the author (§7.2, p. 26). Claude leads and presents; the reviewer is the team
  member who raises anomalies.

It departs from the standard in two places, on purpose:

1. **No preparation before the meeting.** In §7.5.4 (p. 28), team members examine the product
   beforehand and bring a list of general and specific items. The skill has no separate
   preparation step. Instead, predict-first at each stop makes the reviewer form a view of the code
   before hearing the author's explanation. This keeps the reviewer's independent read, but only
   one stop at a time, so issues that span stops rely on the tour order and `refs.py --changed`.
2. **A partial recorder.** In §7.2.2 (p. 26), the recorder notes all decisions and actions, and
   should note every comment about anomalies, style, omissions and alternatives. Here, the state
   records only each stop's outcome (ok, question, change request), and never explanation text
   (INV-3). Notes and the final report go to the chat or, if the reviewer chooses, the notes file.
   So the full discussion is recorded only in file mode, and only as far as the reviewer's notes
   and the final report capture it.

[^ieee1028]: IEEE Std 1028-2008, *IEEE Standard for Software Reviews and Audits*, IEEE, 2008,
    clause 7 "Walk-throughs", pp. 25–30. <https://ieeexplore.ieee.org/document/4601584>.
    Paywalled: read it on IEEE Xplore through an institutional (e.g. university) subscription.
    IEEE lists this edition as inactive-reserved.
