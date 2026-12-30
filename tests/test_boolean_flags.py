"""Boolean synthesis from consecutive conditional writes to a local flag."""

import pytest
from pycparser import c_ast

from conftest import behaves, steady
from wayward_eagle import c
from wayward_eagle.c import passes


@pytest.mark.parametrize(
    "body",
    [
        "int flag=0; if(a) flag=1; if(b) flag=1;",
        "int flag; flag=1; if(a){flag=0;} if(b){flag=0;}",
    ],
    ids=["set", "clear"],
)
def test_boolean_result(tmp_path, body):
    """Both polarities yield exactly zero or one even for non-Boolean inputs."""
    got = behaves(tmp_path, "void f(int a,int b){" + body + "w(flag);}", "f(p,q)")
    unit = c.load_source(got)
    result = next(fd.body for fd in unit.functions if fd.decl.name == "f")
    assert c.cognitive(result) == 1
    assert not any(isinstance(node, c_ast.If) for node in c.walk(result))
    assert c.reduce_unit(unit, functions={"f"}) == got


def test_commented_predicates(tmp_path):
    """Retain each explanation when several nested checks become one expression."""
    src = """
    void f(int a,int b) {
        unsigned flag;
        if (k) {
            flag = 0;
            if (a == 1 && b < 2) {
                /* first pair */
                flag = 1;
            }
            /* second pair */
            if (a == 2 && b == 3) { flag = 1; }
            if (!a) { flag = 1; }
            w(flag);
        }
    }"""
    got = behaves(tmp_path, src, "f(p,q)")
    unit = c.load_source(got)
    body = next(fd.body for fd in unit.functions if fd.decl.name == "f")
    assert sum(isinstance(node, c_ast.If) for node in c.walk(body)) == 1
    assert got.count("/* first pair */") == got.count("/* second pair */") == 1
    assert c.reduce_unit(unit, functions={"f"}) == got


@pytest.mark.parametrize(
    "setup,second",
    [
        ("int flag=0;", "g()"),
        ("int flag=0;", "k++"),
        ("int flag=0;", "(k=q)"),
        ("int flag=0;", "flag || q"),
        ("int flag=0;", "volatile_input"),
        ("int flag=0;", "atomic_input"),
        ("_Atomic int flag=0;", "q"),
        ("static int flag=0;", "q"),
        ("int flag=0;", "CHECK(q)"),
    ],
)
def test_unsafe_fold(cc, setup, second):
    """Reject observable, dependent or macro-expanded tests and shared destinations."""
    unit = cc.unit(
        "#define CHECK(v) (v)\n"
        "volatile int volatile_input; _Atomic int atomic_input;"
        "void f(void){ /* keep */ " + setup + f" if(p) flag=1; if({second}) flag=1; w(flag);}}"
    )
    assert c.reduce_unit(unit) == unit.text.decode()


def test_escaped_flag(cc):
    """The second test can observe the first store through a pointer."""
    unit = cc.unit(
        "void f(void){ /* keep */ int flag; int *alias=&flag;"
        "flag=0; if(p) flag=1; if(*alias || q) flag=1; w(flag);}"
    )
    assert c.reduce_unit(unit) == unit.text.decode()


def test_volatile_accesses(tmp_path):
    """Every volatile assignment and read must still occur in order."""
    src = """void f(void) { /* keep */
        volatile int flag=0;
        if(p) flag=1;
        if(q) flag=1;
        w(flag);
    }"""
    assert src in steady(tmp_path, src)


def test_preprocessing_boundary(cc):
    """A conditional compilation region cannot be folded into its predecessor."""
    unit = cc.unit(
        "void f(void){ /* keep */ int flag=0; if(p) flag=1;\n"
        "#if 1\nif(q) flag=1;\n#endif\nw(flag);}"
    )
    assert c.reduce_unit(unit) == unit.text.decode()


def test_member_tests(tmp_path):
    """Member reads and enum comparisons survive a fold alongside an error guard."""
    src = """
    enum mode { A, B };
    struct options { int limit; enum mode mode; };
    void f(int a, int b) {
        struct options opts = {a, b ? A : B};
        const struct options *ptr = &opts;
        int err = 0;
        unsigned flag = 0;
        if (ptr->mode == A && opts.limit > 0) {
            // enable for A
            flag = 1;
        }
        if (opts.limit == 0) flag = 1;
        if (flag) { err=g(); if(err) goto done; }
        w(flag);
        done: w(err);
    }"""
    with passes.profile() as stats:
        got = behaves(tmp_path, src, "f(p,q)")
    assert stats["boolean_flags"]["edits"] == stats["error_guards"]["edits"] == 1
    assert got.count("// enable for A") == 1
    assert "||" in got and "if(err) goto done;" in got
    assert c.reduce_unit(c.load_source(got), functions={"f"}) == got


@pytest.mark.parametrize(
    "body",
    [
        "int flag=0; if(p) flag=1; if(q) flag=0;",
        "int flag=0; if(p) flag=1; if(q) flag=2;",
        "int flag=0; if(p) flag=1; if(q) flag=1; else flag=0;",
        "int flag=0; if(p) flag=1; if(q) k=1;",
        "int flag=0; if(p) flag=1; if(q){w(q); flag=1;}",
        "int flag=0; if(p) flag=1; if(q > 0.5) flag=1;",
        "int flag=0; if(p) flag=1; if(opts.limit) flag=1;",
        "int flag=0, other=g(); if(p) flag=1; if(q) flag=1; w(other);",
        "int flag=0; if(p) flag=1; if(q) {int flag=0; flag=1; w(flag);}",
    ],
)
def test_incompatible_runs(cc, body):
    """Keep distinct stores, effects, scopes and floating point evaluations intact."""
    unit = cc.unit(
        "struct {volatile int limit;} opts;" "void f(void){ /* keep */ " + body + " w(flag);}"
    )
    assert "if(p) flag=1;" in c.reduce_unit(unit)
