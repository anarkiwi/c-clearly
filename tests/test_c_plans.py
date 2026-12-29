"""Comparing extraction overhead, shared conditional tails and convergence."""

from conftest import behaves, deep
from wayward_eagle.c import extract as ex
from wayward_eagle.c import reduce as r
from wayward_eagle.c import recut


def test_share_conditional_suffix(tmp_path):
    """Different prefixes run in order with a shared guard and unchanged inputs."""
    count = ex.SIZE // 4 + 1
    body = "".join(f"for(int i = 0;i < 3;i++){{ w({j}+i); if(flag)w(i); }}" for j in range(count))
    got = behaves(tmp_path, f"void f(int flag){{{body}}}", "f(p)")
    assert got.count("static void f_x") == 2
    assert got.count("if (flag)") == 1
    assert got.count("f_x1(") == count + 2


def test_distinct_arguments_and_effects(cc):
    """Keep distinct conditional bodies and assignments to helper-private parameters."""
    fn = r.Function([], {"v1"}, True)
    body = "v1 = p;" + "x();" * ex.SIZE
    body += "if(p){w(v1++);if(q)w(v1);} if(q){x();if(q)w(v1);} if(p){y();if(q)w(1);}"
    pieces, _ = ex.extracted("f", [], cc.items(body), fn)
    assert len(pieces) == 4
    assert "v1++" in cc.text(pieces[1].items)


def test_complex_worklist(cc):
    """Revisit a still-complex root, accepting strict improvements only."""
    funcs = [cc.fn(deep(6, deep(n, "x();"))) for n in (4, 3, 2)]
    calls = []

    def again(fd, names):
        assert fd.decl.name in names
        calls.append(fd)
        return [funcs[min(len(calls), 2)]]

    assert recut.recut(funcs[:1], again, None, set()) == funcs[-1:]
    assert calls == funcs


def test_cost_dominance():
    """Penalize extra calls and parameters unless both complexity objectives improve."""
    # pylint: disable=protected-access
    old = ex._Price(45, 27, 1, 3, 4, 1, 44)
    assert old._replace(depth=0).improves(old)
    assert not old._replace(total=42, parameters=6).improves(old)
    assert old._replace(total=42, peak=22, over=0, parameters=6).improves(old)
    assert not old._replace(total=42, peak=26, over=2).improves(old)
