"""Loop entries, initializer recovery and mixed-radix traversal."""

import pytest

from conftest import run, trace
from wayward_eagle import c
from wayward_eagle.c import flatten, flow, source


def _change(src, flags=()):
    unit = c.load_source(src, args=flags)
    fd = unit.functions[-1]
    edits = flatten.edits(unit, fd, flow.Analysis(unit, fd), set())
    return source.splice(unit.text, 0, len(unit.text), edits).decode()


def test_array_addresses(tmp_path):
    """Recover an address fill and preserve both counters on the false edge."""
    src = """
    #include <stdio.h>
    struct Pair { int x; } pairs[2] = {{7},{8}};
    int main(void){
        int *arr[2][3];
        int i,j;
        for(i=0;i<2;++i){
            for(j=0;j<3;j++) arr[i][j]=&pairs[1].x;
        }
        *arr[1][2]+=10;
        printf("%d %d %d %d", i,j,*arr[0][0], pairs[1].x);
    }"""
    got = _change(src)
    assert "[0 ... 1][0 ... 2] = &pairs[1].x" in got
    assert "i = 2; j = 3;" in got
    assert _change(got) == got
    assert run(tmp_path / "original.c", src) == run(tmp_path / "after.c", got) == "2 3 18 18"


def test_minimal_initializers():
    """Null fills use zero initialization and singletons require no extension."""
    src = (
        "void f(void){int *a[4];int b[1];int i;"
        "for(i=0;i<4;i++)a[i]=(void*)0;"
        "for(i=0;i<1;i++)b[i]=(-1);}"
    )
    got = _change(src, ["-std=c99"])
    assert "int *a[4] = {0};" in got and "int b[1] = {-1};" in got
    assert "for" not in got and "i =" not in got


def test_cursor_order_and_live_out(tmp_path):
    """A volatile destination and effectful RHS retain row-major access order."""
    src = """
    #include <stdio.h>
    typedef volatile int Output;
    Output writes[2][1][3];
    static int next;
    int bump(void){return next++;}
    int main(void){
        int i,j,k;
        for(i=0;i<2;i++)
            for(j=0;j<1;j++)
                for(k=0;k<3;k++)
                    writes[i][j][k]=bump()+10*i+j;
        printf("%d %d %d %d", i,j,k,writes[1][0][2]);
    }"""
    got = _change(src)
    assert got.count("for (") == 1
    assert _change(got) == got
    assert run(tmp_path / "original.c", src) == run(tmp_path / "after.c", got) == "2 1 3 15"
    assert trace(tmp_path / "before.c", src) == trace(tmp_path / "traced.c", got)


def test_fixed_entries(tmp_path):
    """Fall through a false test, then leave on the first iteration of a true test."""
    src = """
    #include <stdio.h>
    int x;
    int main(void){
        for(x=2;x<1;++x) { /* no trip */ x++; }
        printf("%d ", x);
        for(x=9;x>=0;x--) { printf("%d",x); return 0; }
        return 2;
    }"""
    got = _change(src)
    assert "for" not in got and "/* no trip */" in got
    assert run(tmp_path / "original.c", src) == run(tmp_path / "after.c", got) == "2 9"


@pytest.mark.parametrize(
    "body",
    [
        "for(i=3;i<2;i++){ label: i++; }",
        "for(i=0;i<2;i++){ if(j) continue; return; }",
        "for(i=0;i<2;i++){ if(j) break; return; }",
        "for(i=0;i<2;i++){ /* keep */ a[i]=0; }",
        "for(i=0;i<2;i++)a[i]=j++;",
        "for(i=0;i<1;i++)a[i]=0;",
        "for(i=0;i<2;i++)a[1-i]=0;",
        "for(i=0;i<2;i++)a[i]=i;",
        "for(i=0;i<2;i++)a[i]=M;",
        "for(i=0;i<2;i++)a[i]=1; int b[i];",
        "int *p=&i;for(i=0;i<2;i++)a[i]=1;",
        "int *p=a;for(i=0;i<2;i++)a[i]=1;",
        "volatile int b[2];for(i=0;i<2;i++)b[i]=1;",
        "int *b[2];int j2;for(i=0;i<2;i++)b[i]=&j2;",
        "for(i=0;i<2;i++)for(j=0;j<2;j++)a[i]=j++;",
        "for(i=0;i<2;i++)for(j=0;j<i;j++)a[j]=1;",
        "volatile int v;for(v=0;v>2;v++){ a[0]=1; }",
        "unsigned short v;for(v=0;v < -1;v++){a[0]=1;}",
        "for(i=0;i<0;i++){\n#if M\na[0]=1;\n#endif\n}",
        "for(i=0;i<2;i++)\n{for(i=0;i<2;i++) a[i]=1;}",
    ],
)
def test_declined(body):
    """Protect declaration identity, aliases, side effects, labels and data models."""
    src = "#define M 1\nvoid f(void){int i,j;int a[2];" + body + "}"
    assert _change(src) == src


@pytest.mark.parametrize("typ", ["volatile int", "_Atomic int", "int *volatile"])
def test_element_qualifier(typ):
    """Clang desugars the accessed element even when the array keeps a typedef."""
    src = f"typedef {typ} V; void f(void){{V a[4];int i;for(i=0;i<4;i++)a[i]=0;}}"
    assert _change(src) == src
