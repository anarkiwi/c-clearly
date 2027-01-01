"""How C source spells what clang parsed: macros standing for whole expressions, the
language standard, and a parameter list's types."""

from __future__ import annotations

import copy
import functools

from pycparser import c_ast, c_generator, c_parser

from . import query as q
from .lexemes import comments, directives, word

#: The statements a macro's name never stands for: the name is printed for expressions.
STATEMENTS = (*q.LOOPS, *q.JUMPS, c_ast.If, c_ast.Switch, c_ast.Compound, c_ast.Label) + (
    c_ast.Case,
    c_ast.Default,
    c_ast.EmptyStatement,
    c_ast.Decl,
    c_ast.DeclList,
)
#: The predefined macros naming when and where a file is compiled, each printed by its name.
BUILTIN_MACROS = frozenset({"__DATE__", "__TIME__", "__TIMESTAMP__", "__FILE__", "__BASE_FILE__"})

#: The compiler flags selecting a C standard before C99.
C89 = frozenset(
    {"-ansi", "-std=c89", "-std=c90", "-std=gnu89", "-std=gnu90"}
    | {"-std=iso9899:1990", "-std=iso9899:199409"}
)


def types_of(params):
    """The C of parameter list ``params``'s types, without their names or an ellipsis."""
    if params is None:
        return None
    out = []
    for x in params.params:
        if isinstance(x, c_ast.EllipsisParam):
            continue
        t = copy.deepcopy(x.type)
        d = t
        while not isinstance(d, c_ast.TypeDecl):
            d = d.type
        d.declname = None
        out.append(c_generator.CGenerator().visit(c_ast.Typename(None, [], None, t)))
    return out


def whole_definition(text, name, first, last):
    """Whether the tokens from offset ``first`` to the token ``last`` (offset and length) of
    ``text`` are the whole replacement list of object-like macro ``name`` (but parentheses
    around it): the first begins the ``#define`` of ``name`` and the last ends that line."""
    start = text.rfind(b"\n", 0, first) + 1
    define = next(directives(text[start:first]), None)
    if define is None or define.name != b"define":
        return False
    body = define.rest.lstrip()
    opening = body[len(word(body)) :]
    if word(body).decode() != name or not opening[:1].isspace() or opening.strip(b"( \t\r\f\v"):
        return False
    end = text.find(b"\n", last[0])
    rest = text[last[0] + last[1] : len(text) if end < 0 else end]
    for comment in reversed(list(comments(rest))):
        rest = rest[: comment.start] + rest[comment.end :]
    if text.rfind(b"\n", 0, last[0]) + 1 != start:
        return False
    return not rest.strip(b") \t\r\f\v") and rest.count(b")") == opening.count(b"(")


def deepest(label):
    """The innermost label of a chain ``case 1: case 2: ...``."""
    while label.stmts and isinstance(label.stmts[-1], (c_ast.Case, c_ast.Default)):
        label = label.stmts[-1]
    return label


def unchain(st):
    """``case 1: case 2: s`` as pycparser holds it: ``Case(1, [])``, ``Case(2, [s])``."""
    out = []
    while isinstance(st, (c_ast.Case, c_ast.Default)):
        out.append(st)
        if len(st.stmts) == 1 and isinstance(st.stmts[0], (c_ast.Case, c_ast.Default)):
            st.stmts, st = [], st.stmts[0]
        else:
            break
    return out or [st]


def attribute(name, begin, end, texts):
    """A GNU attribute with the arguments between Clang's spelling locations."""
    args = None
    if begin and end and begin.file == end.file and begin.file in texts:
        suffix = texts[begin.file][begin.offset + begin.toklen : end.offset + end.toklen].strip()
        if suffix.startswith(b"(") and suffix.endswith(b")"):
            args = suffix[1:-1].decode(errors="replace")
    return c_ast.Attribute(name, None, args)


@functools.cache
def _parser():
    return c_parser.CParser()


@functools.lru_cache
def parsed_type(spelling, typedefs):
    """Read-only type tree keyed by the typedef names used in this spelling."""
    heads = "".join(f"typedef int {t};\n" for t in typedefs)
    try:
        ast = _parser().parse(f"{heads}void __t(void) {{ sizeof({spelling}); }}")
        got = ast.ext[-1].body.block_items[0].expr
    except c_parser.ParseError:
        got = None
    if isinstance(got, c_ast.Typename):
        return got.type
    return c_ast.TypeDecl(None, [], None, c_ast.IdentifierType([spelling]))
