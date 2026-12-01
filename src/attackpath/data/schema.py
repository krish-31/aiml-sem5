"""Common event schema shared by every dataset (LANL, OpTC, lab telemetry, customer logs).

A slim subset of two OCSF classes, flattened to one row per event:

    Authentication   class_uid 3002   activity_id 1 Logon, 2 Logoff, 99 Other
    Network Activity class_uid 4001   activity_id 6 Traffic (flows; Phase 1.5)

Columns
    time         int64    seconds since the dataset's own start
    class_uid    int32    3002 or 4001
    activity_id  int8     see above
    status_id    int8     OCSF status: 0 Unknown, 1 Success, 2 Failure
    user         string   acting account (OCSF actor.user); null for network flows
    dst_user     string   account used on the destination (OCSF user), nullable
    src          string   source computer (OCSF src_endpoint)
    dst          string   destination computer (OCSF dst_endpoint)
    auth_protocol string  e.g. Kerberos, NTLM (nullable)
    logon_type   string   e.g. Network, Interactive (nullable)
    is_attack    bool     labelled malicious (red-team) event
    attack_step  int16    hop number along the rebuilt attack path, 0 when not an attack

The graph builder needs only time, user, src, dst, is_attack and attack_step, so
schema-conforming events plug straight into it (after adding graph_id).
"""

from __future__ import annotations

import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc

AUTHENTICATION = 3002
NETWORK_ACTIVITY = 4001

LOGON, LOGOFF, OTHER = 1, 2, 99
TRAFFIC = 6
ACTIVITIES = {AUTHENTICATION: {LOGON, LOGOFF, OTHER}, NETWORK_ACTIVITY: {TRAFFIC}}

STATUS_UNKNOWN, STATUS_SUCCESS, STATUS_FAILURE = 0, 1, 2

EVENT_SCHEMA = pa.schema(
    [
        pa.field("time", pa.int64(), nullable=False),
        pa.field("class_uid", pa.int32(), nullable=False),
        pa.field("activity_id", pa.int8(), nullable=False),
        pa.field("status_id", pa.int8(), nullable=False),
        pa.field("user", pa.string()),
        pa.field("dst_user", pa.string()),
        pa.field("src", pa.string(), nullable=False),
        pa.field("dst", pa.string(), nullable=False),
        pa.field("auth_protocol", pa.string()),
        pa.field("logon_type", pa.string()),
        pa.field("is_attack", pa.bool_(), nullable=False),
        pa.field("attack_step", pa.int16(), nullable=False),
    ]
)
COLUMNS = EVENT_SCHEMA.names


class SchemaError(ValueError):
    """Events do not match EVENT_SCHEMA. The message lists every problem found."""


def validate(events: pa.Table | pd.DataFrame, check_sorted: bool = False) -> pa.Table:
    """Check events against EVENT_SCHEMA and return them as an Arrow table in schema order.

    Raises SchemaError listing all problems: missing columns, wrong types, nulls in
    required columns, unknown class/activity/status codes, and labels that disagree
    (attack_step > 0 exactly when is_attack).
    """
    table = pa.Table.from_pandas(events, preserve_index=False) if isinstance(events, pd.DataFrame) else events
    problems: list[str] = []

    missing = [c for c in COLUMNS if c not in table.column_names]
    if missing:
        raise SchemaError(f"missing columns: {missing}")
    table = table.select(COLUMNS)

    for field in EVENT_SCHEMA:
        col = table.column(field.name)
        if pa.types.is_dictionary(col.type):
            col = col.cast(col.type.value_type)
        if not col.type.equals(field.type):
            try:
                col = col.cast(field.type)  # safe cast only: fails on overflow or lossy conversion
            except (pa.ArrowInvalid, pa.ArrowNotImplementedError):
                problems.append(f"{field.name}: type {col.type}, expected {field.type}")
                continue
        if not field.nullable and col.null_count:
            problems.append(f"{field.name}: {col.null_count} nulls in a required column")
        table = table.set_column(table.schema.get_field_index(field.name), field, col)

    if problems:
        raise SchemaError("; ".join(problems))
    if table.num_rows == 0:
        return table

    cls = table.column("class_uid")
    bad_cls = pc.invert(pc.is_in(cls, pa.array(list(ACTIVITIES), pa.int32())))
    if pc.any(bad_cls).as_py():
        problems.append(f"class_uid: unknown values {pc.unique(pc.filter(cls, bad_cls)).to_pylist()}")
    else:
        for uid, allowed in ACTIVITIES.items():
            act = pc.filter(table.column("activity_id"), pc.equal(cls, uid))
            bad = pc.invert(pc.is_in(act, pa.array(sorted(allowed), pa.int8())))
            if len(act) and pc.any(bad).as_py():
                problems.append(f"activity_id: {pc.unique(pc.filter(act, bad)).to_pylist()} not valid for class {uid}")

    status = table.column("status_id")
    bad_status = pc.invert(pc.is_in(status, pa.array([STATUS_UNKNOWN, STATUS_SUCCESS, STATUS_FAILURE], pa.int8())))
    if pc.any(bad_status).as_py():
        problems.append(f"status_id: unknown values {pc.unique(pc.filter(status, bad_status)).to_pylist()}")

    auth_no_user = pc.and_(pc.equal(cls, AUTHENTICATION), pc.is_null(table.column("user")))
    if pc.any(auth_no_user).as_py():
        problems.append(f"user: {pc.sum(auth_no_user).as_py()} authentication events without a user")

    step, atk = table.column("attack_step"), table.column("is_attack")
    if pc.any(pc.less(step, 0)).as_py():
        problems.append("attack_step: negative values")
    if pc.any(pc.not_equal(pc.greater(step, 0), atk)).as_py():
        problems.append("attack_step must be > 0 exactly when is_attack")

    if check_sorted and table.num_rows > 1:
        t = table.column("time").to_numpy()
        if (t[1:] < t[:-1]).any():
            problems.append("time: not sorted ascending")

    if problems:
        raise SchemaError("; ".join(problems))
    return table


def empty_events() -> pa.Table:
    return EVENT_SCHEMA.empty_table()
