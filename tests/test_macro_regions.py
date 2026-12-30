"""Source partitioning around macro expansions and changes of preprocessing context."""

import pytest

from conftest import steady
from wayward_eagle import c
from wayward_eagle.c import macro_regions, partition, passes, query


def _slices(source):
    unit = c.load_source(source)
    fd = unit.functions[-1]
    allowed = macro_regions.eligibility(unit, fd)
    if allowed is None:
        return None
    out = []
    for item in query.statements(fd.body):
        start, end = unit.range(item)
        span = partition.Span(start.offset, end.offset + end.toklen, 0, 0, 0, (item,))
        out.append(allowed(span))
    return out


def test_literal_neighbors():
    """An invocation inside a candidate prevents moving even a literal outer if."""
    src = """
    #define PLUS(n) ((n)+1)
    #define READ(n) PLUS(n)
    void f(int x) {
        if (x) ++x;
        if (x) { x = READ(x) + x; }
        if (x) --x;
    }
    """
    with passes.profile() as stats:
        assert _slices(src) == [True, False, True]
    assert stats["partition"]["macro_rejections"] == 1


@pytest.mark.parametrize("marker", ["#", "%:"])
def test_directive_boundary(marker):
    """The helper must see the same macro definitions and conditionals as its span."""
    src = f"""
    #define PART 1
    void f(int x) {{
        if(x) ++x;
        /* context */ {marker}if PART
        if(x) --x;
        {marker}endif
        {marker}undef PART
        if(x) ++x;
    }}
    """
    with passes.profile() as stats:
        assert _slices(src) == [True, False, False]
    assert stats["partition"]["directive_rejections"] == 2


def test_conditional_signature():
    """A preprocessing boundary in the signature affects every potential helper."""
    assert _slices("void f(\n#if 1\nint x\n#endif\n) { if (x) ++x; }") is None


def test_preserve_invocations(tmp_path):
    """Capture an initialized local while leaving volatile macro reads in the caller."""
    src = """
    #define VALUE 1
    #define READ(v) ((v) + device)
    volatile int device;
    void f(int n) { /* keep */
        int v=VALUE;
        device=n;
        if (n) v=READ(v);
    """ + "if(q) ++v; if(k) w(v);" * 16 + "w(v); }"
    got = steady(tmp_path, src, "f(p)")
    helpers, caller = got.split("void f(int n)")
    assert "f_part" in helpers and "int v=VALUE;" in caller and "v=READ(v);" in caller
    assert got.count("READ(") == 2
