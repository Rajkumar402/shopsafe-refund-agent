"""Seed/reset the SQLite database and rebuild the ChromaDB policy index."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config import DEFAULT_CHROMA_PATH, DEFAULT_DB_PATH, POLICY_FILE_PATH
from src.db import get_stats, seed_db
from src.policy_store import index_policy


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed SQLite DB and rebuild ChromaDB index")
    parser.add_argument("--reset", action="store_true", help="Drop and recreate the demo database")
    args = parser.parse_args()

    seed_db(DEFAULT_DB_PATH, reset=args.reset)
    chunk_count = index_policy(chroma_path=DEFAULT_CHROMA_PATH, policy_path=POLICY_FILE_PATH)
    stats = get_stats(DEFAULT_DB_PATH)
    print(f"Database ready at {DEFAULT_DB_PATH}")
    print(f"ChromaDB policy index ready at {DEFAULT_CHROMA_PATH} ({chunk_count} sections)")
    print(f"Stats: {stats}")


if __name__ == "__main__":
    main()
