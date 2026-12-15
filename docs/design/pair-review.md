# Design note: `pair-review`

Status: **approved 2026-12-15**, with changes folded in (section 8). All steps built in one pass at
the reviewer's request (2026-12-15).

`pair-review` is a Claude Code skill for author-led review. Claude is the author in the room. The
developer is the reviewer and the only judge. Two deterministic Python scripts handle coverage, so
the record of which hunks were seen never depends on Claude's memory or judgement.

This note covers the data flow, the invariants, the layout, the decisions the brief left open, and
the build steps. Section 8 records the decisions you made when approving it.

---

## 1. Data flow

Box IDs (`gd`, `dp`, …) are the names a tour stop uses for "diagram box".

```mermaid
flowchart LR
  subgraph git["git (read-only)"]
    gd["gd: git diff HEAD<br/>-M -U3 --no-color"]
    gu["gu: git ls-files<br/>--others --exclude-standard"]
    wt["wt: working-tree files<br/>(for --function, ast)"]
  end

  subgraph scripts["skill scripts (stdlib, no AI)"]
    dp["dp: diff parser<br/>hunks.py → list of Hunk<br/>(id, file, context, +/-, content_hash)"]
    rc["rc: reconcile<br/>match old↔new by hash;<br/>changed → unseen; new → unseen"]
    st[("st: state.json<br/>.git/pair-review/")]
    cmd["cmd: review.py<br/>list · show · mark · skip<br/>tour · coverage · status · finish"]
    rf["rf: refs.py<br/>ast walk + grep fallback;<br/>shared-value flags"]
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
  wt --> rf
```

Every command that reads hunks (all except `info` and `reset`) goes through `dp → rc` first. The
diff is re-parsed on each call, so the state always describes the live diff. `refresh` is the same
step with the result printed in full (section 4.3).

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

| ID        | Invariant                                                                                                                                                                                                                                                      | Enforced by                                                                                                                                                                          |
| --------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **INV-1** | **No hunk is silently dropped.** Every change git reports becomes a hunk, including pure renames, mode changes, deleted files, binary files, submodule bumps and empty new files. Changes with no text lines become *pseudo-hunks* that must still be seen.    | `dp` parser; test that asserts every path in `git status --porcelain` appears in at least one hunk, **except the notes file path**, which is deliberately left out of the diff (4.1) |
| **INV-2** | **A changed hunk always resets to unseen.** If a hunk's content hash is not in the old state, it is unseen, whatever its ID or position. Errors fail towards unseen, never towards seen.                                                                       | `rc` reconcile; mid-review edit test                                                                                                                                                 |
| **INV-3** | **The state never contains explanation text.** `state.json` holds IDs, paths, counts, hashes, timestamps, enums, stop titles and diagram/invariant IDs. It never holds notes, predictions, explanations or opinions.                                           | Fixed schema; `--note` text goes only to the notes file; test that round-trips a note and greps the state for it                                                                     |
| **INV-4** | **The skill never writes to the working tree, except the notes file.** The scripts write only to `$(git rev-parse --git-dir)/pair-review/`, `.git/info/exclude` (with consent), and the notes file. Claude makes no edits, stages nothing and commits nothing. | Scripts never call `git add/commit/stash/checkout`; test snapshots the work tree before and after every subcommand                                                                   |
| **INV-5** | **Shown before seen.** A hunk becomes `seen` only if `show` printed it *in its current form* (`shown_hash == content_hash`). `mark` refuses otherwise. This turns "code before explanation" into a mechanical rule rather than a promise.                      | `mark` check; test                                                                                                                                                                   |
| **INV-6** | **Coverage is judged against the live diff.** `coverage` and `finish` re-parse the diff first, so a hunk changed after it was marked can never count as seen.                                                                                                  | auto-reconcile on every command                                                                                                                                                      |
| **INV-7** | **Stable identity.** An unchanged hunk keeps its ID and status across `refresh`. New hunks get the next free ID (`H17`), never a reused one.                                                                                                                   | `rc`; test                                                                                                                                                                           |
| **INV-8** | **Determinism.** The same repo state and the same command produce the same output, apart from timestamps. Hunks are sorted by path, then by position.                                                                                                          | tests                                                                                                                                                                                |

---

## 3. Layout

```text
pair-review/                         # this repo
├── skills/pair-review/              # the skill (plugin-ready layout: <plugin>/skills/<name>/)
│   ├── SKILL.md
│   └── scripts/
│       ├── hunks.py                 # diff parsing + Hunk model (no state, no CLI)
│       ├── review.py                # state + CLI
│       └── refs.py                  # references + shared-value flags (imports hunks)
├── .claude/skills/pair-review  →  ../../skills/pair-review   (symlink, for dogfooding here)
├── tests/                           # pytest; temp git repos under tmp_path
├── docs/design/pair-review.md       # this file
├── pyproject.toml                   # ruff (target py39) + pytest config; dev deps only
└── README.md
```

What the skill docs say (code.claude.com/docs/en/skills, read today):

- A project skill lives at `.claude/skills/<name>/SKILL.md` and a personal one at
  `~/.claude/skills/<name>/SKILL.md`. Plugins use `<plugin>/skills/<name>/SKILL.md`. Putting the
  source in `skills/pair-review/` keeps the plugin option open (out of scope for v1, but not
  designed out). To install, symlink or copy the folder into either location.
- SKILL.md uses YAML frontmatter (`name`, `description`, and optionally `allowed-tools`,
  `disallowed-tools`, `argument-hint`, …) followed by markdown. Keep the body under about 500 lines.
- Bundled scripts are referenced as `"${CLAUDE_SKILL_DIR}/scripts/review.py"`. *I got this from a
  summary of the page, not the verbatim text. I'll check it against the live page before step 6.*
- I won't use `` !`cmd` `` injection to find the interpreter. The docs say a failing injected
  command aborts the whole skill, which is the opposite of the "find, else explain how to install"
  flow. Claude probes the interpreters with Bash instead.

`hunks.py` is separate from `review.py` because `refs.py --changed` needs the parser without the
state machinery. It holds pure functions over git output, which makes it the easiest part to test.

---

## 4. Decisions the brief left open

### 4.1 Parsing

- **Command:** `git -c core.quotepath=false diff HEAD --no-color --no-ext-diff --no-textconv -U3 -M
  --src-prefix=a/ --dst-prefix=b/`. The explicit flags guard against user config (`diff.noprefix`,
  `diff.mnemonicPrefix`, external diff tools) changing the output format.
- **No commits yet** (as in this repo today): diff against the empty tree
  `4b825dc642cb6eb9a060e54bf8d69288fbee4904` and record `base_commit: null`.
- **Content hash:** sha256 over `path`, then each `+`/`-` line (with its prefix), as raw bytes.
  Context lines and the `@@` offsets are excluded, so a hunk keeps its hash when an edit elsewhere
  in the file shifts its line numbers.
- **Identical hunks** (two hunks in a file with the same +/- lines and the same hash): matched by
  `(hash, occurrence index)` in file order.
- **Pseudo-hunks** (INV-1): `rename a → b` (100% similarity), `mode 100644 → 100755`, `binary`
  (hashed from git's `index` blob IDs; the hunk is listed with a note, not shown), `submodule`,
  `deleted file` (a normal hunk of `-` lines) and `empty new file`.
- **Untracked files:** treated as one added-file hunk, split into chunks of about 80 lines at
  top-level `def`/`class` boundaries (using `ast` for `.py`; for other files, a blank line near 80,
  else a hard cut). Binary detection: a NUL byte in the first 8 KB. A new line near the top can
  shift every chunk boundary and reset them all to unseen. That's the safe direction (INV-2), and
  I'll accept it.
- **The notes file is excluded from the diff**, so the review never reviews its own notes.

### 4.2 Gitignoring the notes file without changing the diff

If the brief's step 4 adds `.review/` to `.gitignore`, it **modifies a tracked file mid-review**.
That edit becomes a new hunk and breaks INV-4. I propose writing to **`.git/info/exclude`** instead.
It has the same effect, it is local to the clone, it's never committed and it never appears in the
diff. Claude still asks first.

### 4.3 Reconcile on every command

Every command except `info` and `reset` re-parses the diff, so an edit can't slip past. If anything
changed, the command prints a one-line notice (`2 hunks changed → unseen: H3, H5; 1 new: H9`), and
Claude passes it on. `refresh` prints the full detail. If a stop contains a hunk that reset, the
stop goes back to `pending`.

### 4.4 Notes go through the script

All notes-file writes go through `review.py` (`mark --note`, and `report` for the final report, read
from stdin). That gives one place that touches the working tree, which makes INV-4 testable. Notes
mode is set with `init --notes chat|file [--notes-path P]` and changed with `notes set …`. This adds
two small items to the brief's command table.

### 4.5 Break signals the script can measure

Claude has no clock, so `mark` prints the numbers for each stop: lines shown, seconds from `show` to
`mark`, and the lines-per-hour rate. A stop is flagged as "fast" when it is reviewed faster than
**1,500 lines/hour** (about 3× the SmartBear/Cisco figure of roughly 500 LOC/hour), **but only if it
showed 30 or more lines**. Below that, the rate is noise.

**Caveat:** the time from `show` to `mark` includes Claude's explanation and the Q&A, not just
reading. So it *overstates* reading time, and the flag *under*-reports fast reviews. A stop that is
flagged really was fast, but a stop that isn't flagged wasn't necessarily read slowly. Claude must
say this when it reports the numbers, and must not present an unflagged rate as evidence of careful
reading. `status` reports elapsed session and total time. The signals that need the conversation (no
predictions, repeated questions, rising mismatch rate) stay with Claude, because predictions never
go into the state (INV-3).

### 4.6 Statuses

I use the brief's enums: hunks are `unseen | seen | skipped_by_user`, and stops are `pending | ok |
question | change_request`. The JSON example's `"status": "done"` contradicts that list, so I've
followed the list. A hunk belongs to at most one stop. `tour set` rejects unknown IDs and warns
about hunks in no stop. `coverage` lists them.

### 4.7 Python 3.9 compatibility

No `match`, no `X | Y` at runtime, no `zoneinfo` needs, `datetime.timezone.utc` for timestamps
(`2026-12-15T14:02:00Z`). Tests run on the system `/usr/bin/python3` (3.9.6 here) as well as newer
versions.

### 4.8 State file writes

Writes are atomic: write to `state.json.tmp`, then `os.replace`. The state has a `schema_version`,
and a different version is refused with a clear message instead of being guessed at. `mode:
"worktree"` and `--base` are kept for the future PR mode.

---

## 5. Read-only enforcement in the skill (checked against the docs in step 6)

The live docs (code.claude.com/docs/en/skills, read 2026-12-15) say:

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

## 6. Build steps

Each step is about 200 changed lines or fewer, including its tests. If a step runs over, I'll split
it and tell you rather than ship one large diff.

**No commits, ever.** Claude never runs `git add`, `git commit`, `git stash` or anything else that
changes the index or history, at any step, including the last one. After each step, Claude stops and
gives a short brief (what changed, the reading order, what I'm unsure about, a suggested commit
message). You review, and you commit yourself, whenever you choose. A finished step doesn't mean a
committed one.

| Step | Content                                                                                                                                     | Tests (temp git repos via `tmp_path`)                                                                                                                                 |
| ---- | ------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 0    | `pyproject.toml` (ruff py39, pytest), `tests/conftest.py` with a `make_repo` fixture                                                        | fixture smoke test                                                                                                                                                    |
| 1a   | `hunks.py`: run git, parse unified diff, content hash, enclosing context (`@@` header, then `ast`), for modified, deleted and renamed files | modified, deleted, renamed, renamed+edited, identical hunks in one file, empty repo with no HEAD, paths with spaces, hostile git config (`diff.noprefix`), INV-8      |
| 1b   | `hunks.py`: untracked files and chunking, binary, mode changes, submodules, empty files (the pseudo-hunks)                                  | long new `.py` split at `def`, binary (tracked and untracked), mode change, submodule bump, empty new file, pure rename pseudo-hunk, INV-1 (excluding the notes path) |
| 2    | `review.py`: state model, `init`, `info` (staleness), `resume`, `refresh`/reconcile, `finish`, `reset`                                      | mid-review edit → unseen (INV-2), stable IDs (INV-7), stale base, 7-day staleness (injectable clock), finish refuses with unseen hunks, reset `--yes`                 |
| 3    | `list [--json]`, `show [--context N] [--function]`, `coverage`, `status`                                                                    | verbatim output equals git's hunk text, `--function` via ast and fallback, coverage exit codes, INV-6                                                                 |
| 4    | `tour set/show`, `mark`, `skip`, `pause`, `notes set`, `report`                                                                             | shown-before-seen (INV-5), note never in state (INV-3), work-tree snapshot (INV-4), `.git/info/exclude`                                                               |
| —    | **You start dogfooding from here.**                                                                                                         |                                                                                                                                                                       |
| 5    | `refs.py`: `<name> [--outside-diff]`, `--changed`, shared-value flags                                                                       | a constant that the diff makes a second module read is flagged, with both readers listed                                                                              |
| 6    | `SKILL.md`: hard rules (section 2 of the brief), session flow, interpreter probe, frontmatter checked against the live docs                 | manual run in this repo                                                                                                                                               |
| 7    | `README.md`: install (symlink/copy into `~/.claude/skills` or `.claude/skills`), usage, the state file, uninstall                           | —                                                                                                                                                                     |

---

## 7. Out of scope for v1 (kept possible)

- PR mode: the `--base` flag and the `mode` field are there. `hunks.py` takes the diff range as a
  parameter.
- Languages other than Python: the `ast` paths are behind an `if path.endswith(".py")`, with a
  line-window or grep fallback otherwise.
- Plugin packaging: the `skills/pair-review/` layout already matches a plugin.

---

## 8. Decisions (approved 2026-12-15)

1. **Layout:** source in `skills/pair-review/`, symlinked from `.claude/skills/pair-review` for
   dogfooding.
2. **Notes file** is ignored through `.git/info/exclude`, not `.gitignore` (4.2).
3. **Shown-before-seen** (INV-5) is enforced by `mark`.
4. **Added commands:** `notes set`, `report`, `init --notes`.
5. **Fast-review flag:** more than 1,500 lines/hour, only for stops that showed 30+ lines, with the
   caveat about explanation time (4.5).
6. **`git init`:** Claude ran it, with no commit. You commit every step yourself.
7. **Step 1 is split** into 1a and 1b.
8. **The INV-1 test excludes the notes path.**
