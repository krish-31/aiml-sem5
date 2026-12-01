import pandas as pd
import pyarrow as pa
import pytest

from attackpath.data.location import DataRootError, data_root, processed_dir
from attackpath.data.schema import COLUMNS, EVENT_SCHEMA, SchemaError, validate


def events(**over):
    base = {
        "time": [0, 5, 9],
        "class_uid": [3002, 3002, 3002],
        "activity_id": [1, 1, 2],
        "status_id": [1, 2, 1],
        "user": ["U1@DOM1", "C2$@DOM1", "U1@DOM1"],
        "dst_user": ["U1@DOM1", None, None],
        "src": ["C1", "C2", "C1"],
        "dst": ["C2", "C3", "C2"],
        "auth_protocol": ["Kerberos", "NTLM", None],
        "logon_type": ["Network", "Network", None],
        "is_attack": [False, True, False],
        "attack_step": [0, 1, 0],
    }
    base.update(over)
    return pd.DataFrame(base)


def test_validate_accepts_and_normalises_types():
    t = validate(events())
    assert t.schema.equals(EVENT_SCHEMA, check_metadata=False)
    assert t.column_names == COLUMNS and t.num_rows == 3


def test_validate_accepts_dictionary_strings():
    t = pa.Table.from_pandas(events().astype({"src": "category", "dst": "category"}), preserve_index=False)
    assert validate(t).schema.field("src").type == pa.string()


def test_validate_reports_every_problem():
    bad = events(class_uid=[3002, 3002, 4001], status_id=[1, 7, 1], attack_step=[0, 0, 0])
    with pytest.raises(SchemaError) as e:
        validate(bad)
    msg = str(e.value)
    assert "activity_id" in msg  # Logoff (2) is not a Network Activity activity
    assert "status_id" in msg
    assert "attack_step must be > 0 exactly when is_attack" in msg


def test_validate_missing_columns_and_nulls():
    with pytest.raises(SchemaError, match="missing columns"):
        validate(events().drop(columns=["status_id"]))
    with pytest.raises(SchemaError, match="src: 1 nulls"):
        validate(events(src=["C1", None, "C1"]))
    with pytest.raises(SchemaError, match="without a user"):
        validate(events(user=[None, "U2", "U1"]))


def test_validate_sorted_check():
    validate(events(time=[9, 5, 0]))  # order not checked by default
    with pytest.raises(SchemaError, match="not sorted"):
        validate(events(time=[9, 5, 0]), check_sorted=True)


def test_data_root_fails_loudly(monkeypatch, tmp_path):
    monkeypatch.delenv("LATERALIS_DATA", raising=False)
    with pytest.raises(DataRootError, match="LATERALIS_DATA is not set"):
        data_root()
    monkeypatch.setenv("LATERALIS_DATA", str(tmp_path / "nope"))
    with pytest.raises(DataRootError, match="does not exist"):
        data_root()
    monkeypatch.setenv("LATERALIS_DATA", str(tmp_path))
    assert processed_dir("lanl") == tmp_path / "processed" / "lanl"
