"""Definite assignments on shared control-flow paths."""

import pytest

from wayward_eagle.c import stmt


@pytest.mark.parametrize(
    "source,missing",
    [
        ("if(p){v1=p;v2=q;}else{v1=q;} w(v1); w(v2);", {"v2"}),
        ("v1=p; L1:; w(v1); v2=q; w(v2);", {"v1"}),
        ("for(v1=p;v1;v1=v2){w(v1);}", {"v2"}),
        ("do {v2=q;} while(v2); w(v1);", {"v1"}),
        ("switch(p){case 1:v1=p;break;default:v1=v2;} w(v1);", {"v2"}),
        ("if(p){v1=q;}else{return;} w(v1);", set()),
    ],
)
def test_unassigned(cc, source, missing):
    """Each path can define a different subset of the locals."""
    assert stmt.unassigned(cc.items(source), ["v1", "v2"]) == missing
