"""Source ranges safe to replace and rendering of edits against original byte offsets."""

import os
import re
import subprocess
from bisect import bisect_left
from itertools import chain

from pycparser import c_ast

from . import query as q
from .printer import render_each
from .front import command, from_dump
from .spelling import CALL, comments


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
    if DIRECTIVE.search(text) or not _utf8(text) or (macros and _names(f) & macros):
        return None
    start, end = unit.range(f.body)
    if not plain_body(unit, f):
        return None
    body = unit.text[start.offset : end.offset + end.toklen]
    if next(comments(body), None) or b"\\\n" in body or b"\\\r\n" in body:
        return None
    return b.offset, e.offset + e.toklen


def spliceable(unit):
    """The ids of the function definitions of ``unit`` whose text a reduction may replace:
    each with a :func:`_span` no other definition's overlaps, called with its number of
    parameters (with a prototype an old-style definition would no longer take such calls,
    nor promoted arguments)."""
    macros = _defined(unit)
    macros.update(s.name for s in unit.symbols.values() if s.type and "_Atomic" in s.type.canon)
    calls, expansions = {}, set()
    for n, info in unit.sema.items():
        if isinstance(n, c_ast.FuncCall) and isinstance(n.name, c_ast.ID):
            calls.setdefault(n.name.name, set()).add(len(n.args.exprs) if n.args else 0)
        loc = info.begin
        if (
            loc
            and loc.macro
            and loc.file == unit.path
            and CALL.match(unit.text, loc.offset + loc.toklen)
        ):
            expansions.add(loc.offset)
    return _disjoint(unit, macros, calls, sorted(expansions))


def _disjoint(unit, macros, calls, expansions):
    spans = sorted(
        ((*s, f) for f in unit.functions if (s := _span(unit, f, macros)) is not None),
        key=lambda entry: entry[0],
    )
    out = set()
    past = 0
    for i, (lo, hi, f) in enumerate(spans):
        shared = lo < past or (i + 1 < len(spans) and spans[i + 1][0] < hi)
        past = max(past, hi)
        if bisect_left(expansions, lo) != bisect_left(expansions, hi):
            continue
        arity = _arity(f)
        if shared or (arity is not None and calls.get(f.decl.name, {arity}) - {arity}):
            continue
        out.add(id(f))
    return out


def plain_body(unit, fd):
    """A literal compound statement in the input file."""
    begin, end = unit.range(fd.body)
    return all(loc and not loc.macro and loc.file == unit.path for loc in (begin, end))


def rendered(unit, plans):
    """Group helper definitions with their body replacement, retaining the signature."""
    groups = []
    for _, nodes in plans:
        if len(nodes) > 1:
            groups.append(nodes[:-1])
        groups.append([nodes[-1].body])
    output = iter(render_each(groups, unit.macros))
    result = []
    for fd, nodes in plans:
        edits = []
        if len(nodes) > 1:
            pos = unit.range(fd)[0].offset
            edits.append((pos, pos, next(output).rstrip().encode() + b"\n"))
        start, end = unit.range(fd.body)
        edits.append((start.offset, end.offset + end.toklen, next(output).rstrip().encode()))
        result.append(edits)
    return result


def _check(unit, data, *flags):
    """Check the edited bytes with Clang under the original path, flags and target."""
    args = [*command(unit.target), "-fsyntax-only", *flags, *unit.flags]
    if unit.path == "<stdin>":
        return subprocess.run([*args, "-"], input=data, capture_output=True, check=False)
    fd = os.memfd_create("reduction")
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        remap = f"{unit.path};/proc/self/fd/{fd}"
        result = subprocess.run(
            [*args, "-Xclang", "-remap-file", "-Xclang", remap, unit.path],
            pass_fds=(fd,),
            capture_output=True,
            check=False,
        )
    return result


def _reparse(unit, data):
    """Refresh source ranges and flow identities after a validated source pass."""
    run = _check(unit, data, "-Xclang", "-ast-dump=json")
    if run.returncode:
        return None
    return from_dump(unit.path, unit.target, unit.flags, data, run.stdout)


def literal_span(unit, node):
    """Byte range with both endpoints spelled in the main source file."""
    info = unit.info(node)
    if info and all(
        loc and not loc.macro and loc.file == unit.path for loc in (info.begin, info.end)
    ):
        return info.begin.offset, info.end.offset + info.end.toklen
    return None


def conditional(text):
    """A directive, including a digraph or trigraph introducing it."""
    return b"#" in text or b"%:" in text or b"??=" in text


def reserved(unit):
    """Names that could change meaning if shadowed by an inserted declaration."""
    taken = unit.types.typedefs.union(s.name for s in unit.symbols.values())
    taken.update(m.decode() for m in MACRO.findall(unit.text))
    return taken


def indent(text, a):
    """Leading whitespace of the source line containing byte offset a."""
    lead = text[text.rfind(b"\n", 0, a) + 1 : a]
    return lead[: len(lead) - len(lead.lstrip())]


def splice(text, start, stop, edits):
    """Apply nonoverlapping replacements to a byte range in source order."""
    result = bytearray()
    for a, b, new in sorted(edits, key=lambda edit: edit[:2]):
        if a < start or b > stop:
            raise ValueError("overlapping source edits")
        result.extend(text[start:a])
        result.extend(new)
        start = b
    result.extend(text[start:stop])
    return bytes(result)


def validated(unit, groups, *, refresh=False):
    """Validate all changes at once. Isolate failing functions by bisection."""
    accepted, result, parsed = [], unit.text, unit
    todo = [groups] if groups else []
    while todo:
        batch = todo.pop()
        try:
            data = splice(unit.text, 0, len(unit.text), chain.from_iterable(accepted + batch))
        except ValueError:
            pass
        else:
            if data == result:
                continue
            trial = _reparse(unit, data) if refresh else not _check(unit, data).returncode
            if trial:
                parsed = trial
                accepted.extend(batch)
                result = data
                continue
        if len(batch) > 1:
            mid = len(batch) // 2
            todo.extend((batch[mid:], batch[:mid]))
    return parsed if refresh else result.decode(errors=BYTES)
