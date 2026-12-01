import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from attackpath.data.aggregate import aggregate_partitions, aggregate_table, snapshot_file
from attackpath.data.schema import validate

DAY = 86_400


def make(rows):
    """rows: (time, user, src, dst, status_id, is_attack, step)"""
    cols = list(zip(*rows))
    n = len(rows)
    return validate(
        pa.table(
            {
                "time": pa.array(cols[0], pa.int64()),
                "class_uid": pa.array([3002] * n, pa.int32()),
                "activity_id": pa.array([1] * n, pa.int8()),
                "status_id": pa.array(cols[4], pa.int8()),
                "user": cols[1],
                "dst_user": pa.nulls(n, pa.string()),
                "src": cols[2],
                "dst": cols[3],
                "auth_protocol": pa.nulls(n, pa.string()),
                "logon_type": pa.nulls(n, pa.string()),
                "is_attack": cols[5],
                "attack_step": pa.array(cols[6], pa.int16()),
            }
        )
    )


DAY0 = [
    (0, "U1", "C1", "C2", 1, False, 0),
    (899, "U1", "C1", "C2", 2, False, 0),  # last second of the first 15-min window
    (900, "U1", "C1", "C2", 1, True, 1),  # first second of the second 15-min window
    (1799, "U2", "C3", "C2", 1, False, 0),
    (3599, "U1", "C1", "C2", 1, True, 2),
    (3600, "U1", "C1", "C2", 1, False, 0),
]
DAY1 = [(DAY + 10, "U1", "C1", "C2", 1, False, 0)]


def as_rows(t):
    return [(r["snapshot"], r["user"], r["src"], r["dst"], r["count"]) for r in t.to_pylist()]


def test_hourly_aggregation_features():
    t = aggregate_table(make(DAY0), 3600)
    assert as_rows(t) == [(0, "U1", "C1", "C2", 4), (0, "U2", "C3", "C2", 1), (1, "U1", "C1", "C2", 1)]
    first = t.to_pylist()[0]
    assert (first["n_success"], first["n_fail"], first["n_attack"], first["max_attack_step"]) == (3, 1, 2, 2)
    assert (first["first_time"], first["last_time"]) == (0, 3599)


def test_window_boundaries_30_and_15_min():
    t30 = aggregate_table(make(DAY0), 1800)
    assert [(r[0], r[4]) for r in as_rows(t30) if r[1] == "U1"] == [(0, 3), (1, 1), (2, 1)]
    t15 = aggregate_table(make(DAY0), 900)
    assert [(r[0], r[4]) for r in as_rows(t15) if r[1] == "U1"] == [(0, 2), (1, 1), (3, 1), (4, 1)]
    assert sum(r[4] for r in as_rows(t15)) == len(DAY0)


def test_non_auth_events_are_ignored():
    t = make(DAY0).to_pandas()
    t.loc[0, "class_uid"], t.loc[0, "activity_id"] = 4001, 6
    assert sum(r[4] for r in as_rows(aggregate_table(pa.Table.from_pandas(t), 3600))) == len(DAY0) - 1


def test_partitions_write_all_windows(tmp_path):
    stats = aggregate_partitions([make(DAY0), make(DAY1)], tmp_path)
    assert set(stats) == {"60min", "30min", "15min"}
    for w in (3600, 1800, 900):
        out = pq.read_table(tmp_path / snapshot_file(w))
        assert sum(out.column("count").to_pylist()) == len(DAY0) + len(DAY1)
        assert sum(out.column("n_attack").to_pylist()) == 2
    assert stats["60min"]["snapshots"] == 3 and stats["60min"]["events"] == 7


def test_partitions_must_be_ordered(tmp_path):
    with pytest.raises(ValueError, match="out of order"):
        aggregate_partitions([make(DAY1), make(DAY0)], tmp_path)
    with pytest.raises(ValueError, match="does not divide a day"):
        aggregate_partitions([make(DAY0)], tmp_path, windows_s=[7 * 60])
