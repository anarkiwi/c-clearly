"""Statement-level edits inside functions that cannot be normalized."""

import pytest

from conftest import behaves
from wayward_eagle import c


def _edit(body, prefix="", args=()):
    src = prefix + "int f(int a,int b){int x[2]={0};" + body + "return b;}"
    got = c.reduce_unit(c.load_source(src, args=args))
    assert c.reduce_unit(c.load_source(got, args=args)) == got
    return src, got


def test_guards(tmp_path):
    """Short-circuit calls in order even with shadowed locals and an escaped array."""
    src = """
    void f(void){
        int storage[2] = {0}; int *a = storage;
        if (g() || p) { if (q++) { if (k) { /* save */ int p=7; *a=p; } } }
        w(*a);
    }"""
    got = behaves(tmp_path, src)
    assert "if ((g() || p) && (q++) && (k)) { /* save */ int p=7;" in got


def test_guarded_exit(tmp_path):
    """Two matching exit tests coalesce after the branch with one volatile access."""
    src = """
    void f(void){
        volatile int error;
        int v[2]={0};
        if(p){error=g();if(error) goto done;}
        else {error=q;if(error) goto done;}
        w(1);
        done: w(v[0]);
    }"""
    got = behaves(tmp_path, src)
    assert got.count("if(error) goto done;") == 1


@pytest.mark.parametrize(
    "body",
    [
        "if(a){if(b){x[0]++;}else{x[0]--;}}",
        "if(a){/*keep*/if(b){x[0]++;}}",
        "if(a){if(b){x[0]++;} /*keep*/}",
        "if(a){int a=b;if(a){x[0]++;}}",
        "if(a){if(M){x[0]++;}}",
        "if(a){if(b){\n#if M\nx[0]++;\n#endif\n}}",
        "if(a){\n#if M\nreturn 1;\n#endif\n}else{return 2;}",
        "if(a){b++;if(a)goto done;}else{b++;if(b)goto done;}done:;",
        "if(a){b=a;if(b)goto done;}else{b=0;if(b)goto other;}done:other:;",
        "int y=7; if (a) y=b; b=y;",
        "int y=7; int *ptr=&y; y=b; b=*ptr;",
        "int y=/*initial*/7; y=b; b=y;",
        "int y=7;\n#if M\ny=b;\n#endif\nb=y;",
        "int *p; if((p=(int[]){1})==0) return 1; else b=*p;",
    ],
)
def test_refusals(body):
    """No scope, macro, directive, declaration, comment or identity crossings."""
    src, got = _edit(body, "#define M 1\n")
    assert src == got


def test_directives():
    """Only complete active statements inside one directive branch are edited."""
    body = (
        "\n#if M\nif(a) return 1; else return 2;\n#else\nif(b) return 3; else return 4;\n#endif\n"
    )
    src, got = _edit(body, args=["-DM=1"])
    assert got == src.replace("else return 2;", " return 2;")
    assert c.load_source(got, args=["-DM=0"]).functions


def test_dead_initialization():
    """A separate declaration in a nested block has a distinct identity."""
    src, got = _edit("int y=7; if (a) y=b; else y=0; {int y=8; x[0]=y;} b=y+x[0];")
    assert got == src.replace("y=7", "y")


def test_multiline_exit():
    """The shared goto uses the indentation of the closing brace."""
    body = """
    if(a) {
        b=1;
        if(b)goto out;
    } else {
        b=2;
        if(b)goto out;
    }
    out: ;
    """
    _, got = _edit(body)
    assert "b=1;\n    } else {\n        b=2;\n    }\n    if(b)goto out;" in got


def test_declaration_and_call_constraints():
    """Preserve automatic cleanup and setjmp as a full controlling expression."""
    prefix = "void clean(int*); int setjmp(int*);"
    src, got = _edit(
        "int y __attribute__((cleanup(clean)))=1; y=a;if(a){if(setjmp(x)){b=y;}}", prefix
    )
    assert got == src


def test_final_else():
    """An entire chain must leave before its final block can stand alone."""
    body = "if(a){return 1;}else if(b){return 2;}\n/* else */\nelse {b=3;}"
    src, got = _edit(body)
    assert got == src.replace("else {b=3;}", " {b=3;}")
    src, got = _edit(body.replace("return 1;", "b=4;"))
    assert src == got


def test_wrapped_else_if():
    """Only an empty scope can disappear around an else-if."""
    src, got = _edit("if(a){b++;}else{/* other */if(b){x[1]++;}}")
    assert got == src.replace("else{", "else ").replace("++;}}", "++;}")
    src, got = _edit("if(a){b++;}else{int b=7;if(b){x[1]++;}}")
    assert src == got


def test_inner_return_stays_inside_else(tmp_path):
    """Removing an inner else can leave two statements requiring the outer braces."""
    src = """
    void f(void) {
        int x[2] = {0};
        if(p){x[0]=1;}
        else { /* branch */
            if(q){w(2);return;}
            else {w(3);return;}
        }
        w(x[0]);
    }"""
    got = behaves(tmp_path, src)
    assert "else { /* branch */" in got
    assert got.count("else") == 1
