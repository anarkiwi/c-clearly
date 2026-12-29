"""Paired whole-file metrics with one fresh Linux worker per input."""

import argparse
import json
import multiprocessing
import resource
import signal
import subprocess
import time
from collections import Counter
from pathlib import Path

from pycparser import c_ast
from tqdm import tqdm

import cognitive_check
import perf
from wayward_eagle import c, census
from wayward_eagle.c.reduce import BYTES
from wayward_eagle.c.spelling import comments


def metrics(path, flags, unit):
    """Measure every function including generated helpers."""
    obj = path.with_suffix(".o")
    subprocess.run(
        ["gcc", "-w", "-O1", *flags, "-c", str(path), "-o", str(obj)],
        capture_output=True,
        check=True,
    )
    scores = cognitive_check.tidy_scores(str(path), flags)
    functions = {}
    for fd in unit.functions:
        name = fd.decl.name
        begin, end = unit.span(fd)
        functions[name] = {
            "complexity": scores.get(name, 0),
            "lines": end - begin + 1,
            "gotos": sum(isinstance(n, c_ast.Goto) for n in c.walk(fd.body)),
        }
    return {
        "functions": functions,
        "count": len(functions),
        "total": sum(scores.values()),
        "maximum": max(scores.values(), default=0),
        "over25": sum(s > 25 for s in scores.values()),
        "gotos": sum(f["gotos"] for f in functions.values()),
        "lines": len(unit.text.splitlines()),
        "object_bytes": obj.stat().st_size,
    }


def changes(row, paths):
    """Count inserted and deleted lines, dropped comments and newly defined functions."""
    diff = subprocess.run(
        ["git", "diff", "--no-index", "--numstat", "--text", *paths],
        capture_output=True,
        check=False,
    )
    if diff.returncode not in (0, 1):
        diff.check_returncode()
    added, removed = map(int, diff.stdout.split()[:2]) if diff.stdout else (0, 0)
    before, after = (Counter(m.group() for m in comments(p.read_bytes())) for p in paths)
    functions = row["after"]["functions"]
    helpers = functions.keys() - row["before"]["functions"].keys()
    row.update(
        added=added,
        removed=removed,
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


def measure(job):
    """Retain partial measurements and identify failures by stage."""
    src, dest, flags, timeout = job
    dest.mkdir(parents=True, exist_ok=True)
    handler = signal.signal(signal.SIGALRM, perf.alarm)
    signal.alarm(timeout)
    config, census.CONFIG = census.CONFIG, cognitive_check.CONFIG
    row = {"file": str(src), "outcome": "reduce"}
    try:
        compare(row, src, dest, flags)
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


def main():
    """Write one JSON record per input in command line order."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", type=Path, nargs="+")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("-I", dest="includes", action="append", default=[])
    parser.add_argument("-j", type=int, default=1)
    parser.add_argument("--timeout", type=int, default=120)
    args = parser.parse_args()
    jobs = [
        (
            p,
            args.out / str(i),
            ["-std=gnu11", f"-I{p.parent.resolve()}", *(f"-I{d}" for d in args.includes)],
            args.timeout,
        )
        for i, p in enumerate(args.files)
    ]
    with multiprocessing.get_context("forkserver").Pool(args.j, maxtasksperchild=1) as pool:
        rows = list(tqdm(pool.imap(measure, jobs), total=len(jobs), unit="file"))
    (args.out / "metrics.json").write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
    return int(any(r["outcome"] != "ok" for r in rows))


if __name__ == "__main__":
    raise SystemExit(main())
