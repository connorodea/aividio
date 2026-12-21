from alembic import context

import video_studio.clip_sourcing_models  # noqa: F401 - register clip sourcing tables
import video_studio.descript_drive_model  # noqa: F401 - register workspace media imports
import video_studio.descript_publish_model  # noqa: F401 - register private publish revisions
import video_studio.resolve_journal  # noqa: F401 - register ResolveAttempt with Base.metadata
from video_studio.config import get_settings
from video_studio.db import Base, get_engine

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(url=get_settings().database_url, target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    with get_engine().connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
