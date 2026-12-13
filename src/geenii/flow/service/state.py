import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pydantic

from geenii.flow.duration import to_seconds
from geenii.flow.service.base import FlowService, register_service, service_method

_SCHEMA = """
CREATE TABLE IF NOT EXISTS state (
    namespace TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    updated REAL NOT NULL,
    expires REAL,
    PRIMARY KEY (namespace, key)
)
"""


class StateServiceConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    namespace: str | None = pydantic.Field(None, description="Scope of the keys; default: the flow name")
    path: str | None = pydantic.Field(None, description="SQLite file; default: flow-state.db in the geenii home")


@register_service("state")
class StateService(FlowService):
    """
    A key-value store kept between runs (SQLite). Values are JSON; entries can expire.
    Flows sharing a namespace share their keys.
    """

    config_model = StateServiceConfig
    title = "State store"
    category = "data"
    icon = "database"

    def open(self):
        c: StateServiceConfig = self.config
        if c.path:
            path = Path(c.path).expanduser()
        else:
            from geenii.config import geenii_home

            path = geenii_home() / "flow-state.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.namespace = c.namespace or (self.ctx.flow_name if self.ctx is not None else None) or "default"
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, timeout=30)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute(_SCHEMA)
        self._db.commit()

    def close(self):
        db = getattr(self, "_db", None)
        if db is not None:
            db.close()
            self._db = None

    def values(self) -> dict:
        return {"namespace": self.config.namespace or (self.ctx.flow_name if self.ctx is not None else None)}

    def _purge(self, key: str | None = None):
        now = time.time()
        if key is None:
            self._db.execute(
                "DELETE FROM state WHERE namespace = ? AND expires IS NOT NULL AND expires <= ?", (self.namespace, now)
            )
        else:
            self._db.execute(
                "DELETE FROM state WHERE namespace = ? AND key = ? AND expires IS NOT NULL AND expires <= ?",
                (self.namespace, key, now),
            )

    @staticmethod
    def _expires(ttl: str | float | int | None) -> float | None:
        seconds = to_seconds(ttl)
        return None if seconds is None else time.time() + seconds

    @service_method
    def get(self, key: str, default: Any = None) -> Any:
        """The value of a key, or `default` if it isn't set (or expired)"""
        with self._lock:
            self._purge(key)
            row = self._db.execute(
                "SELECT value FROM state WHERE namespace = ? AND key = ?", (self.namespace, key)
            ).fetchone()
            self._db.commit()
        return default if row is None else json.loads(row[0])

    @service_method
    def set(self, key: str, value: Any, ttl: str | float | None = None) -> dict:
        """Store a value (JSON); `ttl` like '30d' or seconds makes it expire"""
        text = json.dumps(value, default=str)
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO state (namespace, key, value, updated, expires) VALUES (?, ?, ?, ?, ?)",
                (self.namespace, key, text, time.time(), self._expires(ttl)),
            )
            self._db.commit()
        return {"key": key}

    @service_method
    def put_if_absent(self, key: str, value: Any, ttl: str | float | None = None) -> bool:
        """Store a value only if the key isn't set. True if it was stored."""
        text = json.dumps(value, default=str)
        with self._lock:
            self._purge(key)
            cur = self._db.execute(
                "INSERT OR IGNORE INTO state (namespace, key, value, updated, expires) VALUES (?, ?, ?, ?, ?)",
                (self.namespace, key, text, time.time(), self._expires(ttl)),
            )
            self._db.commit()
        return cur.rowcount == 1

    @service_method
    def delete(self, key: str) -> bool:
        """Remove a key. True if it existed."""
        with self._lock:
            cur = self._db.execute("DELETE FROM state WHERE namespace = ? AND key = ?", (self.namespace, key))
            self._db.commit()
        return cur.rowcount == 1

    @service_method
    def keys(self, prefix: str = "") -> list[str]:
        """The keys (starting with `prefix`), sorted"""
        with self._lock:
            self._purge()
            rows = self._db.execute(
                "SELECT key FROM state WHERE namespace = ? AND substr(key, 1, ?) = ? ORDER BY key",
                (self.namespace, len(prefix), prefix),
            ).fetchall()
            self._db.commit()
        return [r[0] for r in rows]

    @service_method
    def clear(self, prefix: str = "") -> int:
        """Remove all keys (starting with `prefix`). Returns how many."""
        with self._lock:
            cur = self._db.execute(
                "DELETE FROM state WHERE namespace = ? AND substr(key, 1, ?) = ?",
                (self.namespace, len(prefix), prefix),
            )
            self._db.commit()
        return cur.rowcount
