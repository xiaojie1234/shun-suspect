import json
import sqlite3

import pytest

import db_store
from db_store import (
    build_suspect_dict,
    init_db,
    insert_candidates,
    serialize_suspect_json,
    verify_sqlite_file,
)


def test_init_and_verify_sqlite_file(tmp_path):
    db = str(tmp_path / "a.db")
    assert verify_sqlite_file(db) is False
    init_db(db)
    assert verify_sqlite_file(db) is True

    bad = tmp_path / "bad.db"
    bad.write_text("not a sqlite database at all", encoding="utf-8")
    assert verify_sqlite_file(str(bad)) is False


def test_table_schema_has_departure_only_no_publish_at(tmp_path):
    db = str(tmp_path / "schema.db")
    init_db(db)
    conn = sqlite3.connect(db)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(posts)").fetchall()}
    finally:
        conn.close()
    assert cols == {"pc_id", "phone", "departure_at", "route_text"}
    assert "publish_at" not in cols


def test_primary_key_dedupe_keeps_old_row_and_counts_only_new(tmp_path):
    db = str(tmp_path / "dedupe.db")
    r1 = insert_candidates(db, [
        ("1", "13800000001", 2000, "r1"),
        ("2", "13900000002", 2001, "r2"),
    ])
    assert r1 == (2, 2)

    r2 = insert_candidates(db, [
        ("1", "13800000009", 9999, "changed"),
        ("3", "13700000003", 2002, "r3"),
    ])
    assert r2 == (1, 3)

    conn = sqlite3.connect(db)
    try:
        row1 = conn.execute("SELECT phone, departure_at, route_text FROM posts WHERE pc_id=?", ("1",)).fetchone()
        assert row1 == ("13800000001", 2000, "r1")
    finally:
        conn.close()


def test_all_duplicates_new_count_zero(tmp_path):
    db = str(tmp_path / "dup.db")
    insert_candidates(db, [("1", "13800000001", 2000, "r1")])
    new_count, row_count = insert_candidates(db, [("1", "13800000009", 99999, "x")])
    assert new_count == 0
    assert row_count == 1


def test_insert_does_not_run_select_by_pc_id_precheck(tmp_path, monkeypatch):
    db = str(tmp_path / "trace.db")
    statements = []
    real_connect = sqlite3.connect

    def traced_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(lambda s: statements.append(s))
        return conn

    monkeypatch.setattr(db_store.sqlite3, "connect", traced_connect)
    insert_candidates(db, [("1", "13800000001", 2000, "r1")])
    select_pc_id = [
        s for s in statements
        if s.lstrip().upper().startswith("SELECT") and "PC_ID" in s.upper()
    ]
    assert select_pc_id == []


def test_rolling_365d_by_departure_time_and_greater_equal(tmp_path):
    base = 40_000_000
    cutoff = base - 365 * 86400
    db = str(tmp_path / "stats.db")
    insert_candidates(db, [
        ("a_old", "13800000001", cutoff - 1, "r"),
        ("a_b1", "13800000001", cutoff, "r"),
        ("a_b2", "13800000001", cutoff + 10, "r"),
        ("a_b3", "13800000001", cutoff + 20, "r"),
        ("b1", "13900000002", cutoff + 5, "r"),
        ("b2", "13900000002", cutoff + 6, "r"),
        ("c_old", "13700000003", cutoff - 500, "r"),
    ])

    p2 = build_suspect_dict(db, window_now_ts=base, threshold=2)
    assert list(p2["data"].keys()) == ["13800000001", "13900000002"]
    assert p2["data"]["13800000001"] == {"count": 3, "last": cutoff + 20}
    assert p2["data"]["13900000002"] == {"count": 2, "last": cutoff + 6}
    assert p2["updatedAt"] == base

    p3 = build_suspect_dict(db, window_now_ts=base, threshold=3)
    assert list(p3["data"].keys()) == ["13800000001"]

    p4 = build_suspect_dict(db, window_now_ts=base, threshold=4)
    assert p4["data"] == {}

    p1 = build_suspect_dict(db, window_now_ts=base, threshold=1)
    assert "13700000003" not in p1["data"]
    assert p1["data"]["13800000001"]["count"] == 3

    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM posts WHERE pc_id = 'a_old' OR pc_id = 'c_old'").fetchone()[0] == 2
    finally:
        conn.close()


def test_serialize_json_format_and_sorted_keys(tmp_path):
    db = str(tmp_path / "ser.db")
    base = base_ts()
    insert_candidates(db, [
        ("1", "13900000009", base + 1000, "r"),
        ("2", "13900000009", base + 2000, "r"),
        ("3", "13800000001", base + 1500, "r"),
        ("4", "13800000001", base + 2500, "r"),
    ])
    raw = serialize_suspect_json(db, window_now_ts=base, threshold=1)
    assert isinstance(raw, bytes)
    assert b": " not in raw
    parsed = json.loads(raw.decode("utf-8"))
    assert list(parsed["data"].keys()) == ["13800000001", "13900000009"]
    assert parsed["data"]["13900000009"]["last"] == base + 2000


def base_ts():
    return 1_700_000_000
