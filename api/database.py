"""
Database connection handling for the RoleRadar API.

Connections come from a small per-process pool instead of a fresh ``psycopg2.connect()`` per request. On Vercel each
warm function instance keeps its pool between invocations, so a request reuses an already-authenticated TLS
connection instead of paying the TCP + TLS + SCRAM handshake again (the dominant cost for short queries).

The pool is written to be safe behind PgBouncer in *transaction* pooling mode (Neon's ``-pooler`` endpoint):

* every checkout ends its transaction (rollback) before the connection goes back, so nothing is left
  "idle in transaction" and no session state leaks between requests;
* nothing relies on session state: no ``SET`` without ``LOCAL``, no server-side prepared statements (psycopg2 never
  creates them), no advisory locks, no LISTEN/NOTIFY, and no startup ``options`` parameter (PgBouncer rejects it);
* a connection that errored at the socket level, or that the server closed while idle, is discarded, not reused.

Settings (environment):
    DATABASE_URL                  preferred; point it at the pooler endpoint in production
    PGHOST/PGPORT/PGUSER/PGPASSWORD/PGDATABASE   fallback for local development and CI
    DB_POOL_MAX                   connections per process (default 4; Vercel runs one request per instance)
    DB_POOL_ACQUIRE_TIMEOUT       seconds to wait for a free connection before failing (default 5)
    DB_CONNECT_TIMEOUT            seconds for a new connection to be established (default 5)
    DB_POOL_PING_AFTER            re-check a connection with SELECT 1 if it sat idle this many seconds (default 60)
    DB_STATEMENT_TIMEOUT_MS       per-transaction statement timeout, applied with SET LOCAL (default 10000; 0 = off)
"""

from contextlib import contextmanager
import logging
import os
import threading
import time
from typing import Generator, List, Optional, Tuple

import psycopg2
from psycopg2 import pool as pg_pool

logger = logging.getLogger("api.database")


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def _connect_kwargs() -> dict:
    """Connection parameters from DATABASE_URL, or from the standard PG* variables."""
    common = {
        "connect_timeout": _int_env("DB_CONNECT_TIMEOUT", 5),
        # TCP keepalives so a connection silently dropped by a NAT/proxy while idle in the pool is detected.
        "keepalives": 1,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 3,
        "application_name": "roleradar-api",
    }
    database_url = os.getenv("DATABASE_URL")
    if database_url:
        return {"dsn": database_url, **common}

    params = {"dbname": os.getenv("PGDATABASE", "jobber")}
    for env_name, key in (("PGUSER", "user"), ("PGPASSWORD", "password"), ("PGHOST", "host"), ("PGPORT", "port")):
        value = os.getenv(env_name)
        if value:
            params[key] = value
    return {**params, **common}


def get_db_connection():
    """A new, unpooled connection (used by scripts and tests that manage their own transaction)."""
    return psycopg2.connect(**_connect_kwargs())


class _Pool:
    """A small LIFO pool of idle connections, created lazily, bounded by a semaphore.

    Written instead of psycopg2.pool because that pool only keeps `minconn` idle connections (and opens all of them
    eagerly at construction), and hands the *same* connection to nested checkouts on one thread. Here: nothing is
    opened until a request needs it (cold starts stay cheap), up to DB_POOL_MAX connections stay open for reuse, and
    callers wait up to DB_POOL_ACQUIRE_TIMEOUT seconds for a free slot rather than failing immediately.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._idle: List[Tuple[object, float]] = []   # (connection, last time it was returned)
        self._slots: Optional[threading.BoundedSemaphore] = None
        self._key: Optional[tuple] = None
        self._kwargs: dict = {}

    def _configure(self) -> threading.BoundedSemaphore:
        kwargs = _connect_kwargs()
        key = tuple(sorted((k, str(v)) for k, v in kwargs.items())) + (os.getenv("DB_POOL_MAX", ""),)
        with self._lock:
            if self._slots is None or self._key != key:  # first use, or the connection settings changed
                self._close_idle_locked()
                self._slots = threading.BoundedSemaphore(max(1, _int_env("DB_POOL_MAX", 4)))
                self._key = key
                self._kwargs = kwargs
            return self._slots

    def _close_idle_locked(self) -> None:
        for conn, _ in self._idle:
            try:
                conn.close()
            except Exception:  # pragma: no cover - best effort
                pass
        self._idle = []

    def close(self) -> None:
        with self._lock:
            self._close_idle_locked()
            self._slots = None
            self._key = None

    def _checkout(self):
        ping_after = _int_env("DB_POOL_PING_AFTER", 60)
        while True:
            with self._lock:
                if not self._idle:
                    kwargs = self._kwargs
                    break
                conn, returned_at = self._idle.pop()
            if conn.closed:
                continue
            if time.monotonic() - returned_at >= ping_after:
                # Idle for a while (e.g. a frozen serverless instance): the server or a proxy may have dropped it.
                try:
                    with conn.cursor() as cur:
                        cur.execute("SELECT 1")
                    conn.rollback()
                except psycopg2.Error:
                    try:
                        conn.close()
                    except Exception:  # pragma: no cover
                        pass
                    continue
            return conn
        return psycopg2.connect(**kwargs)

    def _checkin(self, conn, discard: bool) -> None:
        if not discard and not conn.closed:
            try:
                conn.rollback()  # end the transaction: required for PgBouncer transaction mode
            except Exception:
                discard = True
        if discard or conn.closed:
            try:
                conn.close()
            except Exception:  # pragma: no cover
                pass
            return
        with self._lock:
            self._idle.append((conn, time.monotonic()))

    @contextmanager
    def connection(self):
        slots = self._configure()
        if not slots.acquire(timeout=_int_env("DB_POOL_ACQUIRE_TIMEOUT", 5)):
            raise pg_pool.PoolError("Timed out waiting for a database connection from the pool.")
        conn = None
        discard = False
        try:
            conn = self._checkout()
            yield conn
        except (psycopg2.OperationalError, psycopg2.InterfaceError):
            discard = True  # broken socket / server gone: never hand this connection out again
            raise
        finally:
            try:
                if conn is not None:
                    self._checkin(conn, discard)
            finally:
                slots.release()


_pool = _Pool()


def close_pool() -> None:
    """Close every pooled connection (tests, and a clean shutdown)."""
    _pool.close()


@contextmanager
def get_db_cursor() -> Generator:
    """Cursor on a pooled connection, inside one read transaction that is always rolled back afterwards.

    The API only reads, so rolling back is both the cheapest way to end the transaction and a guarantee that a
    request can never leave a write behind on a shared connection.
    """
    statement_timeout_ms = _int_env("DB_STATEMENT_TIMEOUT_MS", 10_000)
    with _pool.connection() as conn:
        with conn.cursor() as cur:
            if statement_timeout_ms > 0:
                # LOCAL: scoped to this transaction, so it is safe with PgBouncer transaction pooling.
                cur.execute("SET LOCAL statement_timeout = %s", (statement_timeout_ms,))
            yield cur
