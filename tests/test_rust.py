"""Tests for Rust support: the scanner in rust.py, and its use in hunks, show and refs."""

import hunks as hk
import pytest
import refs
import review
import rust

MODEL = """\
use std::fmt;

/// Upper bound { on retries.
pub const MAX_RETRIES: u32 = 3;

/// A model.
#[derive(Debug)]
pub struct Model<T> {
    pub seed: u64,
    items: Vec<T>,
}

impl<T: Clone> Model<T> {
    pub fn fit<'a>(&'a self, c: char) -> [u8; 2] {
        let brace = '{'; // }
        let raw = r#"} " {"#;
        /* } /* nested } */ */
        [b'}', 0]
    }
}

impl<T> fmt::Display for Model<T>
where
    T: Clone,
{
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}", MAX_RETRIES)
    }
}

mod tests {
    #[test]
    fn works() {}
}
"""


def labels(source):
    return {label: (first, last) for first, last, label in rust.scopes(source)}


def reads(source):
    return [(n, line, kind) for n, line, kind in rust.occurrences(rust.scan(source))]


def test_scopes_survive_braces_in_strings_chars_and_comments():
    assert labels(MODEL) == {
        "struct Model": (6, 11),
        "impl Model": (13, 20),
        "fn Model::fit": (14, 19),
        "impl fmt::Display for Model": (22, 29),
        "fn <Model as fmt::Display>::fmt": (26, 28),
        "mod tests": (31, 34),
        "fn tests::works": (32, 33),
    }


@pytest.mark.parametrize("source", ["fn f() {", "fn f() { ) }", 'fn f() { "open }', "/* open"])
def test_unbalanced_source_is_none(source):
    assert rust.scan(source) is None
    assert rust.scopes(source) is None
    assert rust.names_in_lines(source, {1}) == {}


def test_types_that_look_like_items_are_not_items():
    source = (
        "fn f<const N: usize>(p: *const u8, g: fn(u8) -> u8) -> impl Fn(u8) -> Foo<{ N + 1 }> {\n"
        "    todo!()\n"
        "}\n"
    )
    assert [item.label for item in rust.scan(source).items] == ["fn f"]


def test_occurrence_kinds():
    source = (
        "use crate::config::SEED;\n"
        "fn f(map: &Map) -> Config {\n"
        "    // SEED in a comment\n"
        '    println!("{SEED:?} {{LITERAL}}");\n'
        '    map.get("seed");\n'
        "    let seed = SEED;\n"
        "    let top = u32::MAX;\n"
        "    Config { seed: 3 }\n"
        "}\n"
    )
    found = reads(source)
    assert [r for r in found if r[0] == "SEED"] == [
        ("SEED", 1, "import"),
        ("SEED", 4, "read"),
        ("SEED", 6, "read"),
    ]
    assert [r for r in found if r[0] == "seed"] == [
        ("seed", 5, "key"),
        ("seed", 6, "assign"),
        ("seed", 8, "keyword"),
    ]
    assert not [r for r in found if r[0] in ("LITERAL", "MAX")]


@pytest.mark.parametrize(
    "statement",
    [
        "const X: Limits = make();",
        "static X: a::Limits = make();",
        "let x: Limits = make();",
        "let x: a::b::Limits = make();",
        "let x: ::a::Limits = make();",
        "let x: &$crate::Limits = make();",
        "let x: &'static mut Limits = make();",
        "let x: *const Limits = make();",
        "let x: &dyn Limits = make();",
        "let f: fn(u8) -> Limits = make;",
    ],
)
def test_type_annotation_before_equals_is_a_read(statement):
    found = reads(f"fn f() {{ {statement} }}")
    assert [kind for name, _, kind in found if name == "Limits"] == ["read"]


@pytest.mark.parametrize(
    "statement",
    [
        "target = 1;",
        "*target = 1;",
        "a.target = 3;",
        "self.a[0].target = 3;",
        "module::target = 3;",
        "crate::module::target = 3;",
        "target += 1;",
        "let target = 1;",
        "let mut target: u8 = 1;",
        "match n { _ => target = 1 }",
    ],
)
def test_real_assignments_stay_assign(statement):
    found = reads(f"fn f() {{ {statement} }}")
    assert [kind for name, _, kind in found if name == "target"] == ["assign"]


def test_names_in_lines():
    assert rust.names_in_lines(MODEL, {4}) == {"MAX_RETRIES": "assigned in the diff"}
    assert rust.names_in_lines(MODEL, {9}) == {
        "Model": "body changed in the diff",
        "seed": "defined in the diff",
    }
    assert rust.names_in_lines(MODEL, {27}) == {
        "fmt": "body changed in the diff",
        "MAX_RETRIES": "constant read in the diff",
    }
    assert rust.names_in_lines(MODEL, {13}) == {}  # the type parameter T is not a constant


def test_new_file_is_split_at_methods_with_their_docs():
    method = "    /// Doc.\n    pub fn m{}(&self) {{\n" + "        step();\n\n" * 15 + "    }}\n\n"
    source = "impl Big {\n" + "".join(method.format(i) for i in range(8)) + "}\n"
    lines = source.split("\n")[:-1]
    bounds = hk.chunk_bounds("big.rs", source, len(lines))
    assert len(bounds) > 1
    assert bounds[-1][1] == len(lines)
    assert all(lines[start] == "    /// Doc." for start, _ in bounds[1:])


@pytest.fixture
def rust_repo(make_repo, monkeypatch):
    r = make_repo()
    r.write("src/config.rs", "pub const SEED: u64 = 0;\n")
    r.write("src/train.rs", "use crate::config::SEED;\n\npub fn train() -> u64 {\n    SEED\n}\n")
    r.write("src/eval.rs", "pub fn evaluate() -> u64 {\n    12345\n}\n")
    r.write("src/main.rs", "// evaluate() is slow\nfn main() {\n    eval::evaluate();\n}\n")
    r.commit_all()
    r.write("src/eval.rs", "pub fn evaluate() -> u64 {\n    crate::config::SEED\n}\n")
    monkeypatch.chdir(r.root)
    return r


def test_changed_finds_callers_and_flags_a_shared_constant(rust_repo, capsys):
    assert refs.main(["--changed"]) == 0
    out = capsys.readouterr().out
    assert "evaluate  (body changed in the diff (src/eval.rs))" in out
    assert "src/main.rs:3  read  fn main  | eval::evaluate();" in out
    assert "src/main.rs:1" not in out
    section = out.split("SEED  (")[1].split("\n\n")[0]
    assert "src/config.rs:1  assign  <module>" in section
    assert "src/train.rs:1  import  <module>" in section
    assert "SHARED VALUE: SEED is read in 2 places across 2 file(s)" in section
    assert "src/eval.rs · fn evaluate" in section and "src/train.rs · fn train" in section


def test_type_of_a_module_constant_is_not_a_shared_value(make_repo, monkeypatch, capsys):
    r = make_repo()
    r.write("src/a.rs", "pub struct Limits;\npub const DEFAULT: Limits = Limits;\n")
    r.write(
        "src/b.rs",
        "fn one(l: Limits) {}\nfn two(l: Limits) {}\nfn three() { let x: Limits = make(); }\n",
    )
    r.commit_all()
    r.write(
        "src/a.rs",
        "/// doc\npub struct Limits(u8);\npub const DEFAULT: Limits = Limits(1);\n",
    )
    monkeypatch.chdir(r.root)
    assert refs.main(["--changed"]) == 0
    out = capsys.readouterr().out
    assert "src/b.rs:3  read  fn three" in out
    assert "SHARED VALUE" not in out


def test_changed_reports_a_removed_function(rust_repo, capsys):
    rust_repo.write("src/eval.rs", "")
    refs.main(["--changed"])
    assert "evaluate  (removed in the diff (src/eval.rs))" in capsys.readouterr().out


def test_unscannable_file_falls_back_to_grep(rust_repo, capsys):
    rust_repo.write("src/train.rs", "fn broken( {\n    SEED\n")
    refs.main(["SEED"])
    assert "src/train.rs:2  text  | SEED" in capsys.readouterr().out


def test_show_function_prints_the_enclosing_fn(rust_repo, capsys):
    review.main(["init"])
    review.main(["show", "H1", "--function"])
    out = capsys.readouterr().out
    assert "src/eval.rs · fn evaluate" in out
    assert "--- fn evaluate, lines 1-3 (working tree)" in out


def test_changed_separates_std_constants_from_removed_ones(make_repo, monkeypatch, capsys):
    r = make_repo()
    r.write("a.rs", "const LIMIT: u8 = 1;\nfn a() -> u8 { LIMIT }\nfn b() {}\n")
    r.commit_all()
    r.write(
        "a.rs",
        "fn a() -> u8 { ExitCode::SUCCESS; LIMIT + 1 }\nfn b() { ExitCode::SUCCESS; }\n",
    )
    monkeypatch.chdir(r.root)
    refs.main(["--changed"])
    out = capsys.readouterr().out
    assert "LIMIT  (constant read in the diff (a.rs); removed in the diff (a.rs))" in out
    assert "Read in the diff but not defined in this repo: SUCCESS\n" in out
    assert "SHARED VALUE" not in out


def test_show_function_names_fns_when_hunk_starts_at_use_lines(make_repo, monkeypatch, capsys):
    r = make_repo()
    r.write("main.rs", "fn main() {}\n")
    r.commit_all()
    r.write("main.rs", "use std::fs;\n\nfn run() {\n    fs::x();\n}\n\nfn main() {\n    run()\n}\n")
    monkeypatch.chdir(r.root)
    review.main(["init"])
    review.main(["show", "H1", "--function", "--context", "1"])
    out = capsys.readouterr().out
    assert "    fn run, lines 3-5\n    fn main, lines 7-9\n" in out
    assert "--- fn main, lines 7-9 (working tree)" in out
