"""Pass execution, scoped attribution and source analysis lifetimes."""

from collections import Counter, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter_ns

from . import query as q
from .flow import Analysis
from .source import validated

_STATS = ContextVar("pass_stats", default=None)


@contextmanager
def profile():
    """Collect per-pass counters for the current reduction, including helper cleanup."""
    stats = defaultdict(Counter)
    token = _STATS.set(stats)
    try:
        yield stats
    finally:
        _STATS.reset(token)


def record(name, event, amount=1):
    """Attribute work to the current profile, when requested."""
    if (stats := _STATS.get()) is not None:
        stats[name][event] += amount


def run(name, transform, *args, **kwargs):
    """Run a transformation with optional inclusive timing."""
    if _STATS.get() is None:
        return transform(*args, **kwargs)
    record(name, "runs")
    start = perf_counter_ns()
    try:
        return transform(*args, **kwargs)
    finally:
        record(name, "elapsed_ns", perf_counter_ns() - start)


class Cleanup:
    """Run an ordered set of cleanup rules with one immutable piece context.

    Each rule depends on the current statement tree. A stable result expires
    when another rule or an intervening control rewrite changes that tree.
    """

    def __init__(self, rules, fixed=frozenset()):
        self.rules, self.fixed = rules, fixed
        self.stable = {}

    def run(self, items, names):
        """Apply the requested rules once, skipping already settled inputs."""
        return self._sweep(items, tuple(map(q.key, items)), names)[0]

    def _sweep(self, items, shape, names):
        for name in names:
            if self.stable.get(name) == shape:
                record(name, "skips")
                continue
            result = run(name, self.rules[name], items)
            after = shape if result == items else tuple(map(q.key, result))
            if shape != after:
                record(name, "changes")
            if shape == after or name in self.fixed:
                self.stable[name] = after
            items, shape = result, after
        return items, shape

    def settle(self, items):
        """Revisit dirty rules to a fixed point, stopping on a repeated shape."""
        seen = set()
        shape = tuple(map(q.key, items))
        while any(self.stable.get(name) != shape for name in self.rules):
            if shape in seen:
                record("cleanup", "cycles")
                break
            seen.add(shape)
            items, shape = self._sweep(items, shape, self.rules)
        return items


class Manager:
    """Hold facts for one Clang tree. A reparse replaces every node and symbol."""

    def __init__(self, unit):
        self.unit = unit
        self._facts = {}
        self._settled = set()

    def analysis(self, fd):
        """Share the lazy flow and structural facts within this tree."""
        if fd not in self.unit.sema:
            raise ValueError("stale function")
        if fd not in self._facts:
            record("analysis", "builds")
            self._facts[fd] = Analysis(self.unit, fd)
        else:
            record("analysis", "hits")
        return self._facts[fd]

    def discover(self, name, transform, facts):
        """Remember exhausted source passes only for the current revision."""
        if facts.unit is not self.unit:
            raise ValueError("stale source analysis")
        key = (name, facts.fd)
        if key in self._settled:
            record(name, "skips")
            return []
        edits = run(name, transform, facts)
        if not edits:
            self._settled.add(key)
        else:
            record(name, "edits", len(edits))
        return edits

    def refresh(self, groups, review=None):
        """Validate disjoint edits as a batch and invalidate facts only on success."""
        changed = run("validate", validated, self.unit, groups, refresh=True)
        if review and changed is not self.unit:
            changed = review(changed)
        if changed is None or changed is self.unit:
            return False
        record("analysis", "invalidated", len(self._facts))
        self._facts.clear()
        self._settled.clear()
        self.unit = changed
        return True
