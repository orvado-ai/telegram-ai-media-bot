"""Async SQLAlchemy engine with explicit SQLite WAL, busy_timeout, FK, and BEGIN IMMEDIATE."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from media_bot.db.models import Base


def _ensure_sqlite_parent_dir(database_url: str) -> None:
    """Create parent directory for local file-based SQLite URLs if missing."""
    prefix = "sqlite+aiosqlite:///"
    if not database_url.startswith(prefix):
        return
    raw_path = database_url[len(prefix) :].split("?", 1)[0]
    if not raw_path or raw_path == ":memory:":
        return
    path = Path(raw_path)
    path.parent.mkdir(parents=True, exist_ok=True)


class Database:
    """Manages AsyncEngine and session factory configured for safe SQLite concurrency."""

    def __init__(self, database_url: str, busy_timeout_ms: int = 5000) -> None:
        self.database_url = database_url
        self.busy_timeout_ms = busy_timeout_ms
        self._is_sqlite = database_url.startswith("sqlite")
        _ensure_sqlite_parent_dir(database_url)

        connect_args: dict[str, Any] = {}
        if self._is_sqlite:
            # timeout in seconds for sqlite3 module wait on locks
            connect_args["timeout"] = max(5.0, busy_timeout_ms / 1000.0)

        self.engine: AsyncEngine = create_async_engine(
            database_url,
            echo=False,
            future=True,
            connect_args=connect_args,
        )

        if self._is_sqlite:
            self._configure_sqlite_events()

        self.session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            bind=self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )

    def _configure_sqlite_events(self) -> None:
        busy_timeout = self.busy_timeout_ms

        @event.listens_for(self.engine.sync_engine, "connect")
        def _on_connect(dbapi_connection: Any, _connection_record: Any) -> None:
            # Disable pysqlite implicit BEGIN so SQLAlchemy issues explicit BEGIN IMMEDIATE.
            dbapi_connection.isolation_level = None
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute(f"PRAGMA busy_timeout={busy_timeout}")
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA synchronous=NORMAL")
            finally:
                cursor.close()

        @event.listens_for(self.engine.sync_engine, "begin")
        def _on_begin(conn: Any) -> None:
            conn.exec_driver_sql("BEGIN IMMEDIATE")

    async def init_models(self) -> None:
        """Create schema tables if they do not exist (useful for fresh startup and tests)."""
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    async def check_sqlite_pragmas(self) -> dict[str, Any]:
        """Read back active SQLite PRAGMAs for health checks and tests."""
        if not self._is_sqlite:
            return {}
        async with self.engine.connect() as conn:
            journal = (await conn.execute(text("PRAGMA journal_mode"))).scalar_one()
            busy = (await conn.execute(text("PRAGMA busy_timeout"))).scalar_one()
            fk = (await conn.execute(text("PRAGMA foreign_keys"))).scalar_one()
            return {
                "journal_mode": str(journal).lower(),
                "busy_timeout": int(busy),
                "foreign_keys": int(fk),
            }

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        """Open a standard async session (read queries or explicit commit)."""
        async with self.session_factory() as sess:
            yield sess

    @asynccontextmanager
    async def write_tx(self) -> AsyncIterator[AsyncSession]:
        """Open a write session backed by an explicit BEGIN IMMEDIATE transaction.

        Never perform network I/O inside this context manager.
        """
        async with self.session_factory() as sess, sess.begin():
            yield sess

    async def close(self) -> None:
        """Dispose the underlying engine and connection pool."""
        await self.engine.dispose()


@asynccontextmanager
async def begin_immediate(db: Database) -> AsyncIterator[AsyncSession]:
    """Convenience wrapper for an explicit BEGIN IMMEDIATE write transaction."""
    async with db.write_tx() as session:
        yield session
