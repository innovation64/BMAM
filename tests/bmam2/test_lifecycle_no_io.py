"""`construct()` performs no I/O.

These tests assert the strongest part of the contract:
`BrainInspiredCoordinator.construct()` does not touch the
filesystem, the network, or env vars (the config layer handles
env reads, not the coordinator).

Phase 1.0 already satisfies this — `construct()` uses
`cls.__new__(cls)` to bypass the eager legacy `__init__`, so the
new instance has no agents, no DB connection, no LLM client. The
chained path `construct → wire → initialize_resources` does not
produce a functional coordinator in 1.0; that's Phase 1.1's
work and is captured separately by
`test_lifecycle_stop_persist::test_resume_matches_pre_persist_state`.
"""

from __future__ import annotations

import builtins
import socket

import pytest

from src.coordination.brain_coordinator_refactored import BrainInspiredCoordinator


def test_construct_does_no_file_io(monkeypatch):
    """No `open()` call should fire during construct()."""
    opens = []
    real_open = builtins.open

    def watching_open(file, *a, **kw):
        opens.append(str(file))
        return real_open(file, *a, **kw)

    monkeypatch.setattr(builtins, 'open', watching_open)
    BrainInspiredCoordinator.construct()
    assert opens == [], (
        f'construct() opened files: {opens[:5]} '
        f'({len(opens)} total)'
    )


def test_construct_does_no_network_io(monkeypatch):
    """No socket connect during construct() — proxy for "no LLM
    client / embedding service / vector store init"."""
    connects = []
    real_socket = socket.socket

    class WatchingSocket(real_socket):
        def connect(self, addr):
            connects.append(addr)
            return super().connect(addr)

    monkeypatch.setattr(socket, 'socket', WatchingSocket)
    BrainInspiredCoordinator.construct()
    assert connects == [], f'construct() opened sockets: {connects}'


def test_construct_does_not_create_data_dir(tmp_path, monkeypatch):
    """No `data/` subdirectory should appear from construct()."""
    monkeypatch.chdir(tmp_path)
    before = set(p.name for p in tmp_path.iterdir())
    BrainInspiredCoordinator.construct()
    after = set(p.name for p in tmp_path.iterdir())
    assert after - before == set(), (
        f'construct() created files/dirs: {sorted(after - before)}'
    )
