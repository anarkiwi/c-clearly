"""Definitions eligible for widening in an add-with-carry chain."""

from wayward_eagle.c.carry import Carrier, _Sums


def test_single_store_with_multiple_uses(cc):
    """Keep expression order and repeated reads within an expression."""
    items = cc.items("v1=p+q; w(v1+v1); w(v1);")
    graph = _Sums(items, None)
    assert graph.definition("v1")[2] is items[0]
    reads = graph.reads("v1")
    assert [expr for _, expr, _ in reads] == [items[2], items[1], items[1]]


def test_unsafe_definitions(cc):
    """A nested store or a path bypassing a definition prevents widening."""
    items = cc.items("v1=p+q; if(p){v1++; v2=p+q;} w(v2);")
    graph = _Sums(items, None)
    assert graph.definition("v1") is None
    assert graph.definition("v2") is None


def test_gain_requires_a_bit_or_a_removed_cast(cc):
    """Two byte additions can share a carry only with a one-bit increment."""
    run = Carrier({}, {"v1", "v2"})
    chain = "v1=p+q; v2=v1+{}; w(v1<p || v2<v1);"
    assert not run.potential(cc.items(chain.format("2")))
    assert run.potential(cc.items(chain.format("1")))
    assert run.potential(cc.items("v1=(uint8_t)p+q; w((uint8_t)p>v1);"))
