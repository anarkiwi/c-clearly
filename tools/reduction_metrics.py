"""Paired whole-file metrics with one fresh Linux worker per input."""

import argparse
import json
import multiprocessing
import resource
import signal
import subprocess
import time
from collections import Counter
from functools import partial
from itertools import chain
from pathlib import Path

from pycparser import c_ast
from tqdm import tqdm

import cognitive_check
import competition
import perf
from wayward_eagle import c, census
from wayward_eagle.c.query import cognitive_parts
from wayward_eagle.c.reduce import BYTES
from wayward_eagle.c.spelling import comments


def breakdown(fd):
    """Separate nesting penalties from base costs for the reduction backlog."""
    charges = Counter()
    for part in cognitive_parts(fd.body):
        charges[part.kind] += 1
        charges["nesting"] += part.cost - 1
    return charges


def metrics(path, flags, unit):
    """Measure every function including generated helpers."""
    obj = path.with_suffix(".o")
    subprocess.run(
        ["gcc", "-w", "-O1", *flags, "-c", str(path), "-o", str(obj)],
        capture_output=True,
        check=True,
    )
    tidy = cognitive_check.tidy_scores(str(path), flags)
    functions = {}
    for fd in unit.functions:
        name = fd.decl.name
        begin, end = unit.span(fd)
        functions[name] = {
            "complexity": tidy.get(name, 0),
            "lines": end - begin + 1,
            "charges": breakdown(fd),
            "gotos": sum(isinstance(n, c_ast.Goto) for n in c.walk(fd.body)),
        }
    scores = [f["complexity"] for f in functions.values()]
    return {
        "functions": functions,
        "count": len(functions),
        **competition.scores(scores),
        "gotos": sum(f["gotos"] for f in functions.values()),
        "lines": len(unit.text.splitlines()),
        "object_bytes": obj.stat().st_size,
    }


def changes(row, paths):
    """Count lost comments and new functions."""
    before, after = (Counter(m.group() for m in comments(p.read_bytes())) for p in paths)
    functions = row["after"]["functions"]
    helpers = functions.keys() - row["before"]["functions"].keys()
    row.update(
        comments=before.total(),
        lost_comments=(before - after).total(),
        helpers=len(helpers),
        tiny_helpers=sum(functions[h]["complexity"] < 3 for h in helpers),
    )


def compare(row, src, dest, flags):
    """Reuse the input and output syntax trees for scoring and repeat reduction."""
    start = time.perf_counter()
    unit = c.load(src, args=flags)
    loaded = time.perf_counter()
    text = c.reduce_unit(unit)
    row.update(
        load_s=loaded - start,
        reduce_s=time.perf_counter() - loaded,
        peak_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
    )
    before, after = dest / "before.c", dest / "after.c"
    before.write_bytes(unit.text)
    after.write_bytes(text.encode(errors=BYTES))
    row["outcome"] = "before"
    row["before"] = metrics(before, flags, unit)
    row["outcome"] = "after"
    unit = c.load(after, args=flags)
    row["after"] = metrics(after, flags, unit)
    changes(row, (before, after))
    row["outcome"] = "repeat"
    row["stable"] = text == c.reduce_unit(unit)
    row["outcome"] = "ok"


def measure(job, *, compete=False):
    """Retain partial measurements and identify failures by stage."""
    src, dest, flags, timeout = job
    dest.mkdir(parents=True, exist_ok=True)
    handler = signal.signal(signal.SIGALRM, perf.alarm)
    signal.alarm(timeout)
    config, census.CONFIG = census.CONFIG, cognitive_check.CONFIG
    row = {"file": str(src), "outcome": "reduce"}
    try:
        compare(row, src, dest, flags)
        if compete:
            row["outcome"] = "clang-tidy fixes"
            row["tidy"], row["fallback"] = competition.baseline(dest, flags, row["before"])
            row["outcome"] = "ok"
    except perf.Slow:
        row["error"] = "timeout"
    except subprocess.CalledProcessError as exc:
        row["error"] = exc.stderr.decode(errors="replace")
    except Exception as exc:  # pylint: disable=broad-exception-caught
        row["error"] = repr(exc)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, handler)
        census.CONFIG = config
    return row


def summary(rows, *, handwritten=False):
    """Lower-is-better budgets for one complete, fixed corpus."""
    if not rows or any(row["outcome"] != "ok" for row in rows):
        raise ValueError("cannot budget an empty or incomplete corpus")
    disagreement = 0
    outputs = [row["after"] for row in rows]
    for row in rows:
        after = row["after"]["functions"]
        if missing := row["before"]["functions"].keys() - after.keys():
            raise ValueError(f"{row['file']} lost functions {sorted(missing)}")
        for name, function in after.items():
            gap = abs(function["complexity"] - sum(function["charges"].values()))
            disagreement += gap
            if gap and not handwritten:
                raise ValueError(f"{row['file']} {name} disagrees with clang-tidy")
    return {
        **({"model_gap": disagreement} if handwritten else {}),
        "total": sum(out["total"] for out in outputs),
        "maximum": max(out["maximum"] for out in outputs),
        "over25": sum(out["over25"] for out in outputs),
        "excess25": sum(out["excess25"] for out in outputs),
        "gotos": sum(out["gotos"] for out in outputs),
        "unstable": sum(not row["stable"] for row in rows),
        **{
            key: sum(row[key] for row in rows)
            for key in ("helpers", "tiny_helpers", "lost_comments")
        },
    }


def fixed(out):
    """Include all static inputs, even those without a terminating execution."""
    generated = perf.csmith("1:51", out / "inputs")
    fixtures = sorted(Path("tests/fixtures/fuzz").glob("*.c"))
    if len(generated) != 50 or len(fixtures) != 30:
        raise ValueError("expected 50 Csmith programs and 30 fuzz fixtures")
    return {
        "hand": [
            (Path("hand") / name, []) for name in ("cJSON.c", "ini.c", "lodepng.c", "zpipe.c")
        ],
        "csmith": [(p, flags) for _, p, flags in generated],
        "fuzz": [(p, []) for p in fixtures],
    }


def run(args):
    """Save diagnostics for failed pairs and publish budgets only for a complete run."""
    report = args.out / "ratchet.json"
    if args.ratchet:
        report.unlink(missing_ok=True)
        comparison = args.out / "comparison.md"
        comparison.unlink(missing_ok=True)
        corpora = fixed(args.out)
    else:
        corpora = {"input": [(p, [f"-I{d}" for d in args.includes]) for p in args.files]}
    jobs = [
        (p, args.out / str(i), ["-std=gnu11", f"-I{p.parent.resolve()}", *flags], args.timeout)
        for i, (p, flags) in enumerate(chain.from_iterable(corpora.values()))
    ]
    with multiprocessing.get_context("forkserver").Pool(args.j, maxtasksperchild=1) as pool:
        rows = list(
            tqdm(
                pool.imap(partial(measure, compete=args.ratchet), jobs),
                total=len(jobs),
                unit="file",
            )
        )
    (args.out / "metrics.json").write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
    if any(row["outcome"] != "ok" for row in rows):
        return 1
    if args.ratchet:
        values = {}
        lines = [
            "## Cognitive complexity",
            "",
            "| Corpus | Tool | Total | Peak | Above 25 | Excess |",
            "|---|---|---:|---:|---:|---:|",
        ]
        offset = 0
        for name, inputs in corpora.items():
            group = rows[offset : offset + len(inputs)]
            totals = summary(group, handwritten=name == "hand")
            competition.report(name, group, values, lines)
            values.update({f"{name}:{key}": value for key, value in totals.items()})
            offset += len(inputs)
        comparison.write_text("\n".join(lines) + "\n", encoding="utf-8")
        report.write_text(json.dumps(values, indent=2) + "\n", encoding="utf-8")
    return 0


def main():
    """Write one JSON record per input in command line order."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", type=Path, nargs="*")
    parser.add_argument(
        "--ratchet", action="store_true", help="measure fixed Csmith and fuzz corpora"
    )
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("-I", dest="includes", action="append", default=[])
    parser.add_argument("-j", type=int, default=1)
    parser.add_argument("--timeout", type=int, default=120)
    args = parser.parse_args()
    if args.ratchet == bool(args.files) or (args.ratchet and args.includes):
        parser.error("choose either --ratchet or input files with optional -I")
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
