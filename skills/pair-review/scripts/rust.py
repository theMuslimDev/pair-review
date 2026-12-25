"""A small Rust scanner for pair-review: items, scopes and names, without a compiler.

The standard library can't parse Rust, so this tokenizes it (comments, strings, chars and
lifetimes are told apart) and finds items by matching delimiters. It knows names, not
types: two methods both called `new` look the same, and macros are not expanded.

`scan` returns None when the delimiters don't balance; callers then fall back to what they
do for any other text file.

Standard library only; Python 3.9+.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

TOKEN = re.compile(
    r"""
      (?P<space>\s+)
    | (?P<line>//[^\n]*)
    | (?P<block>/\*)
    | (?P<raw>(?:b|c)?r(?P<hashes>\#*)"(?P<rawbody>.*?)"(?P=hashes))
    | (?P<str>(?:b|c)?"(?P<strbody>(?:\\.|[^"\\])*)")
    | (?P<char>b?'(?:\\(?:x[0-9a-fA-F]{2}|u\{[^}]*\}|.)|[^\\'\n])')
    | (?P<life>'[^\W\d]\w*)
    | (?P<ident>(?:r\#)?[^\W\d]\w*)
    | (?P<num>\d\w*(?:\.\d\w*)?)
    | (?P<punct><<=|>>=|\.\.=|->|=>|==|!=|<=|>=|::|[-+*/%^&|]=|.)
    """,
    re.VERBOSE | re.DOTALL,
)
BLOCK_EDGE = re.compile(r"/\*|\*/")
CLOSER = {"(": ")", "[": "]", "{": "}"}
MODIFIERS = {"pub", "const", "async", "unsafe", "safe", "extern", "default", "auto"}
ITEM_WORDS = {"fn", "struct", "enum", "union", "trait", "mod", "type", "impl", "macro_rules"}
VALUE_WORDS = {"const", "static"}
# What can come before an item. Tells `const X` from `*const T` and `<const N: usize>`, and an
# impl block from an `impl Trait` type.
ITEM_POSITION = {None, ";", "{", "}", "]", ")"} | MODIFIERS
PRIMITIVES = {f"{sign}{bits}" for sign in "iu" for bits in (8, 16, 32, 64, 128, "size")}
PRIMITIVES |= {"f32", "f64", "char"}
KEY_CALLS = {"get", "get_mut", "remove", "contains_key", "var", "var_os"}
FORMAT_ARG = re.compile(r"(?<!\{)(?:\{\{)*\{([^\W\d]\w*)(?=[:}])")


@dataclass
class Token:
    kind: str  # ident | str | char | life | num | punct
    text: str  # identifiers without r#, strings without quotes
    line: int
    start: int  # offsets into the source
    end: int


@dataclass
class Item:
    kind: str  # fn | struct | enum | union | trait | mod | type | impl | macro_rules | const...
    name: str  # for an impl block, the self type without generics
    name_at: int  # token index of the name (of `impl` for an impl block)
    name_line: int
    first_line: int  # including attributes and doc comments
    code_line: int  # including attributes only
    last_line: int
    body: tuple | None  # token indices of the braces
    label: str = ""
    path: str = ""  # prefix for the items inside
    in_fn: bool = False


@dataclass
class Scan:
    tokens: list
    pairs: dict  # delimiter token index -> index of its partner
    items: list
    imports: set  # token indices inside `use` declarations
    members: set  # token indices of struct fields and enum variants where they are declared


def tokenize(source: str) -> tuple | None:
    """([Token], {line numbers of outer doc comments}), or None for an unterminated literal."""
    tokens, docs = [], set()
    pos, line = 0, 1
    if source.startswith("#!") and not re.match(r"#!\s*\[", source):
        pos = len(source.split("\n", 1)[0])  # a shebang line
    while pos < len(source):
        match = TOKEN.match(source, pos)
        kind, end = match.lastgroup, match.end()
        for name in ("raw", "str"):  # lastgroup may name an inner group
            if match.group(name) is not None:
                kind = name
        text = match.group()
        if kind == "block":
            depth, end = 1, pos + 2
            while depth:
                edge = BLOCK_EDGE.search(source, end)
                if edge is None:
                    return None
                depth += 1 if edge.group() == "/*" else -1
                end = edge.end()
            text = source[pos:end]
            if re.match(r"/\*\*[^*/]", text):
                docs.update(range(line, line + text.count("\n") + 1))
        elif kind == "line":
            if re.match(r"///(?!/)", text):
                docs.add(line)
        elif kind == "raw":
            tokens.append(Token("str", match.group("rawbody"), line, pos, end))
        elif kind == "str":
            tokens.append(Token("str", match.group("strbody"), line, pos, end))
        elif kind != "space":
            if text == '"':
                return None
            if kind == "ident" and text.startswith("r#"):
                text = text[2:]
            tokens.append(Token(kind, text, line, pos, end))
        line += source.count("\n", pos, end)
        pos = end
    return tokens, docs


def match_delimiters(tokens: list) -> dict | None:
    pairs, stack = {}, []
    for i, token in enumerate(tokens):
        if token.kind != "punct":
            continue
        if token.text in CLOSER:
            stack.append(i)
        elif token.text in CLOSER.values():
            if not stack or CLOSER[tokens[stack[-1]].text] != token.text:
                return None
            opener = stack.pop()
            pairs[opener], pairs[i] = i, opener
    return None if stack else pairs


def text_at(tokens: list, i: int) -> str | None:
    """The token's text, or None out of range. A literal never looks like code."""
    if not 0 <= i < len(tokens):
        return None
    return tokens[i].text if tokens[i].kind in ("ident", "punct") else ""


def item_start(tokens: list, pairs: dict, i: int) -> int:
    """Walk back from an item's keyword over its modifiers and attributes."""
    while i > 0:
        before = text_at(tokens, i - 1)
        if before in MODIFIERS:
            i -= 1
        elif tokens[i - 1].kind == "str" and text_at(tokens, i - 2) == "extern":
            i -= 2
        elif before == ")" and text_at(tokens, pairs[i - 1] - 1) == "pub":
            i = pairs[i - 1] - 1
        elif before == "]" and text_at(tokens, pairs[i - 1] - 1) == "#":
            i = pairs[i - 1] - 1
        else:
            break
    return i


def item_end(tokens: list, pairs: dict, i: int, is_value: bool) -> tuple:
    """(last token index, body braces or None) of the item whose header continues at i."""
    angle = 0
    while i < len(tokens):
        text = text_at(tokens, i)
        if text == ";":
            return i, None
        if text in CLOSER.values():  # the end of the enclosing block or macro call
            return i - 1, None
        if text in CLOSER:
            if text == "{" and not is_value and angle == 0:
                return pairs[i], (i, pairs[i])
            i = pairs[i]  # a group inside the header, or Foo<{ N + 1 }>
        elif text == "<":
            angle += 1
        elif text == ">":
            angle = max(0, angle - 1)
        i += 1
    return len(tokens) - 1, None


def impl_names(source: str, tokens: list, i: int, end: int) -> tuple:
    """(self type without generics, trait or "") for the impl keyword at i, body at end."""
    i += 1
    angle = 0
    start, split = i, None
    for j in range(i, end):
        text = text_at(tokens, j)
        if text == "<":
            angle += 1
        elif text == ">":
            angle -= 1
            if angle == 0 and text_at(tokens, i) == "<" and start == i:
                start = j + 1  # past the impl's own generics
        elif angle == 0 and text == "for" and text_at(tokens, j + 1) != "<":
            split = j
        elif angle == 0 and text == "where":
            end = j
            break

    def piece(a: int, b: int) -> str:
        return " ".join(source[tokens[a].start : tokens[b - 1].end].split()) if a < b else ""

    trait = piece(start, split) if split is not None else ""
    self_type = piece(split + 1 if split is not None else start, end)
    return self_type.split("<")[0].strip() or self_type, trait


def find_items(source: str, tokens: list, pairs: dict, docs: set) -> list:
    items = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        word = token.text if token.kind == "ident" else None
        before = text_at(tokens, i - 1)
        name_at = i + 1
        if word in VALUE_WORDS:
            if text_at(tokens, name_at) in ("mut", "ref"):  # static mut X; lazy_static's ref
                name_at += 1
            valid = before in ITEM_POSITION and text_at(tokens, name_at + 1) in (":", "=")
        elif word == "macro_rules":
            name_at = i + 2
            valid = text_at(tokens, i + 1) == "!"
        elif word == "impl":
            name_at = i
            valid = before in ITEM_POSITION
        elif word == "union":
            valid = before in ITEM_POSITION and text_at(tokens, i + 2) in ("{", "<", "where")
        else:
            valid = word in ITEM_WORDS
        if not valid or name_at >= len(tokens) or tokens[name_at].kind != "ident":
            i += 1
            continue
        if word == "macro_rules" and name_at + 1 in pairs:
            last = pairs[name_at + 1]
            body = (name_at + 1, last)
        else:
            is_value = word in VALUE_WORDS or word == "type"
            last, body = item_end(tokens, pairs, name_at + 1, is_value)
        code_line = tokens[item_start(tokens, pairs, i)].line
        first = code_line
        while first - 1 in docs:
            first -= 1
        item = Item(
            word, tokens[name_at].text, name_at, tokens[name_at].line, first, code_line, 0, body
        )
        last_token = tokens[last]
        item.last_line = last_token.line + source.count("\n", last_token.start, last_token.end)
        if word == "impl":
            if body is None:
                i += 1
                continue
            item.name, trait = impl_names(source, tokens, i, body[0])
            item.path = f"<{item.name} as {trait}>" if trait else item.name
            item.label = f"impl {trait} for {item.name}" if trait else f"impl {item.name}"
        items.append(item)
        i = last + 1 if word == "macro_rules" else name_at + 1
    name_scopes(items)
    return items


def name_scopes(items: list) -> None:
    """Fill in each item's label and path from the items around it."""
    around = []
    for item in items:  # in source order, so an outer item comes before what it contains
        while around and around[-1].body[1] < item.name_at:
            around.pop()
        prefix = f"{around[-1].path}::" if around else ""
        item.in_fn = any(outer.kind == "fn" for outer in around)
        if item.kind != "impl":
            item.path = prefix + item.name
            item.label = f"{item.kind} {item.path}"
        if item.body:
            around.append(item)


def find_members(tokens: list, pairs: dict, items: list) -> set:
    members = set()
    for item in items:
        if item.kind not in ("struct", "union", "enum") or not item.body:
            continue
        i, close = item.body[0] + 1, item.body[1]
        while i < close:
            if i in pairs:
                i = pairs[i] + 1
                continue
            before = text_at(tokens, i - 1)
            if tokens[i].kind == "ident" and before in ("{", ",", "]", "pub", ")"):
                if item.kind == "enum" or text_at(tokens, i + 1) == ":":
                    members.add(i)
            i += 1
    return members


def find_imports(tokens: list) -> set:
    imports = set()
    i = 0
    while i < len(tokens):
        is_use = tokens[i].kind == "ident" and tokens[i].text == "use"
        is_crate = text_at(tokens, i) == "extern" and text_at(tokens, i + 1) == "crate"
        if (is_use and text_at(tokens, i - 1) in ITEM_POSITION) or is_crate:
            while i < len(tokens) and text_at(tokens, i) != ";":
                imports.add(i)
                i += 1
        i += 1
    return imports


def scan(source: str) -> Scan | None:
    result = tokenize(source)
    if result is None:
        return None
    tokens, docs = result
    pairs = match_delimiters(tokens)
    if pairs is None:
        return None
    items = find_items(source, tokens, pairs, docs)
    members = find_members(tokens, pairs, items)
    return Scan(tokens, pairs, items, find_imports(tokens), members)


def item_scopes(scanned: Scan) -> list:
    return [
        (item.first_line, item.last_line, item.label)
        for item in scanned.items
        if item.kind not in VALUE_WORDS and item.kind != "type"
    ]


def scopes(source: str) -> list | None:
    """Return [(first_line, last_line, label)] for every item with a body, or None.

    Labels look like "fn area", "fn Model::fit", "fn <Model as Display>::fmt" or
    "impl Model". first_line includes attributes and doc comments.
    """
    scanned = scan(source)
    return item_scopes(scanned) if scanned else None


def chunk_starts(source: str) -> set:
    """0-based first lines of items, except those inside a function: where to split a file."""
    scanned = scan(source)
    return {i.first_line - 1 for i in scanned.items if not i.in_fn} if scanned else set()


def occurrences(scanned: Scan) -> list:
    """[(name, line, kind)] for every name used in code: def, assign, read, import,
    keyword (a field in a struct literal or pattern) or key (a string key)."""
    tokens = scanned.tokens
    out = []
    defined = {}
    for item in scanned.items:
        if item.kind != "impl":
            defined[item.name_at] = "assign" if item.kind in VALUE_WORDS else "def"
    for i in scanned.members:
        defined[i] = "def"
    groups = []  # open delimiters
    binding = False  # inside the pattern of a `let` or `for`
    for i, token in enumerate(tokens):
        if i in scanned.pairs:
            if token.text in CLOSER:
                groups.append(i)
            else:
                groups.pop()
            continue
        before, after = text_at(tokens, i - 1), text_at(tokens, i + 1)
        if token.kind == "str":
            if is_key(tokens, i):
                out.append((token.text, token.line, "key"))
            if groups and text_at(tokens, groups[-1] - 1) == "!":  # println!("{SEED}")
                for match in FORMAT_ARG.finditer(token.text):
                    line = token.line + token.text.count("\n", 0, match.start())
                    out.append((match.group(1), line, "read"))
            continue
        if token.kind != "ident":
            if token.text in ("=", ";", ":", "<"):
                binding = False
            continue
        if token.text in ("let", "for", "in"):
            binding = token.text != "in"
            continue
        if before == "::" and text_at(tokens, i - 2) in PRIMITIVES:
            continue  # u32::MAX is not this repo's MAX
        opener = text_at(tokens, groups[-1]) if groups else None
        if i in defined:
            kind = defined[i]
        elif i in scanned.imports:
            kind = "import"
        elif after == ":" and before in ("{", ",", "(", "mut"):
            kind = "keyword" if opener == "{" and before != "mut" else "assign"
        elif after == "=" and before not in ("<", ",", "("):
            kind = "read" if ends_type(tokens, i) else "assign"
        elif after and len(after) > 1 and after[0] in "+-*/%^&|<>" and after[-1] == "=":
            kind = "read" if after in ("<=", ">=") else "assign"
        elif binding and token.text[0].islower() and after not in ("::", "(", "{"):
            kind = "assign"
        else:
            kind = "read"
        out.append((token.text, token.line, kind))
    return out


def ends_type(tokens: list, i: int) -> bool:
    """Whether the name at i, just before an `=`, ends a type: `let x: &a::Limits = ...`.

    Assignment targets have the same shape without the colon: `a::LIMIT = 3`, `*x = 3`.
    """
    while text_at(tokens, i - 1) == "::":
        if text_at(tokens, i - 2) == ">":  # Vec<T>::Item
            return True
        if i < 2 or tokens[i - 2].kind != "ident":  # a leading ::, as in ::a::Limits
            i -= 1
            break
        i -= 2
    i -= 1
    while i >= 0 and (
        tokens[i].kind == "life"
        or text_at(tokens, i) in ("&", "*", "$", "mut", "const", "dyn", "impl")
    ):
        i -= 1
    return text_at(tokens, i) in (":", "->", "+")


def is_key(tokens: list, i: int) -> bool:
    """A string used as a key: cfg["seed"], map.get("seed"), env::var("SEED")."""
    before, after = text_at(tokens, i - 1), text_at(tokens, i + 1)
    if before == "[" and after == "]":
        previous = tokens[i - 2] if i > 1 else None
        return previous is not None and (previous.kind == "ident" or previous.text in (")", "]"))
    return before == "(" and text_at(tokens, i - 2) in KEY_CALLS


def names_in_lines(source: str, lines: set) -> dict:
    """{name: why} for names defined, assigned, or (constants/keys) read on these lines."""
    scanned = scan(source)
    if scanned is None:
        return {}
    found = {}
    for item in scanned.items:
        touched = any(n in lines for n in range(item.code_line, item.last_line + 1))
        if item.kind == "impl":
            continue
        if item.kind in VALUE_WORDS:
            if touched and item.name != "_":
                found[item.name] = "assigned in the diff"
        elif item.name_line in lines:
            found[item.name] = "defined in the diff"
        elif touched and item.kind != "mod":  # a module changes whenever anything in it does
            found.setdefault(item.name, "body changed in the diff")
    for i in scanned.members:
        if scanned.tokens[i].line in lines:
            found.setdefault(scanned.tokens[i].text, "defined in the diff")
    for name, line, kind in occurrences(scanned):
        if line not in lines:
            continue
        # One capital letter is almost always a type parameter.
        if kind == "read" and len(name) > 1 and name.isupper():
            found.setdefault(name, "constant read in the diff")
        elif kind == "key" and name.isidentifier():
            found.setdefault(name, "config key used in the diff")
    return found
