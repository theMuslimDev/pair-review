#!/usr/bin/env python3
"""refs.py: who else is affected by this change?

  refs.py NAME [--outside-diff]   references to a function, class, method, constant or
                                  config key across the repo
  refs.py --changed               every name defined or changed in the diff, with its
                                  references outside the diff, plus shared-value flags

Python files are read with `ast` (definitions, reads, writes, imports, keyword
arguments, string keys such as cfg["seed"]). Rust files are read with the scanner in
rust.py, which matches names, not types. Other text files fall back to a word-boundary
grep.

Shared values: a module-level constant or config key read in two or more different
functions or modules is flagged, with every reader listed. Those readers are coupled
through the value, even if no diff connects them.

The diff is the one under review: a branch review's merge base if one is in progress,
otherwise HEAD.

Read-only. Standard library only; Python 3.9+.
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

if sys.version_info < (3, 9):  # noqa: UP036  (the shebang may find an older python3)
    sys.exit("pair-review needs Python 3.9 or later")

import hunks as hk  # noqa: E402
import review  # noqa: E402
import rust  # noqa: E402

READ_KINDS = ("read", "key", "keyword", "import")
MAX_GREP_BYTES = 2_000_000
MAX_TEXT_REFS = 5  # per name in --changed; more are counted, not listed


@dataclass
class Ref:
    file: str
    line: int
    kind: str  # def | assign | read | import | keyword | key | text
    scope: str  # enclosing "def ..."/"class ..." or "<module>"; "" for grep hits
    text: str

    def reader(self) -> tuple:
        return (self.file, self.scope)


def is_constant_name(name: str) -> bool:
    return name.isupper() and any(ch.isalpha() for ch in name)


def repo_files(root: Path) -> list:
    out = hk.run_git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
    return sorted({p for p in hk.decode(out).split("\0") if p and (root / p).is_file()})


def string_key(node) -> str | None:
    """'seed' for cfg["seed"], cfg.get("seed"), getattr(cfg, "seed"); else None."""
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
        value = node.slice.value
        return value if isinstance(value, str) else None
    if isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
        func = node.func
        is_get = isinstance(func, ast.Attribute) and func.attr in ("get", "pop", "setdefault")
        is_getattr = isinstance(func, ast.Name) and func.id in ("getattr", "hasattr", "setattr")
        if is_getattr and len(node.args) > 1 and isinstance(node.args[1], ast.Constant):
            value = node.args[1].value
            return value if isinstance(value, str) else None
        if is_get:
            value = node.args[0].value
            return value if isinstance(value, str) else None
    return None


def python_refs(path: str, source: str, names: set) -> list:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return grep_refs(path, source, names)
    scopes = hk.python_scopes(source) or []
    lines = source.split("\n")
    found = []

    def add(name: str, line: int, kind: str) -> None:
        scope = hk.innermost_scope(scopes, line)
        found.append((name, Ref(path, line, kind, scope[2] if scope else "<module>", "")))

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name in names:
                add(node.name, node.lineno, "def")
        elif isinstance(node, ast.Name) and node.id in names:
            add(node.id, node.lineno, "read" if isinstance(node.ctx, ast.Load) else "assign")
        elif isinstance(node, ast.Attribute) and node.attr in names:
            add(node.attr, node.lineno, "read" if isinstance(node.ctx, ast.Load) else "assign")
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                for candidate in (alias.name.split(".")[-1], alias.asname):
                    if candidate in names:
                        add(candidate, node.lineno, "import")
        elif isinstance(node, ast.keyword) and node.arg in names:
            add(node.arg, node.value.lineno, "keyword")
        key = string_key(node)
        if key in names:
            add(key, node.lineno, "key")
    out = []
    for name, ref in found:
        ref.text = lines[ref.line - 1].strip() if ref.line <= len(lines) else ""
        out.append((name, ref))
    return out


def rust_refs(path: str, source: str, names: set) -> list:
    if not any(name in source for name in names):
        return []
    scanned = rust.scan(source)
    if scanned is None:
        return grep_refs(path, source, names)
    scopes = rust.item_scopes(scanned)
    lines = source.split("\n")
    out = []
    for name, line, kind in rust.occurrences(scanned):
        if name in names:
            scope = hk.innermost_scope(scopes, line)
            label = scope[2] if scope else "<module>"
            out.append((name, Ref(path, line, kind, label, lines[line - 1].strip())))
    return out


def grep_refs(path: str, source: str, names: set) -> list:
    pattern = re.compile(r"\b(" + "|".join(re.escape(n) for n in sorted(names)) + r")\b")
    out = []
    for number, line in enumerate(source.split("\n"), start=1):
        for match in pattern.finditer(line):
            out.append((match.group(1), Ref(path, number, "text", "", line.strip())))
    return out


def find_refs(root: Path, names: set) -> dict:
    """{name: [Ref]} across every tracked or untracked, non-ignored file."""
    result = {name: [] for name in names}
    if not names:
        return result
    for path in repo_files(root):
        data = (root / path).read_bytes()
        if len(data) > MAX_GREP_BYTES or b"\0" in data[: hk.BINARY_SNIFF_BYTES]:
            continue
        source = hk.decode(data)
        find = {".py": python_refs, ".rs": rust_refs}.get(Path(path).suffix, grep_refs)
        hits = find(path, source, names)
        seen = set()
        for name, ref in hits:
            key = (name, ref.line, ref.kind)
            if key not in seen:
                seen.add(key)
                result[name].append(ref)
    for refs in result.values():
        refs.sort(key=lambda r: (r.file, r.line))
    return result


def changed_ranges(hunks: list) -> dict:
    """{file: set of new-file line numbers covered by a hunk}."""
    ranges = {}
    for h in hunks:
        if h.kind in ("text", "untracked") and h.new_len:
            ranges.setdefault(h.file, set()).update(range(h.new_start, h.new_start + h.new_len))
    return ranges


def inside(ref: Ref, ranges: dict) -> bool:
    return ref.line in ranges.get(ref.file, ())


def added_lines(h) -> set:
    lines, number = set(), h.new_start
    for line in h.lines:
        if line.startswith("+"):
            lines.add(number)
            number += 1
        elif line.startswith(" "):
            number += 1
    return lines


def removed_lines(h) -> set:
    lines, number = set(), h.old_start
    for line in h.lines:
        if line.startswith("-"):
            lines.add(number)
            number += 1
        elif line.startswith(" "):
            number += 1
    return lines


def python_names_in_lines(source: str, lines: set) -> dict:
    """{name: why} for names defined, assigned, or (constants/keys) read on these lines."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return {}
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.lineno in lines:
                found.setdefault(node.name, "defined in the diff")
            elif lines & set(range(node.lineno, node.end_lineno + 1)):
                found.setdefault(node.name, "body changed in the diff")
    containers = [tree] + [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
    for container in containers:
        for stmt in container.body:
            if (
                isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign))
                and stmt.lineno in lines
            ):
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                for target in targets:
                    for node in ast.walk(target):
                        if isinstance(node, ast.Name):
                            found[node.id] = "assigned in the diff"
    for node in ast.walk(tree):
        line = getattr(node, "lineno", None)
        if line not in lines:
            continue
        if isinstance(node, ast.Name) and is_constant_name(node.id):
            found.setdefault(node.id, "constant read in the diff")
        key = string_key(node)
        if key and key.isidentifier():
            found.setdefault(key, "config key used in the diff")
    return found


NAME_FINDERS = {".py": python_names_in_lines, ".rs": rust.names_in_lines}


def changed_names(root: Path, hunks: list, base: str) -> dict:
    """{name: [why, ...]} for every name defined or changed in the diff."""
    names = {}
    by_file = {}
    for h in hunks:
        if h.kind in ("text", "untracked") and Path(h.file).suffix in NAME_FINDERS:
            by_file.setdefault(h.file, []).append(h)
    _, target = hk.resolve_base(root, base)
    for path, file_hunks in sorted(by_file.items()):
        added = set().union(*(added_lines(h) for h in file_hunks))
        removed = set().union(*(removed_lines(h) for h in file_hunks))
        names_in_lines = NAME_FINDERS[Path(path).suffix]
        now_there = {}
        if added and (root / path).is_file():
            source = hk.decode((root / path).read_bytes())
            now_there = names_in_lines(source, added)
            for name, why in now_there.items():
                names.setdefault(name, []).append(f"{why} ({path})")
        if removed:
            old = hk.old_source(root, target, file_hunks[0].old_file or path)
            for name, why in names_in_lines(old or "", removed).items():
                # A line that still reads the name must not hide that its definition is gone.
                still_there = now_there.get(name, "").startswith(("defined", "assigned", "body"))
                if why.startswith(("defined", "assigned")) and not still_there:
                    names.setdefault(name, []).append(f"removed in the diff ({path})")
    return names


def is_foreign_constant(whys: list, refs: list) -> bool:
    """A constant the diff only reads and the repo doesn't define, like ExitCode::SUCCESS.

    A text match in a source file means that file didn't parse, so it may hold the definition.
    """
    if not all(why.startswith("constant read") for why in whys):
        return False
    return not any(
        r.kind in ("def", "assign") or (r.kind == "text" and Path(r.file).suffix in NAME_FINDERS)
        for r in refs
    )


def shared_value_flag(name: str, refs: list) -> str | None:
    """Flag a constant or config key read in 2+ different functions or modules."""
    readers = sorted({r.reader() for r in refs if r.kind in READ_KINDS and r.kind != "import"})
    if len(readers) < 2:
        return None
    files = {f for f, _ in readers}
    lines = [f"SHARED VALUE: {name} is read in {len(readers)} places across {len(files)} file(s):"]
    for file, scope in readers:
        lines.append(f"    {file} · {scope}")
    lines.append(
        "    Every reader gets the same value. Does any of them need it to differ,\n"
        "    or to be independent of the others?"
    )
    return "\n".join(lines)


def is_shared_candidate(name: str, refs: list) -> bool:
    module_assign = any(r.kind == "assign" and r.scope == "<module>" for r in refs)
    return is_constant_name(name) or module_assign or any(r.kind == "key" for r in refs)


def format_ref(r: Ref) -> str:
    scope = f"  {r.scope}" if r.scope else ""
    return f"    {r.file}:{r.line}  {r.kind}{scope}  | {r.text}"


def format_outside(name: str, refs: list) -> list:
    """Lines for one name in --changed. Many text matches (a name like `main`) are counted."""
    text = [r for r in refs if r.kind == "text"]
    if len(text) <= MAX_TEXT_REFS:
        return [format_ref(r) for r in refs]
    files = len({r.file for r in text})
    count = f"    text: {len(text)} matches in {files} file{'s' if files > 1 else ''}"
    hint = f"(refs.py {name} --outside-diff lists them)"
    return [format_ref(r) for r in refs if r.kind != "text"] + [f"{count} {hint}"]


def cmd_name(root: Path, name: str, outside_diff: bool) -> int:
    refs = find_refs(root, {name})[name]
    ranges = {}
    if outside_diff:
        base, exclude = review.active_scope(root)
        ranges = changed_ranges(hk.collect_hunks(root, base, exclude))
    shown = [r for r in refs if not inside(r, ranges)] if outside_diff else refs
    where = " outside the diff" if outside_diff else ""
    how = "ast for .py, scanner for .rs, word grep elsewhere"
    print(f"References to {name}{where}: {len(shown)} ({how})")
    for r in shown:
        print(format_ref(r))
    if is_shared_candidate(name, refs):
        flag = shared_value_flag(name, refs)
        if flag:
            print(flag)
    return 0


def cmd_changed(root: Path) -> int:
    base, exclude = review.active_scope(root)
    hunks = hk.collect_hunks(root, base, exclude)
    names = changed_names(root, hunks, base)
    if not names:
        print("No Python or Rust names defined or changed in the diff.")
        return 0
    refs = find_refs(root, set(names))
    ranges = changed_ranges(hunks)
    foreign = {name for name in names if is_foreign_constant(names[name], refs[name])}
    print("Names defined or changed in the diff, with references outside it:\n")
    for name in sorted(set(names) - foreign):
        whys = "; ".join(sorted(set(names[name])))
        outside_refs = [r for r in refs[name] if not inside(r, ranges)]
        print(f"{name}  ({whys})")
        if outside_refs:
            print("\n".join(format_outside(name, outside_refs)))
        else:
            print("    no references outside the diff")
        if is_shared_candidate(name, refs[name]):
            flag = shared_value_flag(name, refs[name])
            if flag:
                print("  " + flag.replace("\n", "\n  "))
        print()
    if foreign:
        print("Read in the diff but not defined in this repo: " + ", ".join(sorted(foreign)))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="refs.py", description=__doc__.split("\n\n")[0])
    parser.add_argument("name", nargs="?")
    parser.add_argument("--outside-diff", action="store_true")
    parser.add_argument("--changed", action="store_true")
    args = parser.parse_args(argv)
    if bool(args.name) == bool(args.changed):
        parser.error("give a NAME or --changed")
    try:
        root = hk.repo_root(Path.cwd())
        if args.changed:
            return cmd_changed(root)
        return cmd_name(root, args.name, args.outside_diff)
    except review.ReviewError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.code
    except hk.GitError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
