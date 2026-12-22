#!/usr/bin/env python3
"""Rebuild a scope's hippocampus state file from its key-value store.

Until 2026-10-06 the hippocampus auto-save wrote to a scope-less path, so a scope's own
``state/hippocampus_state.json`` stayed empty and every restart brought the episodic agent up with
no memories (dense retrieval was unaffected: brain_loop searches the vectors in the key-value
store). The key-value store is complete, so the state can be rebuilt from it: memories with their
metadata, and the time / event / entity indices. Embeddings are not written (the loader takes them
from the store's keys).

Run with the BMAM service stopped. Without --apply nothing is written.

    python scripts/bmam2/rebuild_hippocampus_state.py --scope alice --data-dir /path/to/bmam/data --apply
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path


def rows(db: Path) -> list[dict]:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        cols = [r[1] for r in con.execute("pragma table_info(memory_values)")]
        if not cols:                      # a scope that never stored anything has an empty database
            return []
        values = [dict(zip(cols, r)) for r in con.execute("SELECT * FROM memory_values")]
        keys = {r[0]: {"entities": r[1], "timestamp": r[2]}
                for r in con.execute("SELECT memory_id, entities, timestamp FROM memory_keys")}
    finally:
        con.close()
    for v in values:
        v["_key"] = keys.get(v["memory_id"], {})
    return values


def _json(x, default):
    if not x:
        return default
    try:
        return json.loads(x)
    except (TypeError, ValueError):
        return default


def build(values: list[dict], existing: dict | None) -> dict:
    memories, time_index, event_index, entity_index = [], defaultdict(list), defaultdict(list), defaultdict(list)
    for v in sorted(values, key=lambda r: str(r.get("created_at") or "")):
        details = _json(v.get("details"), {})
        details.pop("content", None)
        entities = _json(v["_key"].get("entities"), None)
        if not isinstance(entities, list):
            entities = _json(details.get("entities"), [])
        if not isinstance(entities, list):
            entities = []
        ts = details.get("timestamp") or details.get("event_time") or v["_key"].get("timestamp") or v.get("created_at")
        # the hippocampus id is kept in the store row's details (original_id); the row's own id is another uuid
        mid = str(details.get("original_id") or v["memory_id"].replace("-", ""))
        mem = {
            "id": mid, "content": v.get("content") or "", "timestamp": ts, "entities": entities,
            "importance": float(v.get("importance") if v.get("importance") is not None else 0.5),
            "access_count": int(v.get("access_count") or 0), "last_accessed": v.get("last_accessed"),
            "emotion_tags": [], "emotion_intensity": float(v.get("emotion_intensity") or 0.0),
            "metadata": details, "embedding": None, "event_id": details.get("event_id"), "speaker": details.get("speaker"),
        }
        memories.append(mem)
        if ts:
            time_index[str(ts)[:10]].append(mid)
        if mem["event_id"]:
            event_index[mem["event_id"]].append(mid)
        for e in entities:
            if isinstance(e, str) and e:
                entity_index[e].append(mid)
    base = existing or {}
    return {
        "format_version": "1.0.0", "agent_id": base.get("agent_id", "hippocampus"), "brain_region": "hippocampus",
        "capacity": base.get("capacity", 20000), "current_event_id": base.get("current_event_id"),
        "memories": memories, "entity_index": dict(entity_index), "time_index": dict(time_index),
        "event_index": dict(event_index), "entity_action_index": base.get("entity_action_index", {}),
        "statistics": {"total_stored": max(len(memories), int((base.get("statistics") or {}).get("total_stored", 0))),
                       "total_forgotten": int((base.get("statistics") or {}).get("total_forgotten", 0)),
                       "total_consolidated": int((base.get("statistics") or {}).get("total_consolidated", 0)),
                       "current_count": len(memories)},
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scope", required=True)
    ap.add_argument("--data-dir", required=True, help="BMAM data dir holding <scope>/kv and <scope>/state")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    root = Path(a.data_dir) / a.scope
    db, out = root / "kv" / "kv_value_store.db", root / "state" / "hippocampus_state.json"
    if not db.exists():
        print(f"no store at {db}", file=sys.stderr)
        return 2
    existing = _json(out.read_text(), None) if out.exists() else None
    state = build(rows(db), existing)
    print(f"{a.scope}: {len(state['memories'])} memories, {len(state['time_index'])} days, "
          f"{len(state['event_index'])} events, {len(state['entity_index'])} entities "
          f"(file now holds {len((existing or {}).get('memories', []))})")
    if not a.apply:
        print("dry run; add --apply to write")
        return 0
    if out.exists():
        bak = out.with_name(f"hippocampus_state.bak-{time.strftime('%Y%m%d%H%M%S')}.json")
        bak.write_bytes(out.read_bytes())
        print(f"previous file kept as {bak.name}")
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1))
    tmp.replace(out)
    print(f"wrote {out} ({out.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
