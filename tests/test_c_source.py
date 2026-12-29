"""Translation-unit reduction, scope-preserving edits and costed cuts."""

import pytest

from conftest import deep
from wayward_eagle import c
from wayward_eagle.c import extract, reduce, stmt


@pytest.mark.parametrize("target", [c.HOST, c.NARROW])
def test_generated_source(tmp_path, target):
    """Headers, macro tokens, byte offsets and the target agree with file input."""
    (tmp_path / "types.h").write_text("typedef volatile int device;\n", encoding="utf-8")
    path = tmp_path / "input.c"
    data = (
        '/* π */\n#include "types.h"\n#define ONE 1\n'
        "device reg;\nint f(void){ return reg + ONE; }\n"
    )
    path.write_text(data, encoding="utf-8")
    unit = c.load_source(data, include=[tmp_path], target=target)
    assert unit.source(unit.functions[0]) == data.splitlines()[-1]
    got = c.reduce_unit(unit)
    assert got == c.reduce_unit(c.load(path, target=target)) == c.reduce_unit(unit)
    assert "reg + ONE" in got
    assert c.reduce_unit(c.load_source(got.encode(), include=[tmp_path], target=target)) == got


def test_scope_edits():
    """An unsupported array keeps both blocks and the inner declaration."""
    src = "int f(int x){int a[2]; if(x){return 7;} else {int x=3;return x;}}"
    got = c.reduce_unit(c.load_source(src))
    assert got == src.replace("else", "")
    assert c.reduce_unit(c.load_source(got)) == got


@pytest.mark.parametrize(
    "body",
    [
        "if(x){x++;}else{x--;}return x;",
        "while(x)if(x){break;}else{x--;}return x;",
        "if(x){return 1;}OR{return 2;}",
        "if(x){return 1;} /* keep */ else{return 2;}",
    ],
)
def test_keep_else(body):
    """Guard fallthrough, a single statement context, comments and macro boundaries."""
    src = "#define OR else\nint f(int x){int a[2];" + body + "}"
    assert c.reduce_unit(c.load_source(src)) == src


def test_shadowed_stop():
    """The C11 function specifier does not transfer to an indirect call."""
    unit = c.load_source("_Noreturn void die(void); int f(void (*die)(void)){die();return 7;}")
    assert any(s.noreturn for s in unit.symbols.values())
    assert "return 7;" in c.reduce_unit(unit)


def test_selection():
    """Returning two ints needs no extra conversion. A signed/unsigned pair would."""
    src = "long f(int n,int a,int b){if(n)return a;else return b;}"
    assert "return n ? a : b;" in c.reduce_unit(c.load_source(src))
    assert "?" not in c.reduce_unit(c.load_source(src.replace("int b", "unsigned b")))


def test_pointer_advance():
    """Only consecutive loads and advances of one private pointer combine."""
    src = "int f(int *p){int x;x=*p;p=p+1;return x+*p;}"
    got = c.reduce_unit(c.load_source(src))
    assert "p++" in got
    assert c.reduce_unit(c.load_source(got)) == got
    for other in (
        src.replace("p=p+1;", ""),
        src.replace("int *p", "volatile int *p"),
        src.replace("p=p+1", "p=p+2"),
    ):
        assert "p++" not in c.reduce_unit(c.load_source(other))


def test_planned_siblings(cc):
    """Two disjoint cuts can save more nesting than cutting their parent."""
    # pylint: disable=protected-access
    body = cc.items("if(p){" + deep(4, "x();") + deep(4, "y();") + "}")
    fn = reduce.Function([], set(), True)
    search = extract._Search(body, fn)
    assert search.best("g")[0] is stmt.block(body[0].iftrue)
    assert search.planned("g")[0] is not stmt.block(body[0].iftrue)
