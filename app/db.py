from __future__ import annotations

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.domain.models import Base


def _enable_sqlite_foreign_keys(engine: Engine) -> None:
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


class Database:
    def __init__(self, url: str) -> None:
        self.url = url
        is_sqlite = url.startswith("sqlite")
        connect_args = {"check_same_thread": False} if is_sqlite else {}
        engine_kwargs: dict = {
            "connect_args": connect_args,
            "future": True,
            "pool_pre_ping": True,
        }
        if is_sqlite and url in {"sqlite://", "sqlite+pysqlite:///:memory:"}:
            engine_kwargs["poolclass"] = StaticPool
        self.engine = create_engine(url, **engine_kwargs)
        if is_sqlite:
            _enable_sqlite_foreign_keys(self.engine)
        self.SessionLocal = sessionmaker(
            bind=self.engine,
            autoflush=False,
            expire_on_commit=False,
            future=True,
        )

    @property
    def dialect_name(self) -> str:
        return self.engine.dialect.name

    def create_schema(self) -> None:
        if self.dialect_name == "mysql":
            # Multiple workers may start together on an empty database. Use a
            # MySQL advisory lock so only one runs CREATE TABLE at a time.
            with self.engine.connect() as connection:
                acquired = connection.execute(
                    text("SELECT GET_LOCK('after_sales_schema_init', 30)")
                ).scalar_one()
                if acquired != 1:
                    raise RuntimeError("could not acquire MySQL schema initialization lock")
                try:
                    Base.metadata.create_all(connection)
                    connection.commit()
                finally:
                    connection.execute(text("SELECT RELEASE_LOCK('after_sales_schema_init')"))
                    connection.commit()
            return
        Base.metadata.create_all(self.engine)

    def session(self) -> Session:
        return self.SessionLocal()
