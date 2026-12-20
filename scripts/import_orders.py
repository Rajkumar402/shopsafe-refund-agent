"""Bulk-import real products/orders from a CSV file into SQLite."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config import DEFAULT_DB_PATH
from src.db import import_orders_csv


def main() -> None:
    parser = argparse.ArgumentParser(description="Import orders CSV into ShopSafe SQLite DB")
    parser.add_argument("csv_path", type=Path, help="Path to CSV file (see data/sample_orders_template.csv)")
    args = parser.parse_args()

    if not args.csv_path.exists():
        print(f"Error: file not found: {args.csv_path}")
        sys.exit(1)

    csv_text = args.csv_path.read_text(encoding="utf-8")
    report = import_orders_csv(csv_text, db_path=DEFAULT_DB_PATH)
    print(f"Imported: {report['imported']} | Skipped: {report['skipped']}")
    if report["errors"]:
        print("Errors:")
        for err in report["errors"]:
            print(f"  - {err}")


if __name__ == "__main__":
    main()
