from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import get_settings


class Base(DeclarativeBase):
    pass


_settings = get_settings()
_connect_args = {"check_same_thread": False} if _settings.database_url.startswith("sqlite") else {}
engine = create_engine(_settings.database_url, connect_args=_connect_args, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class SchemaOutdated(RuntimeError):
    pass


def init_db() -> None:
    from sqlalchemy import inspect

    from app import models  # noqa: F401  (register tables)

    insp = inspect(engine)
    if insp.has_table("users"):
        cols = {c["name"] for c in insp.get_columns("users")}
        if "wa_id_hash" not in cols:
            raise SchemaOutdated(
                "This database was created before phone numbers were encrypted and still holds them in "
                "plain text. For a development database, delete the file (e.g. bijli.db) and restart. "
                "For real data, migrate it first; it is not upgraded automatically.")
    Base.metadata.create_all(engine)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
