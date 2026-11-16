"""Connection handling and the tiny SQL migration runner."""
from contextlib import contextmanager
from pathlib import Path

import psycopg
from pgvector.psycopg import register_vector
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .config import settings

_pool: ConnectionPool | None = None


def _configure(conn: psycopg.Connection) -> None:
    try:
        register_vector(conn)
    except psycopg.ProgrammingError:
        pass  # extension not created yet (before first migration)
    conn.commit()


def pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        _pool = ConnectionPool(
            settings().database_url,
            min_size=1,
            max_size=8,
            kwargs={"row_factory": dict_row},
            configure=_configure,
            open=True,
        )
    return _pool


@contextmanager
def conn():
    """A pooled connection inside a transaction (commit on success, rollback on error)."""
    with pool().connection() as c:
        yield c


def migrations_dir() -> Path:
    here = Path(__file__).resolve()
    for p in [here.parents[2] / "migrations", Path("/app/migrations"), Path("migrations")]:
        if p.is_dir():
            return p
    raise FileNotFoundError("migrations directory not found")


def migrate() -> list[str]:
    applied: list[str] = []
    with psycopg.connect(settings().database_url, autocommit=False) as c:
        c.execute("CREATE TABLE IF NOT EXISTS public.schema_migrations (name text PRIMARY KEY, applied_at timestamptz DEFAULT now())")
        done = {r[0] for r in c.execute("SELECT name FROM public.schema_migrations")}
        for f in sorted(migrations_dir().glob("*.sql")):
            if f.name in done:
                continue
            c.execute(f.read_text())
            c.execute("INSERT INTO public.schema_migrations(name) VALUES (%s)", (f.name,))
            applied.append(f.name)
        c.commit()
    return applied
