import gzip

import pandas as pd
import pytest

from attackpath.data.lanl import DAY, LanlConfig, load, read_redteam, reconstruct_chains, save
from attackpath.graph.builder import build_from_tables

# red team: launch from C1, reach C2 then C3 (a 2-hop chain), and C4 directly from C1
REDTEAM = [
    (3 * DAY + 100, "U9@DOM1", "C1", "C2"),
    (3 * DAY + 900, "U9@DOM1", "C2", "C3"),
    (3 * DAY + 950, "U9@DOM1", "C1", "C4"),
    (3 * DAY + 999, "U7@DOM1", "C1", "C5"),  # not in auth.txt: must be added back
]


def auth_line(t, user, src, dst, orient="LogOn", result="Success"):
    return f"{t},{user},{user},{src},{dst},Kerberos,Network,{orient},{result}"


@pytest.fixture()
def lanl_files(tmp_path):
    lines = []
    for day in range(6):
        for h in range(0, 24, 2):
            t = day * DAY + h * 3600
            lines.append(auth_line(t, "U1@DOM1", "C1", "C10"))  # C10: popular hub
            lines.append(auth_line(t + 1, "U2@DOM1", "C2", "C10"))
            lines.append(auth_line(t + 2, "U3@DOM1", "C3", "C10"))
            lines.append(auth_line(t + 3, "U4@DOM1", "C11", "C12"))  # never touches the red team
            lines.append(auth_line(t + 4, "C1$@DOM1", "C1", "C10"))  # machine account
            lines.append(auth_line(t + 5, "U1@DOM1", "C1", "C10", orient="LogOff"))
            lines.append(auth_line(t + 6, "U1@DOM1", "C1", "C10", result="Fail"))
            lines.append(auth_line(t + 7, "U1@DOM1", "?", "C10"))
    lines += [auth_line(*r) for r in REDTEAM[:3]]
    lines.sort(key=lambda s: int(s.split(",")[0]))
    auth = tmp_path / "auth.txt.gz"
    with gzip.open(auth, "wt") as f:
        f.write("\n".join(lines) + "\n")
    rt = tmp_path / "redteam.txt.gz"
    with gzip.open(rt, "wt") as f:
        f.write("\n".join(",".join(map(str, r)) for r in REDTEAM) + "\n")
    return auth, rt


def test_reconstruct_chains():
    rt = pd.DataFrame(REDTEAM, columns=["time", "user", "src", "dst"])
    hops, chains = reconstruct_chains(rt)
    assert hops["step"].tolist() == [1, 2, 1, 1]
    assert chains.iloc[0]["path"] == ["C1", "C2", "C3"]
    assert sorted(chains["n_steps"]) == [1, 1, 2]


def test_load_filters_labels_and_rebases(lanl_files, tmp_path):
    auth, rt = lanl_files
    cfg = LanlConfig(auth=str(auth), redteam=str(rt), out=str(tmp_path / "out"), policy="legacy",
                     warmup_days=1, tail_days=1, max_computers=6, n_critical=1, block_mb=1)
    events, nodes, chains, stats = load(cfg, verbose=False)

    # slice is day 2 .. day 4, rebased to start at 0
    assert events["time"].min() >= 0 and events["time"].max() <= 2 * DAY + 999
    assert stats["time_offset"] == 2 * DAY + 100
    # only successful LogOn by humans with known machines
    assert not events["user"].astype(str).str.contains(r"\$").any()
    assert "?" not in set(events["src"].astype(str))
    # red-team machines + C10 (busiest partner) kept; C11/C12 dropped by the cap
    comps = set(nodes.loc[nodes.kind == "computer", "node"])
    assert {"C1", "C2", "C3", "C4", "C5"} <= comps and "C11" not in comps
    # every red-team login is labelled, the missing one was added back
    atk = events[events.is_attack]
    assert len(atk) == 4 and stats["redteam_logins_added"] == 1
    assert atk.sort_values("time")["attack_step"].tolist() == [1, 2, 1, 1]
    assert nodes.loc[nodes.is_critical, "node"].tolist() == ["C10"]
    assert stats["paths_with_2plus_hops"] == 1

    # output works with the existing graph builder
    save(events, nodes, chains, stats, cfg)
    out = tmp_path / "out"
    g = build_from_tables(pd.read_parquet(out / "events.parquet"), pd.read_parquet(out / "nodes.parquet"), verbose=False)
    assert len(g) == 1 and g[0].num_computers == len(comps)
    assert bool(g[0].c2c.attack.any())


def test_read_redteam_sorted(lanl_files):
    _, rt = lanl_files
    assert read_redteam(rt)["time"].is_monotonic_increasing


def test_model_slice_default_policy_keeps_machine_accounts(lanl_files, tmp_path):
    auth, rt = lanl_files
    cfg = LanlConfig(auth=str(auth), redteam=str(rt), out=str(tmp_path / "out"),
                     warmup_days=1, tail_days=1, max_computers=6, n_critical=1, block_mb=1)
    assert cfg.policy == "larroche"
    events, *_ = load(cfg, verbose=False)
    assert events["user"].astype(str).str.contains(r"\$").any()
    assert (events["src"].astype(str) != events["dst"].astype(str)).all()  # remote only
