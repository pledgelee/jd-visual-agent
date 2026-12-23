from hashlib import sha256
import re

from psycopg2.errors import UndefinedTable

from backend.settings import ROOT


MIGRATIONS = ROOT / "migrations"


class SchemaMismatch(RuntimeError):
    """The deployed migration files and the database history differ."""


def migration_files() -> list[tuple[str, str, str]]:
    files = []
    versions = set()
    for path in sorted(MIGRATIONS.glob("*.sql")):
        if not re.fullmatch(r"[0-9]{4}_[a-z0-9_]+\.sql", path.name) or path.name[:4] in versions:
            raise SchemaMismatch("Invalid or duplicate migration version")
        versions.add(path.name[:4])
        source = path.read_text(encoding="utf-8")
        files.append((path.name, sha256(source.encode("utf-8")).hexdigest(), source))
    if not files:
        raise SchemaMismatch("No migration files found")
    return files


def applied_migrations(cursor) -> list[tuple[str, str]]:
    cursor.execute("SELECT filename, checksum FROM migration_history ORDER BY filename")
    return cursor.fetchall()


def check_schema(cursor):
    try:
        actual = applied_migrations(cursor)
    except UndefinedTable as error:
        raise SchemaMismatch("The migration history has not been initialized") from error
    if actual != [(name, checksum) for name, checksum, _ in migration_files()]:
        raise SchemaMismatch("The database schema requires the matching migration files")


def migrate(cursor) -> list[str]:
    files = migration_files()
    cursor.execute("SELECT pg_advisory_xact_lock(18001831)")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS migration_history (
            filename text PRIMARY KEY,
            checksum text NOT NULL,
            applied_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    actual = applied_migrations(cursor)
    if actual != [(name, checksum) for name, checksum, _ in files[:len(actual)]]:
        raise SchemaMismatch("Migration history has changed or is ahead of this release")
    applied = []
    for name, checksum, source in files[len(actual):]:
        cursor.execute(source)
        cursor.execute("INSERT INTO migration_history(filename, checksum) VALUES (%s,%s)", (name, checksum))
        applied.append(name)
    return applied
