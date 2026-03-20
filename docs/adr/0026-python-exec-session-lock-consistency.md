# ADR-0026: Consistent Lock Coverage for python_exec Session State Mutations

**Status:** Accepted
**Date:** 2026-02-28
**Author:** Architect (Software Architect agent)
**Fixes:** BUG-1202

---

## Context

`execute_python()` in `src/tools/python_exec.py` manages persistent Python
execution sessions via `_session_states: OrderedDict[str, SessionState]`. Each
`SessionState` holds two mutable containers:
- `variables: dict[str, Any]` — the live execution context
- `history: list[ExecutionRecord]` — the execution log

A module-level `_session_states_lock: threading.RLock` protects access. After
ADR-0024 introduced parallel tool execution, the LLM can emit two
`execute_python` calls targeting the same `session_id` in a single batch. Both
calls are dispatched concurrently to the `ThreadPoolExecutor` in
`src/orchestration/graph.py`.

The post-subprocess context merge in `execute_python()` (lines 1266–1268)
correctly holds the lock:

```python
with _session_states_lock:
    context.clear()
    context.update(result.get("context", {}))
```

Three other mutation sites do not hold the lock:

1. `clear_context()` calls `state.variables.clear()` after `_get_session_state()`
   has already released the lock.
2. `clear_history()` calls `state.history.clear()` with the same structural gap.
3. `_handle_special_command()` calls `context.clear()` in the `%clear`/`%reset`
   branch without any lock, while `execute_python()` holds the passed-in
   `context` reference before any subprocess is spawned.

## Decision

Extend `_session_states_lock` coverage uniformly to all mutation sites in
`src/tools/python_exec.py`:

### Change 1 — `clear_context()`

```python
def clear_context(session_id: str | None = None) -> None:
    """Clear execution context for a session (keeps history)."""
    with _session_states_lock:
        state = _get_session_state(session_id)
        state.variables.clear()
```

`_session_states_lock` is an `RLock`, so the re-entrant acquisition inside
`_get_session_state()` is safe.

### Change 2 — `clear_history()`

```python
def clear_history(session_id: str | None = None) -> None:
    """Clear execution history for a session."""
    with _session_states_lock:
        state = _get_session_state(session_id)
        state.history.clear()
```

### Change 3 — `_handle_special_command()` `%clear`/`%reset` branch

```python
if cmd in ("%clear", "%reset"):
    with _session_states_lock:
        context.clear()
    return "Context cleared. All variables removed."
```

`context` is already a reference to `state.variables`. Acquiring the lock
around the `.clear()` is sufficient to serialize against the post-subprocess
`context.clear(); context.update()` pair in `execute_python()`.

Read-only special commands (`%vars`, `%history`, `%modules`, `%help`) are
left lock-free. They observe live dict/list state but cannot produce
structural corruption; individual Python container reads are GIL-atomic.

## Options Considered

### Option A — Per-session lock (rejected)

Add a `lock: threading.RLock` field to `SessionState`. Each session's
mutations would use their own lock, permitting true concurrent writes to
different sessions.

Rejected because:
- `SessionState` is a `dataclass`; adding a threading primitive complicates
  pickling, copying, and test setup.
- `_worker_process` runs in a subprocess and cannot share threading primitives
  with the parent process anyway.
- The global `RLock` is held for microseconds (a dict clear + update). The
  contention window is negligible relative to subprocess spawn time (~50–200ms).
- Existing consumers (`add_to_history`, the post-subprocess merge) already use
  the global lock; mixing two lock scopes would require a defined acquisition
  order to prevent deadlock.

### Option B — Replace `context` reference with copy-on-write (rejected)

Return a snapshot copy from `get_context()` and write back atomically after
execution. This would eliminate the shared reference entirely.

Rejected because the subprocess serialization already handles copy semantics
for the execution path — `context_data` is a pickle-round-tripped copy sent
to the worker. The problem is specifically with direct mutations of the live
dict reference by `clear_context()` and `%clear`, not with the subprocess
path. Copy-on-write would be a larger refactor with no benefit over three
targeted lock additions.

### Option C — Minimal targeted lock additions (accepted)

Three one-line `with _session_states_lock:` wrappers. No new abstractions,
no changes to the `SessionState` data structure, no changes to the subprocess
IPC path.

## Consequences

### Positive

- `clear_context()`, `clear_history()`, and the `%clear`/`%reset` special
  commands are now serialized against concurrent post-subprocess context merges
  on the same session.
- No new abstractions. The fix is contained entirely within three functions in
  a single file.
- The `RLock` re-entrancy property means the fix does not require refactoring
  `_get_session_state()`.

### Neutral

- Read-only special commands remain lock-free. This is intentional: they
  cannot produce corruption, and acquiring the lock for reads would block
  normal execution unnecessarily.
- `_worker_process` is unaffected. It operates on a serialized copy in a
  separate process.

### Test requirement

A new test in `tests/tools/test_python_exec.py` must verify the
serialization contract under concurrent access: two threads on the same
`session_id` — one executing code, one calling `clear_context()` — must leave
the session in one of the two valid terminal states after both complete, never
in a partial or unexpected state.

## Files Changed

- `src/tools/python_exec.py` — three targeted `with _session_states_lock:`
  additions in `clear_context()`, `clear_history()`, and
  `_handle_special_command()`.
- `tests/tools/test_python_exec.py` — new concurrency regression test.
