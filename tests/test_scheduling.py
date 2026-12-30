"""Worklist convergence and reuse of stable cleanup results."""

from conftest import LOCALS
from wayward_eagle.c import finish, listflow, passes


def test_dead_store_cascade(cc):
    """Trimming each empty arm removes the only use of its predecessor's stores."""
    items = cc.items(
        "v1=0; if(p) v1=1;"
        "v2=0; if(v1) v2=1;"
        "v3=0; if(v2) v3=1;"
        "v4=0; if(v3) v4=1;"
        "if(v4) v5=q;"
    )
    types = {decl.name: decl.type for decl in cc.fn(LOCALS).body.block_items}
    with passes.profile() as stats:
        result = finish.finished(items, True, types)
    assert result == []
    assert stats["unstored"]["changes"] > 2
    assert stats["trim"]["changes"] > 2
    assert not stats["cleanup"]["cycles"]


def test_control_change_invalidates(cc):
    """Structural copies reuse work. Removing a use wakes dead-store elimination."""
    items = cc.items("v1 = 7; if(p) w(v1);")
    cleanup = passes.Cleanup({"dead": lambda body: listflow.unstored(body, {"v1"})})
    with passes.profile() as stats:
        cleanup.run(items, ["dead"])
        cleanup.run(cc.items("v1 = 7; if(p) w(v1);"), ["dead"])
        assert stats["dead"]["runs"] == stats["dead"]["skips"] == 1
        assert cleanup.settle(items[:1]) == []
    assert stats["dead"]["changes"] == 1


def test_cleanup_cycle(cc):
    """Equivalent alternating rewrites stop at the first repeated input."""
    left, right = cc.items("v1=p+q;"), cc.items("v1=q+p;")
    cleanup = passes.Cleanup({"swap": lambda body: left if body is right else right})
    with passes.profile() as stats:
        assert cleanup.settle(left) == left
    assert stats["cleanup"]["cycles"] == 1
    assert stats["swap"]["runs"] == 2
