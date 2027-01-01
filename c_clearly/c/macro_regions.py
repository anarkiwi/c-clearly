"""Source regions movable into helpers in the function's preprocessing context."""

from functools import cache

from . import passes, query as q

# A helper precedes the function. Even a directive outside a cut can change its meaning.
_BARRIERS = (b"#", b"%:", b"??=", b"\\\n", b"\\\r\n")


def _barrier(text, start, end):
    """The first offset from ``start`` where a directive or spliced line may begin, else ``end``."""
    found = (text.find(mark, start, end) for mark in _BARRIERS)
    return min((at for at in found if at >= 0), default=end)


def literal_body(unit, fd):
    """Whether the entire body is free of directives and expansions."""
    start, end = unit.range(fd.body)
    clear = _barrier(unit.text, start.offset, end.offset) == end.offset
    return clear and q.outside_macros(unit, fd.body)


def eligibility(unit, fd):
    """Return a span predicate for this source revision, or None for a fenced body."""
    start, end = unit.range(fd)
    limit = _barrier(unit.text, start.offset, end.offset)
    if limit <= unit.range(fd.body)[0].offset:
        passes.record("partition", "directive_rejections")
        return None

    @cache
    def literal(item):
        return q.outside_macros(unit, item)

    def allowed(span):
        if span.end > limit:
            passes.record("partition", "directive_rejections")
            return False
        if not all(map(literal, span.items)):
            passes.record("partition", "macro_rejections")
            return False
        return True

    return allowed
