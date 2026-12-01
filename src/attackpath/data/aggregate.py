"""Aggregate events (common schema) into graph snapshots.

One output row per (snapshot, user, src, dst) with these features:

    count          events in the window
    n_success      successful events (status_id 1)
    n_fail         failed events (status_id 2)
    n_attack       red-team events
    max_attack_step  highest hop number among them (0 if none)
    first_time, last_time

snapshot = time // window, so snapshot 0 starts at the dataset's time 0. Only
Authentication events (class 3002) are aggregated; flows come in Phase 1.5.

Input is processed one partition (day) at a time, so memory is bounded by the busiest
day. Partitions must arrive in time order and not share a window: any window that
divides a day (60, 30, 15 min) is safe with day partitions, and this is checked.

Run (after `python -m attackpath.data.lanl` has written the day files):
    python -m attackpath.data.aggregate --dataset lanl --windows 60,30,15
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterable, Sequence
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from attackpath.data.location import processed_dir, snapshots_dir
from attackpath.data.schema import AUTHENTICATION, STATUS_FAILURE, STATUS_SUCCESS

DAY = 86_400
DEFAULT_WINDOWS_MIN = (60, 30, 15)
KEYS = ["snapshot", "user", "src", "dst"]

SNAPSHOT_SCHEMA = pa.schema(
    [
        pa.field("snapshot", pa.int64()),
        pa.field("user", pa.string()),
        pa.field("src", pa.string()),
        pa.field("dst", pa.string()),
        pa.field("count", pa.int64()),
        pa.field("n_success", pa.int64()),
        pa.field("n_fail", pa.int64()),
        pa.field("n_attack", pa.int64()),
        pa.field("max_attack_step", pa.int16()),
        pa.field("first_time", pa.int64()),
        pa.field("last_time", pa.int64()),
    ]
)


def snapshot_file(window_s: int) -> str:
    return f"auth_{window_s // 60}min.parquet" if window_s % 60 == 0 else f"auth_{window_s}s.parquet"


def aggregate_table(events: pa.Table, window_s: int) -> pa.Table:
    """Aggregate one partition of events into (snapshot, user, src, dst) rows."""
    if window_s <= 0:
        raise ValueError("window must be positive")
    ev = events.filter(pc.equal(events.column("class_uid"), AUTHENTICATION))
    if ev.num_rows == 0:
        return SNAPSHOT_SCHEMA.empty_table()
    time = ev.column("time")
    if pc.min(time).as_py() < 0:
        raise ValueError("negative event times: rebase the dataset to start at 0")
    status = ev.column("status_id")
    t = pa.table(
        {
            "snapshot": pc.divide(time, pa.scalar(window_s, pa.int64())),  # integer division
            "user": ev.column("user").cast(pa.string()),
            "src": ev.column("src").cast(pa.string()),
            "dst": ev.column("dst").cast(pa.string()),
            "ok": pc.cast(pc.equal(status, STATUS_SUCCESS), pa.int64()),
            "fail": pc.cast(pc.equal(status, STATUS_FAILURE), pa.int64()),
            "atk": pc.cast(ev.column("is_attack"), pa.int64()),
            "step": ev.column("attack_step"),
            "time": time,
        }
    )
    g = t.group_by(KEYS, use_threads=False).aggregate(
        [([], "count_all"), ("ok", "sum"), ("fail", "sum"), ("atk", "sum"), ("step", "max"), ("time", "min"), ("time", "max")]
    )
    out = pa.table(
        {
            "snapshot": g.column("snapshot"),
            "user": g.column("user"),
            "src": g.column("src"),
            "dst": g.column("dst"),
            "count": g.column("count_all"),
            "n_success": g.column("ok_sum").cast(pa.int64()),
            "n_fail": g.column("fail_sum").cast(pa.int64()),
            "n_attack": g.column("atk_sum").cast(pa.int64()),
            "max_attack_step": g.column("step_max").cast(pa.int16()),
            "first_time": g.column("time_min"),
            "last_time": g.column("time_max"),
        },
        schema=SNAPSHOT_SCHEMA,
    )
    return out.sort_by([("snapshot", "ascending"), ("src", "ascending"), ("dst", "ascending"), ("user", "ascending")])


def aggregate_partitions(
    partitions: Iterable[pa.Table],
    out_dir: str | Path,
    windows_s: Sequence[int] = tuple(m * 60 for m in DEFAULT_WINDOWS_MIN),
) -> dict:
    """Aggregate time-ordered partitions at every window size, appending to one Parquet
    file per window. Returns per-window stats."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for w in windows_s:
        if DAY % w:
            raise ValueError(f"window {w}s does not divide a day, so day partitions could split a snapshot")
    writers = {w: pq.ParquetWriter(out / snapshot_file(w), SNAPSHOT_SCHEMA) for w in windows_s}
    stats = {w: {"rows": 0, "snapshots": 0, "events": 0, "attack_events": 0, "attack_rows": 0} for w in windows_s}
    last_snap: dict[int, int] = {}
    try:
        for part in partitions:
            for w in windows_s:
                agg = aggregate_table(part, w)
                if agg.num_rows == 0:
                    continue
                lo, hi = pc.min(agg.column("snapshot")).as_py(), pc.max(agg.column("snapshot")).as_py()
                if w in last_snap and lo <= last_snap[w]:
                    raise ValueError(
                        f"partitions overlap or are out of order at window {w}s: snapshot {lo} after {last_snap[w]}"
                    )
                last_snap[w] = hi
                writers[w].write_table(agg)
                s = stats[w]
                s["rows"] += agg.num_rows
                s["snapshots"] += len(pc.unique(agg.column("snapshot")))
                s["events"] += pc.sum(agg.column("count")).as_py()
                s["attack_events"] += pc.sum(agg.column("n_attack")).as_py()
                s["attack_rows"] += pc.sum(pc.greater(agg.column("n_attack"), 0)).as_py() or 0
    finally:
        for wr in writers.values():
            wr.close()
    return {f"{w // 60}min" if w % 60 == 0 else f"{w}s": {**s, "file": snapshot_file(w)} for w, s in stats.items()}


def day_files(directory: str | Path) -> list[Path]:
    """Day partitions written by the loaders (day=000.parquet, day=001.parquet, ...), in order."""
    files = sorted(Path(directory).glob("day=*.parquet"))
    if not files:
        raise FileNotFoundError(f"no day=*.parquet files in {directory}")
    return files


def read_partitions(files: Iterable[Path]) -> Iterable[pa.Table]:
    for f in files:
        yield pq.read_table(f)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dataset", default="lanl")
    p.add_argument("--windows", default=",".join(map(str, DEFAULT_WINDOWS_MIN)), help="minutes, comma-separated")
    a = p.parse_args()
    windows = [int(m) * 60 for m in a.windows.split(",") if m]
    files = day_files(processed_dir(a.dataset) / "auth")
    stats = aggregate_partitions(read_partitions(files), snapshots_dir(a.dataset), windows)
    print(json.dumps(stats, indent=2))


if __name__ == "__main__":
    main()
