"""Rewrites of a C function (a ``c_ast.FuncDef``) that lower its cognitive complexity and keep
what it does: sections, tails, early exits, flattened arms and extracted blocks
(docs/rewrites.md), over the statement lists of :mod:`wayward_eagle.c.stmt`."""

from __future__ import annotations

import contextvars
import copy
from collections import Counter
from functools import partial
from typing import Callable, NamedTuple

from pycparser import c_ast

from . import query as q
from . import driver, local_edits, loop_tails, passes, undo, volatiles
from .carry import carried
from .consts import specialised
from .derive import derivable, derived
from .naming import named
from .recut import recut as cut_again
from .lockstep import advanced, lockstepped
from .returns import selected
from .extract import STATUS, At, Piece, call_sites, _extraction, _kinds, ending, extracted
from .finish import finished
from .flow import without_dead_initializers
from .halves import recovered
from .fold import folded
from .front import Opaque
from .partition import Partition
from .planner import Cost
from .listflow import Graph, unpassed
from .outline import outlined
from .source import BYTES, spliceable, rendered
from .refine import INT8, Rotation, refined
from .shifts import definition, helpers, is_helper
from .stmt import (
    LABELS,
    arms,
    assigned,
    unassigned,
    block,
    braced,
    call,
    children,
    cost,
    ends_in_jump,
    fallthrough,
    first_of,
    fresh,
    iff,
    is_goto,
    is_site,
    labels,
    names_in,
    negate,
    nested,
    never,
    order,
    own,
    printed_else,
    rebuild,
    returning,
    settled,
    size,
    spliced,
    swap,
    unelsed,
    targets,
    writes,
)


class Function(NamedTuple):
    """What the rewrites know of a C function: its parameters, its other variables, whether
    it returns nothing, whether a statement is a call that never returns, the names its
    pieces may not take, and whether it returns an exit code (:data:`STATUS`)."""

    params: list
    local: set
    void: bool
    noreturn: Callable = never
    taken: frozenset = frozenset()
    status: bool = False


def sections(items, local, stops=never, params=()):
    """``[(label, items)]`` of a function body cut at each top-level label no variable of
    ``local`` is used across, no parameter of ``params`` (each section takes the function's
    own arguments) is stored before and used after, no goto crosses but into it from before,
    and that no return before it (but one after a call ``stops`` holds) skips: each section a
    function of its own (the label ending the section before it, none after the last)."""
    out, start = [], 0
    for i, st in enumerate(items):
        if not isinstance(st, c_ast.Label):
            continue
        before, rest, lab = items[start:i], items[i + 1 :], st.name
        shared = (names_in(before) & local | writes(before) & set(params)) & names_in(rest)
        kinds = _kinds(before, At(stops))
        if shared or kinds is None or "return" in kinds:
            continue
        if targets(before) & (labels(rest) - {lab}):
            continue
        if targets(rest) & (labels(before) | {lab}):
            continue
        out.append((lab, before))
        start = i + 1
    return out + [(None, items[start:])]


def tails(items, local, make, stops=None):
    """``(head, [(label, items, params)])`` of a function body: from its last top-level label
    back, each label nothing after it jumps back before starts a tail taking the variables
    of ``local`` live into it; gotos to later tails and the fall into the
    next are those tails' calls (``make(label, params)``)."""
    out, refs = [], {}
    while True:
        i = next(
            (i for i in range(len(items) - 1, -1, -1) if isinstance(items[i], c_ast.Label)), None
        )
        if i is None:
            return items, out
        before, rest, lab = items[:i], items[i + 1 :], items[i].name
        if targets(rest) & (labels(before) | {lab}) or targets(before) & labels(rest):
            return items, out
        body = calling(rest, {t: make(t, ps) for t, ps in refs.items()})
        if out:
            body = [*body, make(out[0][0], refs[out[0][0]])]
        live = names_in(body) & names_in(before) & local
        params = sorted(live & Graph(body, stops).live_in(), key=order)
        if volatiles.passes(params):
            return items, out
        refs[lab] = params
        out.insert(0, (lab, rest, params))
        items = before


def _cut(body, fn):
    """Whether :func:`reduced` cuts ``body`` of :class:`Function` ``fn`` into sections."""
    return fn.void and not volatiles.passes(set(fn.params) & names_in(body))


def _cuts(body, fn):
    """The labels :func:`reduced` cuts ``body`` of :class:`Function` ``fn`` into sections at."""
    return (
        {lab for lab, _ in sections(body, fn.local, fn.noreturn, fn.params)} - {None}
        if _cut(body, fn)
        else set()
    )


def weight(pieces):
    """Canonical cost and largest statement count of a proposed decomposition."""
    return Cost.pieces(pieces), max((size(p.items) for p in pieces), default=0)


def joins_outlined(body, name, fn):
    """``(body, fn, reduced)`` of function ``name`` with its joins outlined
    (:func:`~.outline.outlined`), the pieces of each outlined join extracted in turn, where
    that leaves its pieces (:func:`reduced`) better by :func:`weight` in one measure and worse
    in none; else of ``body`` and ``fn`` as they are."""
    plain = reduced(body, name, fn)
    new, joins = outlined(body, name, fn, _extraction, frozenset(_cuts(body, fn)))
    if not joins:
        return body, fn, plain
    fn2 = fn._replace(taken=fn.taken | {p.name for p in joins})
    pieces, secs, temps = reduced(new, name, fn2)
    for p in joins:
        got, more = extracted(
            p.name, p.args, p.items, fn2._replace(local=fn2.local | set(fn2.params))
        )
        pieces, temps = [*pieces, *got], temps | more
    was, now = weight(plain[0]), weight(pieces)
    if now >= was or now[1] > was[1] or now[0].gotos > was[0].gotos or not was[0].permits(now[0]):
        return body, fn, plain
    return new, fn2, (pieces, secs, temps)


def reduced(body, name, fn):
    """``([Piece], [section name], status variables)`` of the statements ``body`` of C
    function ``name`` (:class:`Function` ``fn``): a function returning nothing cut into
    sections (:func:`sections`, ``NAME_K``, called in turn), then each section's pieces."""
    parts = sections(body, fn.local, fn.noreturn, fn.params) if _cut(body, fn) else [(None, body)]
    pieces, temps, names = [], set(), []
    for k, (lab, items) in enumerate(parts, 1):
        sec = name if len(parts) == 1 else fresh(f"{name}_{k}", fn.taken)
        got, more = _pieces(sec, returning_at(items, lab) if lab else items, fn)
        pieces += got
        temps |= more
        names.append(sec)
    return pieces, names, temps


def _chain(sec, items, fn):
    """``[(function name, parameters, items)]`` of section ``sec``: its first statements and
    its tails (:func:`tails`, ``SECTION_LABEL``) when it returns nothing, each goto to a
    tail and the fall into the next one its call."""
    params = fn.params

    def make(t, ps):
        return call(fresh(f"{sec}_{t}", fn.taken), params + ps)

    cut = fn.void and not volatiles.passes(set(params) & names_in(items))
    first, links = tails(items, fn.local, make, fn.noreturn) if cut else (items, [])
    calls = {t: make(t, ps) for t, _, ps in links}
    seq = [(sec, params, first), *((q.callee(calls[t]), params + ps, b) for t, b, ps in links)]
    out = []
    for j, (name, args, body) in enumerate(seq):
        body = calling(body, calls)
        if j < len(links) and not ends_in_jump(body):
            body = [*body, calls[links[j][0]]]
        out.append((name, args, body))
    return out


def _pieces(sec, items, fn):
    """``([Piece], status variables)`` of section ``sec``: its chain (:func:`_chain`), each
    function flattened, ended (:func:`guarded`) when it returns nothing, and its nested
    blocks extracted while above :data:`THRESHOLD` (:func:`extracted`, ``PIECE_xK``)."""
    out, temps = [], set()
    local = fn._replace(local=fn.local | set(fn.params))
    for name, args, body in _chain(sec, items, fn):
        body = guarded(flattened(body)) if fn.void else flattened(body)
        got, more = extracted(name, args, body, local, None if fn.void else STATUS)
        out += got
        temps |= more
    return out, temps


def _splice(items, f):
    """``items`` with each statement, nested ones included, replaced by the list ``f``
    gives for it."""
    return spliced(items, lambda _lst, _i, st: f(st))


def calling(items, calls):
    """``items`` with each goto to a label of ``calls`` (``{label: call}``) the call, a node of
    its own, and a return."""

    def f(st):
        if is_goto(st) and st.name in calls:
            return [copy.deepcopy(calls[st.name]), returning()]
        return [st]

    return _splice(items, f)


def returning_at(items, label):
    """``items`` of a section, each goto to the ``label`` ending it a return."""
    return _splice(items, lambda st: [returning()] if is_goto(st, label) else [st])


def guarded(items):
    """``items`` ending a function that returns nothing (:func:`ending` with ``return``)."""
    return ending(items, returning)


def flattened(items, depth=0):
    """``items`` at nesting ``depth`` with each ``if`` whose ``else`` ends in a jump and whose
    ``then`` does not tested the other way, the jumping arm first, wherever that lowers the
    cost (:func:`cost`), and each loop body ending in an ``if`` continuing first."""
    out = []
    for st in items:
        if isinstance(st, c_ast.If):
            then = flattened(block(st.iftrue), depth + 1)
            els = flattened(block(st.iffalse), depth + 1)
            st = rebuild(st, [then, els])
            if els and ends_in_jump(els) and not ends_in_jump(then):
                alt = [iff(negate(st.cond), els), *then]
                if cost(alt, depth) < cost([st], depth):
                    out += alt
                    continue
        elif isinstance(st, q.LOOPS):
            body = ending(flattened(block(st.stmt), depth + 1), c_ast.Continue, depth + 1)
            st = rebuild(st, [body])
        elif isinstance(st, c_ast.Switch):
            st = nested(st, lambda b: flattened(b, depth + 1))
        out.append(st)
    return out


class Unsupported(ValueError):
    """A function the rewrites leave as it is: one whose locals cannot move between
    functions (static, an array, address taken, one name of two types), or with a
    computed ``goto``."""


def _normal(items, types):  # pylint: disable=too-many-branches
    """``items`` in the form of :mod:`wayward_eagle.c.stmt`, each local declaration an
    assignment (its type in ``types``), braces around plain blocks dropped."""
    out = []
    for st in items:
        if isinstance(st, c_ast.Decl):
            out += _hoist(st, types)
        elif isinstance(st, c_ast.DeclList):
            out += [x for d in st.decls for x in _hoist(d, types)]
        elif isinstance(st, c_ast.Compound):
            out += _normal(block(st), types)
        elif isinstance(st, c_ast.Label):
            out.append(c_ast.Label(st.name, c_ast.EmptyStatement(), st.coord))
            if not isinstance(st.stmt, c_ast.EmptyStatement):
                out += _normal([st.stmt], types)
        elif isinstance(st, c_ast.If):
            then, els = _normal(block(st.iftrue), types), _normal(block(st.iffalse), types)
            out.append(rebuild(st, [then, els]))
        elif isinstance(st, c_ast.For):
            init = st.init
            if isinstance(init, c_ast.DeclList):
                sets = [x for d in init.decls for x in _hoist(d, types)]
                init = sets[0] if len(sets) == 1 else c_ast.ExprList(sets) if sets else None
            loop = c_ast.For(init, st.cond, st.next, None, st.coord)
            out.append(rebuild(loop, [_normal(block(st.stmt), types)]))
        elif isinstance(st, q.LOOPS):
            out.append(rebuild(st, [_normal(block(st.stmt), types)]))
        elif isinstance(st, c_ast.Switch):
            out.append(_switch(st, types))
        elif isinstance(st, LABELS):
            raise Unsupported("a case label outside its switch's body")
        else:
            out.append(st)
    return out


def _switch(st, types):
    """A ``switch`` in the arms form, each arm's statements one ``Compound``, an arm falling
    into the next ending in ``__attribute__((fallthrough))``: falling off an arm's end
    leaves the switch, as :func:`_clean` makes it again with a ``break``."""
    cases, pending = [], []

    def flush():
        if pending:
            cases[-1].stmts[0].block_items += _normal(pending, types)
            pending.clear()

    for x in block(st.stmt):
        if not isinstance(x, LABELS):
            if not cases:
                raise Unsupported("statements before a switch's first label")
            if not cases[-1].stmts:
                cases[-1].stmts = [braced([])]
            pending.append(x)
            continue
        flush()
        stmts = [braced(_normal(list(x.stmts), types))] if x.stmts else []
        if isinstance(x, c_ast.Case):
            cases.append(c_ast.Case(x.expr, stmts, x.coord))
        else:
            cases.append(c_ast.Default(stmts, x.coord))
    flush()
    out = c_ast.Switch(st.cond, braced(cases), st.coord)
    for _, items in arms(out)[:-1]:
        if not ends_in_jump(items):
            items.append(fallthrough())
    return out


def _movable(d):
    """Reject declarations that cannot be lowered to assignments."""
    if d.name is None or isinstance(d.type, c_ast.FuncDecl):
        raise Unsupported("a local type or function declaration")
    if d.attributes:
        raise Unsupported("an attributed local")
    if "static" in d.storage or "extern" in d.storage or isinstance(d.type, c_ast.ArrayDecl):
        raise Unsupported(f"{d.name} cannot move between functions")


def _hoist(d, types):
    """Record a movable local declaration and assign its initializer."""
    _movable(d)
    tree = copy.deepcopy(d.type)
    if d.name in types and q.key(types[d.name]) != q.key(tree):
        raise Unsupported(f"{d.name} has two types")
    types[d.name] = tree
    if d.init is None:
        return []
    if isinstance(d.init, c_ast.InitList):
        raise Unsupported(f"{d.name} has an initializer list")
    return [c_ast.Assignment("=", c_ast.ID(d.name), d.init, d.coord)]


def _declared(tree, name):
    """A ``Decl`` of ``name`` of type ``tree``."""
    tree = copy.deepcopy(tree)
    t = tree
    while not isinstance(t, c_ast.TypeDecl):
        t = t.type
    t.declname = name
    return c_ast.Decl(name, list(t.quals or []), None, [], [], tree, None, None)


#: Whether a loop's counter may be declared in its ``for`` (C99 and later).
LOOP_DECLS = contextvars.ContextVar("loop_decls", default=True)


def declare(items, types):
    """``items`` with each variable of ``types`` they use declared in the innermost statement
    list holding every use that sets it before each read: at its first assignment there when
    that is a statement of the list, else at the list's start."""
    used = names_in(items) & set(types)
    return _declare(items, sorted(used, key=order), types)


def _locations(items, names):
    """Statement indices of each use, and names confined to a single child list
    where every read follows a definition."""
    users = {}
    for i, st in enumerate(items):
        for v in names_in([st]):
            users.setdefault(v, []).append(i)
    down = {}
    singles = {}
    for v in names:
        if len(users[v]) == 1:
            singles.setdefault(users[v][0], set()).add(v)
    for i, group in singles.items():
        st = items[i]
        spare = group - own(st)
        if not spare:
            continue
        lists = children(st)
        within = [names_in(sub) & spare for sub in lists]
        counts = Counter(v for group in within for v in group)
        for sub, group in zip(lists, within):
            exclusive = {v for v in group if counts[v] == 1}
            if exclusive:
                for v in exclusive - unassigned(sub, exclusive):
                    down[v] = id(sub)
    return users, down


def _declare(items, names, types):
    """Declare variables in the smallest list that owns their definitions and reads."""
    users, where = _locations(items, names)
    here, down = [], {}
    for v in names:
        if v in where:
            down.setdefault(where[v], []).append(v)
        else:
            here.append(v)
    out = list(items)
    for i, st in enumerate(items):
        subs = children(st)
        if any(id(s) in down for s in subs):
            out[i] = rebuild(
                st, [_declare(s, down[id(s)], types) if id(s) in down else s for s in subs]
            )
    return _placed(out, here, users, types)


def _placed(out, here, users, types):
    """Initialize each variable where it is first assigned when that is safe."""
    if not here:
        return out
    missing = unassigned(out, here)
    stores = Counter()
    if any("const" in (types[v].quals or ()) for v in here):
        stores.update(
            getattr(q.variable(q.stored(n)), "name", None) for st in out for n in q.walk(st)
        )
    starts = []
    for v in here:
        first = users[v][0]
        st = out[first]
        d = _declared(types[v], v)
        if _initializes(st, v) and v not in missing:
            d.init, d.coord = st.rvalue, st.coord
            out[first] = d
        elif (
            LOOP_DECLS.get()
            and isinstance(st, c_ast.For)
            and _initializes(st.init, v)
            and len(users[v]) == 1
        ):
            d.init = st.init.rvalue
            out[first] = c_ast.For(c_ast.DeclList([d]), st.cond, st.next, st.stmt, st.coord)
        else:
            starts.append(d)
        if d.init is None or stores[v] > 1:
            _unqualified(d, "const")
    return starts + out


def _unqualified(d, qual):
    """Declaration ``d`` (of a variable) without ``qual`` on the object it declares."""
    d.type.quals = [x for x in d.type.quals if x != qual]
    if isinstance(d.type, c_ast.TypeDecl):
        d.quals = [x for x in d.quals if x != qual]


def _initializes(st, v):
    """Whether statement ``st`` is ``v = e`` with ``e`` not reading ``v``."""
    return assigned(st) == v and v not in q.reads(st.rvalue)


def _clean(items):
    """``items`` as plain ``c_ast``: an empty ``else`` none, one holding only an ``if`` an
    ``else if``, an arm falling off its end into the next a ``break``."""

    def plain(_lst, _i, st):
        if not children(st):
            return [st]
        if isinstance(st, c_ast.If):
            st.iffalse = printed_else(st)
        if isinstance(st, c_ast.Switch):
            for _, sub in arms(st)[:-1]:
                if not ends_in_jump(sub):
                    sub.append(c_ast.Break())
        return [st]

    return spliced(items, plain)


def _params(fd):
    """``[(name, type tree)]`` of a function definition's parameters."""
    args = fd.decl.type.args
    out = []
    for p in args.params if args is not None else ():
        if isinstance(p, c_ast.Decl) and p.name:
            out.append((p.name, copy.deepcopy(p.type)))
    return out


def _scopes(node, scope, out):
    """Walk ``node`` with ``scope`` (name to its local ``Decl``, a parameter's ``None``) in
    force, adding to ``out`` each name a reference resolves outside it or a local hides."""
    if isinstance(node, c_ast.ID):
        if node.name not in scope:
            out.add(node.name)
        return
    if isinstance(node, c_ast.StructRef):
        _scopes(node.name, scope, out)
        return
    if isinstance(node, c_ast.Decl):
        if node.name in scope:
            out.add(node.name)
        scope[node.name] = node
        for _, child in node.children():
            _scopes(child, scope, out)
        return
    inner = dict(scope) if isinstance(node, (c_ast.Compound, c_ast.For)) else scope
    for _, child in node.children():
        _scopes(child, inner, out)


def _merged(fd):
    """The local names of ``fd`` a reference or another declaration of the name would share
    once each local is one variable of its name: one hiding a parameter, an outer local or
    a global the function also reads."""
    out, names = set(), {n for n, _ in _params(fd)}
    _scopes(fd.body, dict.fromkeys(names), out)
    locals_ = {n.name for n in q.walk(fd.body) if isinstance(n, c_ast.Decl)}
    return out & (locals_ | names)


def _named_type(names, declname=None):
    return c_ast.TypeDecl(declname, [], None, c_ast.IdentifierType(names))


def _returns_void(fd):
    return q.is_void(fd.decl.type.type)


def _signature(name, args, ret, types, status):
    """A ``static`` declaration of piece ``name`` taking ``args`` and returning ``ret``."""
    if args:
        params = c_ast.ParamList([_declared(types[a], a) for a in args])
    else:
        params = c_ast.ParamList([c_ast.Typename(None, [], None, _named_type(["void"]))])
    if ret is None:
        rtype = _named_type(["void"], name)
    else:
        rtype = _declared(status if ret == STATUS else types[ret], name).type
    return c_ast.Decl(name, [], None, ["static"], [], c_ast.FuncDecl(params, rtype), None, None)


# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def reduce_function(
    fd,
    noreturn=frozenset(),
    status=None,
    taken=frozenset(),
    outer=None,
    *,
    carries=True,
    recut=True,
    name=None,
    volatile=frozenset(),
    loop_decls=True,
):
    """``[FuncDef]`` of C function ``fd`` rewritten (:func:`reduced`): the definitions of the
    :data:`~.shifts.HELPERS` they call first, then the functions it is cut into (each
    ``static``, none named as in ``taken``), ``fd``'s own last; ``[fd]`` when its locals cannot
    move. The arguments are as docs/c.md gives them (*Reducing*)."""
    context = (frozenset(noreturn), status, outer, carries)
    volatile = frozenset(volatile)
    if outer is None:
        declared = {n.name for n in q.walk(fd) if isinstance(n, c_ast.Decl)}
        volatile |= q.names(fd.body) - declared
    token = LOOP_DECLS.set(loop_decls)
    try:
        with volatiles.scope(volatile | volatiles.declared(fd, outer, volatile)):
            got = _reduce(fd, taken, context)
            if recut and got != [fd]:
                got = passes.run(
                    "recut", cut_again, got, partial(_reduce, context=context), status, taken
                )
            got = passes.run("specialize", specialised, got, taken)
    finally:
        LOOP_DECLS.reset(token)
    if name is not None:
        got = named(got, fd.decl.name, name, taken)
    return [definition(h) for h in helpers(got)] + got


# pylint: disable-next=too-many-locals
def _reduce(fd, taken, context):
    """:func:`reduce_function`'s first cut (``context``: noreturn, status, outer, carries), with
    each ``int8_t`` counter (:func:`~.refine.narrowed`) a piece takes kept a byte."""
    noreturn, status, outer, carries = context
    status = status if status is not None else _named_type(["int"])
    params = _params(fd)

    def normal():
        types = dict(params)
        return types, _normal(block(copy.copy(fd.body)), types)

    def stops(st):
        return isinstance(st, c_ast.FuncCall) and q.callee(st) in noreturn

    try:
        types, body = normal()
        if _merged(fd):
            raise Unsupported("a local hides a name the function also means otherwise")
        if q.addressed(fd.body) & set(types):
            raise Unsupported("a local's address is taken")
        if any(isinstance(n, c_ast.Goto) and not isinstance(n.name, str) for n in q.walk(fd.body)):
            raise Unsupported("a computed goto")
        if any(isinstance(n, Opaque) and n.text is None for n in q.walk(fd.body)):
            raise Unsupported("a construct spelled by a macro that c_ast has no node for")
    except Unsupported:
        return [fd]
    names, name, shown = [n for n, _ in params], fd.decl.name, set()
    taken = frozenset(taken) | {n.name for n in q.walk(fd.body) if isinstance(n, c_ast.ID)}
    while True:
        types, body = (types, body) if not shown else normal()
        rot = Rotation(types, stops, widen=True, keep=frozenset(names), shown=frozenset(shown))
        body = lockstepped(rot(refined(body, set(types))), types, stops, set(names), shown)
        fn = Function(names, set(types) - set(names), _returns_void(fd), stops, taken)
        body, fn, (pieces, secs, temps) = joins_outlined(body, name, fn)
        defs = derivable(body, names)
        passed = {a for p in pieces if p.name != name for a in p.args if types[a] is INT8}
        if not passed:
            break
        shown |= passed
    pieces = joined(pieces, fn._replace(params=names))
    types.update({t: copy.deepcopy(status) for t in temps})
    outer = dict(outer or {})
    for p in pieces:
        if p.name != name:
            outer[p.name] = _signature(p.name, p.args, p.ret, types, status).type
    pieces = [
        p._replace(
            items=finished(
                p.items, p.ret is None, types, stops, (_returned(fd, p, types, status), outer)
            )
        )
        for p in pieces
    ]
    if carries:
        pieces = _carried(pieces, types, stops, (fd, status, outer))
    if len(secs) > 1:
        pieces.append(Piece(name, names, [call(sec, names) for sec in secs]))
    out = []
    for p in pruned(derived(pieces, name, defs), name, set(types)):
        mine = {v: types[v] for v in names_in(p.items) - set(p.args) if v in types}
        items = _clean(declare(p.items, mine))
        used = names_in(items)
        unread = [a for a in p.args if a not in used]
        items = [c_ast.Cast(_void(), c_ast.ID(a)) for a in unread] + items
        decl = fd.decl if p.name == name else _signature(p.name, p.args, p.ret, types, status)
        out.append(c_ast.FuncDef(decl, None, braced(items)))
    out.sort(key=lambda f: f.decl.name == name)
    return out


def _shared(pieces, seen):
    """The names more than one of ``pieces`` mentions (``seen`` each one's) or one takes."""
    counts = Counter(v for names in seen for v in names)
    return {v for v, k in counts.items() if k > 1} | {a for p in pieces for a in p.args}


def _carried(pieces, types, stops, context):
    """``pieces`` with add-with-carry chains rewritten (:func:`~wayward_eagle.c.carry.carried`),
    widening only locals one piece alone mentions and none takes, then folded again."""
    fd, status, outer = context
    seen = [names_in(p.items) for p in pieces]
    shared = _shared(pieces, seen)
    out = []
    for p, names in zip(pieces, seen):
        typed = (_returned(fd, p, types, status), outer)
        items, widened = carried(p.items, types, (names & set(types)) - shared, typed, stops)
        out.append(p._replace(items=folded(items, types, *typed, stops) if widened else items))
    return out


def _returned(fd, piece, types, status):
    """The type tree piece ``piece`` of ``fd`` returns, None for nothing."""
    if piece.ret is None:
        return None if _returns_void(fd) or piece.name != fd.decl.name else fd.decl.type.type
    return status if piece.ret == STATUS else types[piece.ret]


def declarators(unit):
    """``{name: declarator}`` of the objects and functions ``unit`` (a ``c_ast.FileAST`` or
    :class:`~wayward_eagle.c.Unit`) declares at file scope, as :func:`reduce_function`'s
    ``outer`` takes them."""
    ast = getattr(unit, "ast", unit)
    out = {}
    for n in ast.ext:
        d = n.decl if isinstance(n, c_ast.FuncDef) else n
        if isinstance(d, c_ast.Decl) and d.name and "typedef" not in d.storage:
            out[d.name] = d.type
    return out


def _status_site(st, name):
    """Whether ``st`` is ``if (name(...)) { return; }``, the test of a status piece."""
    if not isinstance(st, c_ast.If) or block(st.iffalse):
        return False
    then = block(st.iftrue)
    return (
        isinstance(st.cond, c_ast.FuncCall)
        and q.callee(st.cond) == name
        and len(then) == 1
        and isinstance(then[0], c_ast.Return)
        and then[0].expr is None
    )


def _frames(items, name):
    """``[(list, index)]`` from ``items`` in to the status site of ``name`` through ``if``
    arms alone, or None (none, or one inside a loop or ``switch``)."""
    for i, st in enumerate(items):
        if _status_site(st, name):
            return [(items, i)]
        if isinstance(st, c_ast.If):
            for sub in (block(st.iftrue), block(st.iffalse)):
                got = _frames(sub, name)
                if got is not None:
                    return [(items, i), *got]
    return None


def _continuation(frames):
    """What runs after the innermost frame's statement to the function's end: the rest of
    each list outwards, up to one ending in a jump."""
    out = []
    for items, i in reversed(frames):
        out += items[i + 1 :]
        if ends_in_jump(out):
            break
    return out


def _code(st):
    """The status ``return n;`` returns, or None for another statement."""
    if isinstance(st, c_ast.Return) and isinstance(st.expr, c_ast.Constant):
        return int(st.expr.value)
    return None


def _sole_site(pieces, x, callers):
    """Index and frames for the only status test of a piece returning 0 or 1."""
    if len(callers[x.name]) != 1:
        return None
    j = callers[x.name][0]
    frames = _frames(pieces[j].items, x.name)
    codes = {_code(n) for st in x.items for n in q.walk(st) if isinstance(n, c_ast.Return)}
    return (j, frames) if frames and not codes - {0, 1} else None


def joined(pieces, fn):
    """``pieces`` with each status piece returning only "go on" (0) or "return" (1), tested
    by one site its caller (returning nothing) reaches through ``if`` arms, calling the code
    at the join instead (:func:`_join`), until none is left so."""

    def once(pieces):
        status = [k for k, x in enumerate(pieces) if x.ret == STATUS]
        if not status:
            return None
        callers = call_sites(pieces, (pieces[k].name for k in status))
        return first_of(lambda k: _join(pieces, k, fn, callers), status)

    return settled(once, list(pieces)) if fn.void else list(pieces)


def _rejoined(items, join):
    """Status piece body ``items`` with ``join`` and a return for each ``return 0``, a return
    for each ``return 1``."""

    def rejoin(st):
        code = _code(st)
        if code is None:
            return [st]
        return [returning()] if code else [*copy.deepcopy(join), returning()]

    return _splice(items, rejoin)


def _moved(items, join, inner):
    """Whether status piece body ``items`` running ``join`` (its first ``inner`` statements
    the site's own list's, the rest kept by its caller for other paths) at each ``return 0``
    puts no statement of code (not :func:`~wayward_eagle.c.stmt.is_site`) in two places."""
    goes = sum(_code(n) == 0 for st in items for n in q.walk(st))
    return not goes or all(map(is_site, join if goes > 1 else join[inner:]))


def _join(pieces, k, fn, callers):
    """``pieces`` with status piece ``k`` calling the code at its join: what follows its site
    to its caller's end runs in place of each ``return 0``, it returns nothing and its site is
    the call and a return, the join's live variables its parameters; None where it cannot."""
    x, site = pieces[k], _sole_site(pieces, pieces[k], callers)
    if site is None or pieces[site[0]].ret is not None:
        return None
    j, frames = site
    caller, join = pieces[j], _continuation(frames)
    lst, i = frames[-1]
    if not _moved(x.items, join, len(lst) - i - 1):
        return None
    live = Graph(join, fn.noreturn).live_in() & (fn.local | set(fn.params) | set(caller.args))
    args = [*x.args, *sorted(live - set(x.args), key=order)]
    if volatiles.passes(args):
        return None

    out = list(pieces)
    out[k] = Piece(x.name, args, _rejoined(x.items, join), None)
    out[j] = caller._replace(
        items=unelsed(
            swap(caller.items, lst, [*lst[:i], call(x.name, args), returning(), *lst[i + 1 :]])
        )
    )
    return out


def pruned(pieces, top, local=frozenset()):
    """``pieces`` without each parameter a ``static`` piece (not ``top``) never mentions, nor
    its argument in each call of it (:func:`~.listflow.unpassed`, ``local`` the variables)."""
    pieces = list(pieces)
    callers = call_sites(pieces, (p.name for p in pieces))
    seen = [names_in(p.items) for p in pieces]
    while True:
        for k, p in enumerate(pieces):
            used = seen[k]
            gone = {i for i, a in enumerate(p.args) if a not in used}
            if gone and p.name != top:
                break
        else:
            return pieces
        pieces[k] = p._replace(args=[a for i, a in enumerate(p.args) if i not in gone])
        for i in sorted(set(callers[p.name])):
            body = unpassed(pieces[i].items, p.name, gone, local)
            pieces[i] = pieces[i]._replace(items=body)
            seen[i] = names_in(body)


def _void():
    return c_ast.Typename(None, [], None, _named_type(["void"]))


def prototypes(functions):
    """The declarations of the ``static`` functions of ``functions`` (``FuncDef``, as
    :func:`reduce_function` returns them) but the last, the function cut, and the helpers
    (:func:`~.shifts.is_helper`), each defined before its callers; and the function cut's,
    when a piece before it calls it."""
    out = [f.decl for f in functions[:-1] if "static" in f.decl.storage and not is_helper(f)]
    if functions and any(
        isinstance(n, c_ast.FuncCall) and q.callee(n) == functions[-1].decl.name
        for f in functions[:-1]
        for n in q.walk(f.body)
    ):
        out.append(functions[-1].decl)
    return out


def _prepare(analysis, carries):
    """Share flow queries on original nodes only, before declaration lowering."""
    unit, fd = analysis.unit, analysis.fd
    try:
        for decl in q.statements(fd.body):
            if isinstance(decl, c_ast.Decl):
                _movable(decl)
    except Unsupported:
        return fd
    prepared = without_dead_initializers(analysis)
    if carries:
        prepared = recovered(analysis, prepared)
    prepared = advanced(analysis, prepared)
    choices = {
        st: selected(unit, st) for st in q.statements(prepared.body) if isinstance(st, c_ast.If)
    }
    return q.replaced(prepared, choices.get) if any(choices.values()) else prepared


def _transform(unit, status, carries, recut):
    noreturn = {s.name for s in unit.symbols.values() if s.noreturn}
    noreturn -= {s.name for s in unit.symbols.values() if s.kind != "FunctionDecl"}
    return partial(
        reduce_function,
        noreturn=noreturn,
        status=status,
        outer=declarators(unit),
        carries=carries,
        recut=recut,
        loop_decls=unit.c99,
    )


def _guarded_unit(unit, functions):
    """Establish new reads before declaration liveness or source partitioning."""
    manager = passes.Manager(unit)
    rules = [local_edits.boolean_flags, local_edits.shared_exits]
    if b"goto" in unit.text:
        rules.append(local_edits.error_guards)
    groups = [
        edits
        for fd in unit.functions
        if functions is None or fd.decl.name in functions
        for rule in rules
        if (edits := manager.discover(rule.__name__, rule, manager.analysis(fd)))
    ]
    if groups:
        manager.refresh(groups)
    return manager


def _selected(manager, functions):
    unit = manager.unit
    ok = spliceable(unit)
    for f in unit.functions:
        if functions is None or f.decl.name in functions:
            yield manager.analysis(f), id(f) in ok


def _canonical(body):
    """Side-effect sequences and arithmetic updates exposed by split and undo."""
    return len(q.commas(body)), sum(undo.step(n) is not None for n in q.walk(body))


def _planned(transform, analysis, taken, carries):
    unit, f = analysis.unit, analysis.fd
    prepared, guards = driver.plan(unit, _prepare(analysis, carries), taken, _signature)
    got = transform(prepared, taken=taken - {f.decl.name}, volatile=volatiles.unit_names(unit, f))
    if got == [prepared] and not guards:
        return None
    result = guards + got
    before = Cost.of([analysis.complexity])
    after = Cost.of(q.cognitive(g.body) for g in result)
    if not before.permits(after) and not (
        len(result) == 1 and not after.excess and _canonical(result[0].body) < _canonical(f.body)
    ):
        passes.record("function", "cost_rejections")
        return None
    passes.record("function", "saved", before.total - after.total)
    return result


def reduce_unit(unit, status=None, functions=None, carries=True, recut=True):
    """The C text of :class:`~wayward_eagle.c.Unit` ``unit`` with each function definition
    (of the names ``functions``, all when None) reduced (:func:`reduce_function`) in place,
    each :data:`~.shifts.HELPERS` defined with the first that calls it, the rest of the file
    as written: its bytes that are not UTF-8 are held as :data:`BYTES` holds them."""
    if b"__LINE__" in unit.text or b"__COUNTER__" in unit.text:
        return unit.text.decode(errors=BYTES)
    manager = _guarded_unit(unit, functions)
    finalize = loop_tails.schedule(manager, functions)
    unit = manager.unit
    made, defined, groups = [], set(), []
    partition = Partition(manager)
    transform = _transform(unit, status, carries, recut)
    for analysis, eligible in _selected(manager, functions):
        got = (
            passes.run("function", _planned, transform, analysis, partition.taken.copy(), carries)
            if eligible
            else None
        )
        if not got:
            groups.append(partition.local(analysis))
            continue
        partition.taken.update(g.decl.name for g in got)
        got = [g for g in got if not (is_helper(g) and g.decl.name in defined)]
        defined.update(g.decl.name for g in got if is_helper(g))
        if len(got) > 1 or not q.equal(got[0].body, analysis.fd.body):
            made.append((analysis.fd, prototypes(got) + got))
    groups.extend(rendered(unit, made))
    return partition.finish(
        [g for g in groups if g],
        partial(reduce_unit, status=status, carries=carries, recut=recut),
        finalize,
    )
