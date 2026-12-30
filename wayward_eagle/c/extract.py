"""Blocks of a function extracted into functions of their own while it is too complex or
too long (:func:`extracted`), and the ends of functions and loop bodies left by one arm first
(:func:`ending`); docs/rewrites.md."""

from __future__ import annotations

import copy
from graphlib import TopologicalSorter
from heapq import heappop, heappush
from itertools import count
from typing import Callable, NamedTuple

from pycparser import c_ast

from . import query as q
from . import volatiles
from .listflow import Graph
from .stmt import (
    always,
    apart,
    block,
    call,
    children,
    cost,
    ends_in_jump,
    gotos,
    iff,
    is_fallthrough,
    is_jump,
    is_site,
    labels,
    mentions,
    names_in,
    negate,
    nested,
    order,
    positions,
    put,
    settled,
    returning,
    rebuild,
    size,
    swap,
    voided,
    targets,
    writes,
)

#: The cognitive complexity above which nested blocks are extracted (SonarQube's default).
THRESHOLD = 25
#: The statement budget of a printed page.
SIZE = 60
#: What a function returning an exit code returns (:class:`Piece`).
STATUS = "status"


class Piece(NamedTuple):
    """A function of the rewritten C: its name, parameters, statements and what it returns
    (None nothing, :data:`STATUS` an exit code, else the variable it names)."""

    name: str
    args: list
    items: list
    ret: str | None = None


def call_sites(pieces, names):
    """Indices of pieces containing each call, including repeated sites."""
    callers = {name: [] for name in names}
    for j, p in enumerate(pieces):
        for st in p.items:
            for callsite in q.calls(st):
                if (name := q.callee(callsite)) in callers:
                    callers[name].append(j)
    return callers


#: The jump each kind of exit from a block takes.
JUMPS = {"return": returning, "break": c_ast.Break, "continue": c_ast.Continue}


class At(NamedTuple):
    """Where a statement is in the block being judged: the loops and ``switch`` statements
    around it inside the block, which statements are calls that never return, and whether
    the block's function returns exit codes, each ``return`` of a constant an exit of its own."""

    noreturn: Callable
    loops: int = 0
    switches: int = 0
    codes: bool = False

    def into(self, st):
        """Where the statements nested in ``st`` are."""
        return At(
            self.noreturn,
            self.loops + isinstance(st, q.LOOPS),
            self.switches + isinstance(st, c_ast.Switch),
            self.codes,
        )


def _kind(st, k, items, at):
    """The kind of exit jump ``st`` (statement ``k`` of ``items``) takes out of the block,
    ``"stay"`` for none, None for a fall into the next case, which no extraction carries."""
    if is_fallthrough(st):
        return None
    if isinstance(st, c_ast.Return):
        if k and at.noreturn(items[k - 1]):
            return "stay"
        if at.codes and isinstance(st.expr, c_ast.Constant):
            return ("return", st.expr.value)
        return "return"
    if isinstance(st, c_ast.Break) and not at.loops + at.switches:
        return "break"
    return "continue" if isinstance(st, c_ast.Continue) and not at.loops else "stay"


def _kinds(items, at):
    """The kinds of exit control leaves ``items`` by other than their end (``return``,
    ``break``, ``continue``), or None when it may fall into the next case."""
    out = set()
    for k, st in enumerate(items):
        if is_jump(st):
            got = {_kind(st, k, items, at)}
        else:
            got = set()
            for sub in children(st):
                inner = _kinds(sub, at.into(st))
                if inner is None:
                    return None
                got |= inner
        if None in got:
            return None
        out |= got
    return out - {"stay"}


def _recode(items, codes, end, at):
    """``items`` with each exit of a kind in ``codes`` returning its code (``end()`` for
    None), and each other return (one after a call that never returns) ``end()``."""
    out = []
    for k, st in enumerate(items):
        if is_jump(st):
            kind = _kind(st, k, items, at)
            if kind in codes:
                st = end() if codes[kind] is None else returning(codes[kind])
            elif isinstance(st, c_ast.Return):
                st = end()
        else:
            st = nested(st, lambda sub, inner=at.into(st): _recode(sub, codes, end, inner))
        out.append(st)
    return out


def _blocks(items, depth=0, same=frozenset()):
    """``(block, depth, same)`` of each statement list nested in ``items`` at the nesting of
    its statements, ``same`` the kinds of exit that go where falling off its end does
    (``continue`` from a loop body, ``break`` from a case body, an arm ending ``items``)."""
    for k, st in enumerate(items):
        if isinstance(st, q.LOOPS):
            inner = frozenset({"continue"})
        elif isinstance(st, c_ast.Switch):
            inner = frozenset({"break"})
        else:
            inner = same if k == len(items) - 1 else frozenset()
        for sub in children(st):
            yield sub, depth + 1, inner
            yield from _blocks(sub, depth + 1, inner)


def _end(ret):
    """A fresh jump ending a function that returns ``ret`` (:class:`Piece`)."""
    if ret is None:
        return returning()
    return returning(0 if ret == STATUS else ret)


def _jump(kind):
    """The jump taking exit ``kind``: a ``("return", code)`` of a function returning exit
    codes returns that code."""
    return returning(kind[1]) if isinstance(kind, tuple) else JUMPS[kind]()


def _site(xname, site, codes):
    """``(call site, status variable)`` of extracted function ``xname`` (its call ``site``)
    returning exit ``codes`` (``{kind: code}``): one test of the call for one exit, else the
    status in ``NAME_k`` and a test per exit."""
    if len(codes) == 1:
        (kind,) = codes
        return [iff(site, [_jump(kind)])], None
    tmp = f"{xname}_k"
    tests = [
        iff(c_ast.BinaryOp("==", c_ast.ID(tmp), c_ast.Constant("int", str(c))), [_jump(kind)])
        for kind, c in codes.items()
    ]
    return [c_ast.Assignment("=", c_ast.ID(tmp), site), *tests], tmp


class Rest(NamedTuple):
    """What an extraction asks of the statements around its block: the variables they
    mention, the labels their gotos jump to, and the control flow graph of the whole."""

    names: set
    outside: set
    graph: Graph | None = None

    @classmethod
    def of(cls, items):
        """The :class:`Rest` that statements ``items`` are."""
        return cls(names_in(items), targets(items))


def _extraction(xname, chunk, rest, fn, same=frozenset()):  # pylint: disable=too-many-locals
    """``(call site, piece, status variable)`` of extracting ``chunk`` to ``xname`` from a
    function whose other statements are ``rest`` (:class:`Rest`, or the statements), or None:
    a goto crosses its edge, it falls into the next case, returns a value, or sets two
    variables live on leaving it, or one and leaves early to elsewhere than its end."""
    rest = rest if isinstance(rest, Rest) else Rest.of(rest)
    at = At(fn.noreturn, codes=fn.status)
    inside = labels(chunk)
    kinds = _kinds(chunk, at)
    if kinds is None or inside & rest.outside or targets(chunk) - inside:
        return None
    stores = writes(chunk) & fn.local
    used = rest.names if rest.graph is None else rest.graph.leaving(chunk, stores)
    outs = sorted(stores & used)
    if fn.status and not outs and _returns(kinds) and ends_in_jump(chunk, fn.noreturn):
        return _passed(xname, chunk, rest.names, fn)
    kinds -= same
    if "return" in kinds and not fn.void:
        return None
    if (kinds and outs) or len(outs) > 1:
        return None
    ret = outs[0] if outs else STATUS
    codes = {kind: c for c, kind in enumerate(sorted(kinds, key=str), 1)}
    if not kinds and not outs:
        body, ret = _recode(chunk, dict.fromkeys(same), returning, at), None
    else:
        body = _recode(chunk, {**dict.fromkeys(same), **codes}, _ender(ret), at)
        body = body if ends_in_jump(body) else [*body, _end(ret)]
    taken = always(body, codes, fn.noreturn) if not outs else None
    if taken is not None:
        body, ret = voided(body), None
    inputs = _inputs(body, rest.names, fn)
    if volatiles.passes([*inputs, *outs]):
        return None
    site, piece = call(xname, inputs), Piece(xname, inputs, body, ret)
    if outs:
        got, tmp = [c_ast.Assignment("=", c_ast.ID(ret), site)], None
    elif taken is not None:
        got, tmp = [site, _jump(taken)], None
    elif not kinds:
        got, tmp = [site], None
    else:
        got, tmp = _site(xname, site, codes)
    return got, piece, tmp


def _returns(kinds):
    """Whether exit ``kinds`` are all returns."""
    return all(isinstance(k, tuple) or k == "return" for k in kinds)


def _inputs(body, rest, fn):
    """The parameters of a piece of statements ``body``: the variables live into it that
    the rest of its function (the variables ``rest``) or the function's parameters mention."""
    shared = names_in(body) & (rest | set(fn.params)) & fn.local
    return sorted(shared & Graph(body, fn.noreturn).live_in(), key=order)


def _passed(xname, chunk, rest, fn):
    """The extraction of ``chunk`` of a function returning exit codes (the rest of it
    mentioning the variables ``rest``), every path of which returns one: ``return xname(..);``,
    the piece returning the same codes."""
    inputs = _inputs(chunk, rest, fn)
    if volatiles.passes(inputs):
        return None
    piece = Piece(xname, inputs, copy.deepcopy(chunk), STATUS)
    return [c_ast.Return(call(xname, inputs))], piece, None


class _Cuts(Graph):
    """Liveness through successive replacements of single-entry nested lists.

    Each call site is straight-line code with optional outward jumps. Contract
    it into the old entry vertex. The original spans then still identify the
    vertices of every enclosing or disjoint list.
    """

    def __init__(self, items, stops):
        self.context = {}
        super().__init__(items, stops)

    def _list(self, items, nxt, brk, cont, fall):
        self.context[id(items)] = nxt, brk, cont, fall
        return super()._list(items, nxt, brk, cont, fall)

    def _exits(self, key, site):
        """Successors of the call, including jumps for returned status codes."""
        nxt, brk, cont, _ = self.context[key]
        destinations = {c_ast.Return: 0, c_ast.Break: brk, c_ast.Continue: cont}
        exits = set()
        for st in site:
            if isinstance(st, c_ast.If):
                exits.add(destinations[type(block(st.iftrue)[0])])
            elif type(st) in destinations:
                exits.add(destinations[type(st)])
                break
            elif self.stops(st):
                break
        else:
            exits.add(nxt)
        return exits

    def contract(self, chunk, site):
        """Replace a chunk with its generated call and jumps."""
        live, back = self.live(), self.predecessors()
        key = id(chunk)
        lo, hi = self.span[key]
        entry = self.at[key, 0]
        exits = self._exits(key, site)
        # Only the first statement reads inputs. Subsequent tests read the
        # status variable assigned by it.
        gen = self.mask(q.reads(site[0]))
        kill = self.mask(writes(site))
        lost = kill
        for n in range(lo, hi):
            lost |= self.gen[n]
            for s in self.succ[n]:
                if not lo <= s < hi and s not in exits:
                    lost |= live[s]
                back[s].remove(n)
            self.succ[n] = []
            self.gen[n] = self.kill[n] = 0
        for s in exits:
            back[s].append(entry)
        self.succ[entry] = list(exits)
        self.gen[entry], self.kill[entry] = gen, kill
        self._repair(entry, lost & ~gen)

    def rekey(self, old, new):
        """Retain the graph positions of a list rebuilt around a call."""
        self.span[id(new)] = self.span.pop(id(old))
        self.at[id(new), 0] = self.at.pop((id(old), 0))
        self.context[id(new)] = self.context.pop(id(old))

    def _repair(self, entry, lost):
        """Clear possibly unsupported bits back to their definitions before
        propagating liveness. A cycle cannot keep a deleted use alive."""
        live, back = self.live(), self.predecessors()
        todo, dirty = [(entry, lost)], {entry}
        while todo:
            n, bits = todo.pop()
            bits &= live[n] & ~self.gen[n]
            if bits:
                dirty.add(n)
                live[n] &= ~bits
                todo.extend((p, bits) for p in back[n])
        pending = list(dirty)
        while pending:
            n = pending.pop()
            out = 0
            for s in self.succ[n]:
                out |= live[s]
            got = self.gen[n] | (out & ~self.kill[n])
            if live[n] != got:
                live[n] = got
                pending.extend(back[n])


class _Search:  # pylint: disable=too-many-instance-attributes
    """Nested lists in preorder. A cut changes only its path to the root."""

    def __init__(self, items, fn):
        self.fn = fn
        same = frozenset({"return"} if fn.void else ())
        self.blocks = [(items, 0, same), *_blocks(items, 0, same)]
        self.ids = {id(b): i for i, (b, _, _) in enumerate(self.blocks)}
        self.shared = len(self.ids) != len(self.blocks)
        self.parents = {}
        self.end = {}
        path = []
        for k, (chunk, depth, _) in enumerate(self.blocks):
            while len(path) > depth:
                self.end[path.pop()] = k
            path.append(k)
            for i, st in enumerate(chunk):
                for j, b in enumerate(children(st)):
                    if b:
                        self.parents[self.ids[id(b)]] = k, i, j
        for k in path:
            self.end[k] = len(self.blocks)
        self.graph = None
        self.uses, self.jumps = mentions(items), gotos(items)
        self.scores = {}
        self.queue = []
        for k in range(1, len(self.blocks)):
            self._offer(k)

    def _offer(self, k):
        chunk, depth, _ = self.blocks[k]
        self.scores.pop(k, None)
        bound = cost(chunk, depth) - cost(chunk)
        if not bound:
            return
        jumps = gotos(chunk)
        inside = labels(chunk)
        if not self.shared and (
            jumps.keys() - inside or any(self.jumps[v] > jumps[v] for v in inside)
        ):
            return
        self.scores[k] = (-bound, k)
        heappush(self.queue, self.scores[k])

    def _rest(self, chunk):
        if self.graph is None:
            self.graph = _Cuts(self.blocks[0][0], self.fn.noreturn)
        if self.shared:
            return Rest.of(apart(self.blocks[0][0], chunk, []))._replace(graph=self.graph)
        shared = {v for v, n in mentions(chunk).items() if self.uses[v] > n}
        return Rest(shared, set(), self.graph)

    def planned(self, name):
        """First cut of a maximum-saving set of disjoint subtrees.

        In preorder taking k forbids exactly [k+1, end[k]). Charge exit tests at
        their actual nesting, then minimize helpers and parameters on equal gains.
        Recompute after contracting a cut since live inputs and outputs may change.
        """
        n = len(self.blocks)
        scores = [(0, 0, 0)] * (n + 1)
        first = None
        for k in range(n - 1, 0, -1):
            scores[k] = scores[k + 1]
            if k not in self.scores:
                continue
            chunk, depth, same = self.blocks[k]
            take = _extraction(name, chunk, self._rest(chunk), self.fn, same)
            if take is None:
                continue
            gain = cost(chunk, depth) - cost(take[1].items) - cost(take[0], depth)
            saving, helpers, params = scores[self.end[k]]
            score = (saving + gain, helpers - 1, params - len(take[1].args))
            if score >= scores[k]:
                scores[k], first = score, (chunk, take)
        return first

    def best(self, name):
        """First maximum saving, testing blocks by decreasing depth contribution."""
        best, got, checked = (0, 0), None, []
        while self.queue:
            score, k = self.queue[0]
            if (-score, -k) <= best:
                break
            candidate = heappop(self.queue)
            if self.scores.get(k) is not candidate:
                continue
            checked.append(candidate)
            chunk, depth, same = self.blocks[k]
            take = _extraction(name, chunk, self._rest(chunk), self.fn, same)
            if take is not None:
                saved = cost(chunk, depth) - cost(take[1].items) - cost(take[0], depth), -k
                if saved > best:
                    best, got = saved, (chunk, take)
        for entry in checked:
            heappush(self.queue, entry)
        return got

    def cut(self, chunk, site):
        """Return a new root after replacing a subtree by its call site."""
        k = self.ids[id(chunk)]
        self.graph.contract(chunk, site)
        self.uses.subtract(mentions(chunk))
        self.uses.update(mentions(site))
        self.jumps.subtract(gotos(chunk))
        for i in range(k, self.end[k]):
            self.scores.pop(i, None)
        while True:
            old, depth, same = self.blocks[k]
            self.blocks[k] = site, depth, same
            del self.ids[id(old)]
            self.ids[id(site)] = k
            if k:
                self.graph.rekey(old, site)
                self._offer(k)
            else:
                return site
            k, i, j = self.parents[k]
            parent = self.blocks[k][0]
            subs = children(parent[i])
            subs[j] = site
            site = parent.copy()
            site[i] = rebuild(parent[i], subs)


def _tail(piece, local):
    """A final conditional shared by void helpers with movable straight-line prefixes."""
    if len(piece.items) < 2:
        return None
    *prefix, last = piece.items
    if not isinstance(last, c_ast.If) or not isinstance(last.cond, c_ast.ID):
        return None
    if not all(isinstance(st, c_ast.FuncCall) for st in prefix):
        return None
    if not all(
        isinstance(st, c_ast.FuncCall) and is_site(st) for arm in children(last) for st in arm
    ):
        return None
    if writes(prefix) & local or (names_in(prefix) & local) - set(piece.args):
        return None
    return tuple(piece.args), q.key(last)


def _shared_tails(pieces, local):
    """Share repeated conditional tails while keeping each prefix at its own call site.

    Each freshly extracted helper has one direct call with its own argument names.
    Only move prefixes back to the original root, where all names still resolve.
    """
    root = pieces[0]
    candidates = {p.name: p for p in pieces[1:] if p.ret is None}
    if len(candidates) < 2:
        return pieces
    groups = _groups(pieces, candidates, local)
    edits, shared = {}, {}
    for sites in groups.values():
        if len(sites) < 2:
            continue
        first = sites[0][1]
        for pos, piece in sites:
            edits[pos] = [*piece.items[:-1], call(first.name, first.args)]
            shared[piece.name] = None
        shared[first.name] = first._replace(items=first.items[-1:])
    if not edits:
        return pieces
    shared[root.name] = root._replace(items=put(root.items, edits))
    return [new for p in pieces if (new := shared.get(p.name, p)) is not None]


def _groups(pieces, candidates, local):
    groups = {}
    sites = call_sites(pieces, candidates)
    for lst, i, st in positions(pieces[0].items):
        if not isinstance(st, c_ast.FuncCall) or sites.get(q.callee(st)) != [0]:
            continue
        piece = candidates[q.callee(st)]
        key = _tail(piece, local)
        if key is not None:
            groups.setdefault(key, []).append(((id(lst), i), piece))
    return groups


def _depth(pieces):
    """Height of the acyclic generated call graph, excluding recursion to the original."""
    helpers = {p.name for p in pieces[1:]}
    edges = {
        p.name: {q.callee(site) for st in p.items for site in q.calls(st)} & helpers for p in pieces
    }
    depth = {}
    for name in TopologicalSorter(edges).static_order():
        depth[name] = max((depth[x] + 1 for x in edges[name]), default=0)
    return max(depth.values())


class _Price(NamedTuple):
    """Objectives minimized together, using statement count for source growth."""

    total: int
    peak: int
    over: int
    functions: int
    parameters: int
    depth: int
    statements: int

    def improves(self, other):
        """Break Pareto ties only for strictly lower total and peak complexity."""
        dominates = self != other and all(a <= b for a, b in zip(self, other))
        return dominates or (
            self.total < other.total and self.peak < other.peak and self.over <= other.over
        )


def _price(result):
    """Plan objectives including nested exit tests and generated call overhead."""
    pieces, _ = result
    scores = [cost(p.items) for p in pieces]
    return _Price(
        sum(scores),
        max(scores),
        sum(v > THRESHOLD for v in scores),
        len(pieces),
        sum(len(p.args) for p in pieces),
        _depth(pieces),
        sum(size(p.items) for p in pieces),
    )


def extracted(name, args, items, fn, ret=None):
    """Prefer a dominant plan. Trade overhead for lower total and peak complexity together."""

    def plan(disjoint):
        pieces, temps = _extract(name, args, items, fn, ret, disjoint)
        return _shared_tails(pieces, fn.local | set(args)), temps

    greedy = plan(False)
    if len(greedy[0]) == 1 or size(items) > SIZE:
        return greedy
    planned = plan(True)
    return planned if _price(planned).improves(_price(greedy)) else greedy


def _guarded_calls(st):
    """A flat statement or a loop whose only nested decision guards one call."""
    if cost([st]) <= 1:
        return True
    if not isinstance(st, c_ast.For) or not block(st.stmt):
        return False
    *prefix, guard = block(st.stmt)
    if not isinstance(guard, c_ast.If) or block(guard.iffalse):
        return False
    arm = block(guard.iftrue)
    return (
        len(arm) == 1
        and isinstance(arm[0], c_ast.FuncCall)
        and all(isinstance(n, c_ast.FuncCall) for n in prefix)
    )


# pylint: disable-next=too-many-locals,too-many-arguments,too-many-positional-arguments
def _extract(name, args, items, fn, ret, plan):
    out, temps, k = [], set(), 0
    fn = fn._replace(void=ret is None, params=args, status=ret == STATUS)
    long = size(items) > SIZE and (cost(items) > THRESHOLD or not all(map(_guarded_calls, items)))
    search = None
    while long or cost(items) > THRESHOLD:
        if search is None:
            search = _Search(items, fn)
        k = next(j for j in count(k + 1) if f"{name}_x{j}" not in fn.taken)
        choose = search.planned if plan and not search.shared else search.best
        best = choose(f"{name}_x{k}")
        if best is None:
            break
        chunk, (site, piece, tmp) = best
        items = swap(items, chunk, site) if search.shared else search.cut(chunk, site)
        if search.shared:
            search = None
        inner, more = _extract(
            piece.name, piece.args, ending(piece.items, _ender(piece.ret)), fn, piece.ret, plan
        )
        out += inner
        temps |= more | ({tmp} - {None})
    return [Piece(name, args, items, ret), *out], temps


def _ender(ret):
    """A maker of the jump ending a function returning ``ret``."""
    return lambda: _end(ret)


def _exits(items, i, jump):
    """The rewrites of ``if`` statement ``i`` of ``items`` that leave by ``jump()`` first."""
    st, last = items[i], i == len(items) - 1
    then, els = block(st.iftrue), block(st.iffalse)
    if last:
        pairs = [(els, then, True), (then, els, False)]
    elif not els and ends_in_jump(then):
        pairs = [(items[i + 1 :], then, True)]
    else:
        return []
    out = []
    for first, rest, flip in pairs:
        first = first if ends_in_jump(first) else [*first, jump()]
        out.append(([*items[:i], iff(negate(st.cond) if flip else st.cond, first)], rest))
    return out


def ending(items, jump, depth=0):
    """``items`` ending a function or loop body at nesting ``depth`` (``jump()`` its
    ``return`` or ``continue``), each ``if`` ending this level either way leaving first by
    one arm and the other after it, wherever that lowers the cost (:func:`cost`) once the
    statements moved up end the level in turn; each rewrite lowers it, so they end."""

    def once(items):
        low, best = cost(items, depth), None
        for i in range(len(items) - 1, -1, -1):
            for head, rest in _exits(items, i, jump) if isinstance(items[i], c_ast.If) else ():
                got = [*head, *ending(rest, jump, depth)]
                c = cost(got, depth)
                if c < low:
                    low, best = c, got
        return best

    return settled(once, items)
