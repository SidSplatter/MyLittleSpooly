"""SQLite persistence for My Little Spooly."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS spools (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    brand           TEXT,
    material        TEXT NOT NULL,
    color           TEXT,
    initial_g       REAL NOT NULL DEFAULT 1000.0,
    tare_g          REAL,
    remaining_g     REAL NOT NULL,
    low_warn_g      REAL NOT NULL DEFAULT 150.0,
    archived        INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS slots (
    slot_id         INTEGER PRIMARY KEY,
    spool_id        INTEGER REFERENCES spools(id),
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS print_jobs (
    job_key         TEXT PRIMARY KEY,
    filename        TEXT NOT NULL,
    plate_index     INTEGER DEFAULT 1,
    state           TEXT NOT NULL,
    planned_json    TEXT,
    last_percent    INTEGER DEFAULT 0,
    started_at      TEXT NOT NULL,
    finished_at     TEXT
);

CREATE TABLE IF NOT EXISTS usage_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    spool_id        INTEGER NOT NULL REFERENCES spools(id),
    job_key         TEXT REFERENCES print_jobs(job_key),
    delta_g         REAL NOT NULL,
    source          TEXT NOT NULL,
    note            TEXT,
    created_at      TEXT NOT NULL
);
"""

SCHEMA_VERSION = 1


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(Path(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)
    current = conn.execute("PRAGMA user_version;").fetchone()[0]
    if int(current) == 0:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
    elif int(current) > SCHEMA_VERSION:
        raise RuntimeError(f"Database schema version {current} is newer than supported {SCHEMA_VERSION}")
    conn.commit()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    try:
        conn.execute("BEGIN")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def add_spool(
    conn: sqlite3.Connection,
    *,
    name: str,
    material: str,
    brand: str | None = None,
    color: str | None = None,
    initial_g: float = 1000.0,
    tare_g: float | None = None,
    remaining_g: float | None = None,
    low_warn_g: float = 150.0,
) -> int:
    if remaining_g is None:
        remaining_g = initial_g
    with transaction(conn):
        cur = conn.execute(
            """
            INSERT INTO spools (name, brand, material, color, initial_g, tare_g, remaining_g, low_warn_g, archived, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (name, brand, material, color, float(initial_g), tare_g, float(remaining_g), float(low_warn_g), utc_now_iso()),
        )
        return int(cur.lastrowid)


def list_spools(conn: sqlite3.Connection, *, include_archived: bool = False) -> list[dict[str, Any]]:
    sql = "SELECT * FROM spools"
    params: tuple[Any, ...] = ()
    if not include_archived:
        sql += " WHERE archived = 0"
    sql += " ORDER BY id"
    rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def get_spool(conn: sqlite3.Connection, spool_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM spools WHERE id = ?", (spool_id,)).fetchone()
    return _row_to_dict(row)


def assign_slot(conn: sqlite3.Connection, slot_id: int, spool_id: int | None) -> None:
    now = utc_now_iso()
    with transaction(conn):
        if spool_id is not None:
            spool = conn.execute("SELECT id, archived FROM spools WHERE id = ?", (spool_id,)).fetchone()
            if spool is None:
                raise ValueError(f"Spool {spool_id} not found")
            if int(spool["archived"]) != 0:
                raise ValueError(f"Spool {spool_id} is archived")
        conn.execute(
            """
            INSERT INTO slots (slot_id, spool_id, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(slot_id) DO UPDATE SET spool_id = excluded.spool_id, updated_at = excluded.updated_at
            """,
            (slot_id, spool_id, now),
        )


def get_slot(conn: sqlite3.Connection, slot_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM slots WHERE slot_id = ?", (slot_id,)).fetchone()
    return _row_to_dict(row)


def list_slots(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT s.slot_id, s.spool_id, s.updated_at,
               sp.name AS spool_name, sp.material AS spool_material, sp.color AS spool_color,
               sp.remaining_g AS remaining_g, sp.low_warn_g AS low_warn_g
        FROM slots s
        LEFT JOIN spools sp ON sp.id = s.spool_id
        ORDER BY s.slot_id
        """
    ).fetchall()
    return [dict(r) for r in rows]


def create_print_job(
    conn: sqlite3.Connection,
    *,
    job_key: str,
    filename: str,
    plate_index: int = 1,
    state: str = "RUNNING",
    planned_json: str | None = None,
    last_percent: int = 0,
    started_at: str | None = None,
) -> bool:
    """Create a print job if it does not exist. Returns True if created."""
    started = started_at or utc_now_iso()
    with transaction(conn):
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO print_jobs
            (job_key, filename, plate_index, state, planned_json, last_percent, started_at, finished_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
            """,
            (job_key, filename, plate_index, state, planned_json, int(last_percent), started),
        )
        return cur.rowcount == 1


def get_print_job(conn: sqlite3.Connection, job_key: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM print_jobs WHERE job_key = ?", (job_key,)).fetchone()
    return _row_to_dict(row)


def update_print_job_state(
    conn: sqlite3.Connection,
    job_key: str,
    *,
    state: str,
    last_percent: int | None = None,
    planned_json: str | None = None,
    finished_at: str | None = None,
) -> None:
    fields = ["state = ?"]
    params: list[Any] = [state]
    if last_percent is not None:
        fields.append("last_percent = ?")
        params.append(int(last_percent))
    if planned_json is not None:
        fields.append("planned_json = ?")
        params.append(planned_json)
    if finished_at is not None:
        fields.append("finished_at = ?")
        params.append(finished_at)
    params.append(job_key)
    with transaction(conn):
        cur = conn.execute(f"UPDATE print_jobs SET {', '.join(fields)} WHERE job_key = ?", params)
        if cur.rowcount == 0:
            raise ValueError(f"Print job not found: {job_key}")


def book_usage(
    conn: sqlite3.Connection,
    *,
    spool_id: int,
    delta_g: float,
    source: str,
    job_key: str | None = None,
    note: str | None = None,
    allow_negative_remaining: bool = True,
) -> dict[str, Any]:
    """Apply a weight delta to a spool and write a usage_log entry atomically."""
    with transaction(conn):
        spool = conn.execute("SELECT * FROM spools WHERE id = ?", (spool_id,)).fetchone()
        if spool is None:
            raise ValueError(f"Spool {spool_id} not found")
        new_remaining = float(spool["remaining_g"]) + float(delta_g)
        if not allow_negative_remaining and new_remaining < 0:
            raise ValueError("Remaining weight would become negative")
        conn.execute("UPDATE spools SET remaining_g = ? WHERE id = ?", (new_remaining, spool_id))
        conn.execute(
            """
            INSERT INTO usage_log (spool_id, job_key, delta_g, source, note, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (spool_id, job_key, float(delta_g), source, note, utc_now_iso()),
        )
        updated = conn.execute("SELECT * FROM spools WHERE id = ?", (spool_id,)).fetchone()
        assert updated is not None
        return dict(updated)


def set_tare_g(conn: sqlite3.Connection, *, spool_id: int, tare_g: float) -> dict[str, Any]:
    """Set or correct tare weight for a spool."""
    with transaction(conn):
        spool = conn.execute("SELECT * FROM spools WHERE id = ?", (spool_id,)).fetchone()
        if spool is None:
            raise ValueError(f"Spool {spool_id} not found")
        conn.execute("UPDATE spools SET tare_g = ? WHERE id = ?", (float(tare_g), spool_id))
        updated = conn.execute("SELECT * FROM spools WHERE id = ?", (spool_id,)).fetchone()
        assert updated is not None
        return dict(updated)


def set_remaining_by_gross_weight(
    conn: sqlite3.Connection,
    *,
    spool_id: int,
    gross_g: float,
    source: str = "manual_weigh",
    job_key: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Set remaining weight from a gross scale reading using tare_g."""
    with transaction(conn):
        spool = conn.execute("SELECT * FROM spools WHERE id = ?", (spool_id,)).fetchone()
        if spool is None:
            raise ValueError(f"Spool {spool_id} not found")
        tare_g = spool["tare_g"]
        if tare_g is None:
            raise ValueError("tare_g is not set for this spool; cannot calculate remaining weight from gross weight")
        new_remaining = float(gross_g) - float(tare_g)
        delta_g = new_remaining - float(spool["remaining_g"])
        conn.execute("UPDATE spools SET remaining_g = ? WHERE id = ?", (new_remaining, spool_id))
        conn.execute(
            """
            INSERT INTO usage_log (spool_id, job_key, delta_g, source, note, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (spool_id, job_key, float(delta_g), source, note, utc_now_iso()),
        )
        updated = conn.execute("SELECT * FROM spools WHERE id = ?", (spool_id,)).fetchone()
        assert updated is not None
        return dict(updated)


def archive_spool(conn: sqlite3.Connection, spool_id: int, *, clear_slot: bool = True) -> None:
    with transaction(conn):
        cur = conn.execute("UPDATE spools SET archived = 1 WHERE id = ?", (spool_id,))
        if cur.rowcount == 0:
            raise ValueError(f"Spool {spool_id} not found")
        if clear_slot:
            conn.execute("UPDATE slots SET spool_id = NULL, updated_at = ? WHERE spool_id = ?", (utc_now_iso(), spool_id))


def list_usage_log(conn: sqlite3.Connection, *, limit: int = 10) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT ul.*, s.name AS spool_name
        FROM usage_log ul
        JOIN spools s ON s.id = ul.spool_id
        ORDER BY ul.id DESC
        LIMIT ?
        """,
        (int(limit),),
    ).fetchall()
    return [dict(r) for r in rows]


def get_low_stock_spools(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT * FROM spools
        WHERE archived = 0 AND remaining_g < low_warn_g
        ORDER BY remaining_g ASC, id ASC
        """
    ).fetchall()
    return [dict(r) for r in rows]
