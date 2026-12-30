"""Closed source regions, captured objects and caller-side control transfers."""

import pytest

from conftest import behaves, steady
from wayward_eagle import c


def test_alias_and_array(tmp_path):
    """By-reference captures keep aliases, multidimensional types and volatile order."""
    src = (
        """
    volatile int device;
    void f(int n){
        int a[2][2]={{0,1},{2,3}};
        int *ptr=&a[1][0];
        int ref_ptr=3;
        if(n){ /* retain */
    """
        + "if(q) device = ++*ptr + ref_ptr; if(k) w(a[1][0]);" * 10
        + """
        }
        w(*ptr); w(device);
    }"""
    )
    got = steady(tmp_path, src, "f(p)")
    assert "(*ref_a)[2][2]" in got and "ref_ptr_2" in got
    assert got.count("/* retain */") == 1


def test_result_and_jumps(tmp_path):
    """Dispatch early returns with const members, jumps, continue and break."""
    src = """
    struct R { const int v; };
    struct R f(int n){
        struct R early={q}, done={k};
        for(int i=0;i<4;i++) {
            /* keep */
            if (n==i) return early;
            else if (q==i) continue;
            else if (k==i) break;
            else if (c3) goto finish;
            else w(i);
        }
        x();
        finish: return done;
    }"""
    for flag in ("c0", "c1", "c2", "c3", "c4", "c5", "c6", "k", "q", "i"):
        src = src.replace("n==i", f"({flag} && (n==i || p))")
    got = behaves(tmp_path, src, "w(f(p).v)")
    assert "f_part" in got and "goto finish" in got
    assert ".action" in got and ".value" in got and "continue;" in got and "break;" in got


def test_multiple_rounds():
    """A nested region may only fit after carving out an inner region."""
    src = "void w(int); void f(int n){ /* note */ " + "if(n){w(n--);" * 14 + "}" * 15
    got = c.reduce_unit(c.load_source(src))
    unit = c.load_source(got)
    assert len(unit.functions) > 2
    assert max(c.cognitive(fd.body) for fd in unit.functions) <= c.THRESHOLD
    assert c.reduce_unit(unit) == got


@pytest.mark.parametrize(
    "decl",
    [
        "static int v;",
        "typedef int I; I v=0;",
        "struct S {int a;} s; int v=0;",
        "enum E {A} e; int v=0;",
        "int a[n]; int v=0;",
        "int v=0; (void)__func__;",
        "int v=0; (void)__builtin_expect(n,1);",
        "int v=VALUE;",
    ],
)
def test_scope_barriers(decl):
    """Keep context-sensitive syntax in the function that defines it."""
    src = "#define VALUE 1\nvoid f(int n){ /* keep */ " + decl + "if(n) ++v;" * 30 + "}"
    assert "f_part" not in c.reduce_unit(c.load_source(src))
