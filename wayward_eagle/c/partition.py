"""Split complex source bodies at closed intervals of statements."""

from collections import Counter
from functools import partial
from itertools import chain
from typing import NamedTuple

from pycparser import c_ast as c

from . import flatten, local_edits, macro_regions, passes, planner, regions, query as q
from .flow import Analysis
from .planner import Cost, THRESHOLD
from .front import LABELS, Opaque, named
from .model import INTEGERS
from .printer import text as spelling
from .source import BYTES, MACRO, plain_body, splice, validated
from .stmt import fresh


class Span(NamedTuple):
    """Statement sequence and its costs at the call site and at file scope."""

    start: int
    end: int
    depth: int
    original: int
    cost: int
    items: tuple


def blocks(node, depth=0):
    """Compound statements and their cognitive nesting depths."""
    if isinstance(node, c.Compound):
        yield node, depth
        for st in q.statements(node):
            yield from blocks(st, depth)
    elif isinstance(node, c.If):
        yield from blocks(node.iftrue, depth + 1)
        yield from blocks(node.iffalse, depth + (not isinstance(node.iffalse, c.If)))
    elif isinstance(node, q.LOOPS):
        yield from blocks(node.stmt, depth + 1)
    elif isinstance(node, c.Label):
        yield from blocks(node.stmt, depth)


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


def _ranges(unit, block, depth, *, whole=True):
    items = block.stmts if isinstance(block, LABELS) else q.statements(block)
    scores = [q.cognitive(n) for n in items]
    nested = [q.cognitive(n, depth) for n in items] if depth else scores
    if (
        whole
        and isinstance(block, c.Compound)
        and depth
        and 3 <= sum(scores) <= THRESHOLD
        and any(isinstance(s, c.Decl) for s in items)
    ):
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


def _spans(unit, fd):
    for block, depth in blocks(fd.body):
        yield from _ranges(unit, block, depth)


def _case_spans(facts):
    """Keep switch labels in the caller and charge each arm at switch depth."""
    unit = facts.unit
    for arm, depth in facts.switch_arms:
        yield from filter(None, _ranges(unit, arm, depth))
        for st in arm.stmts:
            for block, nested in blocks(st, depth):
                yield from filter(None, _ranges(unit, block, nested, whole=block is not st))


def eligible(unit, fd):
    """Whether source regions can move within this function."""
    if not plain_body(unit, fd) or fd.decl.attributes:
        return False
    loc = unit.range(fd)[0]
    if not loc or loc.macro or loc.file != unit.path:
        return False
    data = unit.text[loc.offset : unit.range(fd)[1].offset]
    if b"__func__" in data or b"__FUNCTION__" in data or b"__PRETTY_FUNCTION__" in data:
        return False
    return _movable(fd)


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
    jumps_saved: int = 0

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
    if any(isinstance(n, LABELS) for n in nodes) and any(
        isinstance(n, LABELS) for n in q.walk(body, (c.Switch,))
    ):
        return None
    for n in q.walk(body, (*q.LOOPS, c.Switch)):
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
    groups = [group for key, group in exits.items() if key.startswith("goto ")]
    if groups:
        moved = {node for group in groups for node in group}
        charges = sum(part.node in moved for part in q.cognitive_parts(body))
        span = span._replace(cost=span.cost - charges)
    cut = Cut(span, refs, exits, sum(len(group) - 1 for group in groups))
    return cut if cut.removed > 0 else None


def _tails(unit, fd):
    """A suffix of an else-if chain leaves an else block around the dispatch."""
    for block, depth in blocks(fd.body):
        for node in q.statements(block):
            suffixes = []
            while isinstance(node, c.If) and isinstance(node.iffalse, c.If):
                node = node.iffalse
                suffixes.append(node)
            for node in reversed(suffixes):
                cost = q.cognitive(node)
                if cost > THRESHOLD:
                    break
                if cost >= 3:
                    original = q.cognitive(node, depth) - depth - 1
                    yield _span(unit, [node], depth + 1, original, cost)


class Choices(NamedTuple):
    """Legal intervals and the independently funded selection for one caller."""

    facts: Analysis
    baseline: planner.Plan
    candidates: list
    case_count: int

    def group(self, slots):
        """Reserve at least one slot for every other required closure."""
        score = self.facts.complexity
        closed = not self.baseline.cost(score).over
        limit = slots + int(closed)
        target = score - THRESHOLD if closed else 0
        candidates = [cut for cut in self.candidates if cut.span.cost >= 3]
        options = tuple(
            plan
            for plan in planner.alternatives(candidates, limit, target)
            if plan.removed >= target
        )
        if self.baseline not in options:
            options += (self.baseline,)
        return score, self.baseline, options


def _discover(facts):
    unit, fd, score = facts.unit, facts.fd, facts.complexity
    if score <= THRESHOLD:
        return None
    if not eligible(unit, fd) or not (allowed := macro_regions.eligibility(unit, fd)):
        passes.record("partition", "safety_rejections")
        return None
    targets = Counter(n.name for n in q.walk(fd.body) if isinstance(n, c.Goto))

    def cuts(spans):
        for span in spans:
            if span and allowed(span):
                if cut := _cut(unit, span, targets):
                    yield cut
                else:
                    passes.record("partition", "safety_rejections")

    candidates = list(cuts(_spans(unit, fd)))
    if macro_regions.literal_body(unit, fd):
        greedy = list(_greedy(candidates, score))
        base = planner.intervals(candidates, score, len(greedy), sum(c.removed for c in greedy))
    else:
        base = planner.intervals(candidates, score, 1)
        if base.cost(score).excess:
            base = planner.Plan()
    candidates.extend(cuts(_tails(unit, fd)))
    cases = list(cuts(_case_spans(facts)))
    passes.record("partition", "case_candidates", len(cases))
    candidates.extend(cases)
    passes.record("partition", "candidates", len(candidates))
    return Choices(facts, base, candidates, len(cases)) if candidates else None


def _plans(rows):
    slots = sum(
        len(r.baseline.cuts) - int(not r.baseline.cost(r.facts.complexity).over) for r in rows
    )
    if (slots <= 0 or len(rows) < 2) and not any(r.case_count and r.baseline.cuts for r in rows):
        return tuple(r.baseline for r in rows)
    return planner.allocate([r.group(slots) for r in rows])


def _greedy(candidates, score):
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


def _private(analysis, cut):
    """Only scratch variables local to the region and dead at entry can move."""
    movable = {
        sym: span
        for sym in cut.refs
        if sym.kind == "VarDecl"
        and sym.type.canon in INTEGERS
        and (span := regions.declaration(analysis.unit, sym))
    }
    if not movable or not macro_regions.literal_body(analysis.unit, analysis.fd):
        return []
    nodes = set(q.walk(c.Compound(list(cut.span.items))))
    entry = analysis.entry(nodes)
    if entry is None:
        return []
    return [
        (span, sym)
        for sym, span in movable.items()
        if span[1] <= cut.span.start
        and sym.id in analysis.flow.own
        and sym.id not in analysis.live[entry]
        and analysis.references[sym.id] <= nodes
    ]


def _render(analysis, cut, taken, declarations):
    fd = analysis.fd
    name = fresh(fd.decl.name + "_part", taken)
    taken.add(name)
    params, args, edits = _arguments(cut.refs, taken)
    record = prefix = ""
    if "return" in cut.exits and not q.is_void(fd.decl.type.type):
        record = "struct " + fresh(name + "_result", taken)
        prefix = f"{record} {{ int action; {_decl(fd.decl.type.type,'value')}; }};\n"
    edits.extend(_signals(analysis.unit, cut.exits, record))
    body = splice(analysis.unit.text, cut.span.start, cut.span.end, edits)
    site = _dispatch(f"{name}({_joined(args)})", cut.exits, record, taken)
    head = (
        f"{prefix}static {record or ('int' if cut.exits else 'void')} "
        f"{name}({_joined(params) or 'void'}) {{\n"
    ).encode()
    tail = (
        f"\n  return ({record}){{0}};\n}}\n".encode()
        if record
        else (b"\n  return 0;\n}\n" if cut.exits else b"\n}\n")
    )
    return head + declarations + b"  " + body + tail, (
        cut.span.start,
        cut.span.end,
        ("{ " + site + " }").encode(),
    )


def _split(analysis, taken, plan):
    unit = analysis.unit
    passes.record("partition", "selected", len(plan.cuts))
    edits, helpers = [], []
    for cut in plan.cuts:
        declarations = []
        refs = cut.refs.copy()
        for (a, b), sym in sorted(_private(analysis, cut)):
            del refs[sym]
            edits.append((a, b, b""))
            declarations.append(unit.text[a:b])
        passes.record("partition", "private_locals", len(declarations))
        helper, edit = _render(analysis, cut._replace(refs=refs), taken, b"".join(declarations))
        helpers.append(helper)
        edits.append(edit)
    if helpers:
        pos = unit.range(analysis.fd)[0].offset
        edits.append((pos, pos, b"".join(helpers)))
    return edits


def _functions(unit):
    return {fd.decl.name: fd for fd in unit.functions}


def _funded(rows, trial, functions):
    """A partial extraction must not unlock an unfunded helper on the next run."""
    for row in rows:
        fd = functions[row.facts.fd.decl.name]
        if q.cognitive(fd.body) <= THRESHOLD:
            continue
        if row.baseline.cuts:
            if not row.baseline.cost(row.facts.complexity).over:
                return False
            continue
        current = _discover(Analysis(trial, fd))
        if current and current.baseline.cuts:
            return False
    return True


def _review(rows, cleanup, reviewed, trial):
    """Accept only a complete allocation whose rendered costs beat independent cuts."""
    unit = rows[0].facts.unit
    existing = _functions(unit)
    names = {r.facts.fd.decl.name for r in rows}
    helpers = _functions(trial).keys() - existing.keys()
    text = cleanup(trial, functions=helpers).encode(errors=BYTES)
    if text != trial.text:
        trial = validated(trial, [[(0, len(trial.text), text)]], refresh=True)
        if trial.text != text:
            return None
    functions = _functions(trial)
    helpers = functions.keys() - existing.keys()
    if not names <= functions.keys() or any(
        not 3 <= q.cognitive(functions[n].body) <= THRESHOLD for n in helpers
    ):
        return None
    budget = Cost.of([], Cost.functions([existing[n] for n in names]).gotos)
    for row in rows:
        budget = budget.combine(row.baseline.cost(row.facts.complexity))
    actual = Cost.functions([functions[n] for n in names | helpers])._replace(helpers=len(helpers))
    if (
        budget.permits(actual)
        and actual[:4] < budget[:4]
        and actual.gotos <= budget.gotos
        and actual.helpers <= budget.helpers
        and _funded(rows, trial, functions)
    ):
        reviewed.update(helpers)
        return trial
    return None


class Partition:
    """Plan source edits and refresh identities before splitting regions."""

    def __init__(self, manager):
        self.manager = manager
        self.taken = {s.name for s in manager.unit.symbols.values() if s.function is None}
        self.pending = set()
        self.reviewed = set()

    def local(self, analysis):
        """Reconsider local simplifications only after a source change."""
        return self.manager.discover("local", self._local, analysis)

    def _local(self, analysis):
        unit, fd = analysis.unit, analysis.fd
        loops = []
        if analysis.complexity > THRESHOLD:
            self.pending.add(fd.decl.name)
            if eligible(unit, fd) and (guards := local_edits.terminal(analysis)):
                return guards
            loops = list(flatten.edits(unit, fd, analysis, self.taken))
        return loops + [
            edit
            for edit in local_edits.edits(unit, fd, analysis)
            if not any(a <= edit[0] and edit[1] <= b for a, b, _ in loops)
        ]

    def _round(self, cleanup):
        rows, groups = [], []
        for fd in self.manager.unit.functions:
            if fd.decl.name not in self.pending:
                continue
            facts = self.manager.analysis(fd)
            if edits := self.local(facts):
                groups.append(edits)
            elif row := passes.run("partition", _discover, facts):
                rows.append(row)
            else:
                self.pending.remove(fd.decl.name)
        if groups:
            return self.manager.refresh(groups)
        baseline = tuple(row.baseline for row in rows)
        plans = passes.run("allocate", _plans, rows)
        if plans != baseline:
            taken = self.taken.copy()
            edits = list(
                chain.from_iterable(
                    _split(r.facts, taken, p) for r, p in zip(rows, plans) if p.cuts
                )
            )
            if self.manager.refresh([edits], partial(_review, rows, cleanup, self.reviewed)):
                passes.record("allocate", "accepted")
                self.taken.update(taken)
                return True
            passes.record("allocate", "fallbacks")
        for row, plan in zip(rows, baseline):
            if plan.cuts:
                groups.append(_split(row.facts, self.taken, plan))
            else:
                self.pending.remove(row.facts.fd.decl.name)
        return self.manager.refresh(groups)

    def finish(self, groups, cleanup, finalize):
        """Reduce each remaining large body until no closed slice improves it."""
        manager = self.manager
        if not self.pending and not finalize:
            return passes.run("validate", validated, manager.unit, groups)
        self.taken.update(m.decode() for m in MACRO.findall(manager.unit.text))
        manager.refresh(groups)
        existing = set(self.taken)
        while True:
            unit = manager.unit
            self.taken.update(s.name for s in unit.symbols.values())
            if not self._round(cleanup):
                break
        if finalize:
            finalize(manager)
            unit = manager.unit
        helpers = {fd.decl.name for fd in unit.functions} - existing - self.reviewed
        return cleanup(unit, functions=helpers) if helpers else unit.text.decode(errors=BYTES)
