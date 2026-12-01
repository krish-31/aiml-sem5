import pandas as pd

from attackpath.data.synthetic import SyntheticConfig, generate
from attackpath.data.india import reskin


def test_reskin_preserves_structure():
    cfg = SyntheticConfig(n_graphs=2, days=5, min_workstations=10, max_workstations=15)
    ev, nd, at = generate(cfg, verbose=False)
    e2, n2, a2 = reskin(ev, nd, at)
    assert len(e2) == len(ev) and e2["is_attack"].sum() == ev["is_attack"].sum()
    assert not e2[["user", "src", "dst"]].isna().any().any()
    assert (a2["n_steps"] == at["n_steps"]).all()
    known = set(n2["node"])
    assert all(x in known for p in a2["path"] for x in p)
    assert n2[n2.kind == "computer"]["node"].str.match(r"^[A-Z]{3}-[A-Z]+-\d+$").all()
