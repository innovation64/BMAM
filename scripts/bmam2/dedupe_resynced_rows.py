#!/usr/bin/env python3
"""Remove the second copy of each memory that the hippocampus load-time sync wrote into a scope's store.

The store files each memory under its own uuid and keeps the hippocampus id in details.original_id.
Until 2026-10-12 the hippocampus wrote every memory it loaded back into the store under the
hippocampus id, so after the 10-06 state rebuild each memory had a second row (alice: 340 rows, 172
memories). A row is removed only when another row names it as its original_id and both hold the same
content; the kept row takes over the larger access count and the later last access.

Run with the BMAM service stopped. Without --apply nothing is written; with it the database is
copied to kv_value_store.db.bak-dedupe-<time> first.

    python scripts/bmam2/dedupe_resynced_rows.py --data-dir /path/to/bmam/data --scope alice --apply
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
import time
from pathlib import Path


def duplicates(con: sqlite3.Connection) -> list[tuple[str, str]]:
    """(row to remove, row to keep) pairs."""
    rows = con.execute("SELECT memory_id, content, details FROM memory_values").fetchall()
    content = {mid: c for mid, c, _ in rows}
    pairs = []
    for mid, c, details in rows:
        try:
            orig = (json.loads(details or "{}") or {}).get("original_id")
        except (TypeError, ValueError):
            continue
        if orig and orig != mid and orig in content and content[orig] == c:
            pairs.append((str(orig), mid))
    return pairs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", required=True, help="BMAM data dir holding <scope>/kv")
    ap.add_argument("--scope", action="append", required=True)
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    for scope in a.scope:
        db = Path(a.data_dir) / scope / "kv" / "kv_value_store.db"
        if not db.exists():
            print(f"{scope}: no store at {db}", file=sys.stderr)
            continue
        con = sqlite3.connect(db)
        try:
            if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'memory_values'").fetchone():
                print(f"{scope}: empty store")     # a scope that never stored anything
                continue
            pairs = duplicates(con)
            total = con.execute("SELECT count(*) FROM memory_values").fetchone()[0]
            print(f"{scope}: {total} rows, {len(pairs)} second copies")
            if not a.apply or not pairs:
                continue
            backup = db.with_name(f"{db.name}.bak-dedupe-{time.strftime('%Y%m%d%H%M%S')}")
            shutil.copy2(db, backup)
            with con:
                for gone, kept in pairs:
                    con.execute(
                        "UPDATE memory_values SET "
                        "access_count = max(coalesce(access_count, 0), "
                        "  (SELECT coalesce(access_count, 0) FROM memory_values WHERE memory_id = ?)), "
                        "last_accessed = nullif(max(coalesce(last_accessed, ''), "
                        "  coalesce((SELECT last_accessed FROM memory_values WHERE memory_id = ?), '')), '') "
                        "WHERE memory_id = ?", (gone, gone, kept))
                    con.execute("DELETE FROM memory_values WHERE memory_id = ?", (gone,))
                    con.execute("DELETE FROM memory_keys WHERE memory_id = ?", (gone,))
            left = con.execute("SELECT count(*) FROM memory_values").fetchone()[0]
            print(f"{scope}: removed {len(pairs)}, {left} rows left; backup {backup.name}")
        finally:
            con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
