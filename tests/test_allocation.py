"""Translation-unit selection under the combined costs of the local plans."""

import pytest

from conftest import DRIVER, HEAD, run
from wayward_eagle import c
from wayward_eagle.c import partition, passes, planner


def _one(removed, helper, jumps=0):
    span = partition.Span(0, 1, 0, removed, helper, ())
    return planner.Plan().add(partition.Cut(span, {}, {}, jumps))


def test_shift_to_partial_reduction():
    """Transfer a helper even when both callers will remain over the threshold."""
    small, large = _one(8, 7), _one(30, 14)
    skip = planner.Plan()
    groups = [(55, small, (skip, small)), (85, skip, (skip, large))]
    assert planner.allocate(groups) == (skip, large)
    assert planner.allocate(groups[::-1]) == (large, skip)


def test_combined_closures():
    """Two smaller closures can beat a single larger cut that costs two helpers."""
    left = _one(12, 6)
    right = _one(14, 8)
    pair = _one(10, 6).add(partition.Cut(partition.Span(1, 2, 0, 10, 6, ()), {}, {}))
    skip = planner.Plan()
    groups = [
        (45, pair, (skip, pair)),
        (37, skip, (skip, left)),
        (39, skip, (skip, right)),
        (50, skip, (skip,)),
    ]
    assert planner.allocate(groups) == (skip, left, right, skip)


@pytest.mark.parametrize(
    "score,baseline,other,alternative",
    [
        pytest.param(30, _one(8, 7), 80, _one(30, 14), id="count-above-threshold"),
        pytest.param(50, _one(12, 3), 70, _one(20, 16), id="total"),
        pytest.param(70, _one(10, 8), 60, _one(20, 9), id="peak"),
        pytest.param(50, _one(8, 7, 1), 80, _one(30, 14), id="gotos"),
    ],
)
def test_lower_excess_cannot_buy_regression(score, baseline, other, alternative):
    """Each transfer improves excess but worsens a different protected measure."""
    skip = planner.Plan()
    groups = [(score, baseline, (skip, baseline)), (other, skip, (skip, alternative))]
    assert planner.allocate(groups) == (baseline, skip)


def test_no_helper_budget():
    """A unit with no baseline helpers cannot spend one."""
    skip = planner.Plan()
    assert planner.allocate([(45, skip, (skip, _one(20, 9)))]) == (skip,)


def test_preserve_baseline_on_primary_tie():
    """A lower jump count alone cannot displace the local choice."""
    baseline, fewer_jumps = _one(20, 9), _one(20, 9, 1)
    groups = [(45, baseline, (planner.Plan(), fewer_jumps, baseline))]
    assert planner.allocate(groups) == (baseline,)


def test_keep_feasible_prefix():
    """A less aggressive cut can save enough total cost to enable a transfer."""
    original, tempting, feasible = _one(8, 4), _one(23, 21), _one(18, 10)
    skip = planner.Plan()
    groups = [(80, skip, (skip, tempting, feasible)), (49, original, (skip, original))]
    assert planner.allocate(groups) == (feasible, skip)


def test_equal_transfers_are_deterministic():
    """Two equivalent recipients compete for one helper."""
    small, large = _one(8, 7), _one(30, 14)
    skip = planner.Plan()
    groups = [(55, small, (skip, small)), (85, skip, (skip, large)), (85, skip, (skip, large))]
    choice = planner.allocate(groups)
    assert choice in ((skip, large, skip), (skip, skip, large))
    assert planner.allocate(groups) == choice


def test_excess_precedes_total():
    """Both transfers fit, and the larger excess reduction saves less total cost."""
    small = _one(8, 7)
    excess, total = _one(30, 22), _one(22, 7)
    skip = planner.Plan()
    groups = [(55, small, (skip, small)), (85, skip, (skip, total, excess))]
    assert planner.allocate(groups) == (skip, excess)


def _program(blocks):
    arms = " else ".join(f"if(n=={i}){{" + "if(k) w(n);" * 4 + "}" for i in range(4))
    nested = "if(n){ if(k){" + "if(q)w(++v);" * 10 + "}}"
    return (
        HEAD
        + "#define VALUE 1\nint donor(int n){ /* chain */ "
        + arms
        + " return n; } void f(int n){ /* keep */ int v=VALUE;"
        + nested * blocks
        + "w(donor(n));}"
    )


def test_macro_recipient(tmp_path):
    """One else-if suffix pays for a partial extraction among literal statements."""
    src = _program(5)
    with passes.profile() as stats:
        got = c.reduce_unit(c.load_source(src))
    assert stats["allocate"]["accepted"] == 1
    assert stats["allocate"]["budget_rejections"] and stats["allocate"]["cost_rejections"]
    assert got.count("/* chain */") == got.count("/* keep */") == 1
    assert "int v=VALUE;" in got.split("void f(int n)")[1]
    result = c.load_source(got)
    scores = {fd.decl.name: c.cognitive(fd.body) for fd in result.functions}
    assert scores.keys() == {"donor", "donor_part", "f", "f_part"}
    assert scores["donor"] <= 25 < scores["f"]
    assert c.reduce_unit(result) == got
    driver = DRIVER.replace("RUN", "f(p)")
    assert run(tmp_path / "after.c", got + driver) == run(tmp_path / "before.c", src + driver)


def test_no_second_budget():
    """A partial cut enabling an extra helper at the next pass is rolled back."""
    with passes.profile() as stats:
        got = c.reduce_unit(c.load_source(_program(3)))
    assert stats["allocate"]["fallbacks"] == 1
    result = c.load_source(got)
    assert {fd.decl.name for fd in result.functions} == {"donor", "donor_part", "donor_part_2", "f"}
    assert c.reduce_unit(result) == got


def test_selected_functions_only():
    """An unselected caller never contributes capacity to another caller."""
    src = _program(5)
    got = c.reduce_unit(c.load_source(src), functions={"f"})
    assert got.partition("void f(")[0] == src.partition("void f(")[0]
    assert "f_part" not in got


def test_preserve_peak_alternative():
    """A more profitable cut can exceed the available peak when all callers close."""
    low_peak = _one(18, 13)
    high_saving = _one(24, 17)
    options = tuple(planner.alternatives([*high_saving.cuts, *low_peak.cuts], 1))
    assert low_peak in options and high_saving in options
    assert planner.allocate([(32, low_peak, options)]) == (low_peak,)
