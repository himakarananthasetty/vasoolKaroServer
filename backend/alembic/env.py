from logging.config import fileConfig

from sqlalchemy import engine_from_config, pool

from alembic import context
from src.core.config import get_settings
from src.db.models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata
VERSION_TABLE = "master_vasoolkaro"


def _sync_url() -> str:
    url = get_settings().database_url
    return url


def run_migrations_offline() -> None:
    context.configure(
        url=_sync_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        transaction_per_migration=True,
        version_table=VERSION_TABLE,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = _sync_url()
    connectable = engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        # Existing databases carry Alembic's default version table. Move it to
        # master_vasoolkaro before configuring the context so the history is read
        # from the new table and future revisions are stamped there.
        with connection.begin():
            connection.exec_driver_sql(
                """DO $$ BEGIN
  IF to_regclass('public.master_vasoolkaro') IS NULL
     AND to_regclass('public.alembic_version') IS NOT NULL THEN
    ALTER TABLE public.alembic_version RENAME TO master_vasoolkaro;
  END IF;
END $$;"""
            )
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            transaction_per_migration=True,
            version_table=VERSION_TABLE,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
