"""Database engine, session factory, and declarative base for SeatDesk."""
import os
from collections.abc import Generator
from typing import Any

from dotenv import load_dotenv
from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL") or "sqlite:///./seatdesk.db"
IS_SQLITE = DATABASE_URL.startswith("sqlite")
# Signed integer ceilings: 32-bit SQL INTEGER (PostgreSQL) and 64-bit SQLite INTEGER.
DB_INT_MAX = 2_147_483_647
SQLITE_INT_MAX = (1 << 63) - 1

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False, "timeout": 30.0} if IS_SQLITE else {},
    pool_pre_ping=not IS_SQLITE,
)

if IS_SQLITE:
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.close()


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    """Base class for all ORM models."""


def get_db() -> Generator[Session, None, None]:
    """Yield a database session and ensure it always closes."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
