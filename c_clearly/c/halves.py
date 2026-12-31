"""Recover promoted words and remove redundant narrowing from pairs of byte loads."""

from pycparser import c_ast

from . import query as q
from . import volatiles
from .front import Opaque

BYTE = "unsigned char"
WORD = "unsigned short"


def _type(unit, node):
    info = unit.info(node)
    return info.type.canon if info and info.type else None


def _binary(node, op):
    return isinstance(node, c_ast.BinaryOp) and node.op == op


def _integer(unit, node):
    if isinstance(node, c_ast.Constant) and node.type == "int" and _type(unit, node) == "int":
        return int(unit.info(node).value)
    return None


def _unbyte(unit, expr):
    """The operand of an explicit narrowing to an unsigned byte."""
    if isinstance(expr, c_ast.Cast) and _type(unit, expr) == BYTE:
        return expr.expr
    if _binary(expr, "&") and _integer(unit, expr.right) == 255:
        return expr.left
    return expr


def _adjacent(analysis, high, low):
    """Two elements of one fixed array with in-bounds consecutive subscripts."""
    unit = analysis.unit
    obj = unit.symbol(low.name)
    if obj is None or obj is not unit.symbol(high.name) or obj.node is None:
        return False
    tree = obj.node.type
    if not isinstance(tree, c_ast.ArrayDecl) or not isinstance(tree.dim, c_ast.Constant):
        return False
    if not tree.dim.value.isdecimal() or tree.dim.value.startswith("0"):
        return False
    size = int(tree.dim.value)
    a, b = high.subscript, low.subscript
    index = _integer(unit, b)
    if index is not None:
        return _integer(unit, a) == index + 1 < size
    return (
        size > 256
        and _binary(a, "+")
        and _integer(unit, a.right) == 1
        and isinstance(a.left, c_ast.ID)
        and isinstance(b, c_ast.ID)
        and _type(unit, b) == BYTE
        and _type(unit, a.left) == BYTE
        and analysis.flow.same_value(a.left, b)
    )


def _related(analysis, high, low):
    """Whether two unsigned byte loads belong to the same array or record."""
    unit = analysis.unit
    if type(high) is not type(low) or not isinstance(high, (c_ast.ArrayRef, c_ast.StructRef)):
        return False
    if not all(isinstance(n.name, c_ast.ID) and _type(unit, n) == BYTE for n in (high, low)):
        return False
    if isinstance(high, c_ast.ArrayRef):
        return _adjacent(analysis, high, low)
    return (
        high.type == low.type == "."
        and high.field.name != low.field.name
        and unit.symbol(high.name) is not None
        and unit.symbol(high.name) is unit.symbol(low.name)
        and (_type(unit, high.name) or "").startswith("struct ")
    )


def _same_word(analysis, a, b):
    return (
        isinstance(a, c_ast.ID)
        and isinstance(b, c_ast.ID)
        and _type(analysis.unit, a) == _type(analysis.unit, b) == WORD
        and analysis.flow.same_value(a, b)
    )


def _joined(analysis, expr, shift, other):
    """A promoted word from two halves, or the same join retaining both loads."""
    unit = analysis.unit
    if not _binary(shift, "<<") or _integer(unit, shift.right) != 8:
        return None
    wide = shift.left
    cast = isinstance(wide, c_ast.Cast) and _type(unit, wide) == WORD
    upper = wide.expr if cast else wide
    high, low = _unbyte(unit, upper), _unbyte(unit, other)
    if (high is upper and low is other) or not q.outside_macros(unit, expr):
        return None
    promoted = cast or high is upper
    if (
        _binary(high, ">>")
        and _integer(unit, high.right) == 8
        and promoted
        and low is not other
        and _same_word(analysis, high.left, low)
    ):
        # Unary plus performs the shift's integer promotions on both targets.
        return c_ast.UnaryOp("+", low, expr.coord)
    if cast and _related(analysis, high, low):
        return q.replaced(expr, {upper: high, other: low}.get)
    return None


def _forward(unit, fd):
    """Forward the last automatic record initializer to its one return or projection."""
    items = q.statements(fd.body)
    if len(items) < 2 or not isinstance(items[-1], c_ast.Return):
        return fd
    decl, ret = items[-2:]
    if not isinstance(decl, c_ast.Decl) or not isinstance(decl.init, c_ast.FuncCall):
        return fd
    use = ret.expr
    if isinstance(use, c_ast.StructRef) and use.type == ".":
        use = use.name
    sym = unit.symbol(decl)
    if (
        not isinstance(use, c_ast.ID)
        or sym is None
        or sym is not unit.symbol(use)
        or sym.attrs
        or decl.storage
    ):
        return fd
    if (
        not (_type(unit, decl) or "").startswith("struct ")
        or _type(unit, decl) != _type(unit, decl.init)
        or decl.name in volatiles.unit_names(unit, fd)
        or decl.name in q.reads(decl.init)
    ):
        return fd
    if not q.outside_macros(unit, decl) or not q.outside_macros(unit, ret):
        return fd
    result = q.replaced(ret, {use: decl.init}.get)
    body = c_ast.Compound([*items[:-2], result], fd.body.coord)
    return q.replaced(fd, {fd.body: body}.get)


def recovered(analysis, fd):
    """Apply source-only matches before lowering declarations to assignments."""
    changes = {}
    for node in q.walk(fd.body, q.TYPES):
        if isinstance(node, Opaque):
            return fd
        if isinstance(node, c_ast.BinaryOp) and node.op in ("|", "+"):
            value = _joined(analysis, node, node.left, node.right) or _joined(
                analysis, node, node.right, node.left
            )
            if value is not None:
                changes[node] = value
    got = _forward(analysis.unit, fd)
    return q.replaced(got, changes.get) if changes else got
