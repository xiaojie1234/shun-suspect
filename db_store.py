import json
import os
import sqlite3
from typing import Any, Dict, Iterable, Tuple

_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS posts (
        pc_id TEXT PRIMARY KEY,
        phone TEXT NOT NULL,
        publish_at INTEGER NOT NULL,
        departure_at INTEGER NOT NULL,
        route_text TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_posts_phone_pub ON posts(phone, publish_at)",
)

_INSERT_SQL = (
    "INSERT OR IGNORE INTO posts(pc_id, phone, publish_at, departure_at, route_text) "
    "VALUES (?, ?, ?, ?, ?)"
)


def init_db(db_path: str) -> None:
    parent = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        for sql in _SCHEMA_SQL:
            conn.execute(sql)
        conn.commit()
    finally:
        conn.close()


def verify_sqlite_file(db_path: str) -> bool:
    try:
        if not os.path.isfile(db_path) or os.path.getsize(db_path) == 0:
            return False
        with open(db_path, "rb") as f:
            if f.read(16) != b"SQLite format 3\x00":
                return False
        conn = sqlite3.connect("file:" + db_path.replace("\\", "/") + "?mode=ro", uri=True)
        try:
            check = conn.execute("PRAGMA integrity_check").fetchone()
            if not check or check[0] != "ok":
                return False
            table = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='posts'"
            ).fetchone()
            return table is not None
        finally:
            conn.close()
    except Exception:
        return False


def insert_candidates(db_path: str, rows: Iterable[Tuple[str, str, int, int, str]]) -> Tuple[int, int]:
    init_db(db_path)
    materialized = list(rows)
    conn = sqlite3.connect(db_path)
    try:
        before = conn.total_changes
        with conn:
            if materialized:
                conn.executemany(_INSERT_SQL, materialized)
        new_count = conn.total_changes - before
        row_count = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
        return int(new_count), int(row_count)
    finally:
        conn.close()


def build_suspect_dict(db_path: str, window_now_ts: int, threshold: int) -> Dict[str, Any]:
    cutoff = window_now_ts - 365 * 86400
    conn = sqlite3.connect("file:" + os.path.abspath(db_path).replace("\\", "/") + "?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT phone, COUNT(*) AS cnt, MAX(publish_at) AS last_pub "
            "FROM posts WHERE publish_at >= ? GROUP BY phone HAVING COUNT(*) >= ?",
            (cutoff, threshold),
        ).fetchall()
    finally:
        conn.close()
    data = {
        phone: {"count": int(cnt), "last": int(last_pub)}
        for phone, cnt, last_pub in rows
    }
    data = {k: data[k] for k in sorted(data.keys())}
    return {"updatedAt": int(window_now_ts), "data": data}


def serialize_suspect_json(db_path: str, window_now_ts: int, threshold: int) -> bytes:
    payload = build_suspect_dict(db_path, window_now_ts, threshold)
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
