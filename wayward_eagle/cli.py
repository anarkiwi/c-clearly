"""Command line for the C census, reduction and cursor analyses."""

import argparse
import json
import multiprocessing
import os
import sys
from contextlib import nullcontext
from functools import partial
from pathlib import Path

from pycparser import c_ast
from tqdm import tqdm

from . import cursors
from .c import load, passes, reduce_unit, regions
from .c.reduce import BYTES
from .census import READERS, Unit, census_all


def _arguments(argv):
    ap = argparse.ArgumentParser(prog="wayward-eagle")
    sub = ap.add_subparsers(dest="command", required=True)
    cur = sub.add_parser("cursors", help="identify persistent indexed advances and resets")
    cur.add_argument("files", nargs="+", metavar="FILE.c")
    cur.add_argument("-I", dest="include", action="append", default=[])
    cen = sub.add_parser("census", help="readability defects of C files, by class")
    cen.add_argument("files", nargs="+", metavar="FILE.c")
    cen.add_argument("-I", dest="include", action="append", default=[], metavar="DIR")
    cen.add_argument("-j", "--jobs", type=int, default=None)
    cen.add_argument("--json", action="store_true", help="sites, counts and complexity as JSON")
    cen.add_argument(
        "--reader",
        dest="readers",
        action="append",
        default=None,
        metavar="NAME",
        help="a function whose one call is no effect-in-condition (default io_read)",
    )
    reg = sub.add_parser(
        "regions", help="factor checks and outline independent regions of generated C"
    )
    reg.add_argument("file", metavar="FILE.c")
    reg.add_argument("-o", dest="out", default=None, metavar="OUT.c")
    reg.add_argument("-I", dest="include", action="append", default=[], metavar="DIR")
    red = sub.add_parser("reduce", help="each function of a C file reduced, as C")
    red.add_argument("files", nargs="+", metavar="FILE.c", type=Path)
    red.add_argument("--out-dir", type=Path, help="one output per input basename")
    red.add_argument("-j", "--jobs", type=int)
    red.add_argument("-o", dest="out", default=None, metavar="OUT.c")
    red.add_argument("-I", dest="include", action="append", default=[], metavar="DIR")
    red.add_argument(
        "--pass-stats",
        action="store_true",
        help="write per-file pass counters and timings to stderr",
    )
    red.add_argument("--status-type", default="int", help="type of exit codes (default int)")
    red.add_argument(
        "--carries",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="carry chains as sums",
    )
    red.add_argument(
        "--recut",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="labelled pieces cut again",
    )
    args = ap.parse_args(argv)
    if args.command == "reduce":
        if not args.out_dir and (len(args.files) > 1 or args.jobs is not None):
            ap.error("batch reduction requires --out-dir")
        if args.out_dir and (args.out or (args.jobs is not None and args.jobs < 1)):
            ap.error("--out-dir requires positive jobs and excludes -o")
    return args


def _cursors(args):
    data = {}
    for path in tqdm(args.files, desc="Cursor graphs", unit="file"):
        unit = Unit(path, args=[f"-I{d}" for d in args.include])
        data[path] = [row for fd in unit.functions for row in cursors.report(unit.flow(fd))]
    print(json.dumps(data, indent=2))
    return 0


def _reduce(path, args):
    status = c_ast.TypeDecl(None, [], None, c_ast.IdentifierType([args.status_type]))
    unit = load(path, args.include)
    with passes.profile() if args.pass_stats else nullcontext() as stats:
        text = reduce_unit(unit, status, carries=args.carries, recut=args.recut)
    data = text.encode(errors=BYTES)
    if args.out_dir:
        (args.out_dir / path.name).write_bytes(data)
    elif args.out:
        Path(args.out).write_bytes(data)
    else:
        sys.stdout.buffer.write(data)
    return {"file": str(path), "passes": stats} if stats is not None else None


def _report(profile):
    if profile is not None:
        print(json.dumps(profile, sort_keys=True), file=sys.stderr)


def _batch(args):
    if not args.out_dir:
        _report(_reduce(args.files[0], args))
        return 0
    inputs = {f.resolve() for f in args.files}
    targets = [args.out_dir / path.name for path in args.files]
    if len(set(targets)) != len(targets) or any(
        p.is_symlink() or (p.exists() and (p.stat().st_nlink > 1 or p.resolve() in inputs))
        for p in targets
    ):
        raise SystemExit("duplicate output or output aliases an input")
    args.out_dir.mkdir(exist_ok=True, parents=True)
    jobs = min(args.jobs or len(os.sched_getaffinity(0)), len(targets))
    with multiprocessing.get_context("forkserver").Pool(jobs) as pool:
        paths, args.files = args.files, None
        done = pool.imap_unordered(partial(_reduce, args=args), paths)
        reports = list(tqdm(done, total=len(targets), desc="reduce", unit="file"))
    for report in reports:
        _report(report)
    return 0


def main(argv=None):
    """Run a subcommand and return its exit status."""
    args = _arguments(argv)
    if args.command == "cursors":
        return _cursors(args)
    if args.command == "regions":
        data = regions.rewrite(load(args.file, args.include))
        if args.out is None:
            sys.stdout.buffer.write(data)
        else:
            with open(args.out, "wb") as output:
                output.write(data)
        return 0
    if args.command == "reduce":
        return _batch(args)
    readers = READERS if args.readers is None else args.readers
    reports = census_all(args.files, args.include, args.jobs, readers=readers)
    if args.json:
        out = {
            path: {
                "sites": [s._asdict() for s in rep.sites],
                "counts": rep.counts(),
                "complexity": rep.complexity,
                "locals": rep.locals,
                "lines": rep.lines,
                "statements": rep.statements,
                "names": dict(zip(("opaque", "declared"), rep.names)),
                "reasons": rep.reasons,
            }
            for path, rep in reports.items()
        }
        json.dump(out, sys.stdout, indent=1, sort_keys=True)
        print()
        return 0
    for path, rep in reports.items():
        print(path)
        for s in rep.sites:
            print(f"  {s.line}: {s.cls} [{s.function}] {s.detail}")
        print("  " + ", ".join(f"{c} {n}" for c, n in rep.counts().items() if n))
    return 0


if __name__ == "__main__":
    sys.exit(main())
