"""Plan selection, attribution and the lifetime of facts across source revisions."""

import json

import pytest

from conftest import steady
from wayward_eagle import c, cli
from wayward_eagle.c import partition, passes, planner

# pylint: disable=protected-access


def _cut(start, end, removed, cost):
    return partition.Cut(partition.Span(start, end, 0, removed, cost, ()), {}, {})


def test_compatible_prefix():
    """Touching intervals can jointly close a caller that the largest cut cannot."""
    left, right = _cut(0, 3, 14, 5), _cut(3, 7, 14, 5)
    middle = _cut(1, 6, 22, 12)
    options = [middle, right, left]
    assert not planner.intervals(options, 50, 0).cuts
    assert planner.intervals(options, 50, 1).cuts == (middle,)
    best = planner.intervals(options, 50, 3)
    assert best.cuts == (left, right)
    assert best.cost(50) == planner.Cost.of([22, 5, 5])


def test_tradeoffs():
    """Keep a less profitable prefix if it can bring the caller under threshold."""
    profit = _cut(0, 4, 15, 3)
    relief = _cut(1, 5, 20, 13)
    last = _cut(5, 8, 5, 3)
    options = [profit, relief, last, _cut(2, 5, 20, 14)]
    assert planner.intervals(options, 50, 2).cuts == (relief, last)
    assert planner.intervals(options, 50, 2, 25).cuts == (relief, last)
    assert planner.intervals(options, 45, 2).cuts == (profit, last)
    assert not planner.Cost.of([30]).permits(planner.Cost.of([20, 11]))


def test_revision():
    """Only a successful reparse expires facts and settled passes."""
    unit = c.load_source("int f(int n){return n;}")
    manager = passes.Manager(unit)
    fd = unit.functions[-1]
    pos = unit.text.rindex(b"n")
    with passes.profile() as stats:
        facts = manager.analysis(fd)
        assert not manager.discover("test", lambda _: [], facts)
        assert not manager.refresh([[(pos, pos + 1, b"unknown")]])
        assert manager.analysis(fd) is facts
        assert not manager.discover("test", lambda _: [1], facts)
        assert manager.refresh([[(pos, pos + 1, b"0")]])
        with pytest.raises(ValueError, match="stale"):
            manager.discover("test", lambda _: [], facts)
        with pytest.raises(ValueError, match="stale"):
            manager.analysis(fd)
        new = manager.analysis(manager.unit.functions[-1])
        assert manager.discover("test", lambda _: [1], new) == [1]
    assert stats["test"]["runs"] == 2
    assert stats["test"]["skips"] == stats["analysis"]["invalidated"] == 1


def test_profile(tmp_path, capsys):
    """Profiling is scoped to one invocation and separate from the emitted C."""
    path, out = tmp_path / "f.c", tmp_path / "out.c"
    path.write_text("int f(int x){return x;}", encoding="utf8")
    with passes.profile() as outer:
        assert cli.main(["reduce", str(path), "--pass-stats", "-o", str(out)]) == 0
        passes.record("test", "restored")
    assert dict(outer) == {"test": {"restored": 1}}
    profile = json.loads(capsys.readouterr().err)
    assert profile["file"] == str(path)
    assert profile["passes"]["function"]["runs"] == 1
    assert out.read_text(encoding="utf8") == c.reduce_unit(c.load(path))


def test_private_scratch(tmp_path):
    """All reads follow an internal definition with no use outside the helper."""
    src = (
        "int f(int n) { /* keep */\n int scratch;\n"
        "if (n) { if(n==1)scratch=2;else scratch=3;" + "if(n)w(++scratch);" * 13 + " } return n; }"
    )
    with passes.profile() as stats:
        got = steady(tmp_path, src, "w(f(p))")
    assert stats["partition"]["private_locals"] == 1
    assert got.index("f_part") < got.index("int scratch;") < got.index("int f(")
    assert "ref_scratch" not in got


def test_tail_guards(tmp_path):
    """Only the selected arm executes after flattening a terminal chain."""
    src = (
        "void f(int n){ /* keep */ if(n){"
        + "if(k)w(1);" * 5
        + "} else if(q) {"
        + "if(p)w(2);" * 5
        + "} else {"
        + "if(k)w(3);" * 5
        + "}}"
    )
    got = steady(tmp_path, src, "f(p)")
    body = got.split("/* keep */")[1].split("int main")[0]
    assert "else" not in body and body.count("return;") == 2


def test_exit_charges():
    """Only braced gotos contributed a point before both became returns."""
    src = """void f(int x) {
        if (x) {goto end;}
        if (x) goto end;
        if (x) ++x;
        end: return;
    }"""
    unit = c.load_source(src)
    fd = unit.functions[-1]
    span = next(s for s in partition._spans(unit, fd) if s and len(s.items) == 3)
    cut = partition._cut(unit, span, {"end": 2})
    cost = planner.Plan().add(cut).cost(c.cognitive(fd.body))
    assert cost.total == 4
    assert cost.gotos == -1


def test_shared_scratch(tmp_path):
    """An external read keeps the caller's object and the helper's reference."""
    src = (
        "int f(int n) { /* keep */\n int scratch;\n"
        "if (!n) return 0; if (n) { if(n==1)scratch=2;else scratch=3;"
        + "if(n)w(++scratch);" * 13
        + " } return scratch; }"
    )
    got = steady(tmp_path, src, "w(f(p))")
    assert "ref_scratch" in got and got.index("int f(") < got.index("int scratch;")
