"""Paired whole-file metrics with one fresh Linux worker per input."""

import argparse
import json
import multiprocessing
import resource
import signal
import subprocess
from pathlib import Path

from pycparser import c_ast
from tqdm import tqdm

import cognitive_check
import perf
from wayward_eagle import c, census
from wayward_eagle.c.reduce import BYTES


def metrics(path, flags):
    """Measure every function including generated helpers."""
    obj = path.with_suffix(".o")
    subprocess.run(
        ["gcc", "-w", "-O1", *flags, "-c", str(path), "-o", str(obj)],
        capture_output=True,
        check=True,
    )
    unit = c.load(path, args=flags)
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


def measure(job):
    """Retain partial measurements and identify failures by stage."""
    src, dest, flags, timeout = job
    dest.mkdir(parents=True, exist_ok=True)
    handler = signal.signal(signal.SIGALRM, perf.alarm)
    signal.alarm(timeout)
    config, census.CONFIG = census.CONFIG, cognitive_check.CONFIG
    row = {"file": str(src), "outcome": "reduce"}
    try:
        text, loading, reducing = perf.reduce_input(src, flags)
        row.update(
            load_s=loading,
            reduce_s=reducing,
            peak_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        )
        for stage, data in (("before", src.read_bytes()), ("after", text.encode(errors=BYTES))):
            path = dest / (stage + ".c")
            path.write_bytes(data)
            row["outcome"] = stage
            row[stage] = metrics(path, flags)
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
