"""Private induction variables, guarded calls and mixed-radix loop indices."""

import pytest

from conftest import behaves, steady
from wayward_eagle import c
from wayward_eagle.c import driver, extract


def test_rectangular_calls(tmp_path):
    """A multi-axis walk observes every volatile load and every tuple in order."""
    walk = """
        for(i=0;i<2;i++) for(j=0;j<1;++j) for(k=0;k<3;k++) {
            w(a[i][j][k]);
            w(i); w(j); w(k);
            if (enabled) w(k);
        }"""
    src = (
        "volatile int a[2][1][3]={{{1,2,3}},{{4,5,6}}};"
        "void f(int enabled) { int i,j,k;" + (walk + "x();") * 3 + "}"
    )
    got = steady(tmp_path, src, "f(p)")
    assert "f_guard" in got and "a[i / 3][0][i % 3]" in got
    assert got.count("i < 6;") == 3 and got.count("if (enabled)") == 1


def test_shared_batches(tmp_path):
    """Outlined batches preserve interspersed calls and avoid name capture."""
    walk = "for(i=0;i<2;++i){w(i); if(enabled)w(i);} x();"
    src = "void f_guard(void); void f(int enabled){int i;" + walk * (2 * c.THRESHOLD + 1) + "}"
    got = behaves(tmp_path, src, "f(p)")
    assert "f_guard_2" in got and "f_batch_2" in got
    unit = c.load_source(
        "void x(void); void w(int);" + got[got.index("void f_guard(void);") : got.index("#include")]
    )
    assert max(c.cognitive(f.body) for f in unit.functions) <= c.THRESHOLD
    assert c.reduce_unit(unit) == unit.text.decode()


def test_independent_counters(tmp_path):
    """A unique guard can stay in the walk after flattening."""
    src = """
    void f(void) {
        int i, j, enabled = p;
        for (i=0; i<2; ++i) for(j=0; j<4; j++) { w(i); if(enabled)w(j); }
    }"""
    got = behaves(tmp_path, src)
    assert "i < 8" in got and "w(i / 4)" in got and "w(i % 4)" in got


NEST = "for(i=0; i<2; i++) for(j=0; j<4; j++) { w(i); if(flag) w(j); }"


def test_inline_small_guards(tmp_path):
    """A long driver with two guarded calls needs no extra helper."""
    src = "void f(int flag){int i,j;" + "x();" * extract.SIZE + NEST * 2 + "}"
    got = behaves(tmp_path, src, "f(p)")
    assert "static void f_" not in got
    assert got.count("if (flag)") == 2


def test_closed_batch(tmp_path):
    """A caller variable between walks cannot leak into a helper."""
    walk = "for(i=0;i<2;i++){w(i);if(flag)w(1);}w(local);"
    src = "void f(int flag){int local=p, i;" + walk * (c.THRESHOLD + 1) + "}"
    got = behaves(tmp_path, src, "f(p)")
    assert "f_batch" not in got


@pytest.mark.parametrize(
    "body",
    [
        "int i,j;" + NEST + "w(j);",
        "int i,j;" + NEST + "int *p=&i; w(*p);",
        "int i,j;" + NEST.replace("j<4", "j<flag"),
        "int i,j;" + NEST.replace("j<4", "j<20000"),
        "int i,j;" + NEST.replace("j<4", "j<0"),
        "int i,j;" + NEST.replace("w(i)", "w(i++)"),
        "int i,j;" + NEST.replace("j++)", "j+=2)"),
        "int i,j;" + NEST.replace("w(j)", "w(flag)"),
        "volatile int i; int j;" + NEST,
        "static int i; int j;" + NEST,
        "unsigned i; int j;" + NEST,
        "int i=1,j;" + NEST,
        "int i,j;" + NEST + "{int i=3;w(i);}",
        "int i,j;" + NEST + "goto end; end: w(1);",
        "int i,j;" + NEST.replace("j", "i"),
        "int i,j;" + NEST.replace("if(flag)", "if(i)"),
        "int i,j;" + NEST.replace("w(i)", "M(i)"),
        NEST + "int i,j;",
    ],
)
def test_walk_refusals(body):
    """Do not discard visible, shadowed, escaping or otherwise unproven state."""
    unit = c.load_source("#define M(i) w(i)\nvoid w(int); int i,j; void f(int flag){" + body + "}")
    fd = unit.functions[-1]
    assert driver.plan(unit, fd, set(), None) == (fd, [])
