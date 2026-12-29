"""Word recovery and forwarding a single record result at its return site."""

import pytest

from conftest import behaves
from wayward_eagle.c import front, printer, reduce
from wayward_eagle.c.flow import Analysis
from wayward_eagle.c.halves import recovered

HEAD = """
struct Pair {uint8_t first, second;};
struct Pair make(void);
uint8_t table[257], other[257], small[2];
volatile uint8_t port[2];
"""


def _recover(cc, body, sig="uint16_t f(uint16_t x, uint16_t y)"):
    unit = cc.unit(f"{HEAD}{sig} {{ {body} }}")
    fd = unit.functions[-1]
    return printer.text(recovered(Analysis(unit, fd), fd))


@pytest.mark.parametrize("target", [front.HOST, front.NARROW])
def test_word(cc, target):
    """The recovered expression has the original promoted type on both targets."""
    src = "long f(uint16_t a){return -(((uint16_t)(uint8_t)(a>>8)<<8)|(a&255));}"
    unit = front.load(cc.unit(src).path, target=target)
    got = reduce.reduce_unit(unit)
    assert ">>" not in got and "<<" not in got
    path = cc.dir / "again.c"
    path.write_text(got, encoding="utf-8")
    second = front.load(path, target=target)
    assert reduce.reduce_unit(second) == got
    before, after = (u.functions[0].body.block_items[0].expr.expr for u in (unit, second))
    assert unit.info(before).type == second.info(after).type


@pytest.mark.parametrize(
    "first,changed",
    [
        ("if (p) y=x; else y=x;", True),
        ("y=x; x++;", False),
        ("if(p) y=x;", False),
        ("y=x; w(*(&x));", False),
        ("y=x; if (p) y=0;", False),
    ],
)
def test_identity(cc, first, changed):
    """The high source and low source agree on all paths."""
    got = _recover(cc, first + "return (y >> 8 << 8) | (uint8_t)x;")
    assert ("<<" not in got) == changed


@pytest.mark.parametrize(
    "high,low,changed",
    [
        ("table[1]", "table[0]", True),
        ("table[i+1]", "table[i]", True),
        ("a.first", "a.second", True),
        ("a.first", "b.second", False),
        ("a.first", "a.first", False),
        ("table[0]", "table[1]", False),
        ("table[0]", "table[0]", False),
        ("other[1]", "table[0]", False),
        ("port[1]", "port[0]", False),
        ("table[i++]", "table[0]", False),
        ("small[i+1]", "small[i]", False),
    ],
)
def test_byte_loads(cc, high, low, changed):
    """Remove byte casts only on proven related loads, preserving both accesses."""
    got = _recover(
        cc,
        f"return ((uint16_t)(uint8_t){high} << 8) | (uint8_t){low};",
        "uint16_t f(struct Pair a, struct Pair b, uint8_t i)",
    )
    assert ("(uint8_t)" not in got) == changed
    assert high in got.replace(" ", "") and low in got.replace(" ", "")


@pytest.mark.parametrize("projection", ["", ".first"])
def test_forward(tmp_path, projection):
    """A multi-result call runs exactly once and its brace initializer stays legal."""
    typ = "uint8_t" if projection else "struct Pair"
    src = HEAD + "struct Pair make(void){struct Pair r={g(),g()};return r;}"
    src += f"{typ} f(void){{struct Pair t=make();return t{projection};}}"
    got = behaves(tmp_path, src, "w(f())" if projection else "w(f().first)")
    assert f"return make(){projection};" in got


def test_volatile_word(cc):
    """Two distinct volatile reads remain two reads."""
    got = _recover(cc, "return (x >> 8 << 8) | (uint8_t)x;", "uint16_t f(volatile uint16_t x)")
    assert "<<" in got


def test_bitfields(cc):
    """Unsigned byte bitfields promote to int with or without their byte cast."""
    got = _recover(
        cc,
        "return ((uint16_t)(uint8_t)a.first << 8) | (uint8_t)a.second;",
        "struct Bits {uint8_t first:3, second:5;}; uint16_t f(struct Bits a)",
    )
    assert "(uint8_t)" not in got


@pytest.mark.parametrize(
    "body",
    [
        "struct Pair a={1,2};return a.first;",
        "volatile struct Pair a=make();return a.first;",
        "struct Pair a=make();w(a.second);return a.first;",
        "struct Pair a=make();return a.first+a.second;",
    ],
)
def test_keep_record(cc, body):
    """Keep brace initializers and materialize volatile and multi-use records."""
    assert "Pair a" in _recover(cc, body, "uint8_t f(void)")
