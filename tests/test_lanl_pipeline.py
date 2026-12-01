"""Pipeline tests on a small gzip fixture: filter policies, red-team counts per step,
day partitions in the common schema, snapshots and the stats file."""

import gzip
import json

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from attackpath.data.aggregate import snapshot_file
from attackpath.data.lanl import (
    DAY, POLICIES, DayWriter, PipelineConfig, policy_steps, read_redteam, run_pipeline, to_schema,
)
from attackpath.data.schema import EVENT_SCHEMA, validate

T1 = DAY + 500  # red-team timestamps, day 1
# one red-team login per filter step, so each step's count is checked
RT = [
    (T1, "U9@DOM1", "C1", "C2"),        # RT1 remote, success, human: kept by every policy
    (T1, "U9@DOM1", "C1", "C2"),        # RT1 again: duplicate line in redteam.txt
    (T1 + 60, "U9@DOM1", "C2", "C3"),   # RT2 failed logon: larroche keeps, legacy drops (success)
    (T1 + 120, "C9$@DOM1", "C2", "C4"),  # RT3 machine account: larroche keeps, legacy drops (humans)
    (T1 + 180, "U9@DOM1", "C4", "C4"),  # RT4 local logon: larroche drops (remote), legacy keeps
    (T1 + 240, "U9@DOM1", "C4", "C5"),  # RT5 absent from auth.txt: never matched
    (45 * DAY, "U9@DOM1", "C5", "C6"),  # RT6 outside the dev subset (days 0-30)
]


def line(t, user, src, dst, orient="LogOn", result="Success", auth="Kerberos", logon="Network"):
    return (t, f"{t},{user},{user},{src},{dst},{auth},{logon},{orient},{result}")


@pytest.fixture()
def data_root(tmp_path, monkeypatch):
    rows = []
    for day in range(3):
        for h in range(0, 24, 3):
            t = day * DAY + h * 3600
            rows += [
                line(t, "U1@DOM1", "C1", "C10"),
                line(t + 1, "U1@DOM1", "C1", "C1"),  # local
                line(t + 2, "U1@DOM1", "C1", "C10", orient="LogOff"),
                line(t + 3, "U2@DOM1", "C2", "C10", orient="TGS", auth="?", logon="?"),
                line(t + 4, "U2@DOM1", "C2", "C10", result="Fail"),
                line(t + 5, "C2$@DOM1", "C2", "C10"),  # machine account
                line(t + 6, "ANONYMOUS LOGON@C2", "C2", "C10", auth="NTLM"),
                line(t + 7, "U3@DOM1", "?", "C10"),  # unknown source host
            ]
    rows += [
        line(T1, "U9@DOM1", "C1", "C2"),
        line(T1, "U9@DOM1", "C1", "C7"),  # same second as RT1, different dst: must not be labelled
        line(T1 + 60, "U9@DOM1", "C2", "C3", result="Fail"),
        line(T1 + 120, "C9$@DOM1", "C2", "C4"),
        line(T1 + 180, "U9@DOM1", "C4", "C4"),
        line(50 * DAY, "U1@DOM1", "C1", "C10"),  # past the dev subset
    ]
    rows.sort(key=lambda r: r[0])
    raw = tmp_path / "raw" / "lanl"
    raw.mkdir(parents=True)
    with gzip.open(raw / "auth.txt.gz", "wt") as f:
        f.write("\n".join(r[1] for r in rows) + "\n")
    with gzip.open(raw / "redteam.txt.gz", "wt") as f:
        f.write("\n".join(",".join(map(str, r)) for r in RT) + "\n")
    monkeypatch.setenv("LATERALIS_DATA", str(tmp_path))
    return tmp_path


def run(root, policy="larroche", end_day=30):
    cfg = PipelineConfig.from_data_root(policy=policy, start_day=0, end_day=end_day,
                                        stats_out=str(root / "stats.json"), block_mb=1)
    return cfg, run_pipeline(cfg, verbose=False)


def matched(stats):
    return {k: v["rows"] for k, v in stats["redteam"]["matched_after_step"].items()}


def test_larroche_counts_per_step(data_root):
    cfg, s = run(data_root)
    assert matched(s) == {"raw": 5, "logon": 5, "remote": 4, "known_hosts": 4}
    rt = s["redteam"]
    assert (rt["file_rows"], rt["file_distinct_events"], rt["rows_in_slice"], rt["rows_outside_slice"]) == (7, 6, 6, 1)
    assert rt["matched_after_step"]["known_hosts"]["distinct_events"] == 3
    assert {(e["src"], e["dst"]) for e in rt["not_kept_examples"]} == {("C4", "C4"), ("C4", "C5")}
    # 3 days x 8 hours: remote LogOn with known hosts = U1->C10, U2 fail, C2$, ANONYMOUS; plus RT1, decoy, RT2, RT3
    assert s["auth"]["kept_rows"] == 3 * 8 * 4 + 4
    assert s["auth"]["attack_rows_kept"] == 3  # RT1 (one auth line), RT2, RT3
    assert s["auth"]["day_files"] == 3
    assert s["nodes"]["computers"] == 6  # C1 C2 C3 C4 C7 C10, and no "?"
    assert s["time_span"]["first"] == 0 and s["time_span"]["last"] < 30 * DAY


def test_legacy_counts_per_step(data_root):
    _, s = run(data_root, policy="legacy")
    assert matched(s) == {"raw": 5, "logon": 5, "success": 4, "known_hosts": 4, "humans": 3}
    assert s["auth"]["attack_rows_kept"] == 2  # RT1 and the local RT4


def test_day_files_follow_schema_and_labels(data_root):
    cfg, _ = run(data_root)
    files = sorted((data_root / "processed" / "lanl" / "auth").glob("day=*.parquet"))
    assert [f.name for f in files] == ["day=000.parquet", "day=001.parquet", "day=002.parquet"]
    t = pa.concat_tables([pq.read_table(f) for f in files])
    validate(t, check_sorted=True)
    atk = t.filter(t.column("is_attack")).to_pylist()
    assert sorted((r["src"], r["dst"], r["attack_step"], r["status_id"]) for r in atk) == [
        ("C1", "C2", 1, 1), ("C2", "C3", 2, 2), ("C2", "C4", 2, 1)
    ]
    assert "?" not in set(t.column("auth_protocol").drop_null().to_pylist())
    assert any(u.endswith("$@DOM1") for u in t.column("user").to_pylist())


def test_snapshots_and_stats_file(data_root):
    cfg, s = run(data_root)
    for w in (60, 30, 15):
        snap = pq.read_table(data_root / "snapshots" / "lanl" / snapshot_file(w * 60))
        assert sum(snap.column("count").to_pylist()) == s["auth"]["kept_rows"]
        assert sum(snap.column("n_attack").to_pylist()) == 3
    assert s["snapshots"]["60min"]["snapshots"] == 3 * 8  # every 3rd hour; the red-team hour (day 1, 00:08) is one of them
    saved = json.loads((data_root / "stats.json").read_text())
    assert saved["peak_rss_mb"]["stream_filter"] > 0 and saved["peak_rss_mb"]["aggregate"] > 0
    assert saved["larroche_reference"]["malicious_events"] == 702


def test_rerun_replaces_old_partitions(data_root):
    run(data_root)
    _, s = run(data_root, end_day=None)  # full range now includes day 50
    files = sorted((data_root / "processed" / "lanl" / "auth").glob("day=*.parquet"))
    assert [f.name for f in files][-1] == "day=050.parquet" and s["auth"]["day_files"] == 4


def test_policy_steps_and_schema_mapping():
    b = pa.table({
        "time": pa.array([1, 2, 3], pa.int64()),
        "src_user": ["U1@D", "C1$@D", "U1@D"], "dst_user": ["U1@D", "?", "U1@D"],
        "src": ["C1", "C1", "C1"], "dst": ["C2", "C2", "C1"],
        "auth_type": ["NTLM", "?", "Kerberos"], "logon_type": ["Network", "?", "Network"],
        "orientation": ["LogOn", "LogOff", "LogOn"], "result": ["Fail", "Success", "Success"],
    })
    assert [n for n, _ in policy_steps(b, POLICIES["larroche"])] == ["logon", "remote", "known_hosts"]
    assert policy_steps(b, POLICIES["larroche"])[-1][1].to_pylist() == [True, False, False]
    assert policy_steps(b, POLICIES["legacy"])[-1][1].to_pylist() == [False, False, True]
    import numpy as np
    t = validate(to_schema(b, np.zeros(3, bool), np.zeros(3, np.int16)))
    assert t.column("activity_id").to_pylist() == [1, 2, 1]
    assert t.column("status_id").to_pylist() == [2, 1, 1]
    assert t.column("dst_user").to_pylist() == ["U1@D", None, "U1@D"]


def test_day_writer_rejects_unsorted(tmp_path):
    import numpy as np
    w = DayWriter(tmp_path)
    mk = lambda ts: validate(pa.table({
        "time": pa.array(ts, pa.int64()), "class_uid": pa.array([3002] * len(ts), pa.int32()),
        "activity_id": pa.array([1] * len(ts), pa.int8()), "status_id": pa.array([1] * len(ts), pa.int8()),
        "user": ["U"] * len(ts), "dst_user": pa.nulls(len(ts), pa.string()), "src": ["A"] * len(ts),
        "dst": ["B"] * len(ts), "auth_protocol": pa.nulls(len(ts), pa.string()),
        "logon_type": pa.nulls(len(ts), pa.string()), "is_attack": np.zeros(len(ts), bool),
        "attack_step": pa.array([0] * len(ts), pa.int16()),
    }))
    w.write(mk([0, 10]))
    w.write(mk([2 * DAY]))
    with pytest.raises(ValueError, match="not sorted"):
        w.write(mk([5]))
    w.close()


def test_pipeline_needs_data_root(monkeypatch):
    from attackpath.data.location import DataRootError
    monkeypatch.delenv("LATERALIS_DATA", raising=False)
    with pytest.raises(DataRootError):
        PipelineConfig.from_data_root()


def test_read_redteam_strips(data_root):
    assert read_redteam(data_root / "raw" / "lanl" / "redteam.txt.gz")["user"].iloc[0] == "U9@DOM1"


def test_multi_block_slice_is_exact(tmp_path, monkeypatch):
    """~3 MB of auth lines read in 1 MB blocks: blocks before the slice are skipped,
    reading stops after it, and the kept count is still exact at both edges."""
    from attackpath.data.lanl import auth_blocks
    n_days, per_day = 10, 6000
    times = [d * DAY + i * (DAY // per_day) for d in range(n_days) for i in range(per_day)]
    raw = tmp_path / "raw" / "lanl"
    raw.mkdir(parents=True)
    with gzip.open(raw / "auth.txt.gz", "wt") as f:
        f.writelines(line(t, "U1@DOM1", "C1", f"C{t % 50 + 2}")[1] + "\n" for t in times)
    with gzip.open(raw / "redteam.txt.gz", "wt") as f:
        f.write(f"{4 * DAY},U1@DOM1,C1,C{4 * DAY % 50 + 2}\n")
    monkeypatch.setenv("LATERALIS_DATA", str(tmp_path))

    blocks = list(auth_blocks(raw / "auth.txt.gz", 0, None, 1, ["time"]))
    assert len(blocks) >= 3  # the test only means something if there are several blocks
    sliced = list(auth_blocks(raw / "auth.txt.gz", 3 * DAY, 5 * DAY, 1, ["time"]))
    assert len(sliced) < len(blocks)

    cfg = PipelineConfig.from_data_root(start_day=3, end_day=5, stats_out=str(tmp_path / "s.json"), block_mb=1)
    s = run_pipeline(cfg, verbose=False)
    assert s["auth"]["rows_after_step"]["raw"] == sum(3 * DAY <= t < 5 * DAY for t in times) == 2 * per_day
    assert s["auth"]["rows_per_day"] == {3: per_day, 4: per_day}
    assert s["redteam"]["matched_after_step"]["known_hosts"]["rows"] == 1
