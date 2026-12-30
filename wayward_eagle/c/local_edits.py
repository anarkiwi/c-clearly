"""Byte edits for independent control regions that retain lexical scopes."""

import re

from pycparser import c_ast as c

from . import query as q
from .flow import without_dead_initializers
from .source import plain_body
from .front import Opaque
from .spelling import comments


def _span(unit, node):
    info = unit.info(node)
    if info and all(
        loc and not loc.macro and loc.file == unit.path for loc in (info.begin, info.end)
    ):
        return info.begin.offset, info.end.offset + info.end.toklen
    return None


def _conditional(text):
    """A directive, including a digraph or trigraph introducing it."""
    return b"#" in text or b"%:" in text or b"??=" in text


def _header(unit, st):
    """Parenthesized condition as spelled, without declarations or compound literals."""
    guard, arm = _span(unit, st), _span(unit, st.iftrue)
    if not guard or not arm:
        return None
    head = unit.text[guard[0] : arm[0]]
    match = re.fullmatch(rb"if\s*(\(.*\))\s*", head, re.S)
    if (
        not match
        or _conditional(head)
        or b"{" in head
        or b"<%" in head
        or not q.outside_macros(unit, st.cond)
    ):
        return None
    return match[1]


def _else_if(unit, st):
    """Remove an empty scope around a single braced conditional, retaining comments."""
    arm = st.iffalse
    body = q.statements(arm)
    if not isinstance(arm, c.Compound) or len(body) != 1 or not isinstance(body[0], c.If):
        return
    inner = body[0]
    block, child = _span(unit, arm), _span(unit, inner)
    if not block or not child or inner.iffalse or not isinstance(inner.iftrue, c.Compound):
        return
    start, end = block
    text = unit.text
    if (
        text[start : start + 1] != b"{"
        or text[end - 1 : end] != b"}"
        or _conditional(text[start:end])
    ):
        return
    for lo, hi in ((start + 1, child[0]), (child[1], end - 1)):
        gap = text[lo:hi]
        at = 0
        for comment in comments(gap):
            if gap[at : comment.start()].strip():
                return
            at = comment.end()
        if gap[at:].strip():
            return
    yield start, start + 1, b" "
    yield end - 1, end, b""


def _unelse(unit, st):
    """Remove only the keyword. Both arms keep their braces and declarations."""
    while isinstance(st.iffalse, c.If):
        body = q.statements(st.iftrue)
        if not body or not isinstance(body[-1], q.JUMPS) or not _header(unit, st):
            return
        inner = st.iffalse
        if not _span(unit, inner) or _conditional(
            unit.text[_span(unit, st)[0] : _span(unit, inner)[0]]
        ):
            return
        st = inner
    body = q.statements(st.iftrue)
    if (
        not st.iffalse
        or not body
        or not isinstance(body[-1], q.JUMPS)
        or isinstance(st.iffalse, c.Goto)
    ):
        return
    left, right = _span(unit, st.iftrue), _span(unit, st.iffalse)
    if not left or not right or not _header(unit, st) or _conditional(unit.text[slice(*left)]):
        return
    gap = unit.text[left[1] : right[0]]
    for comment in comments(gap):
        if b"\n" not in gap[comment.end() :]:
            return
        gap = gap[: comment.start()] + b" " * len(comment.group()) + gap[comment.end() :]
    pattern = rb"\s*else\s*" if isinstance(st.iftrue, c.Compound) else rb"\s*;\s*else\s*"
    if re.fullmatch(pattern, gap):
        pos = left[1] + gap.index(b"else")
        yield pos, pos + 4, b""


def _nested(unit, st):
    """A single inner guard with no other tokens in its containing block."""
    body = q.statements(st.iftrue)
    if len(body) != 1 or not isinstance(body[0], c.If):
        return None
    inner = body[0]
    outer, child = _span(unit, st.iftrue), _span(unit, inner)
    if not outer or not child or inner.iffalse or not isinstance(inner.iftrue, c.Compound):
        return None
    if (
        unit.text[outer[0] : child[0]].strip() != b"{"
        or unit.text[child[1] : outer[1]].strip() != b"}"
    ):
        return None
    return inner


def _guards(unit, st, merged):
    """Join a maximal chain using short-circuit evaluation in source order."""
    if not isinstance(st.iftrue, c.Compound) or not _nested(unit, st):
        return
    terms = []
    current = st
    while current is not None:
        term = _header(unit, current)
        if not term or b"setjmp" in term:
            break
        terms.append(term)
        merged.add(current)
        last = current
        current = _nested(unit, current)
    if len(terms) > 1:
        start, end = _span(unit, st)
        a, b = _span(unit, last.iftrue)
        if not _conditional(unit.text[start:end]):
            yield start, a, b"if (" + b" && ".join(terms) + b") "
            yield b, end, b""


def _tail(unit, arm):
    """A plain assignment or call followed by a guarded jump to a label."""
    items = q.statements(arm)
    if len(items) != 2 or not isinstance(items[0], (c.Assignment, c.FuncCall)):
        return None
    guard = items[-1]
    if not (
        isinstance(guard, c.If)
        and not guard.iffalse
        and isinstance(guard.cond, c.ID)
        and isinstance(guard.iftrue, c.Goto)
        and isinstance(guard.iftrue.name, str)
        and q.outside_macros(unit, guard)
    ):
        return None
    span, block = _span(unit, guard), _span(unit, arm)
    if not span or not block or not re.fullmatch(rb";\s*}", unit.text[span[1] : block[1]]):
        return None
    text = unit.text[span[0] : span[1] + 1]
    if not re.fullmatch(rb"if\s*\(\s*\w+\s*\)\s*goto\s+\w+;", text):
        return None
    return guard, span[0], span[1] + 1


def _trim(text, start, end):
    """Include the preceding line break when a jump occupies its own line."""
    newline = text.rfind(b"\n", 0, start)
    if (
        newline >= 0
        and not text[newline:start].strip()
        and b"\n" in text[end : text.find(b"}", end)]
    ):
        return newline - int(newline > 0 and text[newline - 1] == 13)
    return start


def _common_exit(unit, st):
    """Test the identical exit once after either arm assigns the result."""
    left, right = _tail(unit, st.iftrue), _tail(unit, st.iffalse)
    if not left or not right or not q.equal(left[0], right[0], unit) or not _header(unit, st):
        return
    text = unit.text
    begin, end = _span(unit, st)
    if _conditional(text[begin:end]):
        return
    yield _trim(text, *left[1:]), left[2], b""
    pad = text[right[2] : end - 1] or b" "
    yield _trim(text, *right[1:]), end, text[right[2] : end] + pad + text[right[1] : right[2]]


def _lift(analysis, st):
    unit = analysis.unit
    if st.iffalse or not isinstance(st.iftrue, c.Compound):
        return None
    tail = _tail(unit, st.iftrue)
    if not tail or not _header(unit, st):
        return None
    guard, start, stop = tail
    assign = st.iftrue.block_items[0]
    if (
        not isinstance(assign, c.Assignment)
        or assign.op != "="
        or not isinstance(assign.lvalue, c.ID)
        or unit.symbol(assign.lvalue) is not unit.symbol(guard.cond)
    ):
        return None
    begin, end = _span(unit, st)
    text = unit.text
    if _conditional(text[begin:end]) or not q.outside_macros(unit, assign):
        return None
    sym = unit.symbol(guard.cond)
    if not sym or analysis.truth.branch(st.cond, False, sym) is not False:
        return None
    pad = text[stop : end - 1] or b" "
    return _trim(text, start, stop), end, text[stop:end] + pad + text[start:stop]


def error_guards(analysis):
    """Move a local status check only if the bypass edge proves success."""
    unit, body = analysis.unit, analysis.fd.body
    if not plain_body(unit, analysis.fd) or unit.text.find(b"goto", *_span(unit, body)) < 0:
        return []
    candidates = []
    for node in q.walk(body):
        if isinstance(node, (Opaque, c.AttributedStatement)):
            return []
        if isinstance(node, c.ID):
            sym = unit.symbol(node)
            if "setjmp" in node.name or (sym and "ReturnsTwiceAttr" in sym.attrs):
                return []
        if isinstance(node, c.Compound):
            candidates.extend(st for st in q.statements(node) if isinstance(st, c.If))
    return [edit for st in candidates if (edit := _lift(analysis, st))]


def _initializers(unit, fd, analysis):
    """Erase only a literal or parameter initializer with no reaching use."""
    if _conditional(unit.text[slice(*_span(unit, fd.body))]):
        return
    prepared = without_dead_initializers(analysis)
    if prepared is fd:
        return
    for old, new in zip(q.statements(fd.body), q.statements(prepared.body)):
        if old is new:
            continue
        loc = unit.info(old).loc
        if loc and loc.file == unit.path and not loc.macro and (span := _span(unit, old)):
            a, b = loc.offset + loc.toklen, span[1]
            if re.fullmatch(rb"\s*=\s*\w+", unit.text[a:b]):
                yield a, b, b""


def edits(unit, fd, analysis):
    """Yield disjoint source edits using proof from this function alone."""
    if not plain_body(unit, fd):
        return
    yield from _initializers(unit, fd, analysis)
    merged = set()
    for parent in q.walk(fd.body, (*q.TYPES, c.BinaryOp, c.FuncCall, c.Decl, c.Assignment, Opaque)):
        if not isinstance(parent, c.Compound):
            continue
        for st in q.statements(parent):
            if not isinstance(st, c.If) or st in merged:
                continue
            if st.iffalse is None:
                yield from _guards(unit, st, merged)
            else:
                if removed := list(_unelse(unit, st)):
                    yield from removed
                else:
                    yield from _else_if(unit, st)
                    yield from _common_exit(unit, st)


def terminal(analysis):
    """Flatten branches that flow directly to a void return or a switch break."""
    unit, fd = analysis.unit, analysis.fd
    if (
        not plain_body(unit, fd)
        or not q.outside_macros(unit, fd.body)
        or _conditional(unit.text[slice(*_span(unit, fd.body))])
    ):
        return []
    changes = []
    if q.is_void(fd.decl.type.type):
        changes.extend(_tail_guards(unit, fd.body.block_items, b" return; "))
    for arm, _ in analysis.switch_arms:
        items = _tail_items(arm.stmts)
        if items and isinstance(items[-1], c.Break):
            changes.extend(_case_guards(unit, _tail_items(items[:-1])))
    return changes


def _tail_items(items):
    while items and isinstance(items[-1], c.Compound):
        items = items[-1].block_items
    return items


def _nesting_cost(block):
    return q.cognitive(block, 1) - q.cognitive(block)


def _invert_case(unit, st):
    """Place the less nested branch first without overlapping nested switch edits."""
    if not isinstance(st.iftrue, c.Compound) or not isinstance(st.iffalse, c.Compound):
        return None
    if st.iffalse.block_items and isinstance(st.iffalse.block_items[-1], q.JUMPS):
        return None
    if _nesting_cost(st.iftrue) <= _nesting_cost(st.iffalse):
        return None
    cond = _header(unit, st)
    if not cond or any(isinstance(n, c.Switch) for n in q.walk(st)):
        return None
    start, end = _span(unit, st)
    first, stop = _span(unit, st.iftrue)
    second, close = _span(unit, st.iffalse)
    data = unit.text
    gap = data[stop:second]
    if not re.fullmatch(rb"\s*else\s*", gap) or data[close - 1 : close] != b"}":
        return None
    guard = b"if (!" + cond + b") " + data[second : close - 1] + b" break; } "
    return start, end, guard + data[first:stop]


def _case_guards(unit, items):
    if not items or not isinstance(items[-1], c.If):
        return
    if edit := _invert_case(unit, items[-1]):
        yield edit
    else:
        yield from _tail_guards(unit, items, b" break; ")


def _tail_guards(unit, items, jump):
    if not items:
        return
    st = items[-1]
    if not isinstance(st, c.If):
        return
    arms = []
    while isinstance(st, c.If):
        if isinstance(st.iftrue, c.Compound):
            yield from _tail_guards(unit, st.iftrue.block_items, jump)
        arms.append(st)
        st = st.iffalse
    if not isinstance(st, c.Compound):
        return
    yield from _tail_guards(unit, st.block_items, jump)
    changes = []
    for arm in arms:
        left, right = _span(unit, arm.iftrue), _span(unit, arm.iffalse)
        if not left or not right or not isinstance(arm.iftrue, c.Compound):
            return
        gap = unit.text[left[1] : right[0]]
        if not re.fullmatch(rb"\s*else\s*", gap) or unit.text[left[1] - 1 : left[1]] != b"}":
            return
        if not arm.iftrue.block_items or not isinstance(arm.iftrue.block_items[-1], q.JUMPS):
            changes.append((left[1] - 1, left[1] - 1, jump))
        changes.append((left[1], right[0], b" "))
    yield from changes
