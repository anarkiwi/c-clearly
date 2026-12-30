"""Legal entries and exit targets of extracted switch arms."""

from conftest import DRIVER, HEAD, run, steady
from wayward_eagle import c
from wayward_eagle.c import partition, passes, planner, source
from wayward_eagle.c.flow import Analysis

# pylint: disable=protected-access


def _extract(tmp_path, text, regions):
    unit = c.load_source(HEAD + text)
    fd = unit.functions[-1]
    spans = {
        unit.text[s.start : s.end].decode(): s for s in partition._case_spans(Analysis(unit, fd))
    }
    plan = planner.Plan()
    for region, exits in regions:
        cut = partition._cut(unit, spans[region], {})
        assert cut and cut.exits.keys() == exits
        plan = plan.add(cut)
    edits = partition._split(Analysis(unit, fd), {"f"}, plan)
    got = source.validated(unit, [edits])
    parsed = c.load_source(got)
    assert len(parsed.functions) == len(regions) + 1
    measured = planner.Cost.of(c.cognitive(f.body) for f in parsed.functions)
    assert plan.cost(c.cognitive(fd.body))[:4] == measured[:4]
    driver = DRIVER.replace("RUN", "f(p)")
    assert run(tmp_path / "after.c", got + driver) == run(
        tmp_path / "before.c", HEAD + text + driver
    )


def test_shared_labels_and_fallthrough(tmp_path):
    """Shared labels fall through into a braced arm also reachable directly."""
    first = "if(q) w(1); if(k) w(2); if(n) w(3);"
    second = "if(k) w(4); if(n) w(5); if(q) w(6);"
    last = "if(n) w(7); if(q) w(8); if(k) w(9);"
    text = f"""
    void f(int n) {{
        switch(n) {{
            case 0: case 1: {first} /* fall through */
            case 2: {{ {second} }} break;
            default: {last}
        }}
        w(10);
    }}"""
    _extract(tmp_path, text, [(region, set()) for region in (first, second, last)])


def test_switch_and_loop_exits(tmp_path):
    """Dispatch an outer continue and switch break while keeping inner loop exits local."""
    outer = "if(q==i) continue; if(k==i) break; if(n) w(11); if(k) w(12);"
    inner = "for(int j=0;j<3;++j){ if(j==q) break; if(j==k) continue; w(j); }"
    nested = "switch(i){ case 0: if(k) continue; break; default: if(q) break; w(17); }"
    text = f"""
    void f(int n) {{
        for(int i=0;i<4;++i) {{
            switch((n+i)&3) {{
                case 0: {outer} w(13); break;
                case 1: {inner} w(14); break;
                case 2: {nested} w(18); break;
                default: w(15);
            }}
            w(16);
        }}
    }}"""
    _extract(
        tmp_path, text, [(outer, {"break", "continue"}), (inner, set()), (nested, {"continue"})]
    )


def test_dispatch_into_loop(cc):
    """The switch can enter a loop directly at an embedded case label."""
    unit = cc.unit("""
    void f(int n){
        switch(n){
            case 0:
                do {
                    if(k) w(1);
                    case 1: if(q) w(2);
                } while(--n>0);
                if(n) w(3); if(q) w(4); if(k) w(5);
        }
    }""")
    fd = unit.functions[-1]
    entry = unit.text.index(b"case 1:")
    spans = list(partition._case_spans(Analysis(unit, fd)))
    assert any(span.start > entry for span in spans)
    for span in spans:
        if span.start <= entry < span.end:
            assert partition._cut(unit, span, {}) is None


def test_single_caller_can_spend_its_helper_on_an_arm(tmp_path):
    """An inner case beats extracting the whole switch on the same budget."""
    src = (
        "void f(int n){ /* keep */ "
        + "if(n)w(1);" * 10
        + "switch(n){case 2:"
        + "if(q)w(n);" * 10
        + "break;default: w(5);}}"
    )
    with passes.profile() as stats:
        got = steady(tmp_path, src, "f(p)")
    assert stats["partition"]["case_candidates"] > 0
    assert stats["allocate"]["accepted"] == 1
    assert "case 2:{ f_part(&n); }" in got
    unit = c.load_source(got)
    assert c.reduce_unit(unit, functions={"f", "f_part"}) == got
    scores = {
        f.decl.name: c.cognitive(f.body) for f in unit.functions if f.decl.name.startswith("f")
    }
    assert scores == {"f": 11, "f_part": 10}


def test_case_guards(tmp_path):
    """Hoist either heavy arm, preserving the condition's effects and fallthrough."""
    src = (
        "int f(int n){ /* keep */ switch(n){"
        "case 0: { if(g()) {" + "if(q) w(1);" * 5 + "} else {w(2);} break; }"
        "case 1: { if(g()){w(3);} else {" + "if(k) w(4);" * 5 + "}} break;"
        "case 2: if(g()){w(5);} else {w(6);} /* fall through */"
        "default: w(7); break;} return k;}"
    )
    got = steady(tmp_path, src, "w(f(p))")
    body = got.split("/* keep */", 1)[1].split("return k;", 1)[0]
    assert "if (!(g()))" in body
    assert body.count("else") == 1
    assert "/* fall through */" in body
    assert "f_part" not in body


def test_preprocessor_and_label_boundaries(cc):
    """An invocation in a case body cannot travel with neighboring literal code."""
    src = (
        "#define READ(x) w(x)\nvoid f(int n){ /* keep */switch(n){case 1:"
        + "if(n) { READ(n); }" * 14
        + "break;default: w(0);}}"
    )
    unit = cc.unit(src)
    with passes.profile() as stats:
        out = c.reduce_unit(unit)
    assert stats["partition"]["macro_rejections"]
    assert out == unit.text.decode()
