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
* a connection that errored at the socket level, that sat idle too long, or that belongs to a pool generation
  that was reconfigured or closed while it was checked out, is closed, never reused.

Settings (environment):
    DATABASE_URL                  preferred; point it at the pooler endpoint in production
    PGHOST/PGPORT/PGUSER/PGPASSWORD/PGDATABASE   fallback for local development and CI
    DB_POOL_MAX                   connections per process (default 4; Vercel runs one request per instance)
    DB_POOL_ACQUIRE_TIMEOUT       seconds to wait for a free connection before failing (default 5)
    DB_CONNECT_TIMEOUT            seconds for a new connection to be established (default 5)
    DB_POOL_MAX_IDLE_SECONDS      an idle connection older than this is closed and replaced, never probed (default 60)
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


class _Generation:
    """One configuration of the pool: its connection settings, its slot semaphore and its idle connections.

    Reconfiguring (the DSN or pool size changed) or closing the pool retires the current generation and starts a new
    one. Every checkout remembers the generation it came from and is returned to *that* generation only. A connection
    checked out before a reconfiguration is therefore closed on return instead of joining a pool that now points at a
    different database, and its slot is released on the semaphore it was taken from.
    """

    __slots__ = ("kwargs", "key", "slots", "idle", "retired")

    def __init__(self, kwargs: dict, key: tuple, size: int) -> None:
        self.kwargs = kwargs
        self.key = key
        self.slots = threading.BoundedSemaphore(size)
        self.idle: List[Tuple[object, float]] = []   # (connection, monotonic time it was returned)
        self.retired = False


class _Pool:
    """A small LIFO pool of idle connections, created lazily, bounded by a semaphore.

    Written instead of psycopg2.pool because that pool only keeps `minconn` idle connections (and opens all of them
    eagerly at construction), and hands the *same* connection to nested checkouts on one thread. Here: nothing is
    opened until a request needs it (cold starts stay cheap), up to DB_POOL_MAX connections stay open for reuse, and
    callers wait up to DB_POOL_ACQUIRE_TIMEOUT seconds for a free slot rather than failing immediately.

    A connection idle for longer than DB_POOL_MAX_IDLE_SECONDS is closed and replaced by a new connection (bounded by
    connect_timeout) instead of being probed: a probe on a half-dead socket can block for the TCP timeout while the
    request holds a pool slot, before any statement_timeout applies.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._gen: Optional[_Generation] = None

    def _current(self) -> _Generation:
        kwargs = _connect_kwargs()
        size = max(1, _int_env("DB_POOL_MAX", 4))
        key = tuple(sorted((k, str(v)) for k, v in kwargs.items())) + (size,)
        with self._lock:
            if self._gen is None or self._gen.key != key:  # first use, or the connection settings changed
                if self._gen is not None:
                    self._retire_locked(self._gen)
                self._gen = _Generation(kwargs, key, size)
            return self._gen

    @staticmethod
    def _close_quietly(conn) -> None:
        try:
            conn.close()
        except Exception:  # pragma: no cover - best effort
            pass

    def _retire_locked(self, gen: _Generation) -> None:
        gen.retired = True
        for conn, _ in gen.idle:
            self._close_quietly(conn)
        gen.idle = []

    def close(self) -> None:
        with self._lock:
            if self._gen is not None:
                self._retire_locked(self._gen)
            self._gen = None

    def _checkout(self, gen: _Generation):
        max_idle = _int_env("DB_POOL_MAX_IDLE_SECONDS", 60)
        while True:
            with self._lock:
                if not gen.idle:
                    break
                conn, returned_at = gen.idle.pop()
            if conn.closed or time.monotonic() - returned_at > max_idle:
                # Possibly dropped by the server or a proxy while idle (e.g. a frozen serverless instance):
                # don't probe it, replace it. psycopg2.connect is bounded by connect_timeout.
                self._close_quietly(conn)
                continue
            return conn
        return psycopg2.connect(**gen.kwargs)

    def _checkin(self, gen: _Generation, conn, discard: bool) -> None:
        if not discard and not conn.closed:
            try:
                conn.rollback()  # end the transaction: required for PgBouncer transaction mode
            except Exception:
                discard = True
        with self._lock:
            if not (discard or conn.closed or gen.retired):
                gen.idle.append((conn, time.monotonic()))
                return
        self._close_quietly(conn)  # broken, or its generation was reconfigured/closed while it was checked out

    @contextmanager
    def connection(self):
        gen = self._current()
        if not gen.slots.acquire(timeout=_int_env("DB_POOL_ACQUIRE_TIMEOUT", 5)):
            raise pg_pool.PoolError("Timed out waiting for a database connection from the pool.")
        conn = None
        discard = False
        try:
            conn = self._checkout(gen)
            yield conn
        except (psycopg2.OperationalError, psycopg2.InterfaceError):
            discard = True  # broken socket / server gone: never hand this connection out again
            raise
        finally:
            try:
                if conn is not None:
                    self._checkin(gen, conn, discard)
            finally:
                gen.slots.release()  # the semaphore this checkout was taken from, even if the pool moved on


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
