"""Source ranges safe to replace and rendering of edits against original byte offsets."""

import re

from pycparser import c_ast

from . import query as q
from .printer import render_each


def _arity(fd):
    """The number of parameters of function definition ``fd``, None when it is variadic."""
    params = fd.decl.type.args.params if fd.decl.type.args else []
    if any(isinstance(x, c_ast.EllipsisParam) for x in params):
        return None
    return sum(not (isinstance(x, c_ast.Typename) and q.is_void(x.type)) for x in params)


#: A preprocessor directive other than ``#line``: one a printed definition would lose.
DIRECTIVE = re.compile(rb"^[ \t]*#[ \t]*(?!line\b|\d)\w", re.M)


#: A macro definition, its name.
MACRO = re.compile(rb"^[ \t]*#[ \t]*define[ \t]+(\w+)", re.M)
#: The error handler that keeps a file's bytes that are not UTF-8 through decoding and writing.
BYTES = "surrogateescape"


def _utf8(text):
    try:
        text.decode()
    except UnicodeDecodeError:
        return False
    return True


def _names(f):
    """The identifiers definition ``f`` declares or names."""
    return {n.name for n in q.walk(f) if isinstance(n, (c_ast.ID, c_ast.Decl)) and n.name}


def _defined(unit):
    """The names ``unit``'s file defines a macro of."""
    return {m.decode() for m in MACRO.findall(unit.text)}


def _span(unit, f, macros):
    """``(begin, end)`` offsets of definition ``f``'s own text in ``unit``'s file: spelled
    there in UTF-8, its begin, end and name outside macros, holding no directive but
    ``#line``, its parameters of the types the function takes, naming nothing the file
    defines a macro of (``macros``: printed, the name would expand); else None."""
    info = unit.sema[f]
    b, e, loc = info.begin, info.end, info.loc
    if b is None or e is None or b.macro or e.macro or b.file != unit.path:
        return None
    if (loc is not None and loc.macro) or id(f) in unit.retyped:
        return None
    text = unit.text[b.offset : e.offset + e.toklen]
    if DIRECTIVE.search(text) or not _utf8(text) or _names(f) & macros:
        return None
    return b.offset, e.offset + e.toklen


def spliceable(unit):
    """The ids of the function definitions of ``unit`` whose text a reduction may replace:
    each with a :func:`_span` no other definition's overlaps, called with its number of
    parameters (with a prototype an old-style definition would no longer take such calls,
    nor promoted arguments)."""
    macros = _defined(unit)
    macros.update(s.name for s in unit.symbols.values() if s.type and "_Atomic" in s.type.canon)
    spans = {id(f): (*s, f) for f in unit.functions if (s := _span(unit, f, macros)) is not None}
    calls = {}
    for n in q.walk(unit.ast):
        if isinstance(n, c_ast.FuncCall) and isinstance(n.name, c_ast.ID):
            calls.setdefault(n.name.name, set()).add(len(n.args.exprs) if n.args else 0)
    out = set()
    for key, (lo, hi, f) in spans.items():
        shared = any(lo < h and l < hi for k, (l, h, _) in spans.items() if k != key)
        arity = _arity(f)
        if shared or (arity is not None and calls.get(f.decl.name, {arity}) - {arity}):
            continue
        out.add(key)
    return out


def spliced(unit, made):
    """``unit``'s text with the declarations of each ``(begin, end, declarations)`` of ``made``,
    rendered, in place of its bytes from ``begin`` to ``end``."""
    out, at = [], 0
    made.sort(key=lambda edit: edit[0])
    texts = iter(render_each([nodes for _, _, nodes in made if nodes is not None], unit.macros))
    for begin, end, nodes in made:
        text = next(texts).removesuffix("\n") if nodes is not None else ""
        out += [unit.text[at:begin].decode(errors=BYTES), text]
        at = end
    return "".join(out) + unit.text[at:].decode(errors=BYTES)
