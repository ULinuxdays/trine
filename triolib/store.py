import json
import re
import sqlite3
import sys
import time
from contextlib import contextmanager, suppress
from pathlib import Path

from . import paths
from .usage import Usage


def board_text(text: str) -> str:
    return " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", text).split())


MAX_ID = 2**63 - 1
OPEN_RETRY_SECONDS = 5.0
ACTIVE = ("queued", "running")
TERMINAL = ("done", "failed", "stopped_over_cap", "timed_out", "cancelled")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    n INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT, flow TEXT, spend TEXT, cwd TEXT, task TEXT, manager TEXT,
    workers TEXT, manager_tier TEXT, worker_tier TEXT, subagents INTEGER,
    review_rounds INTEGER, parallel INTEGER, ceiling INTEGER,
    status TEXT, created REAL
);
CREATE TABLE IF NOT EXISTS jobs (
    n INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT, tool TEXT, role TEXT, tier TEXT, read_only INTEGER,
    prompt TEXT, parent TEXT, session_id TEXT, session_total TEXT,
    status TEXT, pid INTEGER, cap INTEGER, usage TEXT, result TEXT,
    structured TEXT, schema TEXT, error TEXT,
    created REAL, started REAL, finished REAL
);
CREATE INDEX IF NOT EXISTS jobs_run ON jobs(run_id);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT, sender TEXT, recipient TEXT, body TEXT, created REAL
);
CREATE INDEX IF NOT EXISTS messages_run ON messages(run_id);
"""

# column -> (kind, default); kind decides how a value is encoded and decoded
_RUN_FIELDS = {
    "mode": ("plain", None), "flow": ("plain", None), "spend": ("plain", None),
    "cwd": ("plain", None), "task": ("plain", ""), "manager": ("plain", None),
    "workers": ("json", []), "manager_tier": ("plain", None),
    "worker_tier": ("plain", None), "subagents": ("plain", 0),
    "review_rounds": ("plain", 0), "parallel": ("plain", 0),
    "ceiling": ("plain", 0), "status": ("plain", "active"),
}
_JOB_FIELDS = {
    "run_id": ("plain", None), "tool": ("plain", None), "role": ("plain", None),
    "tier": ("plain", None), "read_only": ("bool", False),
    "prompt": ("plain", ""), "parent": ("plain", None),
    "session_id": ("plain", None), "session_total": ("usage", None),
    "status": ("plain", "queued"), "pid": ("plain", None), "cap": ("plain", None),
    "usage": ("usage", Usage()), "result": ("plain", ""),
    "structured": ("json", None), "schema": ("json", None),
    "error": ("plain", ""), "started": ("plain", None), "finished": ("plain", None),
}


def _encode(kind, value):
    if kind == "json":
        return None if value is None else json.dumps(value)
    if kind == "usage":
        return None if value is None else json.dumps(value.to_dict())
    if kind == "bool":
        return int(bool(value))
    return value


def _decode(kind, value):
    if kind == "json":
        return None if value is None else json.loads(value)
    if kind == "usage":
        return None if value is None else Usage.from_dict(json.loads(value))
    if kind == "bool":
        return bool(value)
    return value


def _check(fields, allowed):
    for key in fields:
        if key not in allowed:
            raise ValueError(f"unknown field: {key}")


def _use_wal(conn, seconds):
    # Concurrent first opens can fail here without invoking SQLite's busy handler.
    deadline = time.monotonic() + seconds
    while True:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


class Store:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else paths.db_path()
        self.conn = None
        try:
            self.conn = sqlite3.connect(str(self.path), timeout=0,
                                        isolation_level=None)
            self.conn.row_factory = sqlite3.Row
            _use_wal(self.conn, OPEN_RETRY_SECONDS)
            self.conn.execute("PRAGMA busy_timeout = 30000")
            self.conn.executescript(_SCHEMA)
        except (sqlite3.Error, OSError) as e:
            if self.conn is not None:
                self.conn.close()
            raise paths.StateError(self.path.parent, e) from None

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def transaction(self):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self
            self.conn.execute("COMMIT")
        except BaseException:
            try:
                self.rollback_open_transaction()
            except sqlite3.Error as error:
                with suppress(OSError, ValueError):  # stderr may also be unavailable
                    detail = " ".join(str(error).splitlines())
                    print(f"trio: ROLLBACK failed: {detail}", file=sys.stderr)
            raise

    def rollback_open_transaction(self) -> None:
        """Roll back a transaction an interruption left open; do nothing otherwise."""
        if self.conn.in_transaction:
            self.conn.execute("ROLLBACK")

    # -- shared helpers

    def _insert(self, table, specs, fields, extra):
        _check(fields, specs)
        cols = dict(extra)
        for key, (kind, default) in specs.items():
            cols[key] = _encode(kind, fields.get(key, default))
        names = ", ".join(cols)
        marks = ", ".join("?" for _ in cols)
        cur = self.conn.execute(
            f"INSERT INTO {table} ({names}) VALUES ({marks})", list(cols.values()))
        return cur.lastrowid

    def _update(self, table, specs, prefix, item_id, fields):
        _check(fields, specs)
        if not fields:
            return
        sets = ", ".join(f"{k} = ?" for k in fields)
        values = [_encode(specs[k][0], v) for k, v in fields.items()]
        self.conn.execute(f"UPDATE {table} SET {sets} WHERE n = ?",
                          values + [_number(prefix, item_id)])

    @staticmethod
    def _row_to_dict(row, specs, prefix):
        out = {"id": f"{prefix}{row['n']}"}
        for key, (kind, _) in specs.items():
            out[key] = _decode(kind, row[key])
        out["created"] = row["created"]
        return out

    # -- runs

    def create_run(self, **fields) -> dict:
        n = self._insert("runs", _RUN_FIELDS, fields, {"created": time.time()})
        return self.get_run(f"r{n}")

    def get_run(self, run_id) -> dict | None:
        n = _number("r", run_id)
        row = self.conn.execute("SELECT * FROM runs WHERE n = ?", (n,)).fetchone()
        return self._row_to_dict(row, _RUN_FIELDS, "r") if row else None

    def list_runs(self, limit: int = 20) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM runs ORDER BY n DESC LIMIT ?", (limit,)).fetchall()
        return [self._row_to_dict(r, _RUN_FIELDS, "r") for r in rows]

    def update_run(self, run_id, **fields) -> None:
        self._update("runs", _RUN_FIELDS, "r", run_id, fields)

    # -- jobs

    def create_job(self, **fields) -> dict:
        n = self._insert("jobs", _JOB_FIELDS, fields, {"created": time.time()})
        return self.get_job(f"j{n}")

    def get_job(self, job_id) -> dict | None:
        n = _number("j", job_id)
        row = self.conn.execute("SELECT * FROM jobs WHERE n = ?", (n,)).fetchone()
        return self._row_to_dict(row, _JOB_FIELDS, "j") if row else None

    def list_jobs(self, run_id) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM jobs WHERE run_id = ? ORDER BY n", (run_id,)).fetchall()
        return [self._row_to_dict(r, _JOB_FIELDS, "j") for r in rows]

    def jobs_created_since(self, since: float) -> list[dict]:
        """Only what counting usage needs: id, tool, usage and created."""
        rows = self.conn.execute("SELECT n, tool, usage, created FROM jobs WHERE created >= ? "
                                 "ORDER BY n", (since,)).fetchall()
        return [{"id": f"j{r['n']}", "tool": r["tool"], "usage": _decode("usage", r["usage"]),
                 "created": r["created"]} for r in rows]

    def update_job(self, job_id, **fields) -> None:
        self._update("jobs", _JOB_FIELDS, "j", job_id, fields)

    # -- messages

    def post(self, run_id, sender, body, recipient=None) -> int | None:
        body = board_text(body)
        if not body:
            return None
        cur = self.conn.execute(
            "INSERT INTO messages (run_id, sender, recipient, body, created)"
            " VALUES (?, ?, ?, ?, ?)",
            (run_id, sender, recipient, body, time.time()))
        return cur.lastrowid

    def message_count(self, run_id) -> int:
        return self.conn.execute("SELECT count(*) FROM messages WHERE run_id = ?",
                                 (run_id,)).fetchone()[0]

    def messages(self, run_id, since: int = 0, limit: int | None = None) -> list[dict]:
        sql = ("SELECT * FROM messages WHERE run_id = ? AND id > ? ORDER BY id DESC")
        args = [run_id, since]
        if limit is not None:
            sql += " LIMIT ?"
            args.append(limit)
        rows = self.conn.execute(sql, args).fetchall()
        return [dict(r) for r in reversed(rows)]


def _number(prefix, item_id) -> int:
    """Row number behind an id like 'r3'; -1 (matches nothing) if malformed.

    Only the canonical spelling is an id: 'r03' names nothing, as does 'r' with more
    than 18 digits (sqlite's integers stop short of 19)."""
    text = str(item_id)
    digits = text[len(prefix):]
    if (text.startswith(prefix) and digits.isascii() and digits.isdigit() and len(digits) <= 18
            and str(int(digits)) == digits):
        return int(digits)
    return -1
