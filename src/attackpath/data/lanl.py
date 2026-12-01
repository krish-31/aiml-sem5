"""Load the LANL "Comprehensive, Multi-Source Cyber-Security Events" dataset.

Download from https://csr.lanl.gov/data/cyber1/ and put the files in data/raw/lanl/:

    auth.txt.gz      ~1.65 B logins, 58 days, no header:
                     time, src_user@domain, dst_user@domain, src_computer, dst_computer,
                     auth_type, logon_type, auth_orientation, success/failure
    redteam.txt.gz   749 red-team logins, no header:
                     time, user@domain, src_computer, dst_computer

The full auth file is far too big for 8 GB of RAM, and the model keeps a dense
computer x computer history, so the loader keeps a slice:

    time:      the red-team period, plus a warm-up before and a tail after
    machines:  every machine the red team touched, plus the machines that talk to
               them most (capped by --max-computers)
    logins:    successful LogOn events by human accounts (machine accounts "C123$"
               and ANONYMOUS LOGON are dropped by default)

The file is sorted by time, so reading skips everything before the slice and stops
right after it. It takes two passes: one to pick the machines, one to keep the logins.

Output (same common format as data/synthetic, graph_id = 0, time rebased to start at 0):

    events.parquet   graph_id, time, user, src, dst, attack_step, is_attack
    nodes.parquet    graph_id, node, kind, role, is_critical
    chains.parquet   red-team paths rebuilt by chaining hops (A->B then B->C gives A->B->C)
    config.json      settings, time offset, counts

LANL labels single red-team logins, not whole attack paths. `reconstruct_chains`
rebuilds paths from the order in which machines were first reached. It is a
best guess and is reported separately from the synthetic ground truth.

Run:
    python -m attackpath.data.lanl --chains-only            # quick: only analyse redteam.txt.gz
    python -m attackpath.data.lanl                          # full extraction -> data/lanl
"""

from __future__ import annotations

import argparse
import json
import time as clock
from collections import Counter
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv

DAY = 86_400

AUTH_COLS = [
    "time", "src_user", "dst_user", "src", "dst", "auth_type", "logon_type", "orientation", "result",
]
REDTEAM_COLS = ["time", "user", "src", "dst"]


@dataclass
class LanlConfig:
    auth: str = "data/raw/lanl/auth.txt.gz"
    redteam: str = "data/raw/lanl/redteam.txt.gz"
    out: str = "data/lanl"
    warmup_days: float = 2.0  # normal activity kept before the first red-team login
    tail_days: float = 1.0  # kept after the last red-team login
    start_day: float | None = None  # override the time slice (days from the start of the dataset)
    end_day: float | None = None
    max_computers: int = 1500
    humans_only: bool = True  # drop machine accounts and ANONYMOUS LOGON
    n_critical: int = 10  # mark the machines most users log on to as critical (no roles in LANL)
    critical: tuple[str, ...] = ()  # or name them yourself
    block_mb: int = 64


# ------------------------------------------------------------------------------ red team


def read_redteam(path: str | Path) -> pd.DataFrame:
    rt = pd.read_csv(path, header=None, names=REDTEAM_COLS, dtype={"time": "int64"})
    rt["user"] = rt["user"].str.strip()
    return rt.sort_values("time", kind="stable").reset_index(drop=True)


def reconstruct_chains(rt: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Rebuild attack paths from red-team logins.

    A machine counts as compromised from the first time the red team logs on to it.
    A machine that only ever appears as a source is a launch point (depth 0).
    Each newly reached machine's parent is the machine it was first reached from.

    Returns
      hops:   one row per red-team login, with `step` = hop number along its chain
      chains: one row per root-to-leaf path in the compromise tree
    """
    reached: dict[str, dict] = {}
    steps = []
    for t, user, s, d in rt[REDTEAM_COLS].itertuples(index=False):
        if s not in reached:
            reached[s] = {"time": t, "parent": None, "depth": 0, "user": None}
        step = reached[s]["depth"] + 1
        if d not in reached:
            reached[d] = {"time": t, "parent": s, "depth": step, "user": user}
        steps.append(step)
    hops = rt.assign(step=steps)

    children = Counter(v["parent"] for v in reached.values() if v["parent"] is not None)
    rows = []
    for node, info in reached.items():
        if info["parent"] is None or children[node]:
            continue  # only leaves start a path
        path = [node]
        while reached[path[-1]]["parent"] is not None:
            path.append(reached[path[-1]]["parent"])
        path.reverse()
        rows.append(
            {
                "entry": path[0],
                "target": node,
                "path": path,
                "n_steps": len(path) - 1,
                "victim_user": info["user"],
                "start_time": int(reached[path[1]]["time"]),
                "end_time": int(info["time"]),
            }
        )
    chains = pd.DataFrame(rows, columns=["entry", "target", "path", "n_steps", "victim_user", "start_time", "end_time"])
    return hops, chains.sort_values(["n_steps", "start_time"], ascending=[False, True]).reset_index(drop=True)


def chain_summary(rt: pd.DataFrame, hops: pd.DataFrame, chains: pd.DataFrame) -> dict:
    roots = sorted(set(rt["src"]) - set(rt["dst"]))
    return {
        "redteam_logins": len(rt),
        "time_span_days": [round(rt["time"].min() / DAY, 2), round(rt["time"].max() / DAY, 2)],
        "users": int(rt["user"].nunique()),
        "launch_machines": roots,
        "machines_reached": int(rt["dst"].nunique()),
        "hops_by_step": {int(k): int(v) for k, v in hops["step"].value_counts().sort_index().items()},
        "paths": len(chains),
        "paths_by_length": {int(k): int(v) for k, v in chains["n_steps"].value_counts().sort_index().items()},
        "paths_with_2plus_hops": int((chains["n_steps"] >= 2).sum()),
    }


# ------------------------------------------------------------------------------ auth stream


def stream_auth(cfg: LanlConfig, start: int, end: int) -> Iterator[pd.DataFrame]:
    """Yield filtered logins with start <= time <= end, one block at a time."""
    read = pacsv.ReadOptions(column_names=AUTH_COLS, block_size=cfg.block_mb << 20)
    convert = pacsv.ConvertOptions(
        column_types={"time": pa.int64(), **{c: pa.string() for c in AUTH_COLS[1:]}},
        include_columns=["time", "src_user", "src", "dst", "orientation", "result"],
    )
    with pacsv.open_csv(pa.input_stream(cfg.auth, compression="detect"), read_options=read, convert_options=convert) as reader:
        for batch in reader:
            t = batch.column("time")
            if pc.max(t).as_py() < start:
                continue
            if pc.min(t).as_py() > end:
                break
            user = batch.column("src_user")
            keep = pc.and_(pc.greater_equal(t, start), pc.less_equal(t, end))
            keep = pc.and_(keep, pc.equal(batch.column("result"), "Success"))
            keep = pc.and_(keep, pc.equal(batch.column("orientation"), "LogOn"))
            keep = pc.and_(keep, pc.not_equal(batch.column("src"), "?"))
            keep = pc.and_(keep, pc.not_equal(batch.column("dst"), "?"))
            if cfg.humans_only:
                keep = pc.and_(keep, pc.invert(pc.match_substring(user, "$@")))
                keep = pc.and_(keep, pc.invert(pc.starts_with(user, "ANONYMOUS")))
            b = batch.filter(keep).select(["time", "src_user", "src", "dst"])
            if b.num_rows:
                yield b.to_pandas().rename(columns={"src_user": "user"})


def pick_computers(cfg: LanlConfig, seeds: set[str], start: int, end: int) -> list[str]:
    """Pass 1: the red-team machines plus the machines that talk to them most."""
    traffic: Counter = Counter()
    for df in stream_auth(cfg, start, end):
        remote = df[df["src"] != df["dst"]]
        a, b = remote["src"].isin(seeds), remote["dst"].isin(seeds)
        traffic.update(remote.loc[a & ~b, "dst"].value_counts().to_dict())
        traffic.update(remote.loc[b & ~a, "src"].value_counts().to_dict())
    room = max(0, cfg.max_computers - len(seeds))
    return sorted(seeds) + [c for c, _ in traffic.most_common(room)]


def extract_events(cfg: LanlConfig, computers: list[str], start: int, end: int) -> pd.DataFrame:
    """Pass 2: every login between the chosen machines, stored compactly as categories."""
    c_idx = {c: i for i, c in enumerate(computers)}
    u_idx: dict[str, int] = {}
    parts = []
    for df in stream_auth(cfg, start, end):
        s, d = df["src"].map(c_idx), df["dst"].map(c_idx)
        m = (s.notna() & d.notna()).to_numpy()
        if not m.any():
            continue
        users = df["user"].to_numpy()[m]
        u = np.fromiter((u_idx.setdefault(x, len(u_idx)) for x in users), dtype=np.int32, count=len(users))
        parts.append((df["time"].to_numpy()[m], u, s.to_numpy()[m].astype(np.int32), d.to_numpy()[m].astype(np.int32)))
    if not parts:
        raise ValueError("no logins found between the chosen machines in this time slice")
    t, u, s, d = (np.concatenate(x) for x in zip(*parts))
    users = list(u_idx)
    return pd.DataFrame(
        {
            "time": t,
            "user": pd.Categorical.from_codes(u, categories=users),
            "src": pd.Categorical.from_codes(s, categories=computers),
            "dst": pd.Categorical.from_codes(d, categories=computers),
        }
    )


# ------------------------------------------------------------------------------ labelling


def label_events(events: pd.DataFrame, hops: pd.DataFrame) -> tuple[pd.DataFrame, int]:
    """Mark the logins that match a red-team login. Red-team logins missing from the
    filtered auth slice are added, so every label survives. Returns (events, n_added)."""
    key = ["time", "user", "src", "dst"]
    rt = hops[key + ["step"]].drop_duplicates(key).reset_index(drop=True)
    ev = events.copy()
    ev["is_attack"] = False
    ev["attack_step"] = np.int64(0)

    # only logins at a red-team timestamp can match; compare those as plain strings
    cand = ev.loc[ev["time"].isin(rt["time"]), key].astype({"user": str, "src": str, "dst": str})
    hit = cand.reset_index().merge(rt, on=key, how="inner")
    ev.loc[hit["index"], "is_attack"] = True
    ev.loc[hit["index"], "attack_step"] = hit["step"].to_numpy()

    found = set(map(tuple, hit[key].to_numpy().tolist()))
    missing = rt[[tuple(r) not in found for r in rt[key].to_numpy().tolist()]]
    if len(missing):
        extra = missing.rename(columns={"step": "attack_step"}).assign(is_attack=True)
        for col in ("user", "src", "dst"):
            new = sorted(set(extra[col]) - set(ev[col].cat.categories))
            ev[col] = ev[col].cat.add_categories(new)
            extra[col] = pd.Categorical(extra[col], categories=ev[col].cat.categories)
        ev = pd.concat([ev, extra[ev.columns]], ignore_index=True)
    ev = ev.sort_values("time", kind="stable").reset_index(drop=True)
    return ev, len(missing)


def build_nodes(events: pd.DataFrame, cfg: LanlConfig, redteam_machines: set[str]) -> pd.DataFrame:
    computers = sorted(set(events["src"]) | set(events["dst"]))
    critical = set(cfg.critical)
    if not critical:
        # LANL has no machine roles; the machines most users log on to behave like domain controllers
        popular = events.groupby("dst", observed=True)["user"].nunique().sort_values(ascending=False)
        critical = set(popular.index[: cfg.n_critical])
    rows = [
        {
            "node": c,
            "kind": "computer",
            "role": "hub" if c in critical else ("redteam_touched" if c in redteam_machines else "unknown"),
            "is_critical": c in critical,
        }
        for c in computers
    ]
    rows += [{"node": u, "kind": "user", "role": "unknown", "is_critical": False} for u in sorted(set(events["user"]))]
    return pd.DataFrame(rows).assign(graph_id=0)[["graph_id", "node", "kind", "role", "is_critical"]]


# ------------------------------------------------------------------------------ main


def time_slice(cfg: LanlConfig, rt: pd.DataFrame) -> tuple[int, int]:
    start = int(cfg.start_day * DAY) if cfg.start_day is not None else max(0, int(rt["time"].min() - cfg.warmup_days * DAY))
    end = int(cfg.end_day * DAY) if cfg.end_day is not None else int(rt["time"].max() + cfg.tail_days * DAY)
    if end <= start:
        raise ValueError(f"empty time slice: start {start} >= end {end}")
    return start, end


def load(cfg: LanlConfig, verbose: bool = True) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, dict]:
    say = print if verbose else (lambda *a, **k: None)
    rt = read_redteam(cfg.redteam)
    start, end = time_slice(cfg, rt)
    rt = rt[(rt["time"] >= start) & (rt["time"] <= end)]
    hops, chains = reconstruct_chains(rt)
    seeds = set(rt["src"]) | set(rt["dst"])
    say(f"red team: {len(rt)} logins, {len(seeds)} machines, {len(chains)} rebuilt paths")
    say(f"time slice: day {start / DAY:.2f} to {end / DAY:.2f}")

    tic = clock.time()
    computers = pick_computers(cfg, seeds, start, end)
    say(f"pass 1: kept {len(computers)} machines ({clock.time() - tic:.0f}s)")
    tic = clock.time()
    events = extract_events(cfg, computers, start, end)
    say(f"pass 2: {len(events):,} logins ({clock.time() - tic:.0f}s)")

    events, n_added = label_events(events, hops)
    nodes = build_nodes(events, cfg, seeds)
    # rebase time so the slice starts at 0, like the synthetic data
    events["time"] -= start
    chains = chains.assign(graph_id=0, start_time=chains["start_time"] - start, end_time=chains["end_time"] - start)
    events.insert(0, "graph_id", 0)
    for col in ("user", "src", "dst"):
        events[col] = events[col].astype("category")

    stats = {
        **chain_summary(rt, hops, chains),
        "time_offset": start,
        "slice_days": round((end - start) / DAY, 2),
        "events": len(events),
        "attack_events": int(events["is_attack"].sum()),
        "redteam_logins_added": n_added,
        "computers": int((nodes["kind"] == "computer").sum()),
        "users": int((nodes["kind"] == "user").sum()),
        "critical": nodes.loc[nodes["is_critical"], "node"].tolist(),
    }
    return events, nodes, chains, stats


def save(events, nodes, chains, stats, cfg: LanlConfig) -> None:
    out = Path(cfg.out)
    out.mkdir(parents=True, exist_ok=True)
    events.to_parquet(out / "events.parquet", index=False)
    nodes.to_parquet(out / "nodes.parquet", index=False)
    chains.to_parquet(out / "chains.parquet", index=False)
    (out / "config.json").write_text(json.dumps({"config": asdict(cfg), "stats": stats}, indent=2))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    d = LanlConfig()
    p.add_argument("--auth", default=d.auth)
    p.add_argument("--redteam", default=d.redteam)
    p.add_argument("--out", default=d.out)
    p.add_argument("--warmup-days", type=float, default=d.warmup_days)
    p.add_argument("--tail-days", type=float, default=d.tail_days)
    p.add_argument("--start-day", type=float, default=None)
    p.add_argument("--end-day", type=float, default=None)
    p.add_argument("--max-computers", type=int, default=d.max_computers)
    p.add_argument("--include-machine-accounts", action="store_true")
    p.add_argument("--n-critical", type=int, default=d.n_critical)
    p.add_argument("--critical", default="", help="comma-separated machines to mark critical (overrides --n-critical)")
    p.add_argument("--chains-only", action="store_true", help="only analyse redteam.txt.gz (seconds, no auth file needed)")
    a = p.parse_args()

    if a.chains_only:
        rt = read_redteam(a.redteam)
        hops, chains = reconstruct_chains(rt)
        print(json.dumps(chain_summary(rt, hops, chains), indent=2))
        print("\nlongest rebuilt paths:")
        print(chains.head(10)[["path", "n_steps", "victim_user"]].to_string(index=False))
        return

    cfg = LanlConfig(
        auth=a.auth, redteam=a.redteam, out=a.out, warmup_days=a.warmup_days, tail_days=a.tail_days,
        start_day=a.start_day, end_day=a.end_day, max_computers=a.max_computers,
        humans_only=not a.include_machine_accounts, n_critical=a.n_critical,
        critical=tuple(c for c in a.critical.split(",") if c),
    )
    events, nodes, chains, stats = load(cfg)
    save(events, nodes, chains, stats, cfg)
    print(json.dumps(stats, indent=2))
    print(f"saved -> {cfg.out}")


if __name__ == "__main__":
    main()
