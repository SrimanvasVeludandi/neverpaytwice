"""What was asked, what was sent, and how it ended. SQLite, so it survives a crash and needs no server."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS actions (
  id INTEGER PRIMARY KEY, key TEXT UNIQUE NOT NULL, tool TEXT NOT NULL, args TEXT NOT NULL, state TEXT NOT NULL,
  approved INTEGER NOT NULL DEFAULT 0, sent_at REAL, lease_until REAL, result TEXT);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, at REAL NOT NULL, action INTEGER NOT NULL, what TEXT NOT NULL, note TEXT);
CREATE TRIGGER IF NOT EXISTS no_edit BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS no_delete BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
"""
# waiting: needs a person's yes    in_flight: sent, no reply yet    unknown: nobody can tell    failed: proven not to have happened
STATES = ("waiting", "rejected", "in_flight", "unknown", "failed", "done")


class Ledger:
    # ponytail: one SQLite file, so run one gate per file. Move to PostgreSQL if you need several copies of the gate.
    def __init__(self, path: str):
        self.path, self._turn = path, threading.Lock()
        with self._db(begin=None) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def _db(self, begin="BEGIN IMMEDIATE"):
        self._turn.acquire()
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA synchronous=FULL")           # on disk before anything is sent
            if begin:
                db.execute(begin)
            yield db
            if db.in_transaction:
                db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()
            self._turn.release()

    def _event(self, db, action: int, what: str, note: str = "") -> None:
        db.execute("INSERT INTO events (at, action, what, note) VALUES (?, ?, ?, ?)", (time.time(), action, what, note))

    def claim(self, key: str, tool: str, args: dict, needs_approval: bool, lease: float) -> tuple[str, dict]:
        """Decide, in one transaction, what this caller may do: send, check, or neither. Only one caller gets send or check."""
        now = time.time()
        with self._db() as db:
            row = db.execute("SELECT * FROM actions WHERE key = ?", [key]).fetchone()
            if row is None:
                cur = db.execute("INSERT INTO actions (key, tool, args, state) VALUES (?, ?, ?, 'failed')", (key, tool, json.dumps(args)))
                row = db.execute("SELECT * FROM actions WHERE id = ?", [cur.lastrowid]).fetchone()
                self._event(db, row["id"], "asked", json.dumps(args))
            elif row["state"] == "failed" and json.loads(row["args"]) != args:   # it never happened, so new details are a new request
                db.execute("UPDATE actions SET args = ?, approved = 0 WHERE id = ?", (json.dumps(args), row["id"]))
                self._event(db, row["id"], "asked again with new details", json.dumps(args))
                row = db.execute("SELECT * FROM actions WHERE id = ?", [row["id"]]).fetchone()
            verdict = row["state"]
            if verdict == "failed":
                if needs_approval and not row["approved"]:
                    verdict = "waiting"
                    db.execute("UPDATE actions SET state = 'waiting' WHERE id = ?", [row["id"]])
                    self._event(db, row["id"], "waiting for a person")
                else:
                    verdict = "send"
                    db.execute("UPDATE actions SET state = 'in_flight', sent_at = ?, lease_until = ? WHERE id = ?", (now, now + lease, row["id"]))
                    self._event(db, row["id"], "sent")
            elif verdict == "unknown" or (verdict == "in_flight" and row["lease_until"] < now):
                verdict = "check"
                db.execute("UPDATE actions SET state = 'in_flight', lease_until = ? WHERE id = ?", (now + lease, row["id"]))
                self._event(db, row["id"], "checking what happened")
            row = db.execute("SELECT * FROM actions WHERE id = ?", [row["id"]]).fetchone()
            return verdict, dict(row, args=json.loads(row["args"]))

    def finish(self, action: int, state: str, note: str = "", result: str | None = None) -> None:
        with self._db() as db:
            db.execute("UPDATE actions SET state = ?, result = coalesce(?, result) WHERE id = ?", (state, result, action))
            self._event(db, action, state, note)

    def decide(self, action: int, answer: str) -> None:
        """A person's decision: approve or reject a waiting action, or say how an unknown one ended (done or failed)."""
        allowed = {"approve": "waiting", "reject": "waiting", "done": "unknown", "failed": "unknown"}
        with self._db() as db:
            row = db.execute("SELECT state FROM actions WHERE id = ?", [action]).fetchone()
            if row is None or row["state"] != allowed[answer]:
                raise ValueError(f"action {action} is {row['state'] if row else 'not in the ledger'}, so it cannot be marked {answer}")
            state = {"approve": "failed", "reject": "rejected"}.get(answer, answer)
            db.execute("UPDATE actions SET state = ?, approved = max(approved, ?) WHERE id = ?", (state, answer == "approve", action))
            self._event(db, action, f"a person said {answer}")

    def actions(self, *states: str) -> list[dict]:
        with self._db() as db:
            rows = db.execute("SELECT id, tool, args, state FROM actions ORDER BY id").fetchall()
        return [dict(r) for r in rows if not states or r["state"] in states]

    def events(self) -> list[dict]:
        with self._db() as db:
            return [dict(r) for r in db.execute("SELECT * FROM events ORDER BY id")]
