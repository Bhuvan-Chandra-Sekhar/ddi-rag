"""
scripts/migrate_indexes.py — Add the indexes declared in ddi_rag/models.py to an
existing database (create_all() never alters tables that already exist).

    python scripts/migrate_indexes.py            # list what is missing, change nothing
    python scripts/migrate_indexes.py --apply    # create them

Uses DATABASE_URL (from the environment or .env), so check which database that
is: the first line of output names it, without the password. Safe to rerun.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ddi_rag"))

from sqlalchemy import Index, MetaData, Table, func, inspect, select  # noqa: E402

import models  # noqa: E402,F401 — registers tables and indexes
from database import Base, engine  # noqa: E402

UNIQUE_RULE_INDEX = "uq_clinical_rules_pair_key"


def missing_indexes(bind):
    inspector = inspect(bind)
    tables = set(inspector.get_table_names())
    for table in Base.metadata.sorted_tables:
        if table.name not in tables:
            continue  # init_db() creates it, indexes included
        present = {i["name"] for i in inspector.get_indexes(table.name)}
        for index in sorted(table.indexes, key=lambda i: i.name):
            if index.name not in present:
                yield index


def duplicate_pair_keys(bind) -> int:
    rules = models.ClinicalRule.__table__
    repeated = (
        select(rules.c.pair_key).where(rules.c.pair_key.is_not(None))
        .group_by(rules.c.pair_key).having(func.count() > 1).subquery()
    )
    with bind.connect() as conn:
        return conn.execute(select(func.count()).select_from(repeated)).scalar_one()


def unique_rule_index(bind):
    """One rule per drug pair: evaluate_ddi_pairs() keeps only one, so a second
    would win or lose at random. Built here (not on the model) so it is only
    added after the duplicate check. None when it already exists."""
    inspector = inspect(bind)
    if "clinical_rules" not in inspector.get_table_names():
        return None
    if UNIQUE_RULE_INDEX in {i["name"] for i in inspector.get_indexes("clinical_rules")}:
        return None
    table = Table("clinical_rules", MetaData(), autoload_with=bind)
    return Index(UNIQUE_RULE_INDEX, table.c.pair_key, unique=True)


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="Create the missing indexes")
    args = parser.parse_args(argv)

    print(f"Database: {engine.url.render_as_string(hide_password=True)}")
    todo = list(missing_indexes(engine))
    unique = unique_rule_index(engine)
    if unique is not None:
        repeated = duplicate_pair_keys(engine)
        if repeated:
            print(f"Skipping {UNIQUE_RULE_INDEX}: {repeated} drug pair(s) have more than one rule. "
                  "Clean those up, then run again.")
        else:
            todo.append(unique)
    for index in todo:
        print(("creating " if args.apply else "missing  ") + index.name)
        if args.apply:
            index.create(engine, checkfirst=True)
    if not todo:
        print("Nothing to create.")

    if todo and not args.apply:
        print("Nothing changed. Run again with --apply.")


if __name__ == "__main__":
    main()
