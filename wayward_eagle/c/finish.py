"""The last rewrites of each piece of a reduced function (:func:`finished`)."""

from __future__ import annotations

from . import passes
from .argue import argued
from .cases import cased
from .fold import folded
from .joins import rejoined
from .listflow import propagated, reachable, unstored
from .lockstep import lockstepped
from .ranges import ranged
from .refine import Rotation, refined, trimmed
from .returns import returned
from .retarget import retargeted
from .shifts import shifted
from .sink import sunk
from .split import split
from .stmt import unelsed
from .undo import undone


def finished(items, void, types, stops=None, typed=(None, None)):
    """Statements ``items`` of a function (returning nothing when ``void``) after the last
    rewrites, in the order docs/rewrites.md gives them (*Finishing*); ``types`` the
    variables' type trees, ``stops`` noreturn calls, ``typed`` the type tree the function
    returns and ``outer`` as :func:`~wayward_eagle.c.fold.folded` takes them."""
    local = set(types)
    items = reachable(
        lockstepped(Rotation(types, stops)(refined(items, local)), types, stops), stops
    )
    cleanup = passes.Cleanup(
        {
            "propagate": lambda body: propagated(body, types, stops),
            "fold": lambda body: folded(body, types, *typed, stops),
            "unstored": lambda body: unstored(body, local, stops, typed[1]),
            "trim": lambda body: trimmed(body, void),
        },
        fixed=("fold", "unstored"),
    )
    items = shifted(cleanup.run(items, ("propagate", "fold")), types)
    items = argued(items, void, types, typed[1])
    items = cased(undone(ranged(split(items), types), types, typed[1]))
    items = cleanup.run(items, ("unstored", "trim"))
    items = rejoined(sunk(retargeted(items, types, typed[1], stops)), local, typed[1])
    items = cleanup.settle(items)
    items = returned(items, types, typed[0]) if not void else items
    return unelsed(items, stops or (lambda _st: False))
