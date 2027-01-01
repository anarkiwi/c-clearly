"""The words, tokens, comments and directives of C text that clang's locations do not cover."""

import string
from itertools import groupby
from typing import NamedTuple

WORD = (string.ascii_letters + string.digits + "_").encode()
BLANK = b" \t"


class Comment(NamedTuple):
    """A comment's offsets and text."""

    start: int
    end: int
    text: bytes


class Directive(NamedTuple):
    """A directive line's offsets, name and what follows the name."""

    start: int
    end: int
    name: bytes
    rest: bytes


def words(text):
    """The words of ``str`` ``text`` in order: runs of letters, digits and underscores."""
    other = {ord(c): " " for c in set(text) if not (c.isalnum() or c == "_")}
    return text.translate(other).split()


def word(text):
    """The word that bytes ``text`` begins with, empty when there is none."""
    return text[: len(text) - len(text.lstrip(WORD))]


def tokens(text):
    """The words and the single other characters of bytes ``text``, without its spaces."""
    out = []
    for part in text.split():
        for inside, run in groupby(part, WORD.__contains__):
            out += [bytes(run)] if inside else [bytes((c,)) for c in run]
    return out


def after(text, at, mark):
    """The offset past ``mark`` when only spaces lie between it and offset ``at``, else None."""
    while text[at : at + 1].isspace():
        at += 1
    return at + len(mark) if text.startswith(mark, at) else None


def parenthesized(head):
    """The parenthesized condition of bytes ``head``, an ``if`` up to its arm, else None."""
    condition = head[2:].strip()
    whole = head.startswith(b"if") and condition.startswith(b"(") and condition.endswith(b")")
    return condition if whole else None


def directives(text):
    """Yield each :class:`Directive` of bytes ``text``."""
    if b"#" not in text:
        return
    at = 0
    for line in text.split(b"\n"):
        lead, sharp, rest = line.partition(b"#")
        rest = rest.lstrip(BLANK)
        name = word(rest)
        if sharp and name and not lead.strip(BLANK):
            yield Directive(at, at + len(line), name, rest[len(name) :])
        at += len(line) + 1


def defined(text):
    """The names of the macros bytes ``text`` defines."""
    names = (word(d.rest.lstrip(BLANK)) for d in directives(text) if d.name == b"define")
    return {name.decode() for name in names if name}


def _closed(text, at):
    """The offset past the literal opening at ``at``, 0 when it does not close."""
    end = at
    while (end := text.find(text[at : at + 1], end + 1)) >= 0:
        body = text[at + 1 : end]
        if (len(body) - len(body.rstrip(b"\\"))) % 2 == 0:
            return end + 1
    return 0


def comments(text):
    """Yield each :class:`Comment` of bytes ``text`` outside string and character literals."""
    if b"/*" not in text and b"//" not in text:
        return
    size = len(text)
    opens = dict.fromkeys((b'"', b"'", b"/*", b"//"), -1)
    at = 0
    while at < size:
        for mark, seen in opens.items():
            if seen < at:
                found = text.find(mark, at)
                opens[mark] = size if found < 0 else found
        mark = min(opens, key=opens.get)
        start = opens[mark]
        if start == size:
            return
        if mark == b"//":
            end = text.find(b"\n", start)
            end = size if end < 0 else end
        elif mark == b"/*":
            end = text.find(b"*/", start + 2)
            end += 2 if end > 0 else 0
        else:
            end = _closed(text, start)
        if end <= start:
            at = start + 1
            continue
        if mark[:1] == b"/":
            yield Comment(start, end, text[start:end])
        at = end
