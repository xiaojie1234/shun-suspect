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


def test_primary_key_dedupe_keeps_old_row_and_counts_only_new(tmp_path):
    db = str(tmp_path / "dedupe.db")
    r1 = insert_candidates(db, [
        ("1", "13800000001", 1000, 2000, "r1"),
        ("2", "13900000002", 1001, 2001, "r2"),
    ])
    assert r1 == (2, 2)

    r2 = insert_candidates(db, [
        ("1", "13800000001", 9999, 8888, "changed"),
        ("3", "13700000003", 1002, 2002, "r3"),
    ])
    assert r2 == (1, 3)

    conn = sqlite3.connect(db)
    try:
        row1 = conn.execute("SELECT phone, publish_at, departure_at, route_text FROM posts WHERE pc_id=?", ("1",)).fetchone()
        assert row1 == ("13800000001", 1000, 2000, "r1")
    finally:
        conn.close()


def test_all_duplicates_new_count_zero(tmp_path):
    db = str(tmp_path / "dup.db")
    insert_candidates(db, [("1", "13800000001", 1000, 2000, "r1")])
    new_count, row_count = insert_candidates(db, [
        ("1", "13800000009", 99999, 99999, "x"),
    ])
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
    insert_candidates(db, [("1", "13800000001", 1000, 2000, "r1")])
    select_pc_id = [
        s for s in statements
        if s.lstrip().upper().startswith("SELECT") and "PC_ID" in s.upper()
    ]
    assert select_pc_id == []


def test_count_all_stored_rows_and_greater_equal(tmp_path):
    base = 1_700_000_000
    cutoff = base - 365 * 86400
    db = str(tmp_path / "stats.db")
    insert_candidates(db, [
        ("a1", "13800000001", cutoff, 100, "r"),
        ("a2", "13800000001", cutoff + 10, 100, "r"),
        ("a3", "13800000001", cutoff + 20, 100, "r"),
        ("old1", "13800000001", cutoff - 1, 100, "r"),
        ("old2", "13800000001", cutoff - 999, 100, "r"),
        ("b1", "13900000002", cutoff + 5, 100, "r"),
        ("b2", "13900000002", cutoff + 6, 100, "r"),
        ("c1", "13700000003", base, 100, "r"),
    ])

    payload = build_suspect_dict(db, window_now_ts=base, threshold=2)
    assert list(payload["data"].keys()) == ["13800000001", "13900000002"]
    assert payload["data"]["13800000001"]["count"] == 5
    assert payload["data"]["13800000001"]["last"] == cutoff + 20
    assert payload["data"]["13900000002"]["count"] == 2

    payload_t5 = build_suspect_dict(db, window_now_ts=base, threshold=5)
    assert list(payload_t5["data"].keys()) == ["13800000001"]
    assert payload_t5["data"]["13800000001"]["count"] == 5

    payload_t6 = build_suspect_dict(db, window_now_ts=base, threshold=6)
    assert payload_t6["data"] == {}

    payload_t1 = build_suspect_dict(db, window_now_ts=base, threshold=1)
    assert list(payload_t1["data"].keys()) == ["13700000003", "13800000001", "13900000002"]
    assert payload_t1["data"]["13700000003"]["count"] == 1

    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM posts WHERE pc_id LIKE 'old%'").fetchone()[0] == 2
    finally:
        conn.close()


def test_serialize_json_format_and_sorted_keys(tmp_path):
    base = 1_700_000_000
    db = str(tmp_path / "ser.db")
    insert_candidates(db, [
        ("1", "13900000009", base, 10, "r"),
        ("2", "13900000009", base + 1, 10, "r"),
        ("3", "13800000001", base, 10, "r"),
        ("4", "13800000001", base, 10, "r"),
        ("5", "13800000001", base, 10, "r"),
    ])
    raw = serialize_suspect_json(db, window_now_ts=base, threshold=1)
    assert isinstance(raw, bytes)
    assert b": " not in raw
    parsed = json.loads(raw.decode("utf-8"))
    assert parsed["updatedAt"] == base
    assert list(parsed["data"].keys()) == sorted(parsed["data"].keys()) == ["13800000001", "13900000009"]
