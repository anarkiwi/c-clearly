"""Canonical cognitive cost and selection of non-overlapping source intervals."""

from bisect import bisect_right
from itertools import accumulate, chain
from typing import NamedTuple

from pycparser import c_ast

from . import passes, query as q
from .flow import parameters

THRESHOLD = 25


class Cost(NamedTuple):
    """Primary objectives followed by control and interface overhead."""

    excess: int
    over: int
    total: int
    peak: int
    gotos: int
    helpers: int
    arguments: int

    @classmethod
    def of(cls, scores, jumps=0, arguments=0):
        """Include the caller and every generated function."""
        scores = tuple(scores)
        return cls(
            sum(max(v - THRESHOLD, 0) for v in scores),
            sum(v > THRESHOLD for v in scores),
            sum(scores),
            max(scores, default=0),
            jumps,
            max(0, len(scores) - 1),
            arguments,
        )

    @classmethod
    def functions(cls, functions):
        """Score rendered-function candidates before committing their definitions."""
        return cls.of(
            (q.cognitive(f.body) for f in functions),
            sum(isinstance(n, c_ast.Goto) for f in functions for n in q.walk(f.body)),
            sum(len(parameters(f)) for f in functions),
        )

    @classmethod
    def pieces(cls, pieces):
        """Score statement-list plans including conditions and generated calls."""
        return cls.of(
            (q.cognitive(c_ast.Compound(p.items)) for p in pieces),
            sum(isinstance(n, c_ast.Goto) for p in pieces for st in p.items for n in q.walk(st)),
            sum(len(p.args) for p in pieces),
        )

    def combine(self, other):
        """Aggregate independent callers, counting only their generated helpers."""
        return Cost(
            self.excess + other.excess,
            self.over + other.over,
            self.total + other.total,
            max(self.peak, other.peak),
            self.gotos + other.gotos,
            self.helpers + other.helpers,
            self.arguments + other.arguments,
        )

    def permits(self, alternative):
        """No primary objective may regress when replacing a complete plan."""
        return all(a <= b for a, b in zip(alternative[:4], self[:4]))


class Plan(NamedTuple):
    """Additive savings and the largest helper across disjoint source intervals."""

    cuts: tuple = ()
    removed: int = 0
    saved: int = 0
    peak: int = 0
    args: int = 0
    jump_delta: int = 0

    def add(self, cut):
        """Extend a prefix by a compatible single-entry region."""
        return Plan(
            (*self.cuts, cut),
            self.removed + cut.removed,
            self.saved + cut.removed - cut.span.cost,
            max(self.peak, cut.span.cost),
            self.args + len(cut.refs),
            self.jump_delta - cut.jumps_saved,
        )

    def cost(self, score):
        """Cost after charging the caller's exit tests and all helper bodies."""
        caller = score - self.removed
        return Cost(
            max(0, caller - THRESHOLD),
            int(caller > THRESHOLD),
            score - self.saved,
            max(caller, self.peak),
            self.jump_delta,
            len(self.cuts),
            self.args,
        )

    def dominates(self, other):
        """Any common suffix leaves this plan at least as good."""
        return (
            self.removed >= other.removed
            and self.peak <= other.peak
            and self.jump_delta <= other.jump_delta
            and (self.saved, -self.jump_delta, -self.args)
            >= (other.saved, -other.jump_delta, -other.args)
        )


def _extend(best, prefix, cut, required):
    minimum = required - cut.removed
    for plan in prefix:
        if plan.removed < minimum:
            continue
        proposal = plan.add(cut)
        if not any(p.dominates(proposal) for p in best):
            best = tuple(p for p in best if not proposal.dominates(p)) + (proposal,)
    return best


def _predecessors(ordered):
    ends = [cut.span.end for cut in ordered]
    return [bisect_right(ends, cut.span.start) for cut in ordered]


def alternatives(candidates, limit, target=0):
    """Weighted interval scheduling with one layer per available helper.

    Each endpoint holds the nondominated plans for that prefix and cardinality.
    A cut extends only the preceding layer at its last compatible endpoint.
    A feasible solution removing target points bounds the minimum removal
    required even if every remaining helper takes the largest possible cut.
    """
    ordered = sorted(candidates, key=lambda cut: (cut.span.end, cut.span.start))
    predecessors = _predecessors(ordered)
    yield Plan()
    previous = [(Plan(),)] * (len(ordered) + 1)
    largest = max((cut.removed for cut in ordered), default=0)
    for remaining in reversed(range(limit)):
        required = target - remaining * largest
        layer = [()]
        for cut, index in zip(ordered, predecessors):
            layer.append(_extend(layer[-1], previous[index], cut, required))
        if not layer[-1]:
            break
        yield from layer[-1]
        previous = layer


def intervals(candidates, score, limit, relief=0):
    """Best standalone plan, using the greedy savings as a feasible lower bound."""
    options = alternatives(candidates, limit, min(relief, score - THRESHOLD))
    return min(options, key=lambda plan: plan.cost(score))


def _minimum(costs):
    return Cost(*map(min, zip(*costs))) if costs else None


def _bounds(suffix, options):
    """Optimistic costs for each capacity, one independent minimum per measure."""
    return [
        _minimum(
            [
                suffix[k - c.helpers].combine(c)
                for _, c in options
                if c.helpers <= k and suffix[k - c.helpers] is not None
            ]
        )
        for k in range(len(suffix))
    ]


def _offer(bucket, cost, plans):
    """Compare prefixes with equal helper count and number over threshold."""
    for other in tuple(bucket):
        if _dominates(other, cost):
            return
        if _dominates(cost, other):
            del bucket[other]
    bucket[cost] = plans


def _dominates(a, b):
    return (
        a.excess <= b.excess
        and a.total <= b.total
        and a.gotos <= b.gotos
        and a.peak <= b.peak
        and (a.excess, a.total, a.gotos, a.arguments) <= (b.excess, b.total, b.gotos, b.arguments)
    )


def _layer(frontier, options, suffix, budget):
    out = {}
    for prefix, plans in frontier.items():
        for plan, delta in options:
            cost = prefix.combine(delta)
            remaining = budget.helpers - cost.helpers
            if remaining < 0 or suffix[remaining] is None:
                passes.record("allocate", "budget_rejections")
                continue
            bound = cost.combine(suffix[remaining])
            if bound.gotos > budget.gotos or not budget.permits(bound):
                passes.record("allocate", "cost_rejections")
                continue
            _offer(out.setdefault((cost.helpers, cost.over), {}), cost, (*plans, plan))
    return dict(chain.from_iterable(bucket.items() for bucket in out.values()))


def allocate(groups):
    """Choose one plan per caller under the aggregate standalone cost.

    Independent minima for the unprocessed suffix give an optimistic bound
    on every objective, even when no single plan achieves all minima.
    """
    empty = Cost.of(())
    baseline = tuple(plan for _, plan, _ in groups)
    budget = empty
    options = []
    for score, plan, choices in groups:
        budget = budget.combine(plan.cost(score))
        options.append([(p, p.cost(score)) for p in choices])
    suffix = list(accumulate(reversed(options), _bounds, initial=[empty] * (budget.helpers + 1)))
    frontier = {empty: ()}
    for row, bound in zip(options, reversed(suffix[:-1])):
        frontier = _layer(frontier, row, bound, budget)
    best = min(frontier)
    return frontier[best] if best[:4] < budget[:4] else baseline
