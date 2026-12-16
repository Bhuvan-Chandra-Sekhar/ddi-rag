"""
scripts/ingest_stockley.py — Load Stockley's Drug Interactions (9th ed.) into a
LOCAL SQLite database, beside the DDInter rules.

Stockley's is copyrighted and licensed to the owner for private use, so this
script refuses any database that is not a local SQLite file. It will not load
into Supabase, whatever DATABASE_URL says.

    python scripts/ingest_stockley.py
    python scripts/ingest_stockley.py --db sqlite:///./data/stockley/local_app.db --with-ddinter

--with-ddinter also loads the cleaned DDInter rules first, so the local database
holds severity (DDInter) and reference text (Stockley's) together. Run the app
against it with:  DATABASE_URL=<same url>  STOCKLEY_ENABLED=true
"""

import argparse
import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data" / "stockley"
DEFAULT_DB = f"sqlite:///{(DATA_DIR / 'local_app.db').as_posix()}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=DEFAULT_DB, help="A sqlite:/// URL (default: inside data/stockley/, which git ignores)")
    parser.add_argument("--with-ddinter", action="store_true", help="Also load the cleaned DDInter rules first")
    parser.add_argument("--limit", type=int, default=None, help="Read only the first N pair rows (for a quick trial)")
    args = parser.parse_args()

    if not args.db.startswith("sqlite"):
        sys.exit("Refusing: Stockley's is licensed for private use and may only be loaded into a local SQLite file.")
    if not (DATA_DIR / "interaction_pairs.csv").exists():
        sys.exit(f"{DATA_DIR} has no Stockley files. Extract the dataset zip there first.")

    # Must be set before the app modules import (config.py never overrides it).
    os.environ["DATABASE_URL"] = args.db
    sys.path.insert(0, str(ROOT / "ddi_rag"))

    from database import get_session, init_db
    from services.clinical_rules import ingest_ddinter_csv
    from services.reference_data import ingest_stockley

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    init_db()

    if args.with_ddinter:
        ddinter_csv = ROOT / "data" / "datasets" / "ddinter" / "ddinter_cleaned.csv"
        with get_session() as session:
            print("DDInter:", ingest_ddinter_csv(session, str(ddinter_csv)))

    with get_session() as session:
        result = ingest_stockley(session, DATA_DIR, limit=args.limit)
    for key, value in result.items():
        print(f"{key}: {value}")
    print(f"Database: {args.db}")


if __name__ == "__main__":
    main()
