"""Recover rectangular array fills and simplify statically known loop entries."""

import math
import re

from pycparser import c_ast as c

from . import ints, query as q
from .driver import axis, coordinates
from .front import Opaque
from .local_edits import _conditional, _span
from .printer import text as expr_text
from .source import plain_body
from .spelling import comments
from .stmt import fresh


def _literal(expr):
    return isinstance(expr, c.Constant) and expr.type == "int"


def _number(expr):
    return _literal(expr) or (
        isinstance(expr, c.UnaryOp) and expr.op in ("+", "-") and _literal(expr.expr)
    )


def _entry(loop, counter):
    """Truth of the first comparison after assignment on both integer models."""
    init, test = loop.init.rvalue, loop.cond
    if not isinstance(loop.stmt, c.Compound) or not _number(init) or not _number(test.right):
        return None
    if counter.type.canon in ("char", "_Bool") or test.op not in ints.COMPARE:
        return None
    outcomes = set()
    for bits in ints.MODELS:
        typ = ints.named(counter.type.canon.split(), bits)
        value = ints.value(init, {}, bits)
        if not typ or not value or (typ.signed and not typ.holds(value[0])):
            return None
        result = ints.value(test, {counter.name: (typ.wrap(value[0]), typ)}, bits)
        if not result:
            return None
        outcomes.add(bool(result[0]))
    return outcomes.pop() if len(outcomes) == 1 else None


def _counter(unit, loop):
    init, test = loop.init, loop.cond
    if not (
        isinstance(init, c.Assignment)
        and init.op == "="
        and isinstance(init.lvalue, c.ID)
        and isinstance(test, c.BinaryOp)
        and isinstance(test.left, c.ID)
        and q.outside_macros(unit, init)
        and q.outside_macros(unit, test)
    ):
        return None
    sym = unit.symbol(init.lvalue)
    return sym if sym and not sym.attrs and unit.symbol(test.left) is sym else None


def _extent(unit, loop, flow):
    dim = axis(loop)
    if not dim or not ints.Int(min(ints.MODELS), True).holds(dim[1]):
        return None
    sym = _counter(unit, loop)
    if (
        sym
        and sym.id in flow.own
        and sym.type.canon == "int"
        and unit.symbol(loop.next.expr) is sym
    ):
        return sym, dim[1]
    return None


def _nest(unit, loop, flow):
    """Perfect rectangular loop nest ending in a scalar assignment."""
    indices = []
    node = loop
    while isinstance(node, c.For):
        extent = _extent(unit, node, flow)
        if not extent or any(s is extent[0] for s, _ in indices):
            return None
        indices.append(extent)
        items = q.statements(node.stmt)
        if len(items) != 1:
            return None
        node = items[0]
    if not isinstance(node, c.Assignment) or node.op != "=" or not q.outside_macros(unit, loop):
        return None
    return indices, node


def _base(unit, node):
    """Base object of a field or array reference with no pointer loads."""
    while isinstance(node, (c.StructRef, c.ArrayRef)):
        if isinstance(node, c.ArrayRef):
            info = unit.info(node.name)
            if not _literal(node.subscript) or not info or not info.type:
                return None
            if "[" not in info.type.canon or "(*" in info.type.canon:
                return None
        elif node.type != ".":
            return None
        node = node.name
    return unit.symbol(node) if isinstance(node, c.ID) else None


def _stable(unit, rhs, pos):
    """A literal or the address of an object already in scope at the declaration."""
    if _number(rhs):
        return True
    if isinstance(rhs, c.Cast):
        return unit.source(rhs) == "(void*)0"
    if not isinstance(rhs, c.UnaryOp) or rhs.op != "&":
        return False
    sym = _base(unit, rhs.expr)
    if not sym or sym.attrs:
        return False
    return sym.function is None or (sym.node and (span := _span(unit, sym.node)) and span[1] < pos)


def _array(unit, indices, lhs):
    """All subscripts are the loop counters in order and all bounds match."""
    element = unit.info(lhs)
    if (
        not element
        or not element.type
        or any(qual in element.type.canon for qual in ("volatile", "_Atomic"))
    ):
        return None
    for sym, _ in reversed(indices):
        if (
            not isinstance(lhs, c.ArrayRef)
            or not isinstance(lhs.subscript, c.ID)
            or unit.symbol(lhs.subscript) is not sym
        ):
            return None
        lhs = lhs.name
    array = unit.symbol(lhs) if isinstance(lhs, c.ID) else None
    if not array or not array.node or array.attrs or array.storage:
        return None
    tree = array.node.type
    for _, size in indices:
        if (
            not isinstance(tree, c.ArrayDecl)
            or not _literal(tree.dim)
            or tree.dim.value != str(size)
        ):
            return None
        tree = tree.type
    return None if isinstance(tree, c.ArrayDecl) else array


def _initializer(unit, indices, assign, pending):
    array = _array(unit, indices, assign.lvalue)
    if not array or array not in pending:
        return None
    pos = pending[array]
    if not _stable(unit, assign.rvalue, pos):
        return None
    value = unit.source(assign.rvalue)
    if value in ("0", "0L", "0UL", "(void*)0"):
        return pos, pos, b" = {0}"
    sizes = [size for _, size in indices]
    if math.prod(sizes) == 1:
        return pos, pos, (" = {" + value + "}").encode()
    if not unit.c99 or any(
        flag.startswith(("-std=c", "-std=iso", "-pedantic", "-Wpedantic")) for flag in unit.flags
    ):
        return None
    shape = "".join(f"[0 ... {n-1}]" if n > 1 else "[0]" for n in sizes)
    return pos, pos, (" = {" + shape + " = " + value + "}").encode()


def _linear(unit, indices, assign, taken):
    """Mixed-radix coordinates in the original row-major order."""
    axes = {s.name: n for s, n in indices}
    if len(axes) < 2 or not unit.c99 or q.writes(assign) & axes.keys():
        return None
    if any(isinstance(n, Opaque) for n in q.walk(assign)):
        return None
    used = {n.name for n in q.walk(assign) if isinstance(n, c.ID)}
    name = fresh("offset", taken | used | axes.keys())
    total = math.prod(axes.values())
    if not ints.named(["unsigned", "long"], min(ints.MODELS)).holds(total):
        return None
    coords = coordinates(name, axes)
    body = " ".join(f"{key} = {expr_text(expr)};" for key, expr in coords.items())
    return (
        f"for (unsigned long {name} = 0; {name} < {total}UL; ++{name}) "
        f"{{ {body} {unit.source(assign)}; }}"
    )


def _fixed(unit, loop, span, outcome):
    """Keep the initializer and every comment when the loop cannot iterate."""
    if outcome is None:
        return None
    start, end = span
    if outcome:
        body = q.statements(loop.stmt)
        if not body or not isinstance(body[-1], (c.Return, c.Goto)) or not _span(unit, loop.stmt):
            return None
        if any(isinstance(n, (c.Break, c.Continue)) for n in q.walk(loop.stmt)):
            return None
        end = _span(unit, loop.stmt)[0]
    elif any(
        isinstance(n, (c.Label, c.Case, c.Default, Opaque, c.Pragma)) for n in q.walk(loop.stmt)
    ):
        return None
    source = unit.source(loop.init).encode()
    notes = b" ".join(m.group() for m in comments(unit.text[start:end]))
    if b"//" in notes or next(comments(source), None):
        return None
    return start, end, source + b";" + (b" " + notes if notes else b"") + (b" " if outcome else b"")


class _Scope:
    """Original flow and the live indices leaving each nest."""

    def __init__(self, analysis, taken):
        self.analysis, self.taken = analysis, taken
        self.unit = analysis.unit
        self.after = None

    def live(self, loop):
        """Values used on the false edge of the outer loop test."""
        flow = self.analysis.flow
        if self.after is None:
            cfg = flow.cfg
            live = flow.liveness()
            self.after = {
                n: live[cfg.succ[i][1]] for i, n in enumerate(cfg.nodes) if len(cfg.succ[i]) == 2
            }
        return self.after.get(loop.cond, flow.own)

    def replacement(self, loop, pending):
        """Edits for an entire nest, or its outermost header."""
        sym, span = _counter(self.unit, loop), _span(self.unit, loop)
        if not sym or not span:
            return []
        text = self.unit.text[slice(*span)]
        if _conditional(text) or b"\\" in text:
            return []
        if edit := _fixed(self.unit, loop, span, _entry(loop, sym)):
            return [edit]
        if next(comments(text), None) or not axis(loop):
            return []
        nest = _nest(self.unit, loop, self.analysis.flow)
        start, end = span
        if not isinstance(loop.stmt, c.Compound):
            semi = re.compile(rb"\s*;").match(self.unit.text, end)
            if not semi:
                return []
            end = semi.end()
        return self._fill(loop, (start, end), nest, pending) if nest else []

    def _fill(self, loop, span, nest, pending):
        indices, assign = nest
        size = math.prod(n for _, n in indices)
        # Clang expands each initializer element, so bound expansion by the loop span.
        init = (
            _initializer(self.unit, indices, assign, pending) if size <= span[1] - span[0] else None
        )
        if init and _conditional(self.unit.text[init[0] : span[0]]):
            init = None
        code = "" if init else _linear(self.unit, indices, assign, self.taken)
        if code is None:
            return []
        final = [f"{s.name} = {n};" for s, n in indices if s.id in self.live(loop)]
        out = " ".join([code, *final]).strip().encode()
        return ([init] if init else []) + [(*span, out)]


def _track(unit, st, pending):
    """Uninitialized arrays in this block with no intervening reference."""
    if pending:
        if not isinstance(st, (c.Decl, c.For)):
            pending.clear()
        else:
            for n in q.walk(st):
                if isinstance(n, (Opaque, c.Label, c.Case, c.Default)):
                    pending.clear()
                    break
                if isinstance(n, c.ID):
                    pending.pop(unit.symbol(n), None)
    if (
        isinstance(st, c.Decl)
        and not st.init
        and isinstance(st.type, c.ArrayDecl)
        and (span := _span(unit, st))
    ):
        pending[unit.symbol(st)] = span[1]


def edits(unit, fd, analysis, taken):
    """Disjoint simplifications confined to literal blocks."""
    if not plain_body(unit, fd) or any(
        isinstance(n, c.ArrayDecl) and n.dim and not _literal(n.dim) for n in q.walk(fd.body)
    ):
        return
    scope = _Scope(analysis, taken)
    skip = set()
    for block in q.walk(fd.body, (*q.TYPES, c.Decl, c.Assignment, c.FuncCall, c.BinaryOp, Opaque)):
        if not isinstance(block, c.Compound) or block in skip:
            continue
        pending = {}
        for st in q.statements(block):
            if isinstance(st, c.For) and (changes := scope.replacement(st, pending)):
                yield from changes
                if changes[-1][1] >= unit.range(st)[1].offset:
                    skip.update(n for n in q.walk(st) if isinstance(n, c.Compound))
            _track(unit, st, pending)
