"""Factoring equivalent terminal loops with branch-specific inputs."""

import pytest
from pycparser import c_ast

from conftest import behaves, steady
from wayward_eagle import c
from wayward_eagle.c import passes


def test_partial_dispatch(tmp_path):
    """Capture each value once, including both reaching definitions and a skipped loop."""
    src = """
    #define STOP(code) { error = code; break; }
    void f(void) { /* keep */
      int i = 9, error = 0;
      if (p == 1) {
        int length = g(), item;
        if (q) item = k; else item = 7;
        for (i=0; i<length; ++i) {
          if (i==q) STOP(13);
          if(i) w(item); else w(item);
        }
      } else if (p == 2) {
        int n = g();
        for (i=0; i<n; ++i) {
          if (i==q) STOP(14); /* overflow */
          if(i) w(0); else w(0);
        }
      } else if (p == 3) {
        int n = g();
        for (i=0; i<n; ++i) {
          if (i==q) STOP(15); // third arm
          if(i) w(0); else w(0);
        }
      } else { w(8); }
      w(error); w(i);
    }"""
    got = behaves(tmp_path, src)
    unit = c.load_source(got)
    body = next(fd.body for fd in unit.functions if fd.decl.name == "f")
    assert sum(isinstance(n, c_ast.For) for n in c.walk(body)) == 1
    assert got.count("STOP(") == 2
    assert got.count("/* overflow */") == got.count("// third arm") == 1
    assert got.count("loop_item =") == 3
    assert c.reduce_unit(unit, functions={"f"}) == got


def test_complete_dispatch(tmp_path):
    """The common loop is unconditional when both arms reach it or return early."""
    src = """
    void f(void) { /* keep */
      int i;
      volatile int output=0;
      if (p) {
        if(k) return;
        for (i=0; i<q; ++i) { output += 2; }
      } else {
        w(0);
        for (i=0; i<q; ++i) { output += 4; }
      }
      w(output); w(i);
    }"""
    got = steady(tmp_path, src)
    assert got.count("output +=") == 1
    assert "run_loop" not in got


def test_identical(cc):
    """A common suffix with no varying operands needs no temporaries."""
    loop = "for(i=0;i<q;i++){w(i);}"
    unit = cc.unit("void f(void){ /* keep */ int i; if(p){x();" + loop + "}else{y();" + loop + "}}")
    got = c.reduce_unit(unit)
    assert got.count(loop) == 1 and "loop_" not in got


@pytest.mark.parametrize(
    "left",
    [
        "int value; if(k) value=1; for(i=0;i<p;i++){w(value);}",
        "volatile int value=g(); for(i=0;i<p;i++){w(value);}",
        "int value=g(); int *ptr=&value; for(i=0;i<p;i++){w(value);}",
        "int value=g(); for(i=0;i<p;i++){w(value++);}",
        "int value=g(); for(i=0;i<p;i++){w(value);} w(4);",
        "int value=g(); for(i=0;i<p;++i){w(value);}",
        "int value=g(); for(i=0;i<p;i++){w(value); if(q) goto end;}",
        "int value=g(); for(i=0;i<p;i++){w(value);}\n#if 0\nw(1);\n#endif\n",
        "int value=g(); for(i=0;i<p;i++){w(k);}",
        "static int value=0; for(i=0;i<p;i++){w(value);}",
        "int value=g(); for(i=0;i<p;i++) w(value);",
    ],
)
def test_unsafe_or_distinct(cc, left):
    """Varying data, control, storage duration and lexical boundaries prevent sharing."""
    unit = cc.unit(
        "void f(void){ /* keep */ int i; if(p){"
        + left
        + "} else {int value=q; for(i=0;i<p;i++){w(value);}} end:w(i);}"
    )
    with passes.profile() as stats:
        c.reduce_unit(unit)
    assert not stats["loop_tails"]["edits"]


def test_selected_function(cc):
    """Choosing a function cannot rewrite an identical neighbor."""
    body = "(void){ /* keep */ int i; if(p){for(i=0;i<q;i++){w(1);}}else{for(i=0;i<q;i++){w(2);}}}"
    unit = cc.unit("void f" + body + "\nvoid h" + body)
    got = c.reduce_unit(unit, functions={"f"})
    assert "void h" + body in got
    assert got.count("for(") == 3


def test_loop_local_counter(tmp_path):
    """A counter declared in the loop header remains local to the shared loop."""
    src = """void f(int a,int b){
        if(a){for(int i=0;i<b;i++){w(1);}}
        else{for(int i=0;i<b;i++){w(2);}}
    }"""
    got = behaves(tmp_path, src, "f(p,q)")
    unit = c.load_source(got)
    body = next(fd.body for fd in unit.functions if fd.decl.name == "f")
    (loop,) = [n for n in c.walk(body) if isinstance(n, c_ast.For)]
    assert isinstance(loop.init, c_ast.DeclList)
    assert c.reduce_unit(unit, functions={"f"}) == got


@pytest.mark.parametrize(
    "macro",
    [
        "#define SHOW(v) { w(v); w(sizeof(#v)); }",
        "#define SHOW(v) { w(v); output = v; }",
        "#define SHOW(v) { w(value); }",
    ],
)
def test_macro_parameters(cc, macro):
    """Reject changed stringification, conflicting conversions and hidden captures."""
    unit = cc.unit(
        macro + "\nvoid f(void){ /* keep */ unsigned output=0; int i;"
        "if(p){int value=p; for(i=0;i<q;i++){SHOW(value);}}"
        "else{int value=q; for(i=0;i<q;i++){SHOW(value);}}w(output);}"
    )
    assert c.reduce_unit(unit) == unit.text.decode()


def test_independent_groups(tmp_path):
    """Different operations need distinct guards when sharing the same dispatch."""
    src = """void f(void){ /* keep */
        int i;
        if(p==0){for(i=0;i<q;i++){w(1);}}
        else if(p==1){for(i=0;i<q;i++){x();}}
        else if(p==2){for(i=0;i<q;i++){w(2);}}
        else{for(i=0;i<q;i++){x();}}
        w(i);
    }"""
    got = behaves(tmp_path, src)
    assert got.count("for(i=0;") == 2
    assert c.reduce_unit(c.load_source(got), functions={"f"}) == got


def test_dialect():
    """Inserted mixed declarations require a compatible dialect."""
    src = """void w(int); void f(int a, int b){ /* keep */ int i; w(9);
      if(a){for(i=0;i<b;i++){w(1);}}else{for(i=0;i<b;i++){w(2);}}
    }"""
    assert c.reduce_unit(c.load_source(src, args=["-std=c89"])) == src


def test_duplicate_argument(cc):
    """A single macro argument cannot represent two independent parameter columns."""
    unit = cc.unit(
        "#define DUP(x) w(x);w(x)\n"
        "void f(int n){ /*keep*/ int i;"
        "if(n){for(i=0;i<n;i++){DUP(1);}}"
        "else{for(i=0;i<n;i++){w(2);w(3);}}}"
    )
    assert c.reduce_unit(unit) == unit.text.decode()
