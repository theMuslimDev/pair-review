"""Diff parsing and the Hunk model for pair-review.

Pure functions over git output, plus `collect_hunks`, which runs git (read-only)
and returns every change between a base and the working tree as a list of Hunks.

INV-1: nothing git reports is dropped. A change with no text lines (pure rename,
mode change, binary file, empty file, ...) becomes a pseudo-hunk that must still be
seen. INV-2: the content hash covers everything that makes a hunk what it is, so any
edit to it gives a new hash.

Standard library only; Python 3.9+.
"""

from __future__ import annotations

import ast
import hashlib
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import rust

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
CHUNK_TARGET = 80  # new files are split into chunks of about this many lines
CHUNK_MIN = 40
CHUNK_MAX = 120
BINARY_SNIFF_BYTES = 8000

# Flags that pin the diff format regardless of the user's git config.
DIFF_FLAGS = [
    "--no-color",
    "--no-ext-diff",
    "--no-textconv",
    "--no-relative",
    "--ignore-submodules=none",
    "-M",
    "-U3",
    "--inter-hunk-context=0",
    "--src-prefix=a/",
    "--dst-prefix=b/",
]


class GitError(RuntimeError):
    pass


@dataclass
class Hunk:
    file: str  # path in the working tree (the old path for a deleted file)
    kind: str  # text | untracked | rename | mode | binary | submodule | empty | meta
    status: str = "M"  # git status letter: A added, D deleted, M modified, R renamed, ...
    old_file: str | None = None  # set when the file was renamed or copied
    header: str = ""  # the "@@ ... @@" line, or "" for pseudo-hunks
    lines: list = field(default_factory=list)  # body lines with their " ", "+", "-", "\" prefix
    note: str = ""  # human-readable description for pseudo-hunks
    old_start: int = 0
    old_len: int = 0
    new_start: int = 0
    new_len: int = 0
    context: str = ""  # enclosing function/class, or the @@ header's function text
    hash_parts: list = field(default_factory=list)  # extra identity for pseudo-hunks
    content_hash: str = ""

    @property
    def added(self) -> int:
        return sum(1 for line in self.lines if line.startswith("+"))

    @property
    def removed(self) -> int:
        return sum(1 for line in self.lines if line.startswith("-"))

    def first_changed_new_line(self) -> int:
        """Line number in the new file of the first change (the deletion point if only '-')."""
        line_no = self.new_start
        deletion_point = None
        for line in self.lines:
            if line.startswith("+"):
                return line_no
            if line.startswith("-"):
                if deletion_point is None:
                    deletion_point = line_no
            elif line.startswith(" "):
                line_no += 1
        return deletion_point if deletion_point is not None else self.new_start

    def first_changed_old_line(self) -> int:
        line_no = self.old_start
        for line in self.lines:
            if line.startswith("-"):
                return line_no
            if line.startswith(" "):
                line_no += 1
        return self.old_start


def run_git(root, *args: str, check: bool = True) -> bytes:
    result = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args], cwd=str(root), capture_output=True
    )
    if check and result.returncode != 0:
        message = result.stderr.decode("utf-8", "replace").strip()
        raise GitError(f"git {' '.join(args)} failed: {message}")
    return result.stdout


def decode(data: bytes) -> str:
    return data.decode("utf-8", "surrogateescape")


def resolve_base(root, base: str = "HEAD") -> tuple:
    """Return (base_commit or None, tree-ish to diff against).

    A repo with no commits yet has no HEAD: diff against the empty tree.
    """
    out = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", base + "^{commit}"],
        cwd=str(root),
        capture_output=True,
    )
    if out.returncode == 0:
        commit = decode(out.stdout).strip()
        return commit, commit
    if base == "HEAD":
        return None, EMPTY_TREE
    raise GitError(f"base {base!r} is not a commit")


def merge_base(root, base: str) -> str:
    """The commit where HEAD's branch left `base`: what a branch review diffs against.

    Diffing against the tip of `base` instead would show its newer commits reversed.
    """
    tip, _ = resolve_base(root, base)
    head, _ = resolve_base(root)
    if tip is None or head is None:
        raise GitError("a branch review needs at least one commit")
    out = subprocess.run(["git", "merge-base", tip, head], cwd=str(root), capture_output=True)
    if out.returncode != 0:
        raise GitError(f"HEAD and {base} share no commit (unrelated histories or a shallow clone)")
    return decode(out.stdout).strip()


def current_branch(root) -> str | None:
    """The checked-out branch name, or None for a detached HEAD."""
    out = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "--short", "HEAD"], cwd=str(root), capture_output=True
    )
    return decode(out.stdout).strip() if out.returncode == 0 else None


def quote_path(path: str) -> str:
    """Quote a path the way git does in "diff --git" headers (with core.quotepath=false)."""
    specials = {
        "\a": "\\a",
        "\b": "\\b",
        "\t": "\\t",
        "\n": "\\n",
        "\v": "\\v",
        "\f": "\\f",
        "\r": "\\r",
        '"': '\\"',
        "\\": "\\\\",
    }
    if not any(ch in specials or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path):
        return path
    out = []
    for ch in path:
        if ch in specials:
            out.append(specials[ch])
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\{ord(ch):03o}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def parse_raw(raw: bytes) -> list:
    """Parse `git diff --raw -z` output into dicts with modes, shas, status and paths."""
    fields = decode(raw).split("\0")
    records = []
    i = 0
    while i < len(fields) and fields[i]:
        meta = fields[i].lstrip(":").split(" ")
        old_mode, new_mode, old_sha, new_sha, status = meta[:5]
        if status[0] in "RC":
            old_path, new_path = fields[i + 1], fields[i + 2]
            i += 3
        else:
            old_path = new_path = fields[i + 1]
            i += 2
        records.append(
            {
                "old_mode": old_mode,
                "new_mode": new_mode,
                "old_sha": old_sha,
                "new_sha": new_sha,
                "status": status,
                "old_path": old_path,
                "new_path": new_path,
            }
        )
    return records


HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)$")


def parse_patch_sections(patch: str) -> dict:
    """Split a unified diff into {"diff --git ..." header line: list of body lines}."""
    sections = {}
    current = None
    for line in patch.split("\n"):
        if line.startswith("diff --cc ") or line.startswith("* Unmerged path"):
            raise GitError("unmerged paths: resolve merge conflicts before reviewing")
        if line.startswith("diff --git "):
            current = []
            sections[line] = current
        elif current is not None:
            current.append(line)
    return sections


def parse_section_hunks(path: str, body: list) -> list:
    """Parse the @@ hunks out of one file's section of a unified diff."""
    hunks = []
    current = None
    for line in body:
        match = HUNK_HEADER.match(line)
        if match:
            old_start, old_len, new_start, new_len, func = match.groups()
            current = Hunk(
                file=path,
                kind="text",
                header=line,
                old_start=int(old_start),
                old_len=int(old_len) if old_len is not None else 1,
                new_start=int(new_start),
                new_len=int(new_len) if new_len is not None else 1,
                context=func.strip(),
            )
            hunks.append(current)
        elif current is not None and line[:1] in (" ", "+", "-", "\\"):
            current.lines.append(line)
    return hunks


def parse_tracked(root, target: str, exclude: set) -> list:
    """Hunks for every tracked change between `target` and the working tree."""
    raw = run_git(root, "diff", target, "--raw", "-z", "--no-abbrev", *DIFF_FLAGS)
    patch = decode(run_git(root, "diff", target, *DIFF_FLAGS))
    sections = parse_patch_sections(patch)
    hunks = []
    for rec in parse_raw(raw):
        old_path, new_path = rec["old_path"], rec["new_path"]
        if old_path in exclude or new_path in exclude:
            continue
        status = rec["status"][0]
        path = old_path if status == "D" else new_path
        header = "diff --git " + quote_path("a/" + old_path) + " " + quote_path("b/" + new_path)
        body = sections.pop(header, None)
        submodule = "160000" in (rec["old_mode"], rec["new_mode"])
        renamed = old_path != new_path
        file_hunks = parse_section_hunks(path, body or [])
        if status == "A":
            file_hunks = [part for h in file_hunks for part in split_new_file(h)]

        if body is not None and any(line.startswith("Binary files ") for line in body):
            file_hunks = [
                Hunk(
                    file=path,
                    kind="binary",
                    note=f"binary file {describe_status(status)}",
                    hash_parts=["binary", rec["old_sha"], file_digest(root, path, status)],
                )
            ]
        for h in file_hunks:
            h.status = status
            if submodule:
                h.kind = "submodule"
            if renamed:
                h.old_file = old_path
        modes = (rec["old_mode"], rec["new_mode"])
        if "000000" not in modes and modes[0] != modes[1] and not submodule:
            file_hunks.insert(
                0,
                Hunk(
                    file=path,
                    kind="mode",
                    note=f"mode {modes[0]} → {modes[1]}",
                    hash_parts=["mode", *modes],
                ),
            )
        if not file_hunks:
            if renamed:
                kind = "rename"
                note = f"{'copied' if status == 'C' else 'renamed'} {old_path} → {new_path}"
                note += f" ({rec['status'][1:] or '100'}% similar, no content change)"
            elif status in "AD":
                kind = "empty"
                note = f"empty file {describe_status(status)}"
            else:
                kind = "meta"
                note = f"git reports status {rec['status']} with no textual change"
            file_hunks = [
                Hunk(
                    file=path,
                    kind=kind,
                    old_file=old_path if renamed else None,
                    note=note,
                    hash_parts=[kind, rec["status"][0], old_path, new_path],
                )
            ]
        hunks.extend(file_hunks)
    if sections:
        leftover = ", ".join(sorted(sections))
        raise GitError(f"diff sections with no matching raw record: {leftover}")
    return hunks


def describe_status(status: str) -> str:
    return {"A": "added", "D": "deleted", "M": "modified", "T": "type changed"}.get(
        status, "changed"
    )


def file_digest(root, path: str, status: str) -> str:
    """sha256 of the working-tree file, or 'deleted'. Used to hash binary changes."""
    if status == "D":
        return "deleted"
    try:
        return hashlib.sha256((Path(root) / path).read_bytes()).hexdigest()
    except OSError:
        return "unreadable"


def parse_untracked(root, exclude: set) -> list:
    """Hunks for untracked, non-ignored files: chunked text, or a pseudo-hunk."""
    out = run_git(root, "ls-files", "--others", "--exclude-standard", "-z")
    hunks = []
    for path in sorted(p for p in decode(out).split("\0") if p):
        if path in exclude:
            continue
        if path.endswith("/"):
            hunks.append(
                Hunk(
                    file=path,
                    kind="meta",
                    note="untracked nested git repository (contents not shown)",
                    hash_parts=["nested-repo"],
                )
            )
            continue
        data = (Path(root) / path).read_bytes()
        if b"\0" in data[:BINARY_SNIFF_BYTES]:
            digest = hashlib.sha256(data).hexdigest()
            hunks.append(
                Hunk(
                    file=path,
                    kind="binary",
                    note=f"new untracked binary file ({len(data)} bytes)",
                    hash_parts=["binary", "untracked", digest],
                )
            )
            continue
        if not data:
            hunks.append(
                Hunk(file=path, kind="empty", note="new empty file", hash_parts=["empty", "new"])
            )
            continue
        lines = decode(data).split("\n")
        missing_newline = lines[-1] != ""
        if not missing_newline:
            lines.pop()
        body = ["+" + line for line in lines]
        if missing_newline:
            body.append("\\ No newline at end of file")
        whole = Hunk(
            file=path,
            kind="untracked",
            status="A",
            header=f"@@ -0,0 +1,{len(lines)} @@",
            lines=body,
            new_start=1,
            new_len=len(lines),
        )
        hunks.extend(split_new_file(whole))
    return hunks


def split_new_file(whole: Hunk) -> list:
    """Split a new file's single hunk into chunks; a short one is returned as it is.

    Used for untracked and committed files alike, so committing a file doesn't change
    its chunks or their hashes.
    """
    if whole.new_len <= CHUNK_MAX:
        return [whole]
    lines = whole.lines[: whole.new_len]
    trailer = whole.lines[whole.new_len :]  # "\ No newline at end of file", if any
    text = "\n".join(line[1:] for line in lines)
    parts = []
    for start, end in chunk_bounds(whole.file, text, len(lines)):
        parts.append(
            Hunk(
                file=whole.file,
                kind=whole.kind,
                status="A",
                header=f"@@ -0,0 +{start + 1},{end - start} @@",
                lines=lines[start:end] + (trailer if end == len(lines) else []),
                new_start=start + 1,
                new_len=end - start,
            )
        )
    return parts


def chunk_bounds(path: str, text: str, n_lines: int) -> list:
    """Split n_lines into [start, end) chunks of about CHUNK_TARGET lines.

    Prefer top-level def/class starts for .py files and item starts (including those in
    impl, trait and mod blocks) for .rs files, else blank lines, else a hard cut.
    """
    candidates = set()
    if path.endswith(".py"):
        try:
            tree = ast.parse(text)
            for node in tree.body:
                decorators = getattr(node, "decorator_list", [])
                candidates.add(min([node.lineno] + [d.lineno for d in decorators]) - 1)
        except (SyntaxError, ValueError):
            pass
    elif path.endswith(".rs"):
        candidates = rust.chunk_starts(text)
    if not candidates:
        candidates = {i for i, line in enumerate(text.split("\n")[:n_lines]) if not line.strip()}
        candidates = {i + 1 for i in candidates}  # start the next chunk after the blank line
    bounds = []
    start = 0
    while n_lines - start > CHUNK_MAX:
        window = [c for c in candidates if start + CHUNK_MIN <= c <= start + CHUNK_MAX]
        cut = min(window, key=lambda c: (abs(c - start - CHUNK_TARGET), c), default=None)
        if cut is None:
            cut = start + CHUNK_TARGET
        bounds.append((start, cut))
        start = cut
    bounds.append((start, n_lines))
    return bounds


def python_scopes(source: str) -> list | None:
    """Return [(first_line, last_line, label)] for every def/class, or None if unparsable.

    Labels look like "def make_test_data" or "def Model.fit" or "class Model".
    first_line includes decorators.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    scopes = []

    def walk(node, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                first = min([child.lineno] + [d.lineno for d in child.decorator_list])
                kind = "class" if isinstance(child, ast.ClassDef) else "def"
                scopes.append((first, child.end_lineno, f"{kind} {prefix}{child.name}"))
                walk(child, f"{prefix}{child.name}.")
            else:
                walk(child, prefix)

    walk(tree, "")
    return scopes


SCOPE_FINDERS = {".py": python_scopes, ".rs": rust.scopes}


def has_scopes(path: str) -> bool:
    return Path(path).suffix in SCOPE_FINDERS


def source_scopes(path: str, source: str) -> list | None:
    """Scopes of a file in a supported language; None if unsupported or unparsable."""
    return SCOPE_FINDERS[Path(path).suffix](source) if has_scopes(path) else None


def innermost_scope(scopes: list, line: int) -> tuple | None:
    containing = [s for s in scopes if s[0] <= line <= s[1]]
    return min(containing, key=lambda s: s[1] - s[0], default=None)


def touched_scopes(scopes: list, h: Hunk) -> list:
    """The innermost scope of every changed line, in file order, without repeats.

    `scopes` must come from the version `h` is read in: the base for a deleted file, else
    the working tree. There, removed lines count for the scope they were removed inside.
    """
    found = set()
    if h.status == "D":
        found = {innermost_scope(scopes, n) for n in range(h.old_start, h.old_start + h.old_len)}
    else:
        line_no = h.new_start
        for line in h.lines:
            if line.startswith("+"):
                found.add(innermost_scope(scopes, line_no))
            elif line.startswith("-"):
                # A scope that starts here comes after the removed line, so it isn't touched.
                found.add(innermost_scope([s for s in scopes if s[0] < line_no], line_no))
            if line.startswith(("+", " ")):
                line_no += 1
    return sorted((s for s in found if s), key=lambda s: (s[0], -s[1]))


def old_source(root, base_target: str, path: str) -> str | None:
    data = subprocess.run(
        ["git", "show", f"{base_target}:{path}"], cwd=str(root), capture_output=True
    )
    return decode(data.stdout) if data.returncode == 0 else None


def assign_context(root, base_target: str, hunks: list) -> None:
    """Replace the @@ header context with the enclosing scope, for supported languages."""
    cache = {}
    for h in hunks:
        if h.kind not in ("text", "untracked") or not has_scopes(h.file):
            continue
        only_removed = h.added == 0
        key = (h.file, only_removed)
        if key not in cache:
            source = None
            if not only_removed:
                try:
                    source = decode((Path(root) / h.file).read_bytes())
                except OSError:
                    source = None
            else:
                source = old_source(root, base_target, h.old_file or h.file)
            cache[key] = source_scopes(h.file, source) if source is not None else None
        scopes = cache[key]
        if scopes is None:
            continue
        line = h.first_changed_old_line() if only_removed else h.first_changed_new_line()
        scope = innermost_scope(scopes, line)
        h.context = scope[2] if scope else "<module>"


def assign_hashes(hunks: list) -> None:
    """content_hash = sha256(path, kind-specific identity, +/- lines).

    Identical hunks in one file get an occurrence suffix so every hash is unique.
    """
    seen = {}
    for h in hunks:
        digest = hashlib.sha256()
        digest.update(h.file.encode("utf-8", "surrogateescape") + b"\0")
        for part in h.hash_parts:
            digest.update(str(part).encode("utf-8", "surrogateescape") + b"\0")
        for line in h.lines:
            if line[:1] in ("+", "-", "\\"):
                digest.update(line.encode("utf-8", "surrogateescape") + b"\n")
        base_hash = digest.hexdigest()
        n = seen.get(base_hash, 0)
        seen[base_hash] = n + 1
        if n:
            base_hash = hashlib.sha256(f"{base_hash}#{n}".encode()).hexdigest()
        h.content_hash = base_hash


def sort_key(h: Hunk) -> tuple:
    return (h.file, h.new_start if h.kind in ("text", "untracked", "submodule") else 0)


def repo_root(cwd=".") -> Path:
    out = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=str(cwd), capture_output=True)
    if out.returncode != 0:
        raise GitError("not inside a git repository")
    return Path(decode(out.stdout).strip())


def collect_hunks(root, base: str = "HEAD", exclude=()) -> list:
    """Every change between `base` and the working tree, as hunks in path/position order."""
    _, target = resolve_base(root, base)
    excluded = set(exclude)
    hunks = parse_tracked(root, target, excluded) + parse_untracked(root, excluded)
    hunks.sort(key=sort_key)
    assign_context(root, target, hunks)
    assign_hashes(hunks)
    return hunks


def render(h: Hunk) -> str:
    """The hunk as a verbatim unified diff fragment (or its note for a pseudo-hunk)."""
    if h.lines:
        old_label = "/dev/null" if h.status == "A" else f"a/{h.old_file or h.file}"
        new_label = "/dev/null" if h.status == "D" else f"b/{h.file}"
        lines = [f"--- {old_label}", f"+++ {new_label}", h.header, *h.lines]
    else:
        lines = [f"({h.kind}) {h.note}"]
    return "\n".join(lines)
