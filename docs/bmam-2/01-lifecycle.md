# Phase 1 — Lifecycle phases (detailed design)

> Status: design  •  Branch: `bmam-2`  •  Parent: `00-rfc.md`

This document is the contract that Phase 1 tests assert against.
If a test wants to verify a behaviour, the behaviour must be stated
here first. If implementation diverges from this document, update
the document — do not let the contract drift implicitly.

## Goal

Replace `BrainInspiredCoordinator.__init__`'s mixed responsibilities
(currently: store config + spawn metrics + initialise message bus +
build all agents + open DBs + load model clients + sync vector index +
optionally start background loops) with a typed, sequenced state
machine.

This phase is foundation work. It does not improve any benchmark
score. Acceptance criteria are functional and structural, not
metric-based.

## Lifecycle states

Six states, one error sink:

```text
UNDEFINED  ──construct(cfg)──▶  CONSTRUCTED
                                    │
                                wire(deps)
                                    ▼
                                  WIRED
                                    │
                          initialize_resources()
                                    ▼
                              RESOURCES_READY
                                    │
                              attach_state(scope)
                                    ▼
                                ATTACHED
                                    │
                                  start()
                                    ▼
                                 RUNNING ◀──┐
                                    │       │
                              process(req)  │  (idempotent)
                                    │       │
                                  stop()    │
                                    ▼       │
                                STOPPED ────┘
                                    │
                                 persist()
                                    │
                                    ▼
                            (state file on disk;
                             instance still STOPPED)
```

**Error sink**: any out-of-order call raises `LifecycleStateError`.
Example: `process(...)` from `WIRED` raises immediately; does not
attempt the call.

States as Python enum:

```python
class LifecycleState(Enum):
    UNDEFINED        = 'undefined'
    CONSTRUCTED      = 'constructed'
    WIRED            = 'wired'
    RESOURCES_READY  = 'resources_ready'
    ATTACHED         = 'attached'
    RUNNING          = 'running'
    STOPPED          = 'stopped'
```

## Phase contracts

Each phase has the same six fields:

  - **Inputs**: parameter signature
  - **Outputs**: return value + state transition
  - **Allowed**: what side effects are permitted
  - **Forbidden**: what side effects must NOT happen
  - **Postcondition**: structural guarantees after success
  - **Idempotency**: behaviour on repeat call

### `construct(config: Config | None = None)` — classmethod

  - **Inputs**: optional `Config` (defaults to `default_config()`,
    which reads env in the config layer, not the constructor).
  - **Outputs**: returns a `BrainInspiredCoordinator` instance in
    state `CONSTRUCTED`. Bypasses `__init__` (uses `cls.__new__`).
  - **Allowed**:
      - Store config reference
      - Initialise empty in-memory data structures (dicts, lists,
        flags)
      - Set sentinels for not-yet-wired components (`self.agents = {}`,
        `self.message_bus = None`, etc.)
  - **Forbidden**:
      - File I/O of any kind (no DB open, no JSON read, no model
        download, no path mkdir)
      - Network I/O (no LLM client, no embedding service init,
        no HTTP)
      - `os.environ` reads (config layer owns those)
      - asyncio task creation
      - Logger setup beyond `logger = get_logger(__name__)` at
        module scope
  - **Postcondition**:
      - `self._lifecycle_state == CONSTRUCTED`
      - `self._config is not None`
      - All "real" attributes (`self.agents`, `self.message_bus`,
        `self.memory_system`, etc.) exist and equal their empty
        sentinel value
      - No file appears under `data/`, no FAISS index is loaded
  - **Idempotency**: not applicable (classmethod, each call is a
    fresh instance).

### `wire(memory_system=None, agents=None) -> Self`

  - **Inputs**: optional pre-built dependencies for DI/test use.
    If omitted, sub-objects are constructed in their own
    `CONSTRUCTED` (or equivalent) state — also no I/O.
  - **Outputs**: returns `self` in state `WIRED`. Chainable.
  - **Allowed**:
      - Instantiate agent objects with no-IO constructors
      - Wire cross-references between agents (handler functions,
        message bus subscriptions registered, but bus not running)
      - Bind `memory_system` reference (without opening it)
  - **Forbidden**: same set as `construct`.
  - **Postcondition**:
      - `self._lifecycle_state == WIRED`
      - `self.agents` populated (instances exist; their internal
        resources may still be unloaded)
      - `self.message_bus` exists; its `is_running == False`
      - No DB file, no FAISS load
  - **Idempotency**: re-call from `WIRED` is a no-op (returns self
    unchanged); re-call from any other state raises
    `LifecycleStateError`.

### `initialize_resources() -> None`

  - **Inputs**: none (config has paths/keys).
  - **Outputs**: state transitions to `RESOURCES_READY`.
  - **Allowed**:
      - Open SQLite/JSONL files
      - Load FAISS index from disk
      - Initialise embedding service / LLM client (network handshake
        permitted)
      - Create `data/` subdirectories if missing
  - **Forbidden**:
      - Loading user-specific state (that is `attach_state`'s job)
      - Spawning asyncio tasks
      - Touching the message bus run loop
  - **Postcondition**:
      - `self._lifecycle_state == RESOURCES_READY`
      - `self.memory_system` operational at the storage layer
      - LLM/embedding clients respond to a no-op probe (not yet
        guaranteed by Phase 1.0; deferred to 1.1)
  - **Idempotency**: re-call from `RESOURCES_READY` is no-op.

### `attach_state(scope: str = 'default') -> None`

  - **Inputs**: `scope` string. In Phase 1, the only enforced
    semantics is "the scope label is recorded"; namespace
    isolation is Phase 6.
  - **Outputs**: state transitions to `ATTACHED`.
  - **Allowed**:
      - Read this scope's state files (brain-region JSONs, memory
        DB, KG)
      - Hydrate brain regions
      - Restore prefrontal weights / routing weights / etc.
  - **Forbidden**:
      - Spawning background loops
      - Modifying state files (read-only on attach)
  - **Postcondition**:
      - `self._lifecycle_state == ATTACHED`
      - `self._scope == scope`
      - Brain regions populated with this scope's content
  - **Idempotency**: re-call with the same scope is no-op; re-call
    with a different scope raises until `detach_state()` exists
    (Phase 6).

### `start() -> None`

  - **Inputs**: none.
  - **Outputs**: state transitions to `RUNNING`.
  - **Allowed**:
      - Spawn message bus loop (`asyncio.create_task`)
      - Spawn background loops: consolidation, forgetting,
        reconsolidation, reflection, distortion detection
      - Set `self.is_running = True`
  - **Forbidden**:
      - Anything that should have been done in earlier phases
      - I/O on memory state files (already loaded)
  - **Postcondition**:
      - `self._lifecycle_state == RUNNING`
      - `process(req)` works
  - **Idempotency**: re-call from `RUNNING` is no-op.

### `process(request) -> ProcessingResult`

  - **Inputs**: same as current `process_user_input(query, context)`.
  - **Requires**: `self._lifecycle_state == RUNNING`. Any other
    state raises `LifecycleStateError`.
  - **Postcondition**: state unchanged.

### `stop() -> None`

  - **Inputs**: none.
  - **Outputs**: state transitions to `STOPPED`.
  - **Allowed**:
      - Cancel all asyncio tasks (background loops, message bus)
      - Drain in-flight queues
      - Close LLM client connections
  - **Forbidden**:
      - Saving state to disk (that is `persist`'s job; explicit
        separation so callers know what they're paying for)
  - **Postcondition**:
      - `self._lifecycle_state == STOPPED`
      - All asyncio tasks are done or cancelled
  - **Idempotency**: re-call from `STOPPED` is no-op.

### `persist() -> None`

  - **Inputs**: none (uses `self._scope`).
  - **Outputs**: state files on disk; lifecycle state unchanged
    (caller chooses whether to follow with `start()` again).
  - **Allowed**:
      - Write brain-region JSONs
      - Write memory DB snapshot
      - Write routing/prefrontal weights
  - **Forbidden**:
      - Modifying any in-memory state
  - **Required**: state must be one of `RUNNING`, `ATTACHED`, or
    `STOPPED` (anything that has scope loaded). `WIRED` /
    `RESOURCES_READY` raise.
  - **Postcondition**: scope state files reflect current in-memory
    state.
  - **Idempotency**: each call writes a fresh snapshot.

## Error type

```python
class LifecycleStateError(RuntimeError):
    """Raised when a phase method is called from an incompatible
    lifecycle state."""
    def __init__(self, current_state, attempted_call,
                 required_states):
        self.current_state = current_state
        self.attempted_call = attempted_call
        self.required_states = required_states
        super().__init__(
            f"Cannot call {attempted_call} from state "
            f"{current_state.value!r}; "
            f"required: {[s.value for s in required_states]!r}"
        )
```

Error message includes the actual state and the set of acceptable
states so callers can debug without inspecting source.

## Backward compatibility

Two legacy entry points must continue to work without changes to
the calling code:

```python
# pattern A
coord = BrainInspiredCoordinator(memory_system=mem)
await coord.initialize()
await coord.process_user_input(query)

# pattern B
coord = BrainInspiredCoordinator()
await coord.initialize()
result = await coord.process_user_input(query, context={...})
```

Implementation strategy:

  - `__init__` retains its current side-effecting body (Phase 1.0
    does not decompose it). At the end of `__init__`, set
    `self._lifecycle_state = LifecycleState.WIRED` (the work
    `__init__` does roughly maps to `construct + wire +
    initialize_resources`; we conservatively mark it `WIRED` so
    `initialize()` still drives the rest).
  - `initialize()` becomes:
    ```python
    async def initialize(self):
        if self._lifecycle_state == LifecycleState.UNDEFINED:
            # came in via construct(); need wire+resources first
            self.wire()
        if self._lifecycle_state in (LifecycleState.WIRED,
                                     LifecycleState.CONSTRUCTED):
            self.initialize_resources()
        if self._lifecycle_state == LifecycleState.RESOURCES_READY:
            self.attach_state(scope='default')
        if self._lifecycle_state == LifecycleState.ATTACHED:
            await self.start()
        return self
    ```

`construct()` is the new entry; legacy callers never touch it.

## What Phase 1.0 covers

  - `construct()` IS IO-free in 1.0. It uses `cls.__new__(cls)` to
    bypass the eager legacy `__init__`, so no agent is built, no
    DB is opened, no client is initialised. Tests in
    `test_lifecycle_no_io.py` pass against 1.0.
  - State-machine transitions, `LifecycleStateError` shape, and
    legacy backward compatibility (patterns A and B) are the core
    deliverables of 1.0.

## What Phase 1.0 deliberately does NOT do

  - The chained path `construct() → wire() → initialize_resources()
    → attach_state() → start()` does NOT produce a functional
    coordinator. `wire()` and `initialize_resources()` are no-op
    state-transition shims; the actual work still happens
    monolithically inside legacy `__init__`. Phase 1.1 decomposes
    `__init__`'s body into the phase methods proper.
  - Does NOT decompose `_initialize_agents()`. Phase 1.1.
  - Does NOT extract per-component lazy loading. Phase 1.1.
  - Does NOT support multi-scope concurrency. Phase 6.
  - Does NOT guarantee `stop → persist → reload reproduces
    pre-persist state`. Test
    `test_lifecycle_stop_persist::test_resume_matches_pre_persist_state`
    is `xfail(strict=True)` until Phase 1.1.

## What Phase 1.1 will pick up

The single xfail this phase leaves is the contract for the next
sub-phase:

  - `test_lifecycle_stop_persist.py::test_resume_matches_pre_persist_state`

When that turns green (and the legacy compatibility tests still
pass), Phase 1 is complete and Phase 2 begins.

## Acceptance gate (Phase 1.0)

All of the following must hold:

  1. `pytest tests/bmam2/` passes (xfails counted as expected).
  2. `pytest tests/` (existing suite) passes — no behavioural
     regressions on legacy paths.
  3. Smoke: `BrainInspiredCoordinator()` + `await initialize()` +
     a trivial `process_user_input` does not raise.
  4. `git status` clean before commit; commit message references
     this design doc.

If any item fails, halt; do not proceed to Phase 1.1.
