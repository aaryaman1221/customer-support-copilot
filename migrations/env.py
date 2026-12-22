from alembic import context

from support_copilot.review_store import open_database


if context.is_offline_mode():
    raise RuntimeError("Run review migrations against the configured PostgreSQL database")

engine = open_database()
try:
    with engine.connect() as connection:
        context.configure(connection=connection)
        with context.begin_transaction():
            context.run_migrations()
finally:
    engine.dispose()
