"""Linearize rectangular walks with private counters and shared guarded calls."""

from collections import Counter
from math import prod
from typing import NamedTuple

from pycparser import c_ast as c

from . import query as q
from .extract import THRESHOLD
from .front import Opaque
from .ints import MODELS, Int, literal
from .stmt import braced, call, fresh


class Walk(NamedTuple):
    """One perfect loop nest and its final guard."""

    axes: dict
    body: list
    guard: object
    key: object


def axis(loop):
    """Return (name, extent) of a zero-based unit-step for or None."""
    start, test, step = loop.init, loop.cond, loop.next
    if not (
        isinstance(start, c.Assignment)
        and start.op == "="
        and isinstance(start.lvalue, c.ID)
        and isinstance(start.rvalue, c.Constant)
        and start.rvalue.value == "0"
        and isinstance(test, c.BinaryOp)
        and test.op == "<"
        and q.equal(test.left, start.lvalue)
        and isinstance(test.right, c.Constant)
        and test.right.type == "int"
        and isinstance(step, c.UnaryOp)
        and step.op in ("++", "p++")
        and q.equal(step.expr, start.lvalue)
    ):
        return None
    bound = literal(test.right, min(MODELS))
    if bound and bound[0] > 0:
        return start.lvalue.name, bound[0]
    return None


def _direct(unit, st):
    if not isinstance(st, c.FuncCall) or not isinstance(st.name, c.ID):
        return False
    sym = unit.symbol(st.name)
    if not sym or sym.kind != "FunctionDecl" or sym.function:
        return False
    if sym.name.startswith("__builtin_") or sym.name in ("alloca", "setjmp", "longjmp"):
        return False
    return st.args is None or all(
        isinstance(n, (c.ID, c.Constant, c.ArrayRef, c.StructRef, c.ExprList))
        for n in q.walk(st.args)
    )


def _closed(unit, st, allowed):
    """Only globals and the listed inputs are visible from an outlined batch."""
    return all(
        not (sym := unit.symbol(node)) or not sym.function or sym.name in allowed
        for node in q.walk(st)
        if isinstance(node, c.ID)
    )


def _walk(unit, loop):
    """Only unit steps and positive constant extents fitting the narrowest int."""
    if not q.outside_macros(unit, loop):
        return None
    axes = {}
    body = [loop]
    while len(body) == 1 and isinstance(body[0], c.For):
        pair = axis(body[0])
        if pair is None or pair[0] in axes:
            return None
        axes[pair[0]] = pair[1]
        body = q.statements(body[0].stmt)
    if not body or not Int(min(MODELS), True).holds(prod(axes.values())):
        return None
    guard = body[-1]
    if not (
        isinstance(guard, c.If)
        and isinstance(guard.cond, c.ID)
        and guard.iffalse is None
        and len(arm := q.statements(guard.iftrue)) == 1
        and _direct(unit, arm[0])
        and all(isinstance(a, (c.ID, c.Constant)) for a in q.arguments(arm[0]))
        and q.reads(arm[0]) <= axes.keys()
        and all(_direct(unit, st) for st in body[:-1])
    ):
        return None
    return Walk(axes, body[:-1], guard, q.key(guard, unit))


def _declarations(unit, fd, indices, flag):
    """Resolve every induction variable and predicate to one lexical binding."""
    decls = {}
    top = set(q.statements(fd.body))
    for n in q.walk(fd):
        if isinstance(n, (Opaque, c.Goto, c.Label, c.Typedef, c.ArrayDecl, c.Enum)):
            return {}
        if not isinstance(n, c.Decl) or n.name not in indices and n.name != flag:
            continue
        sym = unit.symbol(n)
        if not sym or sym.storage or sym.attrs or n.quals:
            return {}
        if not q.spelled(n.type, "int") or n.name in decls:
            return {}
        if sym.kind == "ParmVarDecl":
            if n.name != flag:
                return {}
        elif n not in top or (n.name == flag) != (n.init is not None):
            return {}
        decls[n.name] = n
    return decls


def _private(unit, fd, walks):
    """Indices and guard are plain local ints with no escape or cross-walk uses."""
    flags = {walk.guard.cond.name for walk in walks.values()}
    indices = {name for walk in walks.values() for name in walk.axes}
    if len(flags) != 1 or indices & flags:
        return None
    flag = next(iter(flags))
    decls = _declarations(unit, fd, indices, flag)
    if indices | flags != decls.keys() or q.addressed(fd.body) & decls.keys():
        return None
    for st in q.statements(fd.body):
        if st in walks:
            if unit.symbol(walks[st].guard.cond) != unit.symbol(decls[flag]):
                return None
            if any(
                unit.symbol(node) != unit.symbol(decls[node.name])
                for node in q.walk(st)
                if isinstance(node, c.ID) and node.name in indices
            ):
                return None
        allowed = walks[st].axes.keys() if st in walks else set()
        if q.reads(st) & (indices - allowed):
            return None
    return flag, decls


def _number(n):
    return c.Constant("int", str(n))


def coordinates(counter, axes):
    """Decode a flat offset with the last axis varying fastest."""
    stride = size = prod(axes.values())
    coords = {}
    for name, bound in axes.items():
        stride //= bound
        value = c.ID(counter)
        if stride > 1:
            value = c.BinaryOp("/", value, _number(stride))
        if stride * bound < size:
            value = c.BinaryOp("%", value, _number(bound))
        coords[name] = _number(0) if bound == 1 else value
    return coords


def _flatten(loop, walk, helper):
    counter = loop.init.lvalue.name
    coords = coordinates(counter, walk.axes)
    body = q.renamed(braced([*walk.body, helper or walk.guard]), coords)
    cond = c.BinaryOp("<", c.ID(counter), _number(prod(walk.axes.values())))
    return c.For(loop.init, cond, loop.next, body, loop.coord)


def _batches(unit, items, ranges, flag):
    """Group flat walks and intervening direct calls in source order."""
    remaining = q.cognitive(braced(items))
    start = None
    cost = 0
    for i, st in enumerate(items):
        if remaining <= THRESHOLD:
            break
        if i in ranges:
            walk = ranges[i]
            if q.cognitive(st) == 1 and all(
                _closed(unit, prefix, walk.axes.keys() | {flag}) for prefix in walk.body
            ):
                if start is None:
                    start = i
                cost += 1
                pieces = (remaining + THRESHOLD - 1) // THRESHOLD
                if cost * pieces >= remaining:
                    yield start, i + 1
                    remaining -= cost
                    start, cost = None, 0
                continue
        if start is not None and not (
            _direct(unit, st) and q.outside_macros(unit, st) and _closed(unit, st, {flag})
        ):
            start, cost = None, 0


def _shared(items, ranges):
    """A flat loop costs one, its nested guard two. Each shared guard replaces
    two statements per site with one call per site plus a two-statement definition.
    Prefer positive statement savings, then use the fewest cuts to meet the limit.
    """
    counts = Counter(w.key for w in ranges.values())
    cost = sum(q.cognitive(st) for i, st in enumerate(items) if i not in ranges)
    cost += 3 * len(ranges)
    for key, uses in counts.most_common():
        if uses <= 2 and cost <= THRESHOLD:
            break
        if uses == 1:
            break
        yield key
        cost -= 2 * uses


def _rewrite(items, ranges, flag, define):
    selected = set(_shared(items, ranges))
    shared = {}
    for i, w in ranges.items():
        if w.key not in shared and w.key in selected:
            args = [flag, *sorted(q.reads(w.guard) - {flag})]
            guard = c.If(w.guard.cond, braced(q.statements(w.guard.iftrue)), None)
            shared[w.key] = define("_guard", args, [guard])
        items[i] = _flatten(items[i], w, shared.get(w.key))


def _outlined(unit, items, ranges, private, define):
    flag, decls = private
    _rewrite(items, ranges, flag, define)
    for a, b in reversed(list(_batches(unit, items, ranges, flag))):
        counters = {st.init.lvalue.name for st in items[a:b] if isinstance(st, c.For)}
        body = [decls[n] for n in sorted(counters)] + items[a:b]
        items[a:b] = [define("_batch", [flag], body)]


def plan(unit, fd, taken, signature):
    """Return a rewritten driver and its static helpers, or the original function."""
    items = q.statements(fd.body)
    walks = {st: _walk(unit, st) for st in items if isinstance(st, c.For)}
    if not walks or None in walks.values():
        return fd, []
    private = _private(unit, fd, walks)
    if not private:
        return fd, []
    helpers = []
    types = {n: d.type for n, d in private[1].items()}
    names = {n.name for n in q.walk(fd) if isinstance(n, (c.ID, c.Decl))}

    def define(suffix, args, body):
        name = fresh(fd.decl.name + suffix, taken | names)
        taken.add(name)
        decl = signature(name, args, None, types, None)
        helpers.append(c.FuncDef(decl, None, braced(body)))
        return call(name, args)

    ranges = {i: walks[st] for i, st in enumerate(items) if st in walks}
    _outlined(unit, items, ranges, private, define)
    return c.FuncDef(fd.decl, fd.param_decls, braced(items)), helpers
