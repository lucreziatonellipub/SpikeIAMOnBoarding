"""Bring the database up to date with models.py, without starting chat or dashboard.

Chat and dashboard already do this at startup (schema.py); this script does the same
on demand and says what changed, so you can check the database after a `git pull`.

    python migrate.py           # add what is missing, then verify
    python migrate.py --check   # only list what is missing, change nothing

It only adds tables and columns and fills empty values: it never deletes or overwrites data.
Exit code 0 when the database matches the code, 1 when something is still missing or the
database cannot be reached.
"""
import argparse
import logging
import sys

from sqlalchemy import inspect
from sqlalchemy.exc import OperationalError

import schema
from database import engine
from models import Base


def missing_schema(bind):
    """[(table, None)] for missing tables and [(table, column)] for missing columns."""
    inspector = inspect(bind)
    missing = []
    for table in Base.metadata.sorted_tables:
        if not inspector.has_table(table.name):
            missing.append((table.name, None))
            continue
        existing = {column["name"] for column in inspector.get_columns(table.name)}
        missing.extend((table.name, column.name) for column in table.columns if column.name not in existing)
    return missing


def describe(missing):
    return "\n".join(f"  - table {t}" if c is None else f"  - column {t}.{c}" for t, c in missing)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--check", action="store_true", help="only list what is missing, change nothing")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    try:
        before = missing_schema(engine)
    except OperationalError:
        print("Database not reachable: start Docker Desktop, then `docker compose up -d db`, and retry.")
        return 1

    if args.check:
        print("Missing:\n" + describe(before) if before else "The database already matches the code.")
        return 1 if before else 0

    if before:
        print("Adding:\n" + describe(before))
    schema.ensure_schema(engine)  # also fills question criticality and older interview data
    after = missing_schema(engine)
    if after:
        print("Still missing after the update:\n" + describe(after))
        return 1
    print("Database up to date." if before else "The database already matched the code; empty values checked.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
