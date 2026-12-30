"""Dispatch exits shared after a single-entry conditional chain."""

import pytest
from pycparser import c_ast

from conftest import behaves, steady
from wayward_eagle import c
from wayward_eagle.c import passes


@pytest.mark.parametrize("jump", ["break", "continue", "goto done"])
def test_dispatch(tmp_path, jump):
    """Only terminal tests share a jump, and a skipped test leaves its flag clear."""
    src = """
    void f(void) { /* keep */
        for(int i=0; i<4; ++i) {
            if (i == p) {
                if (g()) JUMP;
                w(1);
            } else if (i == q) {
                w(2);
                if (g()) JUMP;
            } else if (c0) {
                if (c1) {
                    w(3);
                    if (g()) JUMP;
                }
            } else {
                w(4);
                if (q++) JUMP;
            }
            w(5);
        }
        w(6);
        done: w(7);
    }""".replace("JUMP", jump)
    got = behaves(tmp_path, src)
    assert got.count(jump + ";") == 2
    assert "if (g()) " + jump + ";\n                w(1);" in got
    assert got.count("!!") == 3
    assert c.reduce_unit(c.load_source(got), functions={"f"}) == got


def test_member_access(tmp_path):
    """Evaluate each volatile member at its original point even when another arm skips it."""
    src = """
    void f(void) { /* keep */
        struct State { volatile unsigned error; } obj;
        struct State *state = &obj;
        for(int i=0; i<4; ++i) {
            if (p==i) {
                state->error = g();
                if(state->error) break;
            } else if (q==i) {
                state->error = q;
                if(state->error) break;
            } else { w(3); }
            w(i);
        }
    }"""
    got = steady(tmp_path, src)
    assert got.count("break;") == 1
    assert got.count("!!(state->error)") == 2


def test_destinations(cc):
    """Group exits by destination while reserving names for locals and macros."""
    unit = cc.unit(
        "#define should_break 9\n"
        "void f(int should_continue){ /* keep */ while(k--){"
        "if(p){if(g()) break;} else if(q){if(c1) continue;}"
        "else if(c0){if(c2) break;} else{if(c3) continue;} w(should_continue);}}"
    )
    got = c.reduce_unit(unit)
    assert got.count("break;") == got.count("continue;") == 1
    assert "int should_break_2 = 0;" in got and "int should_continue_2 = 0;" in got


@pytest.mark.parametrize(
    "body",
    [
        "if(p){if(q) break;}else{if(k) continue;}",
        "if(p){if(q) goto one;}else{if(k) goto two;}",
        "if(p){if(q) break; w(1);}else{if(k) break;}",
        "if(p){while(c0){if(q) break;}}else{if(k) break;}",
        "if(p){while(c0){if(c1){if(q) break;} break;}}else{if(k) break;}",
        "if(p){if(q) break;}else{if(M) break;}",
        "if(p){if(q) break;}else{if(k) STOP;}",
        "if(c0) goto in; if(p){in: w(2); if(q) break;}else{if(k) break;}",
        "if(p){if(q) break;}else{if(k) break; one_more: w(2);}",
        "if(p){if(q) break;}\n#ifdef M\nelse{if(k) break;}\n#endif\n",
        "if(p){if(q) break;\n#if 0\nw(2);\n#endif\n}else{if(k) break;}",
    ],
)
def test_unshareable(cc, body):
    """Barriers include different targets, macro spellings and conditional suffixes."""
    unit = cc.unit(
        "#define M k\n#define STOP break\nvoid f(void){ /* keep */"
        "while(g()){" + body + "w(3);}one:w(1);two:w(2);}"
    )
    with passes.profile() as stats:
        c.reduce_unit(unit)
    assert not stats["shared_exits"]["edits"]


def test_optional_arms():
    """The shared test remains available when an optional branch is disabled."""
    src = """void w(int);
    void f(int p,int q){ /* keep */
      while(p--){
        if(q){ if(q==2) break;
#ifdef EXTRA
        }else if(p){ if(p==2) break;
#endif
        }else{ if(!p) break; }
        w(p);
      }
    }"""
    got = c.reduce_unit(c.load_source(src, args=["-DEXTRA"]))
    assert got.count("break;") == 1
    assert c.load_source(got).functions
    assert c.reduce_unit(c.load_source(src, args=["-std=c89"])) == src


def test_typedef_collision(tmp_path):
    """A fresh declaration must leave the type operand of sizeof visible."""
    src = """typedef unsigned char should_break;
    void f(void){ /* keep */
        for(int i=0; i<2; i++){
            if(p){if(q) break;}else{if(k) break;}
            w(sizeof(should_break));
        }
    }"""
    assert "int should_break_2" in behaves(tmp_path, src)


def test_plain_source(tmp_path):
    """Whole-function rewriting can consume the shared loop exit."""
    src = """void f(void){
        for(int i=0; i<3; ++i){
            if(p){w(i); if(q) break;}else{w(2); if(k) break;}
            w(5);
        }
    }"""
    got = behaves(tmp_path, src)
    unit = c.load_source(got)
    body = next(fd.body for fd in unit.functions if fd.decl.name == "f")
    loop = next(node for node in c.statements(body) if isinstance(node, c_ast.For))
    dispatch, guard = [st for st in c.statements(loop.stmt) if isinstance(st, c_ast.If)]
    assert not any(isinstance(n, c_ast.Break) for n in c.walk(dispatch))
    assert isinstance(c.statements(guard.iftrue)[0], c_ast.Break)
    assert c.reduce_unit(unit, functions={"f"}) == got
