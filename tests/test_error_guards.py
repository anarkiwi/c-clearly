"""Path-sensitive lifting of checks after conditional error assignments."""

import pytest
from pycparser import c_ast

from conftest import behaves, steady
from wayward_eagle import c


def test_successive_checks(tmp_path):
    """The first false edge and both paths through each operation imply success."""
    src = """
    void f(int n) { /* keep */
        int err=q;
        if(err) goto fail;
        if(n) {
            err=g();
            if(err) goto fail;
        }
        if(c1) {
            err=g();
            if(err) goto fail;
        }
        w(7);
        fail: w(err);
    }"""
    got = behaves(tmp_path, src, "f(p)")
    result = c.load_source(got)
    body = next(f.body for f in result.functions if f.decl.name == "f")
    checks = [
        st
        for st in c.statements(body)
        if isinstance(st, c_ast.If) and isinstance(st.iftrue, c_ast.Goto)
    ]
    assert len(checks) == 3 and c.cognitive(body) == 5
    assert got.count("/* keep */") == 1
    assert c.reduce_unit(result, functions={"f"}) == got


def test_initial_success(tmp_path):
    """Zero initialization protects the skipped path, including a skipped call."""
    src = """void f(int n){ /* keep */
        int err=0;
        if(n){err=g(); if(err) goto fail;}
        w(1);
        fail: w(err);
    }"""
    got = behaves(tmp_path, src, "f(p)")
    body = next(f.body for f in c.load_source(got).functions if f.decl.name == "f")
    assert c.cognitive(body) == 2


@pytest.mark.parametrize(
    "setup,condition",
    [
        ("int err=1;", "n"),
        ("int err=q;", "n"),
        ("int err=0; int *alias=&err; *alias=q;", "n"),
        ("int err=0;", "c0 && (err=g(), n)"),
        ("int err=q; if(k) goto work; if(err) goto fail; work: w(2);", "n"),
        ("int err=q; {int err=0; w(err);}", "n"),
    ],
    ids=["nonzero", "unknown", "alias", "condition-write", "goto-bypass", "shadow"],
)
def test_unproved_bypass(cc, setup, condition):
    """A skipped operation must not introduce a new jump on a stale error."""
    unit = cc.unit(
        "void f(int n){ /* keep */"
        + setup
        + f"if({condition}){{err=g(); if(err) goto fail;}} w(1); fail: w(err);}}"
    )
    assert "err=g(); if(err) goto fail;}" in c.reduce_unit(unit)


def test_loop_backedge(cc):
    """Zero on first entry does not hold after a loop-carried assignment."""
    unit = cc.unit(
        "void f(int n){ /* keep */ int err=0;"
        "for(int i=0;i<2;i++){if(n){err=g(); if(err) goto fail;} err=q;}"
        "w(1); fail: w(err);}"
    )
    assert "err=g(); if(err) goto fail;}" in c.reduce_unit(unit)


def test_volatile_check(tmp_path):
    """A zero volatile object still cannot be read on the skipped path."""
    src = """void f(int n){ /* keep */
        volatile int err=0;
        if(n){err=g(); if(err) goto fail;}
        w(1);
        fail: w(err);
    }"""
    assert src in steady(tmp_path, src, "f(p)")


def test_macro_guard(cc):
    """A guarded jump spelled by an invocation stays inside its block."""
    unit = cc.unit(
        "#define CHECK(e) if(e) goto fail\n"
        "void f(int n){ /* keep */ int err=0;"
        "if(n){err=g(); CHECK(err);} w(1); fail: w(err);}"
    )
    assert c.reduce_unit(unit) == unit.text.decode()


def test_whole_function(cc):
    """The lifted check also reaches whole-function reduction."""
    unit = cc.unit(
        "void f(int n){int err=0; if(n){err=g(); if(err) goto fail;} w(1); fail: w(err);}"
    )
    got = c.reduce_unit(unit)
    reduced = c.load_source(got)
    body = next(fd.body for fd in reduced.functions if fd.decl.name == "f")
    assert sum(isinstance(node, c_ast.If) for node in c.statements(body)) == 2
    assert c.reduce_unit(reduced) == got


def test_new_read(cc):
    """The initializer becomes live on the bypass path in the selected function."""
    body = "(int n){ /* keep */ int err=0; if(n){err=g(); if(err) goto fail;} w(1); fail: w(3);}"
    unit = cc.unit("void f" + body + "\nvoid h" + body)
    got = c.reduce_unit(unit, functions={"f"})
    assert "void h" + body in got
    assert got.count("int err=0;") == 2
    assert got.count("if(err) goto fail;}") == 1


def test_returns_twice(cc):
    """A nonlocal return can bypass the modeled control flow."""
    unit = cc.unit(
        "int jump(void) __attribute__((returns_twice));"
        "void f(int n){ /* keep */ int err=0; jump();"
        "if(n){err=g(); if(err) goto fail;} w(1); fail: w(err);}"
    )
    assert "err=g(); if(err) goto fail;}" in c.reduce_unit(unit)


def test_directive(cc):
    """A check cannot move out of its conditional compilation region."""
    unit = cc.unit(
        "void f(int n){ /* keep */ int err=0; if(n){err=g();\n"
        "#if 1\nif(err) goto fail;\n#endif\n} w(1); fail: w(err);}"
    )
    assert c.reduce_unit(unit) == unit.text.decode()
