"""SQLite history for Yeezy.com product snapshots and detected changes."""
import json
import os
import sqlite3
from datetime import datetime, timezone

DB_PATH = os.environ.get("DATABASE_PATH", "monitor.db")


def _connect():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=30000")
    return con


def initialize():
    with _connect() as con:
        con.executescript("""
            CREATE TABLE IF NOT EXISTS product_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                product_id TEXT NOT NULL,
                captured_at TEXT NOT NULL,
                product_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_snapshots_product_time
                ON product_snapshots(source, product_id, captured_at);
            CREATE TABLE IF NOT EXISTS product_changes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                product_id TEXT NOT NULL,
                product_name TEXT,
                field TEXT NOT NULL,
                old_value TEXT,
                new_value TEXT,
                detected_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_changes_product_time
                ON product_changes(source, product_id, detected_at);
        """)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def record_snapshot(old, new, source="yeezy.com"):
    initialize()
    now = datetime.now(timezone.utc).isoformat()
    tracked_fields = ("name", "price", "sale_price", "active",
                      "stock_level", "stock_status", "variants")
    with _connect() as con:
        for product_id, product in new.items():
            con.execute(
                "INSERT INTO product_snapshots(source, product_id, captured_at, product_json) "
                "VALUES (?, ?, ?, ?)",
                (source, str(product_id), now, _json(product)),
            )
            previous = old.get(product_id) if isinstance(old, dict) else None
            if previous is None:
                con.execute(
                    "INSERT INTO product_changes(source, product_id, product_name, field, "
                    "old_value, new_value, detected_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (source, str(product_id), product.get("name"), "first_seen",
                     None, _json(product), now),
                )
                continue
            for field in tracked_fields:
                before, after = previous.get(field), product.get(field)
                if before != after:
                    con.execute(
                        "INSERT INTO product_changes(source, product_id, product_name, field, "
                        "old_value, new_value, detected_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (source, str(product_id), product.get("name") or previous.get("name"),
                         field, _json(before), _json(after), now),
                    )
