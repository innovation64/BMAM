"""KV key index survives restarts, follows value-store rebinds, and deletes cleanly."""

from datetime import datetime

import numpy as np

from src.memory.key_value_stores import KeyValueMemoryStore


def _vec(i):
    v = np.zeros(8, dtype=np.float32)
    v[i] = 1.0
    return v


def _fill(store):
    store.store(memory_id="a", content="alpha", vector=_vec(0), entities=["Ann"],
                timestamp=datetime(2026, 9, 1), relations=[("Ann", "likes", "tea")])
    store.store(memory_id="b", content="beta", vector=_vec(1), timestamp=datetime(2026, 9, 2))


def test_keys_survive_a_restart(tmp_path):
    db = str(tmp_path / "kv.db")
    _fill(KeyValueMemoryStore(value_store_path=db))
    reopened = KeyValueMemoryStore(value_store_path=db)          # new process, same file
    hits = reopened.retrieve(query_vector=_vec(1), top_k=1)
    assert hits and hits[0]["memory_id"] == "b" and hits[0]["content"] == "beta"
    ents = reopened.retrieve(query_entities=["Ann"], top_k=5)
    assert [h["memory_id"] for h in ents] == ["a"]


def test_rebind_switches_key_index_with_values(tmp_path):
    s = KeyValueMemoryStore(value_store_path=str(tmp_path / "scope_a.db"))
    _fill(s)
    s.value_store.rebind(str(tmp_path / "scope_b.db"))
    assert s.retrieve(query_vector=_vec(0), top_k=5) == []        # no leak from scope A
    s.store(memory_id="c", content="gamma", vector=_vec(2))
    s.value_store.rebind(str(tmp_path / "scope_a.db"))
    ids = {h["memory_id"] for h in s.retrieve(query_vector=_vec(0), top_k=5)}
    assert ids == {"a", "b"}                                       # scope B's key not here


def test_remove_deletes_persisted_key(tmp_path):
    db = str(tmp_path / "kv.db")
    s = KeyValueMemoryStore(value_store_path=db)
    _fill(s)
    s.remove("a")
    reopened = KeyValueMemoryStore(value_store_path=db)
    assert {h["memory_id"] for h in reopened.retrieve(query_vector=_vec(0), top_k=5)} == {"b"}


def test_in_memory_store_unchanged(tmp_path):
    s = KeyValueMemoryStore()                                      # no DB path: pure RAM as before
    _fill(s)
    assert s.retrieve(query_vector=_vec(0), top_k=1)[0]["memory_id"] == "a"
