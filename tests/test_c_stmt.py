"""Statement lists read with their unchanged statements shared, and goto counts."""

from pycparser import c_ast

from conftest import LOCAL
from wayward_eagle.c import extract as ex
from wayward_eagle.c import reduce as r
from wayward_eagle.c import stmt

BODY = """
    if (p) { x(); if (q) { goto a; } y(); }
    else { goto b; }
    while (k) { if (c0) { goto a; } z(); }
    a: x();
    b: y();
"""


def _blocks(items):
    return [chunk for chunk, _, _ in ex._blocks(items)]  # pylint: disable=protected-access


def test_apart_matches_swap(cc):
    """Each nested list taken out reads as :func:`stmt.swap` writes it."""
    items = cc.items(BODY)
    for chunk in _blocks(items):
        new = cc.items("w(1);")
        assert cc.text(stmt.apart(items, chunk, new)) == cc.text(stmt.swap(items, chunk, new))


def test_apart_shares_statements_without_the_list(cc):
    """Statements not holding the list are the same objects; one holding it is rebuilt."""
    items = cc.items(BODY)
    loop = next(st for st in items if st.__class__.__name__ == "While")
    inner = stmt.children(loop)[0]
    got = stmt.apart(items, inner, [])
    assert [a is b for a, b in zip(got, items)] == [st is not loop for st in items]
    assert stmt.apart(items, [], []) is items
    assert stmt.apart(items, items, inner) is inner


def test_gotos_counts_each_jump(cc):
    """Two gotos to ``a`` and one to ``b``, nested ones included."""
    assert stmt.gotos(cc.items(BODY)) == {"a": 2, "b": 1}
    assert not stmt.gotos(cc.items("x();"))


def test_gotos_outside_a_list_are_the_rest_s_targets(cc):
    """The counts less a list's are the labels the statements around it jump to."""
    items = cc.items(BODY)
    for chunk in _blocks(items):
        outside = set(stmt.gotos(items) - stmt.gotos(chunk))
        assert outside == stmt.targets(stmt.swap(items, chunk, []))


def test_mentions_outside_a_list_are_the_rest_s_names(cc):
    """The counts less a list's are the variables the statements around it mention, one a
    statement holding the list reads in its own condition among them."""
    items = cc.items("v1 = p; " + BODY + " if (v2) { v3 = v2; w(v1); }")
    assert set(stmt.mentions(items)) == stmt.names_in(items)
    for chunk in _blocks(items):
        outside = set(stmt.mentions(items) - stmt.mentions(chunk))
        assert outside == stmt.names_in(stmt.swap(items, chunk, []))
    last = stmt.children(items[-1])[0]
    assert "v2" in stmt.mentions(items) - stmt.mentions(last)
    assert "v3" not in stmt.mentions(items) - stmt.mentions(last)


def test_a_list_two_statements_hold_is_extracted_from_both(cc):
    """A variable only a list held twice mentions is no parameter of its extraction, which
    takes the list out of both; one a second, equal list mentions too is."""
    fn = r.Function([], LOCAL, True)

    def args(first, second):
        arms = (("p", first), ("q", second))
        items = [c_ast.If(c_ast.ID(c), stmt.braced(b), stmt.braced([])) for c, b in arms]
        _, (_, piece, _) = ex._Search(items, fn).best("f_x1")  # pylint: disable=protected-access
        return piece.args

    body = "if (p) { w(v1); } if (q) { x(); }"
    shared = cc.items(body)
    assert args(shared, shared) == []
    assert args(shared, cc.items(body)) == ["v1"]


def test_a_switch_body_with_a_statement_under_no_label_is_one_list(cc):
    """A ``switch`` as written, a statement of it under no label, nests its body whole."""
    (sw,) = stmt.block(cc.fn("switch (k) { ; case 1: x(); }").body)
    assert stmt.children(sw) == [stmt.block(sw.stmt)] and len(stmt.children(sw)[0]) == 2


def test_positions_index_each_statement_and_skip_nested_lists(cc):
    """Each position holds its statement; ``skip`` leaves out what a loop holds alone."""
    items = cc.items(BODY)
    every = list(stmt.positions(items))
    assert all(lst[i] is st for lst, i, st in every)
    assert [type(st).__name__ for st in stmt.walk(items)].count("Goto") == 3
    outside = [type(st).__name__ for st in stmt.walk(items, stmt.LOOPS)]
    assert outside.count("Goto") == 2 and "While" in outside and "If" in outside


def test_put_and_nested(cc):
    """Statements put at positions replace theirs; ``nested`` copies only a holder."""
    items = cc.items(BODY)
    gone = {(id(lst), i): [] for lst, i, st in stmt.positions(items) if stmt.is_goto(st)}
    assert not stmt.gotos(stmt.put(items, gone))
    assert stmt.labels(stmt.put(items, gone)) == {"a", "b"}
    call = items[-1]
    assert stmt.nested(call, lambda sub: []) is call
    loop = next(st for st in items if st.__class__.__name__ == "While")
    emptied = stmt.nested(loop, lambda sub: [])
    assert emptied is not loop and stmt.children(emptied) == [[]] and stmt.children(loop)[0]


def _fresh(name, items, fn):
    """Score every candidate in preorder against an independently rebuilt graph."""
    # pylint: disable=protected-access
    graph = ex.Graph(items)
    score, best = 0, None
    for chunk, depth, same in ex._blocks(items, same=frozenset({"return"})):
        rest = ex.Rest.of(stmt.swap(items, chunk, []))._replace(graph=graph)
        got = ex._extraction(name, chunk, rest, fn, same)
        if got is None:
            continue
        saving = stmt.cost(chunk, depth) - stmt.cost(got[0], depth) - stmt.cost(got[1].items)
        if saving > score:
            score, best = saving, (chunk, got)
    return best


def test_incremental_extraction_matches_fresh_graphs(cc):
    """Contractions preserve liveness and preorder among all remaining choices."""
    # pylint: disable=protected-access
    items = cc.items("""
       v1 = p;
       while(q) {
           if (v1) { if (q) { if (p) { v1 = 5; } } }
           if (k) { if (v1) { w(v1); } if (q) { continue; } }
           if (v2) { if (k) { if (p) { return; } else { break; } } }
           if (p) { goto next; }
           if (v3) { if (p) { v2 = v1; } }
           next: w(v2);
       }
       if (p) { if (q) { if (v1) { w(v2); } } }
       if (q) { if (p) { w(v1); } }
       w(v1);
    """)
    fn = r.Function(["p", "q"], LOCAL | {"p", "q"}, True)
    search = ex._Search(items, fn)
    count = 0
    while True:
        name = f"piece{count}"
        best = search.best(name)
        fresh = _fresh(name, items, fn)
        if fresh is None:
            assert best is None
            break
        chunk, (site, piece, _) = best
        assert chunk is fresh[0]
        assert cc.text(site) == cc.text(fresh[1][0])
        assert (piece.args, piece.ret) == (fresh[1][1].args, fresh[1][1].ret)
        items = search.cut(chunk, site)
        rebuilt = ex.Graph(items)
        for body in _blocks(items):
            if body and id(body) in search.graph.span:
                assert search.graph.leaving(body) == rebuilt.leaving(body)
        count += 1
    assert count >= 3
