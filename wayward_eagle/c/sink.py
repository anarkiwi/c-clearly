"""Forward gotos as structure: the statements a ``goto`` jumps past, put on each path that
falls through to its label, so the ``goto`` leaves and the label goes (docs/rewrites.md,
*Sunk tails*), over the statement lists of :mod:`wayward_eagle.c.stmt`."""

from __future__ import annotations

import copy

from pycparser import c_ast

from .stmt import arms, block, braced, cost, ends_in_jump, is_goto, is_site, mapped, negate
from .stmt import has_default, labels, rebuild, gotos as jumps


class _Held(ValueError):
    """A ``goto`` inside a loop or a nested ``switch``, one before statements holding a
    label, or a tail of code for a second path: no tail is put after it."""


def _placed(tail, placed):
    """Move the tail to its first path. Only sites can be copied to further paths."""
    if id(tail) not in placed:
        placed[id(tail)] = tail
        return tail
    if not all(map(is_site, tail)):
        raise _Held(tail)
    return copy.deepcopy(tail)


def _sunk(items, tail, label, placed, *, after=None):  # pylint: disable=too-many-arguments
    """``items`` then ``tail``, each ``goto label`` in ``items`` leaving past ``tail``: a copy
    of ``tail`` (:func:`_placed`) on each path falling off their end. In a ``switch`` arm
    (``after`` what follows the ``switch``) a ``break`` takes ``after`` first, as falling off
    the arm's end does, and a ``goto label`` breaks; a ``switch`` without a ``default`` gets
    one of ``tail``, the path of a value no case names."""
    for j, st in enumerate(items):
        if jumps([st])[label] or after is not None and _breaks(st):
            nested = isinstance(st, (c_ast.If, c_ast.Switch))
            if not nested and labels(items[j + 1 :]):
                raise _Held(label)
            rest = _sunk(items[j + 1 :], tail, label, placed, after=after) if nested else []
            return [*items[:j], *_into(st, rest, label, placed, after)]
    return items if ends_in_jump(items) else [*items, *_placed(tail, placed)]


def _breaks(st):
    """Whether ``st`` breaks out of the ``switch`` it is in."""
    if isinstance(st, c_ast.Break):
        return True
    return isinstance(st, c_ast.If) and any(map(_breaks, [*block(st.iftrue), *block(st.iffalse)]))


def _into(st, rest, label, placed, after):
    """Statement ``st`` then ``rest``, as :func:`_sunk` makes it."""
    if is_goto(st, label):
        return [c_ast.Break()] if after is not None else []
    if isinstance(st, c_ast.Break) and after is not None:
        return [*_placed(after, placed), st]
    if isinstance(st, c_ast.If):
        then = _sunk(block(st.iftrue), rest, label, placed, after=after)
        els = _sunk(block(st.iffalse), rest, label, placed, after=after)
        if not then:
            return [c_ast.If(negate(st.cond), braced(els), braced([]), st.coord)]
        return [c_ast.If(st.cond, braced(then), braced(els), st.coord)]
    if isinstance(st, c_ast.Switch) and after is None:
        lists = [_sunk(b, rest, label, placed, after=rest) for _, b in arms(st)]
        new = rebuild(st, lists)
        if rest and not has_default(st):
            block(new.stmt).append(c_ast.Default([braced(_placed(rest, placed))]))
        return [new]
    raise _Held(label)


def sunk(items, depth=0, gotos=None):
    """``items`` (nested lists first) with each label whose every ``goto`` lies in the
    statements before it in its own list gone, the statements between the first of them and
    the label put on each path falling to it (:func:`_sunk`) where no statement of code goes
    on two (:func:`_placed`) and the cost (:func:`~wayward_eagle.c.stmt.cost`) does not rise."""
    gotos = jumps(items) if gotos is None else gotos
    items = mapped(items, lambda sub: sunk(sub, depth + 1, gotos))
    k = 0
    while k < len(items):
        st = items[k]
        name = st.name if isinstance(st, c_ast.Label) else None
        before = [i for i in range(k) if jumps([items[i]])[name]] if name else []
        if not before or jumps(items[before[0] : k])[name] != gotos[name]:
            k += 1
            continue
        i = before[0]
        try:
            new = _sunk(items[i:k], [], name, {})
        except _Held:
            k += 1
            continue
        if cost(new, depth) > cost(items[i:k], depth) or labels(items[i:k]) - labels(new):
            k += 1
            continue
        gotos[name] = 0
        items = [*items[:i], *new, *items[k + 1 :]]
        k = i + len(new)
    return items
