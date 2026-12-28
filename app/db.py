from __future__ import annotations

from pathlib import Path

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.models import Base


def build_engine(database_url: str) -> Engine:
    """Build a SQLAlchemy engine for SQLite (local/tests) or MySQL (runtime)."""
    url = make_url(database_url)
    kwargs: dict = {"pool_pre_ping": True, "future": True}
    if url.get_backend_name() == "sqlite":
        kwargs["connect_args"] = {"check_same_thread": False}
        if url.database and url.database != ":memory:" and not url.database.startswith("file:"):
            Path(url.database).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        if url.database in (None, "", ":memory:"):
            kwargs["poolclass"] = StaticPool
    engine = create_engine(database_url, **kwargs)

    if url.get_backend_name() == "sqlite":
        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_connection, _connection_record):  # pragma: no cover - glue
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    return engine


def create_sessionmaker(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)


def _backfill_memory_schema(engine: Engine) -> None:
    """Small forward-only migration for the memory v1 columns.

    ``create_all`` does not add columns to an existing table.  The repository
    keeps a local SQLite file across runs, so add the new memory columns in
    place instead of asking the user to delete their data.
    """
    columns = {column["name"] for column in inspect(engine).get_columns("memory_entries")}
    additions = {
        "version": "INTEGER NOT NULL DEFAULT 1",
        "source": "VARCHAR(32) NOT NULL DEFAULT 'seed'",
        "source_application_id": "VARCHAR(64)",
        "confirmed_at": "DATETIME",
    }
    with engine.begin() as connection:
        for name, ddl_type in additions.items():
            if name not in columns:
                connection.execute(
                    text(f"ALTER TABLE memory_entries ADD COLUMN {name} {ddl_type}")
                )
        connection.execute(
            text(
                "UPDATE memory_entries SET confirmed_at = updated_at "
                "WHERE confirmed_at IS NULL"
            )
        )


def create_schema(engine: Engine) -> None:
    Base.metadata.create_all(engine)
    _backfill_memory_schema(engine)
