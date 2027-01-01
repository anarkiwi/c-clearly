"""Share structurally equal terminal for loops across a conditional dispatch."""

from collections import defaultdict
from functools import partial
from typing import NamedTuple

from pycparser import c_ast as c

from . import local_edits, partition, query as q
from .flow import bits
from .model import INTEGERS
from .planner import Cost, THRESHOLD
from .source import conditional, indent, literal_span, plain_body, reserved, splice
from .spelling import comments
from .stmt import fresh


class Tail(NamedTuple):
    """A terminal loop and its replaceable integer leaves in tree order."""

    loop: c.For
    span: tuple
    leaves: tuple


def _arms(root):
    while isinstance(root, c.If):
        yield root.iftrue
        root = root.iffalse
    yield root


def _chains(unit, fd):
    for block, depth in partition.blocks(fd.body):
        for root in q.statements(block):
            if not isinstance(root, c.If) or not root.iffalse:
                continue
            arms = list(_arms(root))
            loops = [
                a
                for a in arms
                if isinstance(a, c.Compound)
                and a.block_items
                and isinstance(a.block_items[-1], c.For)
            ]
            if len(loops) < 2:
                continue
            span = literal_span(unit, root)
            if (
                span
                and unit.text[span[1] - 1 : span[1]] == b"}"
                and not conditional(unit.text[slice(*span)])
            ):
                yield root, span, depth, len(arms), loops


def _initialized(facts, entry, key):
    """A capture may be evaluated even on a zero-trip path."""
    flow = facts.flow
    reaching = flow.reaching_bits(entry, key)
    return (
        key in facts.live[entry]
        and reaching
        and all(flow.defs[i].value is not None for i in bits(reaching))
    )


def _captures(facts, arm, loop):
    unit = facts.unit
    nodes = set(q.walk(loop))
    locals_ = {unit.symbol(n) for n in q.walk(arm) if isinstance(n, c.Decl) and n not in nodes}
    if any(
        not sym or sym.id not in facts.flow.own or sym.type.canon not in INTEGERS for sym in locals_
    ):
        return None
    entry = facts.entry(nodes)
    if entry is None or any(isinstance(n, c.Decl) for n in q.walk(loop.stmt)):
        return None
    refs = {n for n in nodes if isinstance(n, c.ID) and unit.symbol(n) in locals_}
    if any(not unit.info(n).casts or unit.info(n).casts[0].kind != "LValueToRValue" for n in refs):
        return None
    if not all(_initialized(facts, entry, key) for key in {unit.info(n).ref for n in refs}):
        return None
    return refs


def _template(facts, arm):
    """Abstract integer inputs, retaining all other declaration identities and operations."""
    unit, loop = facts.unit, arm.block_items[-1]
    span = literal_span(unit, loop)
    if not span or not isinstance(loop.stmt, c.Compound):
        return None
    refs = _captures(facts, arm, loop)
    if refs is None:
        return None
    leaves, offsets = {}, set()
    for node in q.walk(loop):
        if node not in refs and not (isinstance(node, c.Constant) and node.type == "int"):
            continue
        info = unit.info(node)
        loc = info.spelling
        if (
            info.converted.canon not in INTEGERS
            or not loc
            or loc.file != unit.path
            or not span[0] <= loc.offset < span[1]
        ):
            if node in refs:
                return None
            continue
        typ = info.converted.canon
        if loc.offset in offsets:
            return None
        offsets.add(loc.offset)
        leaves[node] = c.ID("@" + typ)
    # Arm-local references are abstracted. Loop-local counters bind in the copied header.
    shape = q.key(q.replaced(loop, leaves.get), unit, by_name=True)
    return shape, Tail(loop, span, tuple(leaves))


def _parameters(unit, tails):
    """Share a parameter wherever the vector of branch inputs is identical."""
    columns = defaultdict(list)
    for column in zip(*(t.leaves for t in tails), strict=True):
        values = tuple(n.name if isinstance(n, c.ID) else n.value for n in column)
        if isinstance(column[0], c.Constant) and len(set(values)) == 1:
            continue
        typ = unit.info(column[0]).converted.canon
        columns[typ, values].append(column[0])
    return columns


def _name(base, taken):
    name = fresh(base, taken)
    taken.add(name)
    return name


def _inputs(unit, tails, taken):
    declarations, stores, replacements = [], [[] for _ in tails], {}
    for (typ, values), uses in _parameters(unit, tails).items():
        base = next((v for v in values if v.isidentifier()), "constant")
        name = _name("loop_" + base, taken)
        declarations.append(f"{typ} {name};".encode())
        for row, value in zip(stores, values):
            row.append(f"{name} = {value};".encode())
        replacements.update(dict.fromkeys(uses, c.ID(name)))
    return declarations, stores, replacements


def _body(unit, tail, replacements):
    edits = []
    for node, new in replacements.items():
        loc = unit.info(node).spelling
        edits.append((loc.offset, loc.offset + loc.toklen, new.name.encode()))
    return splice(unit.text, *tail.span, edits)


def _stores(text, tails, rows):
    for i, tail in enumerate(tails):
        gap = b"\n" + indent(text, tail.span[0])
        if i:
            rows[i].extend(m.text for m in comments(text[slice(*tail.span)]))
        line = gap.join(rows[i])
        yield (*tail.span, line + gap if b"//" in line else line)


def _render(unit, span, tails, guarded, taken):
    declarations, stores, replacements = _inputs(unit, tails, taken)
    body = _body(unit, tails[0], replacements)
    pad = b"\n" + indent(unit.text, span[0])
    if guarded:
        flag = _name("run_loop", taken).encode()
        declarations.append(b"int " + flag + b" = 0;")
        for row in stores:
            row.append(flag + b" = 1;")
        body = b"if (" + flag + b") {" + pad + b"  " + body + pad + b"}"
    edits = [
        (span[0], span[0], b"".join(line + pad for line in declarations)),
        *_stores(unit.text, tails, stores),
        (span[1], span[1], pad + body),
    ]
    expected = q.replaced(tails[0].loop, replacements.get)
    return edits, q.key(expected)


def _cost(facts, tails, depth, guarded):
    loop = tails[0].loop
    removed = len(tails) * q.cognitive(loop, depth + 1)
    added = q.cognitive(loop, depth + guarded) + (depth + 1 if guarded else 0)
    return Cost.of(
        [facts.complexity - removed + added], arguments=len(_parameters(facts.unit, tails))
    )


def _profitable(facts, root, depth, count, arms):
    nodes = set(q.walk(root))
    if (
        any(
            isinstance(n, (c.Label, c.Goto, c.Case, c.Default))
            or local_edits.barrier(facts.unit, n)
            for n in nodes
        )
        or facts.entry(nodes) is None
    ):
        return
    groups = defaultdict(list)
    for arm in arms:
        if pair := _template(facts, arm):
            groups[pair[0]].append(pair[1])
    baseline = Cost.of([facts.complexity])
    for tails in groups.values():
        if len(tails) < 2:
            continue
        guarded = len(tails) < count
        price = _cost(facts, tails, depth, guarded)
        if price < baseline:
            yield tails, guarded


def schedule(manager, functions):
    """Allow small bodies to normalize, deferring large ones until after region allocation."""
    unit = manager.unit
    if not unit.c99:
        return None
    candidates = [
        fd
        for fd in unit.functions
        if (functions is None or fd.decl.name in functions)
        and plain_body(unit, fd)
        and unit.text.count(b"for", *literal_span(unit, fd.body)) >= 2
        and next(_chains(unit, fd), None)
    ]
    early = {fd.decl.name for fd in candidates if manager.analysis(fd).complexity <= THRESHOLD}
    late = {fd.decl.name for fd in candidates} - early
    if early:
        _finish(early, manager)
    return partial(_finish, late) if late else None


def _plans(facts):
    unit, fd = facts.unit, facts.fd
    if not partition.eligible(unit, fd):
        return []
    taken, plans = reserved(unit), []
    for root, span, depth, count, arms in _chains(unit, fd):
        for choice in _profitable(facts, root, depth, count, arms):
            plans.append(_render(unit, span, *choice, taken))
    return plans


def _finish(names, manager):
    """Validate the planned loop against Clang's expanded tree after substitution."""
    expected, groups = {}, []
    for fd in manager.unit.functions:
        if fd.decl.name not in names:
            continue
        for edits, key in manager.discover("loop_tails", _plans, manager.analysis(fd)):
            expected.setdefault(fd.decl.name, set()).add(key)
            groups.append(edits)

    def review(unit):
        for fd in unit.functions:
            if keys := expected.get(fd.decl.name):
                actual = {q.key(n) for n in q.walk(fd.body) if isinstance(n, c.For)}
                if not keys <= actual:
                    return None
        return unit

    if groups:
        manager.refresh(groups, review)
