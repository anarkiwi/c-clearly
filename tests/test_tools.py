"""The scripts under ``tools/`` run as their docs say."""

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import TOOLS

_SPEC = importlib.util.spec_from_file_location("ioccc_score", TOOLS / "ioccc_score.py")
SCORE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(SCORE)


@pytest.mark.skipif(shutil.which("gcc") is None, reason="needs gcc")
def test_a_build_past_its_timeout_is_no_build(tmp_path):
    """An IOCCC build that compiles is one; one gcc does not finish in time is not, so the
    score goes on to the next entry."""
    src = tmp_path / "t.c"
    src.write_text("int main(void) { return 0; }\n", encoding="utf-8")
    flags = ([], [])
    assert SCORE.build(src, flags, tmp_path / "a.out", tmp_path)
    assert not SCORE.build(src, flags, tmp_path / "b.out", tmp_path, timeout=1e-4)
    assert not (tmp_path / "b.out").exists()


@pytest.mark.skipif(shutil.which("gcc") is None, reason="needs gcc")
def test_main_falling_off_is_found_and_assumed_when_gcc_is_slow(tmp_path):
    """``main`` running off its end is found; one gcc does not judge in time is taken to, so
    its exit status is not compared."""
    (tmp_path / "ok.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")
    (tmp_path / "off.c").write_text("int main(int c) { if (c) return 1; }\n", encoding="utf-8")
    flags = (["-std=c89"], [])
    assert SCORE.main_falls_off(tmp_path / "off.c", flags, tmp_path)
    assert not SCORE.main_falls_off(tmp_path / "ok.c", flags, tmp_path)
    assert SCORE.main_falls_off(tmp_path / "ok.c", flags, tmp_path, timeout=1e-4)


@pytest.fixture(name="reduction")
def reduction_module(monkeypatch):
    """The paired measurement command with its sibling scripts on the import path."""
    monkeypatch.syspath_prepend(str(TOOLS))
    spec = importlib.util.spec_from_file_location(
        "reduction_metrics", TOOLS / "reduction_metrics.py"
    )
    report = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, report)
    spec.loader.exec_module(report)
    return report


def test_reduction_metrics(tmp_path, reduction):
    """A paired measurement includes helpers, jumps and failed compilations."""
    src = tmp_path / "probe.c"
    src.write_text("int f(int n){if(n)goto done;return 1;done:return 0;}", encoding="utf-8")
    row = reduction.measure((src, tmp_path / "result", [], 60))
    assert row["outcome"] == "ok"
    assert row["stable"] and row["lost_comments"] == 0
    assert "tidy" not in row
    assert row["before"]["gotos"] == 1
    assert row["before"]["functions"]["f"]["complexity"] > 0
    assert row["after"]["object_bytes"] > 0 and row["peak_kib"] > 0
    src.write_text("int f( {", encoding="utf-8")
    failed = reduction.measure((src, tmp_path / "bad", [], 60))
    assert failed["outcome"] == "reduce" and "CError" in failed["error"]
    with pytest.raises(ValueError, match="incomplete"):
        reduction.summary([row, failed])


def test_budget_counts_only_input_definitions(tmp_path, reduction):
    """Header functions never enter the sum, peak, or number above the limit."""
    header = tmp_path / "lib.h"
    header.write_text("static int lib(int x){" + "if(x)x--;" * 40 + "return x;}", encoding="utf8")
    src = tmp_path / "test.c"
    src.write_text(
        '#include "lib.h"\nint f(register int x){/* keep */' + "if(x)x--;" * 26 + "return lib(x);}",
        encoding="utf8",
    )
    row = reduction.measure((src, tmp_path / "result", [f"-I{tmp_path}"], 60))
    assert row["outcome"] == "ok"
    values = reduction.summary([row])
    assert values["total"] == values["maximum"] == 26
    assert values["excess25"] == values["over25"] == 1
    assert values["lost_comments"] == values["unstable"] == 0
    row["after"]["functions"]["f"]["charges"]["if"] -= 1
    assert reduction.summary([row], handwritten=True)["model_gap"] == 1
    with pytest.raises(ValueError, match="disagrees"):
        reduction.summary([row])
    del row["after"]["functions"]["f"]
    with pytest.raises(ValueError, match="lost functions"):
        reduction.summary([row])


def test_missing_corpus(tmp_path, reduction, monkeypatch):
    """Never leave a successful report for a partial rerun."""
    report = tmp_path / "ratchet.json"
    report.write_text("{}", encoding="utf8")
    monkeypatch.setattr(reduction.perf, "csmith", lambda *_: [])
    monkeypatch.setattr(sys, "argv", ["reduction_metrics", "--out", str(tmp_path), "--ratchet"])
    with pytest.raises(ValueError, match="50 Csmith"):
        reduction.main()
    assert not report.exists()


def test_reduction_budget(tmp_path):
    """Exercise the shipped config and budgets against an actual regression."""
    vc = Path(sys.executable).with_name("virtuous-cycles")
    if not vc.exists():
        pytest.skip("needs virtuous-cycles")
    for name in ("virtuous-cycles.toml", "budgets/reduction.json"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        shutil.copy(TOOLS.parent / name, tmp_path / name)
    values = json.loads((tmp_path / "budgets/reduction.json").read_text(encoding="utf8"))["budgets"]
    path = tmp_path / "out/ratchet/ratchet.json"
    path.parent.mkdir(parents=True)

    def check():
        path.write_text(json.dumps(values), encoding="utf8")
        return subprocess.run(
            [vc, "-q", "check"], cwd=tmp_path, capture_output=True, text=True, check=False
        )

    values["csmith:maximum"] -= 1
    assert check().returncode == 0
    values["hand:behind_total"] += 1
    result = check()
    assert result.returncode == 1 and "hand:behind_total" in result.stdout + result.stderr
    values["hand:behind_total"] -= 1
    values["csmith:excess25"] += 1
    result = check()
    assert result.returncode == 1 and "csmith:excess25" in result.stdout + result.stderr


def test_competition(tmp_path, reduction):
    """Score fixed code under the same flags and omit included definitions."""
    (tmp_path / "api.h").write_text("static int g(int n){if(n)return 1;return 0;}", encoding="utf8")
    src = tmp_path / "input.c"
    src.write_text(
        '#include "api.h"\nint f(int x){if(x)return g(x);else return 2;}', encoding="utf8"
    )
    row = reduction.measure((src, tmp_path / "result", [f"-I{tmp_path}"], 60), compete=True)
    assert row["outcome"] == "ok" and not row["fallback"]
    assert row["before"]["total"] == 2 and row["tidy"]["total"] == 1
    assert row["after"]["total"] <= 1


def test_competition_fallback(tmp_path, reduction):
    """Removing else can leak a declaration into a scope with a conflicting name."""
    src = tmp_path / "input.c"
    src.write_text(
        "int f(int n){int a=n; if(n)return a;else {int a=2; return a;}}", encoding="utf8"
    )
    row = reduction.measure((src, tmp_path / "result", [], 60), compete=True)
    assert row["outcome"] == "ok" and row["fallback"]
    assert row["tidy"]["total"] == row["before"]["total"] == 2
    assert (tmp_path / "result/tidy.c").read_bytes() == src.read_bytes()


def test_uncompensated_losses(reduction):
    """Compare each file to the better of original and fixed input for each metric."""
    scores = reduction.competition.scores
    rows = [
        {
            "before": scores([original]),
            "tidy": scores([tidy]),
            "after": scores([we]),
            "fallback": False,
        }
        for original, tidy, we in ((30, 24, 27), (50, 50, 3), (2, 4, 3))
    ]
    values, lines = {}, []
    reduction.competition.report("hand", rows, values, lines)
    assert values == {
        "hand:behind_total": 4,
        "hand:behind_maximum": 4,
        "hand:behind_over25": 1,
        "hand:behind_excess25": 2,
    }
    assert "| hand | Wayward Eagle | 33 | 27 | 1 | 2 |" in lines


def test_competition_publish(tmp_path, reduction, monkeypatch):
    """A completed run emits the CI table and budgets. A failed rerun invalidates both."""
    src = tmp_path / "sample.c"
    src.write_text("int f(int n){if(n)return 1;else return 2;}", encoding="utf8")
    monkeypatch.setattr(reduction, "fixed", lambda _: {"hand": [(src, [])]})
    monkeypatch.setattr(sys, "argv", ["reduction_metrics", "--out", str(tmp_path), "--ratchet"])
    assert reduction.main() == 0
    table = tmp_path / "comparison.md"
    report = tmp_path / "ratchet.json"
    assert "| hand | clang-tidy (0 retries) | 1 |" in table.read_text(encoding="utf8")
    assert json.loads(report.read_text(encoding="utf8"))["hand:behind_total"] == 0
    src.write_text("int f( {", encoding="utf8")
    assert reduction.main() == 1
    assert not table.exists() and not report.exists()
