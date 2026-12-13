import base64
import datetime as dt
import re
import sqlite3
import threading
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pydantic

from geenii.flow.service.base import FlowService, register_service, service_method

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")


class DatabaseServiceConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    url: str = pydantic.Field(
        ...,
        description="sqlite:///path/to/file.db (sqlite:///:memory: for a scratch database) "
        "or postgresql://user:${secrets.DB_PASSWORD}@host/db (needs the psycopg package)",
    )
    read_only: bool = pydantic.Field(False, description="Refuse writes")
    timeout: float = pydantic.Field(30.0, description="Seconds to wait for a lock / to connect")

    @pydantic.field_validator("url")
    @classmethod
    def _scheme(cls, v: str) -> str:
        if not v.startswith(("sqlite:///", "postgresql://", "postgres://")):
            raise ValueError("url must start with sqlite:/// or postgresql://")
        return v


def jsonable(value: Any) -> Any:
    """Database values as JSON-friendly values"""
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode()
    return value


def quote_identifier(name: str) -> str:
    if not _IDENTIFIER.match(name):
        raise ValueError(f"Invalid table or column name '{name}'")
    return ".".join(f'"{part}"' for part in name.split("."))


@register_service("database")
class DatabaseService(FlowService):
    """
    A SQL database: SQLite (built in) or PostgreSQL (with the psycopg package).
    Parameters are passed separately from the SQL: SQLite uses ? or :name,
    PostgreSQL %s or %(name)s.
    """

    config_model = DatabaseServiceConfig
    title = "SQL database"
    category = "data"
    icon = "database"
    thread_safe = False  # one connection

    def open(self):
        c: DatabaseServiceConfig = self.config
        self._lock = threading.Lock()
        if c.url.startswith("sqlite:///"):
            self.driver = "sqlite"
            path = c.url[len("sqlite:///") :]
            if path == ":memory:":
                self.conn = sqlite3.connect(":memory:", timeout=c.timeout, check_same_thread=False)
            else:
                file = Path(path).expanduser()
                if c.read_only:
                    self.conn = sqlite3.connect(
                        f"{file.resolve().as_uri()}?mode=ro", uri=True, timeout=c.timeout, check_same_thread=False
                    )
                else:
                    file.parent.mkdir(parents=True, exist_ok=True)
                    self.conn = sqlite3.connect(str(file), timeout=c.timeout, check_same_thread=False)
            self.conn.row_factory = sqlite3.Row
            if c.read_only:
                self.conn.execute("PRAGMA query_only = ON")
        else:
            self.driver = "postgresql"
            try:
                import psycopg
                from psycopg.rows import dict_row
            except ImportError:
                raise RuntimeError(
                    "The database service needs the psycopg package for PostgreSQL: pip install 'psycopg[binary]'"
                ) from None
            self.conn = psycopg.connect(c.url, row_factory=dict_row, connect_timeout=int(c.timeout))
            if c.read_only:
                self.conn.read_only = True

    def close(self):
        conn = getattr(self, "conn", None)
        if conn is not None:
            conn.close()
            self.conn = None

    def values(self) -> dict:
        u = urlsplit(self.config.url)
        database = u.path.lstrip("/") if self.config.url.startswith("postgres") else self.config.url[10:]
        return {"driver": "sqlite" if u.scheme == "sqlite" else "postgresql", "database": database, "host": u.hostname}

    def _run(self, sql: str, params: Any, fetch: bool) -> Any:
        with self._lock:
            cur = self.conn.cursor()
            try:
                cur.execute(sql, params if params is not None else ())
                if fetch:
                    rows = cur.fetchall() if cur.description else []
                    result = [{k: jsonable(row[k]) for k in row.keys()} for row in rows]
                else:
                    result = {"rowcount": cur.rowcount, "lastrowid": getattr(cur, "lastrowid", None)}
                self.conn.commit()
                return result
            except Exception:
                self.conn.rollback()
                raise
            finally:
                cur.close()

    @service_method
    def query(self, sql: str, params: list | dict | None = None) -> list[dict]:
        """Run a query; returns the rows as objects"""
        return self._run(sql, params, fetch=True)

    @service_method
    def execute(self, sql: str, params: list | dict | None = None) -> dict:
        """Run a statement (INSERT, UPDATE, DELETE, DDL); returns rowcount and lastrowid"""
        return self._run(sql, params, fetch=False)

    @service_method
    def insert_rows(self, table: str, rows: list[dict]) -> dict:
        """Insert objects as rows (keys are column names) in one transaction; returns the count"""
        if not rows:
            return {"count": 0}
        columns = list(dict.fromkeys(k for row in rows for k in row))
        cols = ", ".join(quote_identifier(col) for col in columns)
        marks = ", ".join(["?" if self.driver == "sqlite" else "%s"] * len(columns))
        sql = f"INSERT INTO {quote_identifier(table)} ({cols}) VALUES ({marks})"
        values = [tuple(row.get(col) for col in columns) for row in rows]
        with self._lock:
            cur = self.conn.cursor()
            try:
                cur.executemany(sql, values)
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise
            finally:
                cur.close()
        return {"count": len(rows)}
