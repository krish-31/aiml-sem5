"""Load the LANL "Comprehensive, Multi-Source Cyber-Security Events" dataset.

Download from https://csr.lanl.gov/data/cyber1/ into $LATERALIS_DATA/raw/lanl/:

    auth.txt.gz      ~1.65 B logins, 58 days, no header:
                     time, src_user@domain, dst_user@domain, src_computer, dst_computer,
                     auth_type, logon_type, auth_orientation, success/failure
    redteam.txt.gz   749 red-team logins, no header:
                     time, user@domain, src_computer, dst_computer

Two modes.

1. Pipeline (default): stream auth.txt.gz block by block, filter it, label red-team
   events, and write the common event schema (data/schema.py) as one Parquet file per
   day, then aggregate 60/30/15-min snapshots (data/aggregate.py):

       $LATERALIS_DATA/processed/lanl/auth/day=000.parquet ...
       $LATERALIS_DATA/snapshots/lanl/auth_60min.parquet, auth_30min.parquet, auth_15min.parquet
       results/data_stats_lanl.json   counts per filter step, nodes, time span, peak RAM

   Filter policies (--policy):
       larroche (default)  the fair protocol from Larroche (ANUBIS '26): remote LogOn events
                           (src != dst), machine and built-in accounts kept, failures kept,
                           no NTLM-only filter, no benign downsampling
       legacy              the Phase 0 behaviour: successful LogOn by human accounts only
                           (local logons kept)
   Both drop events whose src or dst computer is unknown ("?"); that step is logged too.
   Red-team events are counted after every step, so the stats show exactly where events
   are lost. Larroche reports 702 malicious events; the stats confirm or refute that.

2. Model slice (--model-slice): the smaller extract the current GNN trains on. It keeps
   the red-team period plus a warm-up, and only the red-team machines and their busiest
   partners (capped by --max-computers), because the model keeps a dense
   computer x computer history. Output: events/nodes/chains Parquet + config.json in the
   synthetic-data format.

LANL labels single red-team logins, not whole attack paths. `reconstruct_chains`
rebuilds paths from the order in which machines were first reached. It is a best guess
and is reported separately from the synthetic ground truth.

Run:
    export LATERALIS_DATA=~/lateralis-data
    python -m attackpath.data.lanl --chains-only     # seconds: analyse redteam.txt.gz only
    python -m attackpath.data.lanl --dev-subset      # days 0-30 (every red-team event), faster
    python -m attackpath.data.lanl                   # all 58 days
    python -m attackpath.data.lanl --model-slice     # model training extract
"""

from __future__ import annotations

import argparse
import json
import resource
import sys
import time as clock
from collections import Counter
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv
import pyarrow.parquet as pq

from attackpath.data import aggregate as agg
from attackpath.data.location import processed_dir, raw_dir, snapshots_dir
from attackpath.data.schema import (
    AUTHENTICATION,
    EVENT_SCHEMA,
    LOGOFF,
    LOGON,
    OTHER,
    STATUS_FAILURE,
    STATUS_SUCCESS,
    STATUS_UNKNOWN,
    validate,
)

DAY = 86_400
DEV_SUBSET_DAYS = (0.0, 30.0)  # roadmap: days 1-30 contain every red-team event (checked in the stats)
ROOT = Path(__file__).resolve().parents[3]
STATS_FILE = ROOT / "results" / "data_stats_lanl.json"
LARROCHE_REFERENCE = {  # Larroche, ANUBIS '26 (arXiv 2607.29390): for comparison, not used in any computation
    "nodes": 16_159,
    "events": 369_569_626,
    "malicious_events": 702,
}

AUTH_COLS = [
    "time", "src_user", "dst_user", "src", "dst", "auth_type", "logon_type", "orientation", "result",
]
REDTEAM_COLS = ["time", "user", "src", "dst"]
RT_KEY = ["time", "user", "src", "dst"]


# ------------------------------------------------------------------------------ filter policy


@dataclass(frozen=True)
class FilterPolicy:
    name: str
    logon_only: bool = True  # orientation == LogOn (drops LogOff, TGS, TGT, AuthMap)
    remote_only: bool = True  # src != dst
    success_only: bool = False
    known_hosts: bool = True  # drop src or dst == "?"
    humans_only: bool = False  # drop machine accounts (C123$@DOM) and ANONYMOUS LOGON


POLICIES = {
    "larroche": FilterPolicy("larroche"),
    "legacy": FilterPolicy("legacy", remote_only=False, success_only=True, humans_only=True),
}


def policy_steps(batch: pa.RecordBatch | pa.Table, policy: FilterPolicy) -> list[tuple[str, pa.Array]]:
    """Cumulative keep-masks, one per enabled filter step, in the order applied."""
    steps: list[tuple[str, pa.Array]] = []
    keep = pa.array(np.ones(batch.num_rows, dtype=bool))

    def add(name: str, mask) -> None:
        nonlocal keep
        keep = pc.and_(keep, pc.fill_null(mask, False))
        steps.append((name, keep))

    if policy.logon_only:
        add("logon", pc.equal(batch.column("orientation"), "LogOn"))
    if policy.remote_only:
        add("remote", pc.not_equal(batch.column("src"), batch.column("dst")))
    if policy.success_only:
        add("success", pc.equal(batch.column("result"), "Success"))
    if policy.known_hosts:
        add("known_hosts", pc.and_(pc.not_equal(batch.column("src"), "?"), pc.not_equal(batch.column("dst"), "?")))
    if policy.humans_only:
        user = batch.column("src_user")
        add("humans", pc.invert(pc.or_(pc.match_substring(user, "$@"), pc.starts_with(user, "ANONYMOUS"))))
    if not steps:
        steps.append(("none", keep))
    return steps


# ------------------------------------------------------------------------------ red team


def read_redteam(path: str | Path) -> pd.DataFrame:
    rt = pd.read_csv(path, header=None, names=REDTEAM_COLS, dtype={"time": "int64"})
    for c in ("user", "src", "dst"):
        rt[c] = rt[c].astype(str).str.strip()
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
    if rt.empty:
        return {"redteam_logins": 0, "paths": 0}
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


def auth_blocks(path: str | Path, start: int, end: int | None, block_mb: int, columns: list[str]) -> Iterator[pa.RecordBatch]:
    """Stream auth.txt(.gz) block by block, skipping blocks wholly before `start` and
    stopping after the first block wholly at or past `end`. The file is sorted by time,
    so this never reads more than one block outside the slice; callers still mask rows."""
    read = pacsv.ReadOptions(column_names=AUTH_COLS, block_size=block_mb << 20)
    convert = pacsv.ConvertOptions(
        column_types={"time": pa.int64(), **{c: pa.string() for c in AUTH_COLS[1:]}},
        include_columns=columns,
    )
    with pacsv.open_csv(pa.input_stream(str(path), compression="detect"), read_options=read, convert_options=convert) as reader:
        for batch in reader:
            if batch.num_rows == 0:
                continue
            t = batch.column("time")
            if pc.max(t).as_py() < start:
                continue
            if end is not None and pc.min(t).as_py() >= end:
                break
            yield batch


def stream_auth(cfg: LanlConfig, start: int, end: int) -> Iterator[pd.DataFrame]:
    """Model slice: logins with start <= time <= end that pass cfg.policy, as small DataFrames."""
    policy = POLICIES[cfg.policy]
    cols = ["time", "src_user", "src", "dst", "orientation", "result"]
    for batch in auth_blocks(cfg.auth, start, end + 1, cfg.block_mb, cols):
        t = batch.column("time")
        keep = pc.and_(pc.greater_equal(t, start), pc.less_equal(t, end))
        keep = pc.and_(keep, policy_steps(batch, policy)[-1][1])
        b = batch.filter(keep).select(["time", "src_user", "src", "dst"])
        if b.num_rows:
            yield b.to_pandas().rename(columns={"src_user": "user"})


# ------------------------------------------------------------------------------ pipeline


@dataclass
class PipelineConfig:
    auth: str
    redteam: str
    processed: str  # day files go in <processed>/auth/
    snapshots: str
    stats_out: str = str(STATS_FILE)
    policy: str = "larroche"
    start_day: float = 0.0
    end_day: float | None = None  # None: to the end of the file
    windows_min: tuple[int, ...] = agg.DEFAULT_WINDOWS_MIN
    block_mb: int = 64

    @classmethod
    def from_data_root(cls, **over) -> PipelineConfig:
        raw = raw_dir("lanl")
        return cls(
            auth=str(raw / "auth.txt.gz"),
            redteam=str(raw / "redteam.txt.gz"),
            processed=str(processed_dir("lanl")),
            snapshots=str(snapshots_dir("lanl")),
            **over,
        )


def peak_rss_mb() -> float:
    """Process high-water mark of resident memory so far (MB)."""
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(r / (1 << 20) if sys.platform == "darwin" else r / (1 << 10), 1)


def _null_if_unknown(col: pa.Array) -> pa.Array:
    return pc.if_else(pc.equal(col, "?"), pa.scalar(None, pa.string()), col)


def to_schema(batch: pa.RecordBatch | pa.Table, is_attack: np.ndarray, step: np.ndarray) -> pa.Table:
    """Map raw LANL auth columns onto the common event schema."""
    orient, result = batch.column("orientation"), batch.column("result")
    activity = pc.if_else(pc.equal(orient, "LogOn"), LOGON, pc.if_else(pc.equal(orient, "LogOff"), LOGOFF, OTHER))
    status = pc.if_else(
        pc.equal(result, "Success"), STATUS_SUCCESS, pc.if_else(pc.equal(result, "Fail"), STATUS_FAILURE, STATUS_UNKNOWN)
    )
    n = batch.num_rows
    return pa.table(
        {
            "time": batch.column("time"),
            "class_uid": pa.array(np.full(n, AUTHENTICATION, np.int32)),
            "activity_id": pc.cast(activity, pa.int8()),
            "status_id": pc.cast(status, pa.int8()),
            "user": batch.column("src_user"),
            "dst_user": _null_if_unknown(batch.column("dst_user")),
            "src": batch.column("src"),
            "dst": batch.column("dst"),
            "auth_protocol": _null_if_unknown(batch.column("auth_type")),
            "logon_type": _null_if_unknown(batch.column("logon_type")),
            "is_attack": pa.array(is_attack),
            "attack_step": pa.array(step.astype(np.int16)),
        },
        schema=EVENT_SCHEMA,
    )


class DayWriter:
    """Append rows to one Parquet file per day. Input must be sorted by time."""

    def __init__(self, directory: Path):
        self.dir = directory
        self.dir.mkdir(parents=True, exist_ok=True)
        for old in self.dir.glob("day=*.parquet"):  # stale partitions would corrupt aggregation
            old.unlink()
        self.writers: dict[int, pq.ParquetWriter] = {}
        self.closed_through = -1
        self.rows: Counter = Counter()

    def write(self, table: pa.Table) -> None:
        if table.num_rows == 0:
            return
        days = pc.divide(table.column("time"), pa.scalar(DAY, pa.int64()))
        lo, hi = pc.min(days).as_py(), pc.max(days).as_py()
        if lo <= self.closed_through:
            raise ValueError(f"auth file is not sorted by time: day {lo} seen after day {self.closed_through} was closed")
        for d in list(self.writers):
            if d < lo:
                self.writers.pop(d).close()
                self.closed_through = max(self.closed_through, d)
        for d in range(lo, hi + 1):
            part = table.filter(pc.equal(days, d)) if lo != hi else table
            if part.num_rows == 0:
                continue
            if d not in self.writers:
                self.writers[d] = pq.ParquetWriter(self.dir / f"day={d:03d}.parquet", EVENT_SCHEMA)
            self.writers[d].write_table(part)
            self.rows[d] += part.num_rows

    def close(self) -> list[Path]:
        for w in self.writers.values():
            w.close()
        self.writers.clear()
        return agg.day_files(self.dir) if self.rows else []


def stream_to_days(cfg: PipelineConfig) -> dict:
    """Stage 1: filter + label auth.txt.gz into day-partitioned Parquet. Returns stats."""
    policy = POLICIES[cfg.policy]
    start = int(cfg.start_day * DAY)
    end = int(cfg.end_day * DAY) if cfg.end_day is not None else None

    rt_all = read_redteam(cfg.redteam)
    in_slice = (rt_all["time"] >= start) & ((rt_all["time"] < end) if end is not None else True)
    rt = rt_all[in_slice].reset_index(drop=True)
    hops, chains = reconstruct_chains(rt)
    # several identical red-team lines may exist; count rows, match by key
    rt_keys = hops.groupby(RT_KEY, sort=False).agg(step=("step", "min"), rows=("step", "size")).reset_index()
    rt_times = pa.array(rt_keys["time"].unique(), pa.int64())

    step_names = ["raw"] + [name for name, _ in policy_steps(pa.table({c: pa.array([], pa.string()) for c in AUTH_COLS[1:]}), policy)]
    auth_rows = Counter()
    rt_matched: dict[str, set] = {s: set() for s in step_names}
    attack_rows_written = 0
    users: set[str] = set()
    computers: set[str] = set()
    t_first = t_last = None

    writer = DayWriter(Path(cfg.processed) / "auth")
    try:
        for batch in auth_blocks(cfg.auth, start, end, cfg.block_mb, AUTH_COLS):
            t = batch.column("time")
            window = pc.greater_equal(t, start)
            if end is not None:
                window = pc.and_(window, pc.less(t, end))
            batch = batch.filter(window)
            if batch.num_rows == 0:
                continue
            steps = policy_steps(batch, policy)
            auth_rows["raw"] += batch.num_rows
            for name, mask in steps:
                auth_rows[name] += pc.sum(mask).as_py() or 0

            # red-team matching on the few rows at a red-team timestamp
            is_attack = np.zeros(batch.num_rows, dtype=bool)
            step = np.zeros(batch.num_rows, dtype=np.int16)
            cand = pc.is_in(batch.column("time"), rt_times)
            if pc.any(cand).as_py():
                idx = np.flatnonzero(cand.to_numpy(zero_copy_only=False))
                sub = batch.take(pa.array(idx))
                df = pd.DataFrame(
                    {
                        "row": idx,
                        "time": sub.column("time").to_numpy(),
                        "user": sub.column("src_user").to_pylist(),
                        "src": sub.column("src").to_pylist(),
                        "dst": sub.column("dst").to_pylist(),
                    }
                )
                for name, mask in steps:
                    df[name] = mask.take(pa.array(idx)).to_numpy(zero_copy_only=False)
                hit = df.merge(rt_keys, on=RT_KEY, how="inner")
                for name in step_names:
                    sel = hit if name == "raw" else hit[hit[name]]
                    rt_matched[name].update(map(tuple, sel[RT_KEY].itertuples(index=False, name=None)))
                is_attack[hit["row"].to_numpy()] = True
                step[hit["row"].to_numpy()] = hit["step"].to_numpy()

            final = steps[-1][1]
            out = validate(to_schema(batch.filter(final), is_attack[final.to_numpy(zero_copy_only=False)],
                                     step[final.to_numpy(zero_copy_only=False)]))
            if out.num_rows:
                writer.write(out)
                attack_rows_written += pc.sum(out.column("is_attack")).as_py() or 0
                users.update(pc.unique(out.column("user")).to_pylist())
                computers.update(pc.unique(out.column("src")).to_pylist())
                computers.update(pc.unique(out.column("dst")).to_pylist())
                lo, hi = pc.min(out.column("time")).as_py(), pc.max(out.column("time")).as_py()
                t_first = lo if t_first is None else min(t_first, lo)
                t_last = hi if t_last is None else max(t_last, hi)
    finally:
        files = writer.close()

    rows_of = dict(zip(map(tuple, rt_keys[RT_KEY].itertuples(index=False, name=None)), rt_keys["rows"]))
    final_name = step_names[-1]
    lost = rt_keys[[k not in rt_matched[final_name] for k in rt_keys[RT_KEY].itertuples(index=False, name=None)]]
    return {
        "policy": asdict(policy),
        "slice_days": [cfg.start_day, cfg.end_day],
        "redteam": {
            "file_rows": len(rt_all),
            "file_distinct_events": int(rt_all.drop_duplicates(RT_KEY).shape[0]),
            "rows_in_slice": len(rt),
            "rows_outside_slice": int((~in_slice).sum()),
            "matched_after_step": {
                s: {"rows": int(sum(rows_of[k] for k in rt_matched[s])), "distinct_events": len(rt_matched[s])}
                for s in step_names
            },
            "not_kept_examples": lost.head(10)[RT_KEY].to_dict("records"),
            "chains": chain_summary(rt, hops, chains),
        },
        "auth": {
            "rows_after_step": {s: int(auth_rows[s]) for s in step_names},
            "kept_rows": int(auth_rows[final_name]),
            "attack_rows_kept": int(attack_rows_written),
            "day_files": len(files),
            "rows_per_day": {int(d): int(n) for d, n in sorted(writer.rows.items())},
        },
        "nodes": {"computers": len(computers), "users": len(users), "total": len(computers | users)},
        "time_span": {
            "first": t_first,
            "last": t_last,
            "days": round((t_last - t_first) / DAY, 3) if t_first is not None else 0,
        },
    }


def run_pipeline(cfg: PipelineConfig, verbose: bool = True) -> dict:
    say = print if verbose else (lambda *a, **k: None)
    stats: dict = {"generated_at": clock.strftime("%Y-%m-%dT%H:%M:%S%z"), "config": asdict(cfg)}
    timings, ram = {}, {}

    tic = clock.time()
    say(f"stage 1: stream + filter ({cfg.policy}) -> {cfg.processed}/auth")
    stats.update(stream_to_days(cfg))
    timings["stream_filter"], ram["stream_filter"] = round(clock.time() - tic, 1), peak_rss_mb()
    m = stats["redteam"]["matched_after_step"]
    say("  red-team events kept after each step: " + ", ".join(f"{k}={v['rows']}" for k, v in m.items()))
    say(f"  auth rows kept: {stats['auth']['kept_rows']:,}  ({timings['stream_filter']}s, peak {ram['stream_filter']} MB)")

    tic = clock.time()
    say(f"stage 2: snapshots {cfg.windows_min} min -> {cfg.snapshots}")
    files = agg.day_files(Path(cfg.processed) / "auth") if stats["auth"]["day_files"] else []
    stats["snapshots"] = agg.aggregate_partitions(
        agg.read_partitions(files), cfg.snapshots, [w * 60 for w in cfg.windows_min]
    )
    timings["aggregate"], ram["aggregate"] = round(clock.time() - tic, 1), peak_rss_mb()

    stats["seconds"] = timings
    stats["peak_rss_mb"] = {
        **ram,
        "note": "process high-water mark at the end of each stage (cumulative, so a stage's own peak is <= its value)",
    }
    stats["larroche_reference"] = LARROCHE_REFERENCE
    out = Path(cfg.stats_out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(stats, indent=2, default=str))
    say(f"stats -> {out}")
    return stats


# ------------------------------------------------------------------------------ model slice


@dataclass
class LanlConfig:
    auth: str
    redteam: str
    out: str
    policy: str = "larroche"
    warmup_days: float = 2.0  # normal activity kept before the first red-team login
    tail_days: float = 1.0  # kept after the last red-team login
    start_day: float | None = None  # override the time slice (days from the start of the dataset)
    end_day: float | None = None
    max_computers: int = 1500
    n_critical: int = 10  # mark the machines most users log on to as critical (no roles in LANL)
    critical: tuple[str, ...] = field(default_factory=tuple)  # or name them yourself
    block_mb: int = 64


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


def label_events(events: pd.DataFrame, hops: pd.DataFrame) -> tuple[pd.DataFrame, int]:
    """Mark the logins that match a red-team login. Red-team logins missing from the
    filtered auth slice are added, so every label survives. Returns (events, n_added)."""
    key = RT_KEY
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
    say(f"time slice: day {start / DAY:.2f} to {end / DAY:.2f}, policy {cfg.policy}")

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
        "policy": cfg.policy,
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


# ------------------------------------------------------------------------------ main


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--policy", choices=sorted(POLICIES), default="larroche")
    p.add_argument("--dev-subset", action="store_true", help=f"only days {DEV_SUBSET_DAYS[0]:g}-{DEV_SUBSET_DAYS[1]:g}")
    p.add_argument("--start-day", type=float, default=None)
    p.add_argument("--end-day", type=float, default=None)
    p.add_argument("--windows", default=",".join(map(str, agg.DEFAULT_WINDOWS_MIN)), help="snapshot minutes")
    p.add_argument("--stats-out", default=str(STATS_FILE))
    p.add_argument("--block-mb", type=int, default=64)
    p.add_argument("--chains-only", action="store_true", help="only analyse redteam.txt.gz (seconds, no auth file needed)")
    g = p.add_argument_group("model slice (--model-slice)")
    g.add_argument("--model-slice", action="store_true", help="write the GNN training extract instead of the pipeline")
    g.add_argument("--out", default=None, help="default: $LATERALIS_DATA/processed/lanl_model_slice")
    g.add_argument("--warmup-days", type=float, default=2.0)
    g.add_argument("--tail-days", type=float, default=1.0)
    g.add_argument("--max-computers", type=int, default=1500)
    g.add_argument("--n-critical", type=int, default=10)
    g.add_argument("--critical", default="", help="comma-separated machines to mark critical (overrides --n-critical)")
    a = p.parse_args()

    raw = raw_dir("lanl")  # fails loudly if LATERALIS_DATA is unset
    if a.chains_only:
        rt = read_redteam(raw / "redteam.txt.gz")
        hops, chains = reconstruct_chains(rt)
        print(json.dumps(chain_summary(rt, hops, chains), indent=2))
        print("\nlongest rebuilt paths:")
        print(chains.head(10)[["path", "n_steps", "victim_user"]].to_string(index=False))
        return

    start_day, end_day = (DEV_SUBSET_DAYS if a.dev_subset else (a.start_day, a.end_day))
    if a.model_slice:
        cfg = LanlConfig(
            auth=str(raw / "auth.txt.gz"), redteam=str(raw / "redteam.txt.gz"),
            out=a.out or str(processed_dir("lanl_model_slice")), policy=a.policy,
            warmup_days=a.warmup_days, tail_days=a.tail_days, start_day=start_day, end_day=end_day,
            max_computers=a.max_computers, n_critical=a.n_critical,
            critical=tuple(c for c in a.critical.split(",") if c), block_mb=a.block_mb,
        )
        events, nodes, chains, stats = load(cfg)
        save(events, nodes, chains, stats, cfg)
        print(json.dumps(stats, indent=2))
        print(f"saved -> {cfg.out}")
        return

    cfg = PipelineConfig.from_data_root(
        policy=a.policy, start_day=start_day or 0.0, end_day=end_day, stats_out=a.stats_out,
        windows_min=tuple(int(m) for m in a.windows.split(",") if m), block_mb=a.block_mb,
    )
    run_pipeline(cfg)


if __name__ == "__main__":
    main()
