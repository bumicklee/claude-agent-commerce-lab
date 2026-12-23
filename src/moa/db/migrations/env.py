from alembic import context
from sqlalchemy import create_engine, pool

config = context.config


def run() -> None:
    engine = create_engine(config.get_main_option("sqlalchemy.url"), poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=None, version_table="moa_schema_version")
        with context.begin_transaction():
            context.run_migrations()


run()
