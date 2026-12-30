"""Branch-sensitive facts for the zero tests of automatic integers."""

from pycparser import c_ast

from . import ints, query as q


def _literal_truth(unit, value, canon):
    """Classify an integer literal only when conversion preserves it in both models."""
    if not isinstance(value, c_ast.Constant) or value.type != "int":
        return None
    number = int(unit.info(value).value)
    if all(ints.named(canon.split(), bits).holds(number) for bits in ints.MODELS):
        return bool(number)
    return None


def _tested_id(unit, cond):
    """The variable tested and whether a true edge means nonzero."""
    positive = True
    while isinstance(cond, c_ast.UnaryOp) and cond.op == "!":
        positive = not positive
        cond = cond.expr
    if isinstance(cond, c_ast.BinaryOp) and cond.op in ("==", "!="):
        positive = positive == (cond.op == "!=")
        if _literal_truth(unit, cond.right, "int") is False:
            cond = cond.left
        elif _literal_truth(unit, cond.left, "int") is False:
            cond = cond.right
    if isinstance(cond, c_ast.ID):
        return unit.symbol(cond), positive
    return None, positive


class Truth:
    """Zero and nonzero must facts for unaliased automatic integers."""

    def __init__(self, flow, solve):
        keys = (key for key in flow.own if _integer(flow.unit.symbols[key]))
        # Adjacent bits denote definitely zero and definitely nonzero.
        self.bits = {key: 1 << (2 * i) for i, key in enumerate(keys)}
        self.vertices = {node: i for i, node in enumerate(flow.cfg.nodes) if node is not None}
        self.edges = {}
        gen = [0] * len(flow.cfg.nodes)
        kill = gen.copy()
        for d in flow.defs:
            if bit := self.bits.get(d.var):
                kill[d.vertex] |= bit * 3
                if d.node is flow.cfg.nodes[d.vertex] and d.must:
                    value = _literal_truth(flow.unit, d.value, flow.unit.symbols[d.var].type.canon)
                    if value is not None:
                        gen[d.vertex] |= bit << value
        graph = self._split(flow, gen, kill)
        self.before, self.after = solve(graph, gen, kill, (1 << (2 * len(self.bits))) - 1)

    def _split(self, flow, gen, kill):
        """Split tested edges on a private graph so the shared CFG stays immutable."""
        cfg = flow.cfg
        graph = cfg.fork()
        for st in cfg.origin:
            if not isinstance(st, (c_ast.If, *q.LOOPS)) or st.cond is None:
                continue
            x = self.vertices[st.cond]
            self.edges[st.cond] = (x, x)
            sym, positive = _tested_id(flow.unit, st.cond)
            if not sym or not (bit := self.bits.get(sym.id)):
                continue
            yes, no = (graph.add(None, [dest]) for dest in cfg.succ[x])
            graph.succ[x] = [yes, no]
            self.edges[st.cond] = (no, yes)
            gen.extend((bit << positive, bit << (not positive)))
            kill.extend((bit * 3, bit * 3))
        return graph

    def _value(self, mask, symbol):
        bit = self.bits.get(symbol.id, 0)
        if mask & bit:
            return False
        if mask & (bit << 1):
            return True
        return None

    def at(self, node, symbol):
        """Truth of symbol on entry to an evaluated CFG node, or None if unknown."""
        return self._value(self.before[self.vertices[node]], symbol)

    def branch(self, cond, taken, symbol):
        """Truth after evaluating a condition on its selected edge."""
        return self._value(self.after[self.edges[cond][taken]], symbol)


def _integer(sym):
    return not sym.attrs and ints.named(sym.type.canon.split(), ints.MODELS[0]) is not None
