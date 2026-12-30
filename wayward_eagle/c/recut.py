"""Revisit labelled and complex functions after finishing opens new cuts."""

from typing import NamedTuple

from pycparser import c_ast

from . import query as q
from .planner import Cost, THRESHOLD
from .stmt import block


def recut(functions, again, status, taken):
    """Revisit labels and complex bodies after finishing unlocks new cuts.

    Accepted rewrites strictly decrease summed cognitive complexity. New pieces
    are revisited in definition order, reserving names across the worklist.
    """
    names = set(taken) | {f.decl.name for f in functions}
    out, pending = [], list(reversed(functions))
    while pending:
        f = pending.pop()
        labels = q.is_void(f.decl.type.type) and any(
            isinstance(st, c_ast.Label) for st in block(f.body)
        )
        if labels or q.cognitive(f.body) > THRESHOLD:
            cut = again(f, names)
            before, after = measures([f], status), measures(cut, status)
            if after.improves(before, labels):
                names.update(g.decl.name for g in cut)
                pending.extend(reversed(cut))
                continue
        out.append(f)
    return out


def measures(functions, status):
    """Include exit-code helpers when comparing labelled functions."""
    return Measures(Cost.functions(functions), sum(_returns_status(f, status) for f in functions))


class Measures(NamedTuple):
    """Canonical cost and number of exit-code helpers."""

    cost: Cost
    codes: int

    def improves(self, other, labels):
        """Recuts must lower total complexity and preserve labelled exit discipline."""
        return (
            other.cost.permits(self.cost)
            and self.cost.total < other.cost.total
            and self.cost.gotos <= other.cost.gotos
            and (not labels or (self.cost.gotos < other.cost.gotos and self.codes <= other.codes))
        )


def _returns_status(f, status):
    """Whether function definition ``f`` returns the exit codes' type ``status``."""
    t = f.decl.type.type
    names = status.type.names if status is not None else ["int"]
    return isinstance(t, c_ast.TypeDecl) and getattr(t.type, "names", None) == names
