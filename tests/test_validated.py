"""Preserving declarations, checking edits and sharing parsed inputs."""

import pytest

from c_clearly import c, census, cli
from c_clearly.c import lexemes, source


def test_prototype_attribute():
    """A header's visibility does not become a bare attribute on a definition."""
    signature = 'int f(int) __attribute__((visibility("default")));\nint  f /* api */ (int x) '
    unit = c.load_source(signature + "{if(x)return 3;else return 5;}")
    rendered = c.render(unit.ast.ext)
    assert rendered.count("visibility") == 1 and 'visibility("default")' in rendered
    c.load_source(rendered)
    got = c.reduce_unit(unit)
    assert got.startswith(signature) and "return x ? 3 : 5;" in got


def test_local_attribute():
    """Keep cleanup on the original block-scoped object."""
    src = (
        "void done(int *); int f(int n){int x __attribute__((cleanup(done)))=n;"
        "if(n){return x;}else{return 2;}}"
    )
    assert c.reduce_unit(c.load_source(src)) == src.replace("else", "")


@pytest.mark.parametrize("target", [c.HOST, c.NARROW])
def test_isolate_bad_groups(tmp_path, target):
    """Validate in memory with the path, target, includes and defines of the input."""
    (tmp_path / "types.h").write_text("typedef int T;", encoding="utf8")
    path = tmp_path / "input.c"
    width = 2 if target == c.NARROW else 4
    src = (
        f'#include "types.h"\n_Static_assert(sizeof(T)=={width},"width");\n'
        "T f(void){return FLAG;} T g(void){return 2;} T h(void){return 3;}"
    )
    path.write_text(src, encoding="utf8")
    unit = c.load(path, args=["-DFLAG=1"], target=target)
    groups = [
        [(src.index(token), src.index(token) + len(token), value)]
        for token, value in [("FLAG", b"4"), ("2;", b"unknown;"), ("3;", b"5;")]
    ]
    assert source.validated(unit, groups) == src.replace("FLAG", "4").replace("3;", "5;")
    refreshed = source.validated(unit, groups, refresh=True)
    assert (
        refreshed.path == unit.path and refreshed.target == target and refreshed.flags == unit.flags
    )
    assert [refreshed.source(f.body) for f in refreshed.functions] == [
        "{return 4;}",
        "{return 2;}",
        "{return 5;}",
    ]
    assert path.read_text(encoding="utf8") == src


def test_function_macro(tmp_path):
    """A function-like macro defined in an include keeps its spelling."""
    (tmp_path / "test.h").write_text("#define POS(x) ((x)>0)\n", encoding="utf8")
    src = '#include "test.h"\nint f(int x){if(POS(x))return 1;else return 0;}'
    assert c.reduce_unit(c.load_source(src, include=[tmp_path])) == src


def test_literal_comments():
    """Distinguish delimiters in escaped literals and opaque comment bytes."""
    src = rb"""char c='"'; char *s="hello\"//"; /* note */ // tail"""
    assert [m.text for m in lexemes.comments(src)] == [b"/* note */", b"// tail"]
    assert not list(lexemes.comments(b"/* open")) and not list(lexemes.comments(b"/*/"))
    assert [m.text for m in lexemes.comments(b"' /* kept */")] == [b"/* kept */"]


def test_loop_growth():
    """A short-circuit step should not become a costlier break guard."""
    src = "void f(int x, int y){for(;x && y--; x--){} }"
    assert c.reduce_unit(c.load_source(src)) == src


def test_share_host_unit(tmp_path):
    """Census uses the original declaration identities and options."""
    path = tmp_path / "unit.c"
    path.write_text("int f(int x){return x+K;}", encoding="utf8")
    unit = c.load(path, args=["-DK=2"])
    report = census.Unit(unit)
    assert report.functions[0] is unit.functions[0]
    assert report.census() == census.Unit(path, args=["-DK=2"]).census()
    with pytest.raises(ValueError):
        census.Unit(unit, args=["-DK=3"])


def test_batch(tmp_path):
    """Worker output matches a single reduction without overwriting inputs."""
    dest = tmp_path / "outputs"
    paths = [tmp_path / f"{name}.c" for name in "ab"]
    for path in paths:
        path.write_text(f"int {path.stem}(int a){{if(a)return 1;else return 2;}}", encoding="utf8")
    assert cli.main(["reduce", *map(str, paths), "--out-dir", str(dest), "-j", "1"]) == 0
    for path in paths:
        assert (dest / path.name).read_text(encoding="utf8") == c.reduce_unit(c.load(path))
    for args in (
        [],
        ["--out-dir", str(tmp_path)],
        ["--out-dir", str(dest), str(paths[0])],
        ["--out-dir", str(dest), "-o", "single.c"],
    ):
        with pytest.raises(SystemExit):
            cli.main(["reduce", *map(str, paths), *args])
