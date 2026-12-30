"""Compare the fixed inputs against the pinned clang-tidy readability fixes."""

import subprocess

import cognitive_check
from wayward_eagle import census

CHECKS = (
    "readability-else-after-return",
    "readability-redundant-control-flow",
    "readability-redundant-nested-if",
    "readability-simplify-boolean-expr",
    "readability-avoid-return-with-void-value",
)
KEYS = ("total", "maximum", "over25", "excess25")


def scores(values):
    """Complexity of all definitions in a translation unit, including helpers."""
    return {
        "total": sum(values),
        "maximum": max(values, default=0),
        "over25": sum(s > 25 for s in values),
        "excess25": sum(max(0, s - 25) for s in values),
    }


def baseline(dest, flags, before):
    """Retry uncompilable scope edits from pristine input without else-after-return."""
    source = (dest / "before.c").read_bytes()
    path = dest / "tidy.c"
    for checks in (CHECKS, CHECKS[1:]):
        path.write_bytes(source)
        fallback = checks != CHECKS
        subprocess.run(
            [
                census.executable(),
                "--quiet",
                "--config={}",
                "--checks=-*," + ",".join(checks),
                "--fix",
                path,
                "--",
                *flags,
            ],
            capture_output=True,
            check=True,
        )
        if path.read_bytes() == source:
            return {key: before[key] for key in KEYS}, fallback
        build = subprocess.run(
            ["gcc", "-w", *flags, "-fsyntax-only", path], capture_output=True, check=False
        )
        if not build.returncode:
            break
    build.check_returncode()
    tidy = cognitive_check.tidy_scores(str(path), flags)
    return scores([tidy.get(name, 0) for name in before["functions"]]), fallback


def report(name, rows, values, lines):
    """Charge per-input losses so improvements elsewhere cannot cancel them."""
    for key in KEYS:
        values[f"{name}:behind_{key}"] = sum(
            max(0, r["after"][key] - min(r["before"][key], r["tidy"][key])) for r in rows
        )
    retries = sum(r["fallback"] for r in rows)
    for arm, label in (
        ("before", "Original"),
        ("tidy", f"clang-tidy ({retries} retries)"),
        ("after", "Wayward Eagle"),
    ):
        totals = [(max if key == "maximum" else sum)(r[arm][key] for r in rows) for key in KEYS]
        lines.append("| " + " | ".join(map(str, [name, label, *totals])) + " |")
