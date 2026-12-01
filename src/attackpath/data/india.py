"""Re-skin the synthetic networks as an Indian company.

This is SYNTHETIC data, not real logs. It takes the output of `attackpath.data.synthetic`
and renames things so a demo reads like an Indian enterprise:

    machines   BLR-WS-014, PUN-WS-031, MUM-DB-01, MUM-DC-01 ...   (site-role-number)
    users      priya.sharma, rohan.iyer, svc-payments ...
    sites      Bengaluru, Pune, Hyderabad, Gurugram, Chennai; servers sit in the Mumbai data centre

Only names change (plus a new `site` column on nodes). Events, timing, attack paths and
labels keep exactly the same structure, so the graph builder, model and app work unchanged.

Run:
    python -m attackpath.data.india --in data/synthetic --out data/synthetic_india
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

OFFICES = {"BLR": "Bengaluru", "PUN": "Pune", "HYD": "Hyderabad", "GGN": "Gurugram", "MAA": "Chennai"}
OFFICE_WEIGHTS = [0.32, 0.22, 0.20, 0.14, 0.12]
DATACENTRE = ("MUM", "Mumbai")

ROLE_CODE = {
    "workstation": "WS",
    "file_server": "FS",
    "mail_server": "MAIL",
    "app_server": "APP",
    "web_server": "WEB",
    "print_server": "PRN",
    "domain_controller": "DC",
    "database": "DB",
}

FIRST = [
    "aarav", "aditi", "ananya", "arjun", "deepak", "divya", "gaurav", "isha", "karthik", "kavya",
    "lakshmi", "manish", "meera", "neha", "nikhil", "pooja", "pranav", "priya", "rahul", "riya",
    "rohan", "sandeep", "sanjay", "shreya", "sneha", "suresh", "tanvi", "varun", "vikram", "yash",
    "harini", "imran", "farah", "gurpreet", "jasleen", "abhishek", "swati", "ritesh", "nandini", "tarun",
]
LAST = [
    "sharma", "iyer", "reddy", "patel", "nair", "gupta", "singh", "menon", "joshi", "kulkarni",
    "rao", "mehta", "bose", "khan", "das", "verma", "pillai", "chopra", "bhatt", "naidu",
    "agarwal", "desai", "ghosh", "malhotra", "krishnan", "saxena", "thakur", "shetty", "banerjee", "kapoor",
]
SERVICES = ["payments", "billing", "etl", "backup", "reports", "crm", "sync", "scheduler", "monitor", "gateway"]


def _user_names(rng: np.random.Generator, users: dict[str, str]) -> dict[str, str]:
    """Unique readable names; service accounts get svc-* names."""
    combos = [f"{f}.{l}" for f in FIRST for l in LAST]
    pool = iter(rng.permutation(combos).tolist())
    svc = iter(rng.permutation(SERVICES).tolist())
    out: dict[str, str] = {}
    used_svc = 0
    for u, kind in users.items():
        if kind == "service":
            name = next(svc, None)
            out[u] = f"svc-{name}" if name else f"svc-{used_svc:02d}"
            used_svc += 1
        else:
            out[u] = next(pool)
    return out


def rename_graph(rng: np.random.Generator, nodes: pd.DataFrame):
    """Return (machine_map, user_map, site_of_new_machine_name) for one graph."""
    comps = nodes[nodes["kind"] == "computer"]
    users = dict(zip(nodes.loc[nodes["kind"] == "user", "node"], nodes.loc[nodes["kind"] == "user", "role"]))

    codes = list(OFFICES)
    cmap: dict[str, str] = {}
    site: dict[str, str] = {}
    counters: dict[tuple[str, str], int] = {}
    for old, role in zip(comps["node"], comps["role"]):
        if role == "workstation":
            sc = str(rng.choice(codes, p=OFFICE_WEIGHTS))
            sname = OFFICES[sc]
        else:
            sc, sname = DATACENTRE
        rc = ROLE_CODE.get(role, role.upper()[:4])
        counters[(sc, rc)] = counters.get((sc, rc), 0) + 1
        width = 3 if role == "workstation" else 2
        new = f"{sc}-{rc}-{counters[(sc, rc)]:0{width}d}"
        cmap[old] = new
        site[new] = sname
    return cmap, _user_names(rng, users), site


def reskin(events: pd.DataFrame, nodes: pd.DataFrame, attacks: pd.DataFrame, seed: int = 42):
    ev, nd, at = [], [], []
    for gid in sorted(nodes["graph_id"].unique()):
        rng = np.random.default_rng([seed, int(gid), 7])
        n = nodes[nodes["graph_id"] == gid].copy()
        e = events[events["graph_id"] == gid].copy()
        a = attacks[attacks["graph_id"] == gid].copy()
        cmap, umap, site = rename_graph(rng, n)
        allmap = {**cmap, **umap}

        n["site"] = n["node"].map(lambda x: site.get(cmap.get(x, ""), ""))
        n["node"] = n["node"].map(allmap)
        e["user"] = e["user"].map(umap)
        e["src"] = e["src"].map(cmap)
        e["dst"] = e["dst"].map(cmap)
        a["entry"] = a["entry"].map(cmap)
        a["target"] = a["target"].map(cmap)
        a["victim_user"] = a["victim_user"].map(umap)
        a["path"] = a["path"].map(lambda p: [cmap[x] for x in p])
        ev.append(e), nd.append(n), at.append(a)
    return (pd.concat(ev, ignore_index=True), pd.concat(nd, ignore_index=True),
            pd.concat(at, ignore_index=True))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--in", dest="src", default="data/synthetic")
    p.add_argument("--out", default="data/synthetic_india")
    p.add_argument("--seed", type=int, default=42)
    args = p.parse_args()

    src, out = Path(args.src), Path(args.out)
    events = pd.read_parquet(src / "events.parquet")
    nodes = pd.read_parquet(src / "nodes.parquet")
    attacks = pd.read_parquet(src / "attacks.parquet")
    e, n, a = reskin(events, nodes, attacks, args.seed)

    out.mkdir(parents=True, exist_ok=True)
    e.to_parquet(out / "events.parquet", index=False)
    n.to_parquet(out / "nodes.parquet", index=False)
    a.to_parquet(out / "attacks.parquet", index=False)
    cfg = json.loads((src / "config.json").read_text()) if (src / "config.json").exists() else {}
    cfg["profile"] = "india (synthetic, renamed)"
    (out / "config.json").write_text(json.dumps(cfg, indent=2))
    print(f"wrote {len(e):,} events, {n['graph_id'].nunique()} graphs -> {out}")
    print(a[["graph_id", "entry", "target", "target_role", "n_steps"]].head(3).to_string(index=False))


if __name__ == "__main__":
    main()
