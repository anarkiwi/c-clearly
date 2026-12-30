"""Use-site evidence for source-level reductions."""

import pytest

from wayward_eagle import c
from wayward_eagle.c.flow import Analysis, without_dead_initializers


def analysis(cc, body):
    """A function with a global, a clobbering call and two parameters."""
    unit = cc.unit("int shared; int tick(void); int f(int a,int b) {" + body + "}")
    return Analysis(unit, unit.functions[-1])


@pytest.mark.parametrize(
    "step",
    [
        "if (b) x = a;",
        "while (b--) x = a;",
        "b && (x = a);",
        "if (b) goto end; x = a; end: ;",
        "switch (b) { case 1: x = a; break; }",
    ],
)
def test_initializer_reaches(cc, step):
    """A single path retaining the initializer precludes substituting the other copy."""
    context = analysis(cc, "int x = 73;" + step + "return x;")
    flow = context.flow
    use = context.fd.body.block_items[-1].expr
    assert {context.unit.source(d.node) for d in flow.definitions(use)} == {"int x = 73", "x = a"}
    assert flow.source(use) is flow.copy_at(use) is None
    assert without_dead_initializers(context) is context.fd
    assert "73" in c.reduce_unit(context.unit)


@pytest.mark.parametrize("name", ["x", "another_name"])
def test_branch_agreement(cc, name):
    """All arms set the same source and kill a previous initializer."""
    context = analysis(cc, f"int {name}=73; if(b) {name}=a;else {{ {name} = a; }}return {name}+a;")
    flow = context.flow
    use = context.fd.body.block_items[-1].expr
    assert flow.source(use.left) is None
    assert flow.copy_at(use.left) == ("var", context.unit.symbol(use.right).id)
    assert flow.same_value(use.left, use.right)
    assert without_dead_initializers(context).body.block_items[0].init is None
    assert context.fd.body.block_items[0].init.value == "73"
    assert "73" not in c.reduce_unit(context.unit)


@pytest.mark.parametrize("step", ["tick();", "shared++;", "if (a) shared = b;"])
def test_intervening_writes(cc, step):
    """A write invalidates a copy of a global on any path."""
    context = analysis(cc, "int x = shared;" + step + "return x;")
    flow = context.flow
    use = context.fd.body.block_items[-1].expr
    assert flow.source(use).node is context.fd.body.block_items[0]
    assert flow.clobbered(flow.source(use), use)
    assert flow.copy_at(use) is None


@pytest.mark.parametrize(
    "decl", ["volatile int x = 1;", "int x = 1; int *p = &x;", "int x=tick();"]
)
def test_required_evaluation(cc, decl):
    """Escaped locals, volatiles and effectful initializers cannot disappear."""
    context = analysis(cc, decl + "x = a; return x;")
    assert without_dead_initializers(context) is context.fd


def test_shadowed_and_unevaluated(cc):
    """Shadowing and unevaluated stores leave the original definition reaching the return."""
    context = analysis(cc, "int x = a; {int x = b; shared = x;} (void)sizeof(x=0); return x+a;")
    flow = context.flow
    use = context.fd.body.block_items[-1].expr
    assert flow.same_value(use.left, use.right)
    assert not flow.clobbered(flow.source(use.left), use.left)
    assert not flow.same_value(use.left, context.fd.body.block_items[1].block_items[1].rvalue)


def test_late(cc):
    """Within a vertex keep possible stores and disallow replacing a modified copy."""
    context = analysis(cc, "int x = a; return (b && (x=b), x+a);")
    use = context.fd.body.block_items[-1].expr.exprs[-1]
    assert len(context.flow.definitions(use.left)) == 2
    assert not context.flow.same_value(use.left, use.right)
    assert context.flow.copy_at(use.left) is None


@pytest.mark.parametrize("qual", ["volatile", "_Atomic", ""])
def test_uncertain_source(cc, qual):
    """Observable or indeterminate source reads stay in the original declaration."""
    context = analysis(cc, f"{qual} int local; int x=local; x = a; return x;")
    assert without_dead_initializers(context) is context.fd


def test_goto_bypasses_initializer(cc):
    """The sole reaching store need not dominate the read."""
    context = analysis(cc, "if(b) goto use; int x=a; use: return x;")
    use = context.fd.body.block_items[-1].stmt.expr
    assert len(context.flow.definitions(use)) == 1
    assert context.flow.source(use) is None
    assert context.flow.copy_at(use) is None


@pytest.mark.parametrize(
    "test,expected",
    [
        ("a", True),
        ("!a", False),
        ("a == 0", False),
        ("0 != a", True),
        ("0 == !a", None),
        ("a != 1", None),
    ],
)
def test_truth_edges(cc, test, expected):
    """Each branch refines the tested parameter until the paths join."""
    context = analysis(cc, f"if({test}) tick(); return a;")
    branch, result = context.fd.body.block_items
    sym = context.unit.symbol(result.expr)
    truth = context.truth
    assert truth.at(branch.iftrue, sym) is expected
    assert truth.branch(branch.cond, False, sym) is (None if expected is None else not expected)
    assert truth.at(result, sym) is None


@pytest.mark.parametrize(
    "body,expected",
    [
        ("int x;", None),
        ("int x=1; if(b) x=2;", True),
        ("int x=0; if(b) x=1;", None),
        ("int x; if(b) x=0; else x=0;", False),
        ("int x=0; b && (x=a);", None),
        ("int x=0; x++;", None),
        ("int x=a; while(x) x=tick();", False),
        ("int x=a; switch(x){case 1: return b;}", None),
        ("unsigned char x=256;", None),
    ],
)
def test_truth_join(cc, body, expected):
    """Only agreeing facts survive every incoming edge and conversion."""
    context = analysis(cc, body + "return x;")
    result = context.fd.body.block_items[-1]
    assert context.truth.at(result, context.unit.symbol(result.expr)) is expected
