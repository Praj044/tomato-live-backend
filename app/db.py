from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import settings


database_url = settings.database_url
if database_url.startswith("postgres://"):
    database_url = "postgresql+psycopg://" + database_url[len("postgres://"):]
elif database_url.startswith("postgresql://"):
    database_url = "postgresql+psycopg://" + database_url[len("postgresql://"):]
connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {}
pool_options = {} if database_url.startswith("sqlite") else {"pool_size": 1, "max_overflow": 0, "pool_recycle": 300}
engine = create_engine(database_url, pool_pre_ping=True, connect_args=connect_args, **pool_options)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def init_db() -> None:
    # Importing here registers all table definitions before create_all.
    from app import models  # noqa: F401

    Base.metadata.create_all(bind=engine)
