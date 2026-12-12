"""Small SQLite store: audit trail, alert history, work orders and technician feedback.

Survives server restarts (the simulation itself is in memory). File:
data/runtime/pdm.db (gitignored).
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime

from pdm.config import RUNTIME_DIR


class Store:
    def __init__(self, path=None):
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        self.path = str(path or RUNTIME_DIR / "pdm.db")
        self.lock = threading.Lock()
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY, ts TEXT, sim_hour INTEGER,
                actor TEXT, role TEXT, action TEXT, detail TEXT);
            CREATE TABLE IF NOT EXISTS records (kind TEXT, id TEXT, ts TEXT, body TEXT,
                PRIMARY KEY (kind, id));
        """)
        self.db.commit()

    def audit(self, actor: str, role: str, action: str, detail: str = "", sim_hour: int | None = None):
        with self.lock:
            self.db.execute("INSERT INTO audit (ts, sim_hour, actor, role, action, detail) VALUES (?,?,?,?,?,?)",
                            (datetime.now().isoformat(timespec="seconds"), sim_hour, actor, role, action, detail))
            self.db.commit()

    def list_audit(self, limit: int = 100) -> list[dict]:
        with self.lock:
            cur = self.db.execute("SELECT ts, sim_hour, actor, role, action, detail FROM audit "
                                  "ORDER BY id DESC LIMIT ?", (limit,))
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, r, strict=False)) for r in cur.fetchall()]

    def save(self, kind: str, rid: str, body: dict):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO records (kind, id, ts, body) VALUES (?,?,?,?)",
                            (kind, rid, datetime.now().isoformat(timespec="seconds"),
                             json.dumps(body, default=str)))
            self.db.commit()

    def list(self, kind: str, limit: int = 200) -> list[dict]:
        with self.lock:
            cur = self.db.execute("SELECT body FROM records WHERE kind=? ORDER BY ts DESC LIMIT ?", (kind, limit))
            return [json.loads(r[0]) for r in cur.fetchall()]
