from alembic import context
from krypton.db import Base, engine

if context.is_offline_mode():
    raise RuntimeError("Use a connected PostgreSQL database")
with engine.connect() as connection:
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()
