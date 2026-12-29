"""The control flow graph of a C function body in the statement-list form of
:mod:`wayward_eagle.c.stmt`, and dataflow over it: reachability, liveness and available
copies. Sets of variables are bit masks over :attr:`Graph.bits`."""

from __future__ import annotations

import weakref

from pycparser import c_ast

from . import query as q
from . import volatiles
from .ints import MODELS, Int, constant, promoted, type_of, value
from .stmt import (
    args_dropped,
    arms,
    assigned,
    block,
    braced,
    children,
    heads,
    is_fallthrough,
    never,
    PURE,
    positions,
    put,
    rehead,
    remap,
    settled,
    spliced,
)


def killed(e):
    """The variables expression ``e`` stores to on every evaluation: the targets of ``=`` at
    its top level, through comma expressions and the left operand of ``&&`` and ``||``."""
    if isinstance(e, c_ast.Assignment) and e.op == "=" and isinstance(e.lvalue, c_ast.ID):
        return {e.lvalue.name} | killed(e.rvalue)
    if isinstance(e, c_ast.ExprList):
        return set().union(*map(killed, e.exprs))
    if isinstance(e, c_ast.BinaryOp) and e.op in ("&&", "||"):
        return killed(e.left)
    return set()


def exposed(e):
    """The variables expression ``e`` may read before storing to them in the same
    evaluation: its reads but those after a store :func:`killed` sequences before them, in
    comma expressions, ``&&``, ``||`` and ``?:``."""
    if isinstance(e, c_ast.ExprList):
        out, gone = set(), set()
        for x in e.exprs:
            out |= exposed(x) - gone
            gone |= killed(x)
        return out
    if isinstance(e, c_ast.BinaryOp) and e.op in ("&&", "||"):
        return exposed(e.left) | (exposed(e.right) - killed(e.left))
    if isinstance(e, c_ast.TernaryOp):
        return exposed(e.cond) | ((exposed(e.iftrue) | exposed(e.iffalse)) - killed(e.cond))
    if isinstance(e, c_ast.Assignment) and e.op == "=" and isinstance(e.lvalue, c_ast.ID):
        return exposed(e.rvalue)
    return set(q.reads(e))


def copy_of(e):
    """``(v, u)`` when expression ``e`` is the copy ``v = u`` of a variable ``u`` (a name)
    or of an integer constant ``u`` (its value, the same with either ``int``) to ``v``,
    neither volatile."""
    if not (isinstance(e, c_ast.Assignment) and e.op == "=" and isinstance(e.lvalue, c_ast.ID)):
        return None
    v, rhs = e.lvalue.name, e.rvalue
    if volatiles.touches(e):
        return None
    if isinstance(rhs, c_ast.ID):
        return (v, rhs.name) if rhs.name != v else None
    if q.reads(rhs):
        return None
    got = {x and x[0] for x in (value(rhs, {}, b) for b in MODELS)}
    return (v, got.pop()) if len(got) == 1 and None not in got else None


def fits(tree, k):
    """Whether reading a variable of type ``tree`` holding ``k`` gives what the literal
    ``k`` does: its type holds ``k`` and promotes to ``int`` with either ``int``."""
    for bits in MODELS:
        t = type_of(tree, bits)
        if t is None or not t.holds(k) or promoted(t, bits) != Int(bits, True):
            return False
    return True


def true(e):
    """Whether condition ``e`` is a nonzero integer literal."""
    if not isinstance(e, c_ast.Constant) or "int" not in e.type:
        return False
    try:
        return int(e.value.rstrip("uUlL"), 0) != 0
    except ValueError:
        return False


def reached(edges, starts, avoid=()):
    """The nodes reached from ``starts`` along ``edges`` (``[[node]]`` of each node's
    successors, or predecessors), not passing through ``avoid``: its nodes are reached but
    not left."""
    seen, todo = set(), list(starts)
    while todo:
        n = todo.pop()
        if n in seen:
            continue
        seen.add(n)
        if n not in avoid:
            todo += edges[n]
    return seen


_FACTS = weakref.WeakKeyDictionary()


def _facts(e):
    """``(reads, exposed, killed, writes)`` of expression ``e`` (:func:`exposed`,
    :func:`killed`), memoized: nodes are never changed once built."""
    got = _FACTS.get(e)
    if got is None:
        got = _FACTS[e] = (
            frozenset(q.reads(e)),
            frozenset(exposed(e)),
            frozenset(killed(e)),
            frozenset(q.writes(e)),
        )
    return got


def _bits(mask):
    """Indices of the set bits of a nonnegative mask."""
    while mask:
        yield (mask & -mask).bit_length() - 1
        mask &= mask - 1


class Graph:  # pylint: disable=too-many-instance-attributes
    """The control flow graph of statement list ``items``: a node per expression evaluated
    (``expr``), ``succ`` its successors (none after a call ``stops`` holds), node 0 the exit.
    ``at``, ``heads`` and ``after`` give each statement's entry, head and next nodes by
    ``(id(list), index)``; ``span`` the range of each list's nodes by ``id(list)``."""

    def __init__(self, items, stops=None):
        self.stops = stops or never
        self.bits, self.succ, self.expr = {}, [], []
        self.use, self.kill, self.store, self.gen = [], [], [], []
        self.heads, self.span, self.after, self.at, self.labels = {}, {}, {}, {}, {}
        gotos = []
        self._gotos = gotos
        self._node(None)
        self.entry = self._list(items, 0, None, None, None)
        for n, name in gotos:
            self.succ[n] = [self.labels.get(name, 0)]
        self._live = self._wanted = self._copies = self._back = self._reachable = None

    def references(self):
        """Yield each expression node with the names it reads and stores."""
        for n, expr in enumerate(self.expr):
            if expr is not None:
                reads, _, _, stores = _facts(expr)
                yield n, reads, stores

    def mask(self, names):
        """The mask of variable ``names``."""
        out = 0
        for v in names:
            out |= 1 << self.bits.setdefault(v, len(self.bits))
        return out

    def names(self, mask, restrict=None):
        """The variables of ``mask``, restricted to the given names if any."""
        if restrict is not None:
            return {v for v in restrict if v in self.bits and mask >> self.bits[v] & 1}
        return {v for v, b in self.bits.items() if mask >> b & 1}

    def _node(self, e, succ=()):
        self.succ.append(list(succ))
        self.expr.append(e)
        use, gen, kill, store = ((),) * 4 if e is None else _facts(e)
        self.use.append(self.mask(use))
        self.gen.append(self.use[-1] if use == gen else self.mask(gen))
        self.kill.append(self.mask(kill))
        self.store.append(self.kill[-1] if store == kill else self.mask(store))
        return len(self.succ) - 1

    def _list(self, items, nxt, brk, cont, fall):  # pylint: disable=too-many-arguments
        """The entry of ``items`` falling into ``nxt``; ``break``, ``continue`` and a fall
        into the next case going to ``brk``, ``cont`` and ``fall``."""
        lo = len(self.succ)
        for i in range(len(items) - 1, -1, -1):
            self.after[(id(items), i)] = nxt
            nxt = self.at[(id(items), i)] = self._stmt(
                items[i], (id(items), i), nxt, (brk, cont, fall)
            )
        self.span[id(items)] = (lo, len(self.succ))
        return nxt

    def _stmt(self, st, at, nxt, ctx):
        brk, cont, fall = ctx
        if isinstance(st, q.LOOPS):
            return self._loop(st, at, nxt, fall)
        if isinstance(st, c_ast.Label):
            self.labels[st.name] = self._node(None, [nxt])
            return self.labels[st.name]
        parts = heads(st)
        n = self._node(parts[0] if parts else None)
        self.heads[at] = [n] if parts else []
        if isinstance(st, c_ast.If):
            self.succ[n] = [self._list(sub, nxt, brk, cont, fall) for sub in children(st)]
        elif isinstance(st, c_ast.Switch):
            after = nxt
            for _, sub in reversed(arms(st)):
                after = self._list(sub, nxt, nxt, cont, after)
                self.succ[n].insert(0, after)
            if not any(isinstance(x, c_ast.Default) for x in block(st.stmt)):
                self.succ[n].append(nxt)
        elif isinstance(st, c_ast.Goto):
            self._gotos.append((n, st.name))
        elif not self.stops(st):
            to = {c_ast.Return: 0, c_ast.Break: brk, c_ast.Continue: cont}.get(type(st), nxt)
            self.succ[n] = [fall if is_fallthrough(st) else to]
        return n

    def _loop(self, st, at, nxt, fall):
        """The entry of loop ``st``: its init, condition (a node of none when it has none),
        body and step."""
        step_e = st.next if isinstance(st, c_ast.For) else None
        init_e = st.init if isinstance(st, c_ast.For) else None
        cond = self._node(st.cond)
        step = self._node(step_e, [cond]) if step_e is not None else cond
        body = self._list(block(st.stmt), step, nxt, step, fall)
        self.succ[cond] = [body] if st.cond is None or true(st.cond) else [body, nxt]
        init = self._node(init_e, [cond]) if init_e is not None else None
        parts = ((init_e, init), (st.cond, cond), (step_e, step))
        self.heads[at] = [n for e, n in parts if e is not None]
        if init is not None:
            return init
        return body if isinstance(st, c_ast.DoWhile) else cond

    def reachable(self):
        """The nodes control reaches from the entry."""
        if self._reachable is None:
            self._reachable = reached(self.succ, [self.entry])
        return self._reachable

    def predecessors(self):
        """``[[node]]`` of each node's predecessors."""
        if self._back is None:
            self._back = [[] for _ in self.succ]
            for n, ss in enumerate(self.succ):
                for s in ss:
                    self._back[s].append(n)
        return self._back

    def wanted(self):
        """Bits read along some path before an intervening store."""
        if self._wanted is None:
            self._wanted = self._ahead(self.use)
        return self._wanted

    def only_reader(self, d, v):
        """The one node that may read the value node ``d`` stores in variable ``v``, None where
        several do or none does."""
        wanted = self.wanted()
        bit, found = self.mask((v,)), None
        seen, todo = set(), [n for n in self.succ[d] if wanted[n] & bit]
        while todo:
            n = todo.pop()
            if n in seen:
                continue
            seen.add(n)
            if self.use[n] & bit:
                if found is not None:
                    return None
                found = n
            if n != d and not self.kill[n] & bit:
                todo += [s for s in self.succ[n] if wanted[s] & bit]
        return found

    def between(self, d, u, v):
        """The nodes that may run after node ``d`` stores variable ``v`` and before node ``u``
        reads it; None where another store of ``v``, or none, may give what ``u`` reads, or
        ``u`` may read what ``d`` stored once more."""
        bit, preds = self.mask((v,)), self.predecessors()
        seen, todo = {u}, [u]
        while todo:
            n = todo.pop()
            if n == self.entry:
                return None
            for p in preds[n]:
                if p == d:
                    continue
                if p == u or self.store[p] & bit:
                    return None
                if p not in seen:
                    seen.add(p)
                    todo.append(p)
        run = self.reachable()
        if d not in run:
            run = reached(self.succ, self.succ[d], {d, u})
        return (seen & run) - {u}

    def live(self):
        """``[mask]`` of the variables live into each node: read before stored on some path
        from it."""
        if self._live is None:
            self._live = self._ahead(self.gen)
        return self._live

    def _ahead(self, reads):
        """``[mask]`` of the variables ``reads`` gives of some node on a path from each, itself
        first, that stores them at no node before."""
        out, preds = [0] * len(self.succ), self.predecessors()
        todo = list(range(len(self.succ)))[::-1]
        while todo:
            n = todo.pop()
            got = 0
            for s in self.succ[n]:
                got |= out[s]
            got = reads[n] | (got & ~self.kill[n])
            if got != out[n]:
                out[n] = got
                todo += preds[n]
        return out

    def live_out(self, n, restrict=None):
        """The variables live out of node ``n``, restricted to the given names if any."""
        out, live = 0, self.live()
        for s in self.succ[n]:
            out |= live[s]
        return self.names(out, restrict)

    def live_in(self, n=None):
        """The variables live into node ``n`` (the entry by default)."""
        return self.names(self.live()[self.entry if n is None else n])

    def leaving(self, items, restrict=None):
        """The variables live wherever control goes on leaving nested statement list
        ``items``: past its end, or by a jump out of it. With ``restrict``, only those names."""
        lo, hi = self.span[id(items)]
        live, out = self.live(), 0
        for n in range(lo, hi):
            for s in self.succ[n]:
                if not lo <= s < hi:
                    out |= live[s]
        return self.names(out, restrict)

    def copies(self):
        """``[{(v, u)}]`` of the copies ``v = u`` available into each node: on every path to
        it the last store to ``v`` is that copy, and ``u`` is not stored since."""
        if self._copies is None:
            made = [copy_of(e) if e is not None else None for e in self.expr]
            pairs = sorted({c for c in made if c is not None}, key=repr)
            ins = self.holding(made, pairs)
            self._copies = [{pairs[k] for k in _bits(m)} for m in ins]
        return self._copies

    def holding(self, made, pairs, hidden=0, opaque=None):
        """Masks over copy pairs guaranteed at each entry. A write kills
        pairs mentioning its target; an opaque node also kills hidden pairs."""
        at = {c: k for k, c in enumerate(pairs)}
        gen = [1 << at[c] if c else 0 for c in made]
        of = [0] * len(self.bits)
        for k, pair in enumerate(pairs):
            for v in filter(self.bits.__contains__, pair):
                of[self.bits[v]] |= 1 << k
        kill = []
        for k, (s, expr) in enumerate(zip(self.store, self.expr)):
            gone = hidden if hidden and expr is not None and opaque(expr) else 0
            for v in _bits(s):
                gone |= of[v]
            kill.append(gone & ~gen[k])
        return self._must(gen, kill, (1 << len(pairs)) - 1)

    def _must(self, gen, kill, full):
        """``[mask]`` into each node of a forward problem holding on every path from the
        entry: ``gen`` and ``kill`` the masks each node adds and removes."""
        preds = self.predecessors()
        ins, outs = [full] * len(self.succ), [full] * len(self.succ)
        todo = list(range(len(self.succ)))
        while todo:
            n = todo.pop()
            got = 0 if n == self.entry else full
            for p in preds[n]:
                got &= outs[p]
            ins[n], out = got, gen[n] | (got & ~kill[n])
            if out != outs[n]:
                outs[n] = out
                todo += self.succ[n]
        return ins


def reachable(items, stops=None):
    """``items`` without the statements control never reaches."""
    graph = Graph(items, stops)
    seen = graph.reachable()

    def keep(lst, i, st):
        """A goto can enter a nested body without reaching its enclosing statement's head."""
        return [st] if graph.at[id(lst), i] in seen or any(children(st)) else []

    return spliced(items, keep)


def unstored(items, local, stops=None, outer=None):
    """``items`` without each store ``v = e;`` to a variable of ``local``, not volatile, dead
    after it: gone when ``e`` is computed from variables, constants and elements of arrays
    ``outer`` (the file-scope declarators) declares, none volatile; ``e;`` when it calls or
    stores."""

    def once(items):
        graph, new = Graph(items, stops), {}
        for lst, i, st in positions(items):
            if (
                assigned(st) in local
                and not volatiles.named(st.lvalue.name)
                and not graph.live_out(graph.at[(id(lst), i)], (st.lvalue.name,))
            ):
                if _reads_only(st.rvalue, outer or {}):
                    new[(id(lst), i)] = []
                elif q.calls(st.rvalue) or q.writes(st.rvalue):
                    new[(id(lst), i)] = [st.rvalue]
        return put(items, new) if new else None

    return settled(once, items)


def _reads_only(e, outer):
    """Whether ``e`` is computed from variables, constants and elements of the arrays
    ``outer`` declares, none volatile."""
    if volatiles.touches(e, outer):
        return False
    for n in q.walk(e):
        if isinstance(n, c_ast.ArrayRef):
            t = outer.get(n.name.name) if isinstance(n.name, c_ast.ID) else None
            if not isinstance(t, c_ast.ArrayDecl):
                return False
        elif not (isinstance(n, PURE) or (isinstance(n, c_ast.UnaryOp) and n.op in "-+~!")):
            return False
    return True


def unpassed(items, name, gone, local):
    """``items`` with the arguments at the positions ``gone`` left out of each call of
    ``name`` (:func:`~.stmt.args_dropped`), each store to a variable of ``local`` so passed
    then dead after it left out too (:func:`unstored`)."""
    passed = {
        a.name
        for n in q.walk(braced(items))
        if isinstance(n, c_ast.FuncCall) and q.callee(n) == name
        for i, a in enumerate(q.arguments(n))
        if i in gone and isinstance(a, c_ast.ID)
    }
    items = args_dropped(items, name, gone)
    return unstored(items, passed & set(local)) if passed & set(local) else items


def propagated(items, types, stops=None):
    """``items`` reading ``u`` for ``v`` wherever a copy ``v = u`` (of a variable of the same
    type, or a constant :func:`fits` it) is available, for each copy whose every use is such
    a read; the copies are then dead."""
    graph = Graph(items, stops)
    avail = graph.copies()
    same = {
        (v, u)
        for v, u in set().union(*avail)
        if v in types
        and (
            fits(types[v], u)
            if isinstance(u, int)
            else u in types and q.key(types[v]) == q.key(types[u])
        )
    }
    makers = {}
    for n, e in enumerate(graph.expr):
        if e is not None and (pair := copy_of(e)) in same:
            makers.setdefault(pair, []).append(n)
    ok = {p for p in same if all(_covered(graph, n, p, avail) for n in makers.get(p, ()))}

    def fix(lst, i, st):
        nodes = graph.heads.get((id(lst), i), [])
        return rehead(st, [_renamed(e, avail[n] & ok) for e, n in zip(heads(st), nodes)])

    return remap(items, fix)


def _covered(graph, start, pair, avail):
    """Whether every read of ``v`` that copy node ``start`` (``v = u``) reaches has the copy
    available and may read ``u`` instead."""
    v = graph.mask(pair[:1])
    wanted = graph.wanted()
    seen, todo = set(), list(graph.succ[start])
    while todo:
        n = todo.pop()
        if n in seen or not wanted[n] & v:
            continue
        seen.add(n)
        if graph.use[n] & v and (pair not in avail[n] or not _safe_copy(graph.expr[n], *pair)):
            return False
        if not graph.kill[n] & v:
            todo += graph.succ[n]
    return True


def _safe_copy(e, name, source):
    """A read may use the copy unless its source changes or another store redefines it."""
    _, _, _, stored = _facts(e)
    if source in stored:
        return False
    return name not in stored or (assigned(e) == name and name not in q.writes(e.rvalue))


def _renamed(e, pairs):
    """Substitute available copies together when all the reads are safe."""
    if not pairs:
        return e
    reads, _, _, _ = _facts(e)
    names = {}
    for name, source in pairs:
        if name in reads:
            if not _safe_copy(e, name, source):
                return e
            names[name] = constant(source) if isinstance(source, int) else source
    return q.renamed(e, names) if names else e
