"""Canonical cognitive cost and selection of non-overlapping source intervals."""

from bisect import bisect_right
from typing import NamedTuple

from pycparser import c_ast

from . import query as q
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
        return self.removed >= other.removed and (
            self.saved > other.saved
            or (
                self.saved == other.saved
                and self.peak <= other.peak
                and (self.jump_delta, self.args) <= (other.jump_delta, other.args)
            )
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


def intervals(candidates, score, limit, relief=0):
    """Weighted interval scheduling with one layer per available helper.

    Each endpoint holds the nondominated plans for that prefix and cardinality.
    A cut extends only the preceding layer at its last compatible endpoint.
    A feasible solution removing relief points bounds the minimum removal
    required even if every remaining helper takes the largest possible cut.
    """
    ordered = sorted(candidates, key=lambda cut: (cut.span.end, cut.span.start))
    predecessors = _predecessors(ordered)
    winner = Plan()
    previous = [(winner,)] * (len(ordered) + 1)
    target = min(relief, score - THRESHOLD)
    largest = max((cut.removed for cut in ordered), default=0)
    for remaining in reversed(range(limit)):
        required = target - remaining * largest
        layer = [()]
        for cut, index in zip(ordered, predecessors):
            layer.append(_extend(layer[-1], previous[index], cut, required))
        if not layer[-1]:
            break
        winner = min(winner, *layer[-1], key=lambda p: p.cost(score))
        previous = layer
    return winner
