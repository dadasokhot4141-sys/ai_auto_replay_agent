"""Alembic environment: uses the app's own engine and models."""
from alembic import context

from app import models  # noqa: F401  (registers every table on Base.metadata)
from app.db import Base, engine as app_engine

config = context.config
target_metadata = Base.metadata


def run_migrations_offline():
    context.configure(url=str(app_engine.url), target_metadata=target_metadata,
                      literal_binds=True, render_as_batch=app_engine.dialect.name == "sqlite")
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online():
    engine = config.attributes.get("engine") or app_engine
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata,
                          render_as_batch=connection.dialect.name == "sqlite", compare_type=True)
        with context.begin_transaction():
            context.run_migrations()
        connection.commit()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
