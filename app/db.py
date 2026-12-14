import logging
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from sqlalchemy.pool import StaticPool

from .config import settings

log = logging.getLogger("db")


class Base(DeclarativeBase):
    pass


def normalize_url(url: str) -> str:
    """Hosting providers hand out postgres:// or postgresql:// URLs; use the psycopg 3 driver."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def make_engine(url: str):
    url = normalize_url(url)
    if url.startswith("sqlite"):
        kw = {"connect_args": {"check_same_thread": False}}
        if url in ("sqlite://", "sqlite:///:memory:"):
            kw["poolclass"] = StaticPool
        return create_engine(url, **kw)
    return create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=10, pool_recycle=1800)


engine = make_engine(settings.DATABASE_URL)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def configure(url: str):
    """Point the app at another database (used by tests)."""
    global engine
    engine = make_engine(url)
    SessionLocal.configure(bind=engine)
    return engine


def init_db():
    """Bring the database schema up to date.

    Tests (APP_ENV=test) build tables straight from the models. Everywhere else the schema is
    owned by Alembic migrations (migrations/versions). A database made by an older version of
    this app (tables but no alembic_version) gets its missing columns added once, is stamped at
    the first migration, and then upgraded like any other."""
    from . import models  # noqa: F401
    if settings.APP_ENV == "test":
        Base.metadata.create_all(engine)
        return
    migrate()


def _alembic_config():
    from alembic.config import Config
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.attributes["engine"] = engine
    return cfg


def migrate(revision: str = "head") -> None:
    """Run Alembic migrations. On Postgres an advisory lock makes parallel starts (several web
    processes) wait for each other instead of migrating twice."""
    from alembic import command
    from sqlalchemy import inspect, text
    from . import models  # noqa: F401  (fills Base.metadata)
    cfg = _alembic_config()
    lock = engine.connect() if engine.dialect.name == "postgresql" else None
    try:
        if lock is not None:
            lock.execute(text("SELECT pg_advisory_lock(727274)"))
        insp = inspect(engine)
        legacy = set(insp.get_table_names()) & set(Base.metadata.tables)
        if legacy and not insp.has_table("alembic_version"):
            log.info("existing database without migrations: adding missing columns and stamping baseline")
            Base.metadata.create_all(engine)  # tables an old version never made
            add_missing_columns()
            command.stamp(cfg, BASELINE_REVISION)
        command.upgrade(cfg, revision)
    finally:
        if lock is not None:
            lock.execute(text("SELECT pg_advisory_unlock(727274)"))
            lock.close()


BASELINE_REVISION = "0001_initial"


def add_missing_columns():
    """Tiny forward-only migration: add columns that newer versions introduced to tables an
    older version already created (keeps an existing data/app.db working after an upgrade)."""
    from sqlalchemy import inspect, text
    insp = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            have = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in have:
                    continue
                ddl = col.type.compile(dialect=engine.dialect)
                default = col.default.arg if col.default is not None and not callable(col.default.arg) else None
                if isinstance(default, bool):
                    default_sql = f" DEFAULT {int(default) if engine.dialect.name == 'sqlite' else str(default).upper()}"
                elif isinstance(default, (int, float)):
                    default_sql = f" DEFAULT {default}"
                elif isinstance(default, str):
                    default_sql = " DEFAULT '" + default.replace("'", "''") + "'"
                else:
                    default_sql = ""
                conn.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {ddl}{default_sql}'))


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
