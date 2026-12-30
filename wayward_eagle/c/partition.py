"""Split complex source bodies at closed intervals of statements."""

from collections import Counter
from typing import NamedTuple

from pycparser import c_ast as c

from . import flatten, local_edits, query as q
from .extract import THRESHOLD
from .flow import Analysis
from .front import Opaque, named
from .printer import text as spelling
from .source import BYTES, DIRECTIVE, MACRO, plain_body, splice, validated
from .stmt import fresh


class Span(NamedTuple):
    """Statement sequence and its costs at the call site and at file scope."""

    start: int
    end: int
    depth: int
    original: int
    cost: int
    items: tuple


def _blocks(node, depth=0):
    if isinstance(node, c.Compound):
        yield node, depth
        for st in q.statements(node):
            yield from _blocks(st, depth)
    elif isinstance(node, c.If):
        yield from _blocks(node.iftrue, depth + 1)
        yield from _blocks(node.iffalse, depth + (not isinstance(node.iffalse, c.If)))
    elif isinstance(node, q.LOOPS):
        yield from _blocks(node.stmt, depth + 1)
    elif isinstance(node, c.Label):
        yield from _blocks(node.stmt, depth)


def _span(unit, items, depth, original, cost):
    start = unit.range(items[0])[0]
    end = unit.range(items[-1])[1]
    if any(not loc or loc.macro or loc.file != unit.path for loc in (start, end)):
        return None
    stop = end.offset + end.toklen
    if unit.text[end.offset : stop] != b"}":
        while unit.text[stop : stop + 1].isspace():
            stop += 1
        if unit.text[stop : stop + 1] != b";":
            return None
        stop += 1
    return Span(start.offset, stop, depth, original, cost, tuple(items))


def _ranges(unit, block, depth):
    items = q.statements(block)
    scores = [q.cognitive(n) for n in items]
    nested = [q.cognitive(n, depth) for n in items] if depth else scores
    if depth and 3 <= sum(scores) <= THRESHOLD and any(isinstance(s, c.Decl) for s in items):
        yield _span(unit, [block], depth, sum(nested), sum(scores))
    for i, score in enumerate(scores):
        if not score or isinstance(items[i], c.Decl):
            continue
        cost = original = 0
        for j in range(i, len(items)):
            if isinstance(items[j], c.Decl):
                break
            cost += scores[j]
            original += nested[j]
            if cost > THRESHOLD:
                break
            if scores[j] and cost >= 3:
                yield _span(unit, items[i : j + 1], depth, original, cost)


def _eligible(unit, fd):
    if not plain_body(unit, fd) or fd.decl.attributes:
        return False
    loc = unit.range(fd)[0]
    if not loc or loc.macro or loc.file != unit.path:
        return False
    data = unit.text[loc.offset : unit.range(fd)[1].offset]
    if (
        DIRECTIVE.search(data)
        or b"__func__" in data
        or b"__FUNCTION__" in data
        or b"__PRETTY_FUNCTION__" in data
    ):
        return False
    return _movable(fd) and q.outside_macros(unit, fd.body)


def _local_type(n):
    return (
        (isinstance(n, (c.Struct, c.Union)) and n.decls is not None)
        or (isinstance(n, c.Enum) and n.values is not None)
        or (isinstance(n, c.ArrayDecl) and not isinstance(n.dim, c.Constant))
    )


def _movable(fd):
    for n in q.walk(fd.body):
        if _local_type(n) or isinstance(n, (c.Typedef, Opaque, c.Pragma, c.CompoundLiteral)):
            return False
        if isinstance(n, c.ID) and (
            n.name in {"alloca", "setjmp", "longjmp", fd.decl.name}
            or n.name.startswith("__builtin_")
        ):
            return False
        if isinstance(n, c.Decl) and (not n.name or n.attributes or n.storage):
            return False
        if isinstance(n, c.Return) and n.expr is not None and q.is_void(fd.decl.type.type):
            return False
    return True


def _capture(unit, nodes):
    """Pass addresses, so aliases and volatile reads stay at their use sites."""
    refs = {}
    for node in nodes:
        if not isinstance(node, c.ID):
            continue
        sym = unit.symbol(node)
        if not sym or not sym.function or sym.node in nodes:
            continue
        if not sym.node or sym.storage or sym.attrs or unit.source(node) != sym.name:
            return None
        refs.setdefault(sym, []).append(unit.range(node)[0].offset)
    return refs


class Cut(NamedTuple):
    """An interval with one entry and an ordered set of exit actions."""

    span: Span
    refs: dict
    exits: dict

    @property
    def removed(self):
        """Complexity removed from the parent including the exit test."""
        return self.span.original - (self.span.depth + 1) * len(self.exits)


def _exits(body, nodes, targets):
    labels = {n.name for n in nodes if isinstance(n, c.Label)}
    jumps = Counter(n.name for n in nodes if isinstance(n, c.Goto))
    if any(targets[label] != jumps[label] for label in labels):
        return None
    exits = {}
    for n in nodes:
        if isinstance(n, c.Return):
            exits.setdefault("return", []).append(n)
        elif isinstance(n, c.Goto) and n.name not in labels:
            exits.setdefault("goto " + n.name, []).append(n)
    for n in q.walk(body, (*q.LOOPS, c.Switch)):
        if isinstance(n, (c.Case, c.Default)):
            return None
        if isinstance(n, c.Break):
            exits.setdefault("break", []).append(n)
    for n in q.walk(body, q.LOOPS):
        if isinstance(n, c.Continue):
            exits.setdefault("continue", []).append(n)
    return exits


def _cut(unit, span, targets):
    body = c.Compound(list(span.items))
    nodes = list(q.walk(body))
    exits = _exits(body, nodes, targets)
    if exits is None or any(
        loc.macro for group in exits.values() for n in group for loc in unit.range(n)
    ):
        return None
    refs = _capture(unit, set(nodes))
    if refs is None:
        return None
    cut = Cut(span, refs, exits)
    return cut if cut.removed > 0 else None


def _choose(unit, fd, score):
    """Prefer a single cut that meets the limit, then disjoint cuts reducing excess."""
    targets = Counter(n.name for n in q.walk(fd.body) if isinstance(n, c.Goto))
    candidates = []
    for block, depth in _blocks(fd.body):
        for span in _ranges(unit, block, depth):
            if span and (cut := _cut(unit, span, targets)):
                candidates.append(cut)
    while candidates and score > THRESHOLD:

        def price(cut):
            return (
                max(0, score - cut.removed - THRESHOLD),
                cut.span.cost - cut.removed,
                len(cut.refs),
                abs(score - cut.removed - cut.span.cost),
                cut.span.start,
            )

        best = min(candidates, key=price)
        yield best
        score -= best.removed
        candidates = [
            c for c in candidates if c.span.end <= best.span.start or c.span.start >= best.span.end
        ]


def _decl(tree, name, pointer=False):
    typ = named(q.clone(tree), name)
    if pointer:
        typ = c.PtrDecl([], typ)
    return spelling(c.Typename(None, [], None, typ))


def _arguments(refs, taken):
    taken = taken.copy()
    params, args, edits = [], [], []
    for sym, offsets in sorted(refs.items(), key=lambda item: min(item[1])):
        ref = fresh("ref_" + sym.name, taken)
        taken.add(ref)
        params.append(_decl(sym.node.type, ref, True))
        args.append("&" + sym.name)
        for pos in set(offsets):
            edits.append((pos, pos + len(sym.name.encode()), f"(*{ref})".encode()))
    return params, args, edits


def _signals(unit, exits, record):
    for code, group in enumerate(exits.values(), 1):
        for node in group:
            start, end = unit.range(node)
            stop = end.offset + end.toklen
            if isinstance(node, c.Return) and record:
                prefix = f"return ({record}){{{code}, ("
                yield start.offset, start.offset + start.toklen, prefix.encode()
                yield stop, stop, b")}"
            else:
                value = f"({record}){{{code}}}" if record else str(code)
                if isinstance(node, c.Goto):
                    yield start.offset, start.offset + start.toklen, b"return"
                    yield end.offset, stop, value.encode()
                else:
                    yield start.offset, stop, f"return {value}".encode()


def _dispatch(call, exits, record, taken):
    if not exits:
        return call + ";"
    result = fresh("outcome", taken)
    lines = []
    if record or len(exits) > 1:
        lines.append(f"{record or 'int'} {result} = {call};")
        call = result + (".action" if record else "")
    for i, action in enumerate(exits, 1):
        test = f"{call} == {i}" if len(exits) > 1 else call
        if action == "return" and record:
            action += f" {result}.value"
        lines.append(f"if ({test}) {action};")
    return " ".join(lines)


def _joined(args):
    line = ", ".join(args)
    return line if len(line) <= 60 else "\n    " + ",\n    ".join(args)


def _render(unit, fd, cut, taken):
    name = fresh(fd.decl.name + "_part", taken)
    taken.add(name)
    params, args, edits = _arguments(cut.refs, taken)
    record = prefix = ""
    if "return" in cut.exits and not q.is_void(fd.decl.type.type):
        record = "struct " + fresh(name + "_result", taken)
        prefix = f"{record} {{ int action; {_decl(fd.decl.type.type,'value')}; }};\n"
    edits.extend(_signals(unit, cut.exits, record))
    body = splice(unit.text, cut.span.start, cut.span.end, edits)
    site = _dispatch(f"{name}({_joined(args)})", cut.exits, record, taken)
    typ = record or ("int" if cut.exits else "void")
    head = f"{prefix}static {typ} {name}({_joined(params) or 'void'}) {{\n".encode()
    tail = (
        f"\n  return ({record}){{0}};\n}}\n".encode()
        if record
        else (b"\n  return 0;\n}\n" if cut.exits else b"\n}\n")
    )
    return head + b"  " + body + tail, (cut.span.start, cut.span.end, ("{ " + site + " }").encode())


def _split(unit, fd, taken):
    score = q.cognitive(fd.body)
    if score <= THRESHOLD or not _eligible(unit, fd):
        return []
    edits, helpers = [], []
    for cut in _choose(unit, fd, score):
        helper, edit = _render(unit, fd, cut, taken)
        helpers.append(helper)
        edits.append(edit)
    if helpers:
        pos = unit.range(fd)[0].offset
        edits.append((pos, pos, b"".join(helpers)))
    return edits


class Partition:
    """Plan source edits and refresh identities before splitting regions."""

    def __init__(self, unit, taken):
        self.unit, self.taken = unit, taken
        self.pending = set()

    def local(self, analysis):
        """Simplify local control and array initialization without hoisting."""
        unit, fd = analysis.unit, analysis.fd
        loops = []
        if q.cognitive(fd.body) > THRESHOLD:
            self.pending.add(fd.decl.name)
            loops = list(flatten.edits(unit, fd, analysis, self.taken))
        return loops + [
            edit
            for edit in local_edits.edits(unit, fd, analysis)
            if not any(a <= edit[0] and edit[1] <= b for a, b, _ in loops)
        ]

    def finish(self, groups, cleanup):
        """Reduce each remaining large body until no closed slice improves it."""
        if not self.pending:
            return validated(self.unit, groups)

        self.taken.update(m.decode() for m in MACRO.findall(self.unit.text))
        unit = validated(self.unit, groups, refresh=True)
        existing = set(self.taken)
        while True:
            self.taken.update(s.name for s in unit.symbols.values())
            groups = []
            for fd in unit.functions:
                if fd.decl.name in self.pending:
                    edits = self.local(Analysis(unit, fd)) or _split(unit, fd, self.taken)
                    if edits:
                        groups.append(edits)
            changed = validated(unit, groups, refresh=True)
            if changed is unit:
                break
            unit = changed
        helpers = {fd.decl.name for fd in unit.functions} - existing
        return cleanup(unit, functions=helpers) if helpers else unit.text.decode(errors=BYTES)
