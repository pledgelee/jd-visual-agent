"""Apply the ordered generation SQL migrations using the deployment database role."""

import sys

import psycopg2

from backend.migrations import SchemaMismatch, migrate
from backend.store import Store


def main() -> int:
    try:
        with Store().database() as connection, connection.cursor() as cursor:
            applied = migrate(cursor)
    except SchemaMismatch as error:
        print(str(error), file=sys.stderr)
        return 1
    except psycopg2.Error as error:
        print(f"Database migration failed ({error.pgcode or 'connection'}); transaction was rolled back", file=sys.stderr)
        return 1
    print("Applied " + ", ".join(applied) if applied else "Schema is up to date")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
