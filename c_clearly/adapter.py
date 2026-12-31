"""virtuous-cycles adapter ``c-clearly-census``: the census' site counts and per-file measures
as keys (docs/census.md)."""

import glob
import pathlib
from collections import Counter

from .c.flow import REASONS
from .census import CLASSES, COGNITIVE, READERS, census_all

#: The per-file measures ``combine`` may weight beside classes (docs/census.md, *Ratchet*).
MAXIMA = ("lines", "statements")
MEASURES = (*MAXIMA, "locals", *(f"locals:{r}" for r in REASONS))


def _measures(rep):
    """``{measure: value}`` of one file's report, :data:`MEASURES` in order."""
    out = {m: max(getattr(rep, m).values(), default=0) for m in MAXIMA}
    out["locals"] = sum(rep.locals.values())
    for r in REASONS:
        out[f"locals:{r}"] = sum(c[r] for c in rep.reasons.values())
    return out


def _weights(combine):
    """Each weighted component contributes to exactly one combined key."""
    weights = {}
    for name, terms in combine.items():
        for component, weight in terms.items():
            if component == COGNITIVE:
                raise ValueError(f"{COGNITIVE} is recorded by total and cannot be combined")
            if component not in CLASSES and component not in MEASURES:
                raise ValueError(f"combine names no class or measure: {component}")
            if component in weights:
                raise ValueError(f"multiple combine groups for {component}")
            weights[component] = name, weight
    return weights


def _counts(rep, by_function):
    """Site counts and measures, with zeros for every file-level class."""
    if by_function:
        counts = Counter((s.cls, s.function) for s in rep.sites if s.cls != COGNITIVE)
        for (cls, fn), n in counts.items():
            yield cls, fn, n
    else:
        for cls, n in rep.counts().items():
            if cls != COGNITIVE:
                yield cls, "", n
    for measure, value in _measures(rep).items():
        yield measure, "", value


def _keys(options):
    reasons = options.get("reasons", "{stem}:locals:{reason}")
    keys = {m: options.get(m, f"{{stem}}:{m}") for m in (*MAXIMA, "locals")}
    keys.update({f"locals:{r}": reasons and reasons.replace("{reason}", r) for r in REASONS})
    return keys


def _reports(options):
    files = sorted({p for g in options["files"] for p in glob.glob(g, recursive=True)})
    if not files:
        raise ValueError(f"no files match {options['files']}")
    return census_all(files, options.get("include", ()), readers=options.get("readers", READERS))


def adapter(options):
    """Return the c-clearly-census metrics configured in docs/census.md."""
    template = options.get("key", "{stem}:{class}")
    total = options.get("total", "{stem}:cognitive-complexity")
    keys = _keys(options)
    weights = _weights(options.get("combine", {}))
    out = Counter()
    for path, rep in _reports(options).items():
        names = {"stem": pathlib.Path(path).stem, "path": path}
        out[total.format(**names)] += sum(rep.complexity.values())
        for component, fn, value in _counts(rep, "{function}" in template):
            if component in keys and component not in weights:
                if keys[component]:
                    key = keys[component].format(**names)
                    out[key] = max(out[key], value) if component in MAXIMA else out[key] + value
            else:
                cls, weight = weights.get(component, (component, 1))
                key = template.format(function=fn, **names, **{"class": cls})
                out[key] += value * weight
    return dict(out)
