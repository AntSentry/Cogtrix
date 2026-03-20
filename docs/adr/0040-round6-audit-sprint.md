# ADR-0040 — Round 6 Audit Sprint Plan (2026-03-03)

**Date:** 2026-03-03
**Status:** Proposed
**Author:** Software Architect
**Scope:** 11 HIGH findings + selected MEDIUM/LOW one-liners from three Round 6 audit
reports — bug report (BUG-083 through BUG-090), architectural audit (ARCH-040-01 through
ARCH-040-12), and performance audit (PERF-1001 through PERF-1008).

---

## 1. Context

Three independent audit reports were produced on 2026-03-03, covering 21 distinct source
files. Aggregated findings:

| Severity | Count | Source |
|----------|-------|--------|
| HIGH     | 11    | 3 bug + 5 arch + 3 perf |
| MEDIUM   | 11    | 3 bug + 5 arch + 3 perf |
| LOW      | 6     | 2 bug + 2 arch + 2 perf |

All 11 HIGH findings require code changes. Several MEDIUM and LOW items are trivial
one-liners that can be batched into the same sprint without meaningful risk. The remaining
items are deferred with rationale in section 5.

---

## 2. Batching Constraints

Two developer agents will work in parallel, each in an isolated git worktree. A file must
appear in exactly one agent's batch; no file may be edited by both agents concurrently.

The primary constraint is **file ownership**: each file belongs to one agent for the
duration of the sprint. Secondary constraint is logical cohesion — items that touch related
abstractions (e.g. lock ordering in the assistant layer) are grouped together so the agent
can verify cross-file consistency.

---

## 3. Sprint A — Agent 1

**Theme:** Assistant-layer concurrency correctness + guardrail performance

**Files touched:**

| File | Item(s) |
|------|---------|
| `src/assistant/session.py` | ARCH-040-01 / BUG-088 — `save_all()` lock inversion |
| `src/assistant/service.py` | ARCH-040-02 — shared `_asst_session_state` structural trap |
| `src/assistant/guardrails.py` | ARCH-040-03 — dead `check()` removal; PERF-1001 — hoist `unicodedata` import; PERF-1002 — O(N) minute-count scan; PERF-1003 — disk I/O inside `record_violation` lock |
| `src/assistant/knowledge.py` | BUG-085 — `_extraction_pool._shutdown` private API; ARCH-040-11 — promote parse-failure log to WARNING |

### 3.1 Item A1 — ARCH-040-01 / BUG-088: `save_all()` holds registry lock while acquiring per-session locks

**File:** `Cogtrix/src/assistant/session.py`, lines 179–197

**Problem:** `save_all()` holds `self._lock` (the registry `RLock`) for the entire
save loop. If any handler thread holds a `session.lock` and calls `get_or_create()` (which
acquires `self._lock`) for a different session, the classic lock-ordering inversion
produces a deadlock. The 10-second timeout prevents an infinite deadlock but means
shutdown hangs for up to `N_sessions × 10` seconds.

**Fix:** Snapshot the session items under the registry lock, then release the lock before
acquiring any per-session locks — the same pattern already used correctly in `evict_idle()`.

```python
def save_all(self) -> None:
    with self._lock:
        items = list(self._sessions.items())   # snapshot; registry lock released here
    for key, session in items:
        acquired = session.lock.acquire(timeout=10.0)
        if not acquired:
            log.warning("Failed to acquire lock for session %s on shutdown; skipping", key)
            continue
        try:
            session.memory_manager.save()
            log.debug("Saved session %s", key)
        except Exception as exc:
            log.warning("Failed to save session %s: %s", key, exc)
        finally:
            session.lock.release()
```

**Edge cases:**
- A session evicted between the snapshot and the save: `memory_manager.save()` is idempotent
  and saving an already-evicted session is a no-op. Acceptable.
- No change to `evict_idle()` (already correct from ADR-0034 Item 2).

**Tests:** Add a test to `tests/test_assistant_session.py` that verifies `save_all()` does
not hold the registry lock during the `memory_manager.save()` call. Use a `threading.Event`
to synchronise a concurrent `get_or_create()` call on a different session key; assert the
concurrent call completes within 0.5 s while `save()` is still in progress.

---

### 3.2 Item A2 — ARCH-040-02: Shared `_asst_session_state` in `AssistantService`

**File:** `Cogtrix/src/assistant/service.py`, lines 131 and 163

**Problem:** A single `SessionState(no_confirm=True)` instance is created at construction
time and passed to `MessageHandler`. `MessageHandler._run_agent()` already creates a fresh
`SessionState` per call and only reads `no_confirm` from `self._session_state`, so no
active state bleeding occurs today. However, the parameter creates a structural trap: any
future code that writes to `self._session_state` inside the handler immediately races
across all concurrent chat sessions.

**Fix (option a — remove the trap):** Stop passing `session_state` to `MessageHandler`
entirely. Replace the `MessageHandler.__init__` parameter with a boolean `no_confirm: bool`
(or remove the parameter and hard-code `no_confirm=True` in assistant mode). `_run_agent()`
constructs the per-call `SessionState(no_confirm=True)` inline with no external reference.

Concretely:

1. In `service.py`: remove the `_asst_session_state` local variable and the
   `session_state=_asst_session_state` keyword argument from the `MessageHandler(...)` call.
2. In `handler.py` `__init__`: remove the `session_state: SessionState | None` parameter.
   Replace all uses of `self._session_state.no_confirm` with the literal `True` (assistant
   mode always runs with `no_confirm=True`).
3. In `handler.py` `_run_agent()`: construct `SessionState(no_confirm=True)` directly.

**Edge cases:**
- Any test that constructs `MessageHandler` with a `session_state=` argument must be
  updated to remove it.
- The `session_state` parameter must not appear elsewhere in assistant-mode code paths;
  `grep` for `session_state` in `src/assistant/` before submitting.

**Tests:** Verify the unit tests for `MessageHandler` in `tests/test_assistant_handler.py`
still pass after removing the parameter. Add an assertion that two concurrent
`_run_agent()` calls do not share any `SessionState` instance.

---

### 3.3 Item A3 — ARCH-040-03: Remove dead `ChatRateLimiter.check()` method

**File:** `Cogtrix/src/assistant/guardrails.py`, lines 426–455

**Problem:** `ChatRateLimiter.check()` is never called from any production path. It also
contains a logical bug: it returns `is_safe=True` immediately for new chats (no window
entry), which would bypass rate limiting for first messages if ever substituted for
`check_and_record()`. The two similar names create a maintenance hazard.

**Fix:** Delete the `check()` method entirely. Update any test that directly exercises
`check()` to use `check_and_record()` instead. Add a docstring to `check_and_record()`
stating it is the sole public entry point for rate limit enforcement.

**Tests:** Run `grep -rn 'rate_limiter\.check\b\|ChatRateLimiter.*\.check\b'` in
`tests/` to locate any test references; update them. Confirm all guardrail tests pass.

---

### 3.4 Item A4 — PERF-1001: Hoist `unicodedata` import out of `_skeleton()`

**File:** `Cogtrix/src/assistant/guardrails.py`, line 153

**Problem:** `import unicodedata` executes on every `_skeleton()` call. `_skeleton()` is
invoked for every incoming message (via `InputGuard.check()`) and for every string argument
in every tool call (via `ToolCallGuard._scan_injection()`). The import lookup overhead is
small per call but entirely avoidable.

**Fix:** Move the import to module level:

```python
import unicodedata as _unicodedata

def _skeleton(text: str) -> str:
    """Reduce text to a Latin skeleton for confusable-resistant matching."""
    return _unicodedata.normalize("NFKC", text).translate(_CONFUSABLE_TRANS)
```

Note: `_CONFUSABLE_TRANS` is already at module level (line 148) so the `translate()` call
is unchanged. This item combines cleanly with A3 since both are in `guardrails.py`.

**Tests:** All existing `test_assistant_guardrails.py` tests serve as regression coverage.

---

### 3.5 Item A5 — PERF-1002: Replace O(N) minute-count scan in `check_and_record()`

**File:** `Cogtrix/src/assistant/guardrails.py`, line 473

**Problem:** `sum(1 for ts in window.timestamps if (now - ts) <= 60.0)` iterates the
entire timestamp deque under `self._lock`. Since `window.timestamps` is maintained in
insertion (monotonically increasing) order, the timestamps within the last 60 seconds form
a suffix of the deque. A right-side linear scan with early termination is O(k) where k is
the count of recent timestamps — far cheaper than O(N) when the deque is large.

**Fix:** Replace the linear sum with a reversed early-termination count:

```python
minute_count = 0
for ts in reversed(window.timestamps):
    if (now - ts) > 60.0:
        break
    minute_count += 1
```

This is O(k) where k is the number of timestamps in the last 60 seconds (typically much
smaller than the full deque). No new imports required. The semantics are identical.

**Alternative note:** The PERF report suggests `bisect` with a list copy. The reversed
scan is simpler and avoids allocating an intermediate list.

**Tests:** Add a unit test for `check_and_record()` with a deque of 60 entries where only
the last 5 fall within the 60-second window; assert `minute_count` is computed as 5 and
that the result is `is_safe=True`.

---

### 3.6 Item A6 — PERF-1003: Move disk I/O outside the lock in `record_violation()`

**File:** `Cogtrix/src/assistant/guardrails.py`, lines 542–551

**Problem:** `_save_snapshot()` is called inside `with self._lock:` in `record_violation()`.
This serializes all guardrail checks (`is_blacklisted()`, `check_and_record()`) for the
duration of a disk write (mkstemp + write + os.replace). Under load the snapshot
serialization can take up to 2ms with 500 violating chats.

**Fix:** Build the snapshot dict inside the lock, then release the lock before calling
`_save_snapshot()`. This matches the documented fix in the CLAUDE.md note about
`_save_snapshot()` being called inside the lock:

```python
def record_violation(self, chat_id: str) -> None:
    with self._lock:
        if chat_id not in self._violations:
            self._violations[chat_id] = deque()
        self._violations[chat_id].append(time.monotonic())
        snapshot = {
            cid: [ts - _MONO_OFFSET for ts in timestamps]
            for cid, timestamps in self._violations.items()
        }
    # Lock released — disk write does not block other threads
    self._save_snapshot(snapshot)
```

**Note:** The CLAUDE.md currently states `_save_snapshot()` is called inside the lock as a
correctness invariant. After this fix, update the CLAUDE.md description to read:
"snapshot dict is built inside the lock; `_save_snapshot()` is called outside the lock."

**Tests:** Verify the existing `tests/test_assistant_guardrails.py` snapshot persistence
tests still pass. Add a test that concurrent `is_blacklisted()` calls are not blocked
during a `record_violation()` call (use a mock `_save_snapshot` that sleeps briefly).

---

### 3.7 Item A7 — BUG-085: Replace `_extraction_pool._shutdown` private-API check

**File:** `Cogtrix/src/assistant/knowledge.py`, line 36

**Problem:** `_extraction_pool._shutdown` accesses a private CPython attribute not in the
public `ThreadPoolExecutor` API. It works on CPython 3.9–3.12 but would raise
`AttributeError` on PyPy, GraalPy, or a future CPython that renames the field.

**Fix:** Replace the private-attribute check with an explicit module-level shutdown flag:

```python
_extraction_pool_shutdown: bool = False

def _get_extraction_pool() -> _cf.ThreadPoolExecutor:
    global _extraction_pool, _extraction_pool_shutdown
    with _extraction_pool_lock:
        if _extraction_pool is None or _extraction_pool_shutdown:
            _extraction_pool = _cf.ThreadPoolExecutor(
                max_workers=_EXTRACTION_MAX_WORKERS,
                thread_name_prefix="knowledge-extract",
            )
            _extraction_pool_shutdown = False
    return _extraction_pool
```

If there is a `flush()` or `shutdown()` path that calls `_extraction_pool.shutdown()`,
add `_extraction_pool_shutdown = True` (inside `_extraction_pool_lock`) immediately before
or after the `shutdown()` call so the flag stays consistent.

Search for all callers of `_extraction_pool.shutdown` in `knowledge.py` before
implementing to confirm there is at most one shutdown site.

**Tests:** Add a unit test that creates a `SharedKnowledgeStore`, calls the shutdown path,
then calls `extract_and_store(...)`. Assert the pool is recreated without raising
`AttributeError`. Mock the `ThreadPoolExecutor` to count instantiations.

---

### 3.8 Item A8 — ARCH-040-11: Promote knowledge extraction parse-failure log to WARNING

**File:** `Cogtrix/src/assistant/knowledge.py`, lines 322–323

**Problem:** `json.JSONDecodeError` in `_extract_facts()` is logged at `DEBUG`. Operators
cannot diagnose a misconfigured extraction LLM returning malformed JSON.

**Fix:** Change one log level:

```python
except json.JSONDecodeError:
    log.warning("Knowledge extraction: JSON parse failed for: %s", json_str[:200])
    return []
```

Also promote the top-level `except Exception` in `_extract_and_store_sync()` (which
wraps the entire extraction pipeline) from `DEBUG` to `WARNING`:

```python
except Exception as exc:
    log.warning("Fact extraction failed: %s", exc)
    return
```

**Tests:** No new test needed — existing guardrail/knowledge tests are unaffected. Verify
with `grep` that the correct lines are changed.

---

### Sprint A — Summary

| Item | Severity | File(s) | Effort |
|------|----------|---------|--------|
| A1 (ARCH-040-01 / BUG-088) | HIGH | session.py | trivial |
| A2 (ARCH-040-02) | HIGH | service.py, handler.py | small |
| A3 (ARCH-040-03) | HIGH | guardrails.py | trivial |
| A4 (PERF-1001) | HIGH | guardrails.py | trivial |
| A5 (PERF-1002) | HIGH | guardrails.py | small |
| A6 (PERF-1003) | HIGH | guardrails.py | small |
| A7 (BUG-085) | HIGH | knowledge.py | small |
| A8 (ARCH-040-11) | LOW | knowledge.py | trivial |

**Total files:** `session.py`, `service.py`, `handler.py`, `guardrails.py`, `knowledge.py`

No file in Sprint A overlaps with Sprint B.

---

## 4. Sprint B — Agent 2

**Theme:** Infrastructure correctness — MCP resource safety, file-ops eviction,
config wiring, optimizer UI decoupling, memory factory thread safety

**Files touched:**

| File | Item(s) |
|------|---------|
| `src/mcp_client.py` | BUG-083 — `asyncio.gather(return_exceptions=False)` |
| `src/tools/file_ops.py` | BUG-084 — LRU eviction `break` skips busy entries; PERF-1004 — redundant `Path.cwd().resolve()` |
| `src/orchestration/graph.py` | ARCH-040-10 — `compression_min_age`/`compression_min_chars` not wired from config |
| `src/prompt/optimizer.py` | ARCH-040-05 — `print()` calls in library function |
| `cogtrix.py` | ARCH-040-05 — register optimizer progress callback at startup |
| `src/memory/factory.py` | ARCH-040-04 — unprotected class-level `_registry` dict; ARCH-040-12 — `clear_registry()` public test-only method |
| `src/config.py` | ARCH-040-06 — circular import risk in `ProviderConfig.__post_init__` |
| `src/agent/safety.py` | ARCH-040-09 — silent denial with no WARNING log when `ui is None` |
| `src/tools/http_request.py` | PERF-1007 — O(N) stale scan under lock on every failure record |

### 4.1 Item B1 — BUG-083: `asyncio.gather(return_exceptions=False)` in MCP connection

**File:** `Cogtrix/src/mcp_client.py`, lines 392–401

**Problem:** If any `_connect_one_async` coroutine raises (after entering the transport
but before completing), `asyncio.gather` cancels all remaining coroutines via
`CancelledError`, which the `except Exception` guard does not catch. The practical
consequence: one failing server causes all MCP tools to become unavailable.

**Fix:** Change `return_exceptions=False` to `return_exceptions=True` and filter results:

```python
async def _connect_all_async(
    self, configs: list[MCPServerConfig]
) -> list[tuple[str, MCPConnection | None]]:
    raw = await asyncio.gather(
        *[self._connect_one_async(cfg) for cfg in configs],
        return_exceptions=True,
    )
    results = []
    for cfg, result in zip(configs, raw):
        if isinstance(result, BaseException):
            get_logger().warning(
                "MCP: unexpected error connecting to '%s': %s", cfg.name, result
            )
            results.append((cfg.name, None))
        else:
            results.append(result)
    return results
```

`isinstance(result, BaseException)` covers both `Exception` and `CancelledError`
(which inherits from `BaseException`). The existing `_connect_one_async` still catches
`Exception` internally and returns `(cfg.name, None)`, so in practice only
`CancelledError` / `TimeoutError` from `asyncio.wait_for` would reach this handler.

**Tests:** Add a test to `tests/test_mcp_client.py` that mocks `_connect_one_async` to
raise `asyncio.CancelledError` for one server and succeed for another. Assert that
`connect_all()` returns exactly one connected server and one `None` entry.

---

### 4.2 Item B2 — BUG-084: LRU eviction loop uses `break` instead of skip-and-continue

**File:** `Cogtrix/src/tools/file_ops.py`, lines 62–68

**Problem:** The eviction loop breaks when the least-recently-used entry has
`ref_count > 0` (it is held by another thread). This allows the registry to grow without
bound if the front entry is perpetually busy — a memory exhaustion vector in
adversarial assistant-mode deployments.

**Fix:** Replace `break` with a "move to end and stop trying" approach. Since we cannot
evict a live entry, move it to the back of the `OrderedDict` so the next insertion attempt
will try the next-oldest entry, not the same busy one:

```python
while len(_append_locks) > _APPEND_LOCK_MAX:
    try:
        oldest_key, candidate = next(iter(_append_locks.items()))
    except StopIteration:
        break
    acquired = candidate._ref_lock.acquire(blocking=False)
    if not acquired:
        # _ref_lock is itself held — cannot inspect ref_count safely; stop.
        break
    try:
        if candidate.ref_count == 0:
            _append_locks.pop(oldest_key, None)
        else:
            # Entry is live; move to end so next cycle tries a different entry.
            _append_locks.move_to_end(oldest_key)
            candidate._ref_lock.release()
            break
    except Exception:
        candidate._ref_lock.release()
        break
    else:
        candidate._ref_lock.release()
```

The `break` after `move_to_end` is intentional: we make at most one re-ordering attempt
per insertion so the loop terminates in O(1). The cap is a soft limit when all entries are
concurrently held (extremely unlikely given cap=256), but the eviction correctly skips past
permanently idle entries in sequential insertions.

**Tests:** The existing regression test for `_get_append_lock` (CLAUDE.md mentions it)
must still pass. Add a test that creates 257 paths where the first path always has
`ref_count > 0` (simulate with a mock `_RefLock`); assert `len(_append_locks)` does not
grow beyond `_APPEND_LOCK_MAX + 1` (one transient overage before the move).

---

### 4.3 Item B3 — PERF-1004: Compute `Path.cwd().resolve()` once in `_validate_path()`

**File:** `Cogtrix/src/tools/file_ops.py`, lines 136 and 162

**Problem:** `_validate_path()` calls `Path.cwd().resolve()` at line 136 (inside the
`".." in path` branch) and again unconditionally at line 162. Paths containing `".."` pay
two `getcwd()` + symlink-resolution syscalls instead of one.

**Fix:** Hoist the `cwd` computation to the top of the `try` block, before the `".."` check:

```python
def _validate_path(path: str, is_write: bool = False) -> tuple[bool, str, Path | None]:
    try:
        p = Path(path).resolve()
        cwd = Path.cwd().resolve()   # compute ONCE

        if ".." in path:
            in_allowed = False
            try:
                p.relative_to(cwd)   # reuse cached cwd
                in_allowed = True
            except ValueError:
                pass
            # ... rest of .. check unchanged, using cached cwd ...

        # Normal root check — reuse cached cwd (remove the second Path.cwd().resolve() call)
        in_cwd = False
        try:
            p.relative_to(cwd)
            in_cwd = True
        ...
```

Remove the duplicate `cwd = Path.cwd().resolve()` at line 162 entirely.

**Tests:** All existing `tests/test_file_ops.py` path-traversal tests serve as regression
coverage. Add a test for a path containing `".."` and assert the result is identical to
the pre-fix behaviour (path traversal rejected or allowed depending on root).

---

### 4.4 Item B4 — ARCH-040-10: Wire `compression_min_age` and `compression_min_chars` through `config=` path

**File:** `Cogtrix/src/orchestration/graph.py`, lines 324–348

**Problem:** The `config=` override block in `build_agent_graph()` does not read
`config.compression_min_age` or `config.compression_min_chars`. User config values for
these fields are set in `AgentRunConfig` by `run_agent()` but are then silently ignored
when `build_agent_graph` is called via the config path.

**Fix:** Add two lines to the config-override block immediately after the
`context_compression = config.context_compression` line:

```python
if config is not None:
    ...
    context_compression = config.context_compression
    compression_min_age = config.compression_min_age      # ADD
    compression_min_chars = config.compression_min_chars  # ADD
    ...
```

These are unconditional assignments (no `if config.compression_min_age is not None` guard
needed) because both fields have defaults on `AgentRunConfig` that match the compile-time
constants, so assigning them is always safe.

**Tests:** Add a test to `tests/test_compression.py` or `tests/test_runner.py` that builds
an `AgentRunConfig` with `compression_min_age=10` and `compression_min_chars=5000`, calls
`build_agent_graph(config=run_config)`, and asserts that the graph's closure captures the
overridden values (inspect via the `compress_eligible` internal or mock the compression
call site).

---

### 4.5 Item B5 — ARCH-040-05: Replace `print()` calls in `optimize_prompt()` with a callback

**Files:** `Cogtrix/src/prompt/optimizer.py` (add callback);
`Cogtrix/cogtrix.py` (register callback at startup)

**Problem:** `optimize_prompt()` in `src/prompt/optimizer.py` calls `print()` directly at
lines 221, 223, 229, and 236. Library code under `src/` must not write to stdout — this
corrupts output in assistant mode and in unit tests. The pattern is inconsistent with
`deep_think.py`, which correctly uses a module-level `_progress_callback`.

**Fix — optimizer.py:**

Add at module level (after the imports):

```python
_progress_callback: Callable[[str], None] | None = None
_progress_lock: threading.Lock = threading.Lock()


def set_progress_callback(cb: Callable[[str], None] | None) -> None:
    global _progress_callback
    with _progress_lock:
        _progress_callback = cb
```

Replace all four `print()` calls with a helper:

```python
def _emit(msg: str) -> None:
    with _progress_lock:
        cb = _progress_callback
    if cb is not None:
        cb(msg)
    else:
        log.debug(msg)
```

Then replace each `print("  [optimizer] ...")` with `_emit("  [optimizer] ...")`.

Add `import threading` and `from collections.abc import Callable` if not already imported.

**Fix — cogtrix.py:**

In the startup section where `deep_think.set_progress_callback` is called, add:

```python
from src.prompt.optimizer import set_progress_callback as set_optimizer_callback
set_optimizer_callback(print)
```

This is the exact same pattern already used for `deep_think` in `cogtrix.py`.

**Tests:** Add a test in `tests/test_optimizer.py` (or existing optimizer test file) that
calls `optimize_prompt()` without registering a callback and asserts nothing is written to
`sys.stdout` (use `capsys` or mock `sys.stdout`). Also test that registering a callback
via `set_progress_callback(my_fn)` routes messages to `my_fn` instead of stdout.

---

### 4.6 Item B6 — ARCH-040-04: Add threading lock to `MemoryFactory._registry`

**File:** `Cogtrix/src/memory/factory.py`, lines 27–55

**Problem:** `MemoryFactory._registry` is a class-level dict with no synchronization.
Concurrent `register()` / `create()` / `unregister()` calls from different threads (e.g.,
concurrent `_create_session()` calls in assistant mode on first import) can produce data
races.

**Fix:** Add a class-level `threading.RLock` and acquire it in all four public class
methods. Use `RLock` (not `Lock`) so `create()` can call `available_modes()` without
deadlock:

```python
import threading

class MemoryFactory:
    _registry: dict[str, type[BaseMemoryManager]] = {}
    _lock: threading.RLock = threading.RLock()

    @classmethod
    def register(cls, mode: str, manager_class: type[BaseMemoryManager]) -> None:
        with cls._lock:
            ...  # existing body

    @classmethod
    def unregister(cls, mode: str) -> None:
        with cls._lock:
            cls._registry.pop(mode, None)

    @classmethod
    def create(cls, mode: str, ...) -> BaseMemoryManager:
        with cls._lock:
            ...  # existing body

    @classmethod
    def available_modes(cls) -> list[str]:
        with cls._lock:
            return sorted(cls._registry.keys())

    @classmethod
    def is_registered(cls, mode: str) -> bool:
        with cls._lock:
            return mode in cls._registry

    @classmethod
    def get_manager_class(cls, mode: str) -> type[BaseMemoryManager] | None:
        with cls._lock:
            return cls._registry.get(mode)
```

`clear_registry()` is addressed by item B7 below.

**Tests:** Verify existing `tests/test_memory_factory.py` (if it exists) or create one.
Add a concurrent-registration test: spawn 10 threads each calling `register()` with a
unique mode name; assert no `ValueError` for duplicate-registration false positives and
that all 10 modes are present after join.

---

### 4.7 Item B7 — ARCH-040-12: Guard `clear_registry()` against production use

**File:** `Cogtrix/src/memory/factory.py`, lines 135–142

**Problem:** `clear_registry()` is a public classmethod documented as "for testing only"
but callable from any production code path. Calling it from a test without isolation wipes
all registered modes for the rest of the process.

**Fix:** Add a pytest-only guard inside `clear_registry()`:

```python
@classmethod
def clear_registry(cls) -> None:
    """Clear all registrations. For testing only — do not call in production."""
    import sys
    if "pytest" not in sys.modules:
        raise RuntimeError(
            "MemoryFactory.clear_registry() is for testing only and must not be "
            "called outside a pytest session."
        )
    with cls._lock:
        cls._registry.clear()
```

The `sys.modules` check is a well-established pattern for guarding test-only code. The
`with cls._lock` is added here to be consistent with item B6 (all registry mutations must
hold the lock).

**Tests:** Verify the test that currently calls `clear_registry()` still works. Add a test
that calling `clear_registry()` outside pytest raises `RuntimeError`.

---

### 4.8 Item B8 — ARCH-040-06: Replace circular-import-risk in `ProviderConfig.__post_init__`

**File:** `Cogtrix/src/config.py`, lines 143–148

**Problem:** `ProviderConfig.__post_init__` imports `src.providers` at validation time.
`src/providers/defaults.py` already defines `PROVIDER_TYPES` with no dependency on
`src/config`. The deferred `from src.providers import PROVIDER_TYPES` creates a latent
circular import risk: if any `src/providers/*.py` module is ever modified to import
`Config` at module scope, the import cycle will surface as a hard startup error.

**Fix:** Change the deferred import to import directly from `src.providers.defaults`:

```python
# Before (line 143):
from src.providers import PROVIDER_TYPES

# After:
from src.providers.defaults import PROVIDER_TYPES
```

Apply the same change to `get_base_url()` at line 155 if it also imports from
`src.providers` (check the actual code at that line).

This is a one-line change. No behavioral difference — `PROVIDER_TYPES` is the same
`frozenset` in both locations.

**Tests:** Run the full test suite to verify no import order regressions. Add a test in
`tests/test_provider_config.py` that constructs a `ProviderConfig` with `type="openai"`
before any `src.providers` module has been imported (use `importlib.import_module` in
a subprocess or mock `sys.modules`).

---

### 4.9 Item B9 — ARCH-040-09: Add WARNING log when `ui is None` silently denies a tool

**File:** `Cogtrix/src/agent/safety.py`, lines 173–174

**Problem:** When `ui is None` and a tool `requires_confirmation`, the wrapper returns
`"User denied execution"` with no log output at WARNING or above. MCP tools in assistant
mode have `requires_confirmation=True` by default. Operators have no visibility into why
tools are silently failing.

**Fix:** Add a WARNING log at the silent-denial site:

```python
if ui is None:
    log.warning(
        "Tool '%s' requires confirmation but no UI is available "
        "(assistant mode?); denying. Set requires_confirmation: false "
        "in the MCP server config to allow this tool in assistant mode.",
        tool_name,
    )
    return "User denied execution"
```

No behavioral change — the denial still happens. The log makes the cause diagnosable.

**Tests:** Add a unit test that creates a safe tool wrapper with `ui=None` for a tool
that has `requires_confirmation=True`, calls it, and asserts (a) the return value is
`"User denied execution"` and (b) a WARNING was emitted (use `caplog` or mock `log.warning`).

---

### 4.10 Item B10 — PERF-1007: Rate-limit stale scan in `_record_failure()`

**File:** `Cogtrix/src/tools/http_request.py`, lines 244–250

**Problem:** `_record_failure()` runs an O(N) linear scan over `_recent_failures` on
every call, while holding `_recent_failures_lock`. With `_RECENT_FAILURES_MAX=1000`,
each call holds the lock for ~0.07ms scanning all entries.

**Fix:** Rate-limit the stale eviction scan to at most once per 30 seconds. The size cap
still fires on every insertion to prevent unbounded growth between scans:

```python
_FAILURE_EVICT_INTERVAL = 30.0
_last_failure_evict: float = 0.0


def _record_failure(url: str) -> None:
    global _last_failure_evict
    now = time.time()
    with _recent_failures_lock:
        _recent_failures[url] = now
        if now - _last_failure_evict >= _FAILURE_EVICT_INTERVAL:
            stale = [k for k, v in _recent_failures.items() if (now - v) >= _FAILURE_COOLDOWN]
            for k in stale:
                del _recent_failures[k]
            _last_failure_evict = now
        # Always enforce the hard cap regardless of eviction rate
        while len(_recent_failures) > _RECENT_FAILURES_MAX:
            _recent_failures.pop(next(iter(_recent_failures)))
```

**Tests:** All existing `tests/test_http_request.py` tests serve as regression coverage.
Add a test that calls `_record_failure()` 10 times in quick succession and asserts the
stale-scan list comprehension ran at most once (mock the comprehension or count calls).

---

### Sprint B — Summary

| Item | Severity | File(s) | Effort |
|------|----------|---------|--------|
| B1 (BUG-083) | HIGH | mcp_client.py | small |
| B2 (BUG-084) | HIGH | file_ops.py | small |
| B3 (PERF-1004) | MEDIUM | file_ops.py | trivial |
| B4 (ARCH-040-10) | MEDIUM | graph.py | trivial |
| B5 (ARCH-040-05) | HIGH | optimizer.py, cogtrix.py | small |
| B6 (ARCH-040-04) | HIGH | factory.py | small |
| B7 (ARCH-040-12) | LOW | factory.py | trivial |
| B8 (ARCH-040-06) | MEDIUM | config.py | trivial |
| B9 (ARCH-040-09) | MEDIUM | safety.py | trivial |
| B10 (PERF-1007) | MEDIUM | http_request.py | small |

**Total files:** `mcp_client.py`, `file_ops.py`, `graph.py`, `optimizer.py`, `cogtrix.py`,
`factory.py`, `config.py`, `safety.py`, `http_request.py`

No file in Sprint B overlaps with Sprint A.

---

## 5. Deferred Items

### 5.1 BUG-086 — Dead code in `process_tools` single-element parallel path

**Item:** `saw_request_tools = True` at graph.py line 788 is unreachable dead code.

**Rationale for deferral:** The analysis concludes this is a maintenance hazard, not a
functional bug. The multi-element parallel handler (lines 790–841) already correctly sets
`saw_request_tools` on line 820. No user-visible misbehavior exists. The dead code can be
removed in a low-risk cleanup sprint; however, `graph.py` is a high-complexity file (850+
lines) and modifying it without full understanding of the parallel execution classification
invariants risks introducing a regression. Scheduled for a dedicated graph cleanup ADR.

**Proposed action when scheduled:** Remove the dead `saw_request_tools` check at line 788;
add an `assert all(c["name"] != "request_tools" for c in parallel_calls)` invariant
comment documenting why it can never be reached.

---

### 5.2 BUG-087 — `ModelCircuitBreaker.record_failure/record_success` locking convention

**Item:** `record_failure` and `record_success` in `delegate.py` rely on callers holding
`_circuit_breaker_lock`, rather than acquiring it internally. Race condition requires two
parallel delegate failures at nearly the same instant.

**Rationale for deferral:** The race requires extremely tight timing (two threads writing
`consecutive_failures` within a single GIL quantum on a failure path). All current call
sites correctly wrap the calls in `with _circuit_breaker_lock:`. Moving the lock inside
the methods requires auditing all call sites to remove the now-redundant outer lock
acquisitions, which risks introducing a regression if any external caller is missed. The
proposed fix (internalizing the lock) should be done in a targeted `delegate.py` refactor
sprint with full call-site audit, not rushed into a parallel batch with other items.

**Proposed action when scheduled:** Internalize locking in `record_failure` and
`record_success`; remove the outer `with _circuit_breaker_lock:` wrappers from
`_execute_single_task`; add a test for concurrent failure recording.

---

### 5.3 BUG-089 — Spurious timer fire after `flush_all` in `MessageBuffer`

**Item:** A timer created for key A after `flush_all` cancels A's timer but before
`_flush(A)` runs will fire as a no-op after `_flush` empties the buffer.

**Rationale for deferral:** This is a LOW-severity issue with no functional impact — the
spurious timer fires dispatch an empty batch, and `handle_batch(messages=[])` returns
immediately. Fixing it requires a lock re-acquisition after each `_flush(key)` call
during shutdown, adding complexity to the shutdown path for zero observable benefit.
WONTFIX unless load testing reveals a measurable CPU impact from spurious no-op callbacks.

---

### 5.4 BUG-090 / BUG-063 — MCP `_ensure_loop` TOCTOU and `call_tool` / `close_all` race

**Item:** `_ensure_loop` double-checked locking with non-thread-safe `is_closed()` check.

**Rationale for deferral:** This is a LOW-severity issue that only materializes when
`close_all()` races with `call_tool()` — which only happens on process exit. The
`except Exception` in `call_tool` (line 523) already catches the `RuntimeError: Event
loop is closed` and returns it as an error string to the agent, not a crash. A fully safe
fix requires a connect-on-demand architecture (acknowledged in the bug report). Deferred
to a future MCP lifecycle refactor. Workaround is already in place.

---

### 5.5 ARCH-040-07 — `ChatSession.guardrail_violations` semantic clarification

**Item:** The `guardrail_violations` counter permanently disables knowledge extraction
after the first violation, with no reset mechanism.

**Rationale for deferral:** The mutation and read both occur under `session.lock`, so the
thread-safety concern is mild. The behavioral question (is permanent suppression correct
policy?) is a product decision, not a correctness bug. Deferred to the `ai_designer` for
policy review; the architect recommends documenting the intentional permanent-suppression
behavior with a code comment as a minimum-effort fix.

---

### 5.6 ARCH-040-08 — MCP `restart()` stale tool objects after schema change

**Item:** Active MCP tools loaded before a `/mcp restart` use stale argument schemas if
the server advertises different schemas after reconnect.

**Rationale for deferral:** The underlying call routing works correctly (tool calls are
routed by name to the new connection). Only the schema/description shown to the agent is
stale. The impact requires a server that advertises different schemas after reconnect —
an unusual deployment pattern. The correct fix involves re-emitting tool expansion
notifications via the `on_tool_expansion` callback after restart, which requires a
non-trivial change to `cogtrix.py`'s `/mcp` command handler. Scheduled for a future MCP
management sprint. Document as a known limitation in `restart()`'s docstring.

---

### 5.7 PERF-1005 — Per-compression-pass `ThreadPoolExecutor` creation

**Item:** `apply_message_compression()` creates a new pool for each pass.

**Rationale for deferral:** Pool creation cost (~0.02ms) is negligible compared to the
LLM call latency of the compression pass itself. The per-pass pool is the correct design
for isolation (noted in CLAUDE.md). WONTFIX.

---

### 5.8 PERF-1006 — Per-multi-tool-response `ThreadPoolExecutor` creation in `process_tools`

**Item:** Each LLM response with multiple parallel tool calls creates a new pool.

**Rationale for deferral:** Explicitly acknowledged as a correct design tradeoff in
CLAUDE.md ("Per-step pool (not persistent) — correct for session isolation in assistant
mode"). WONTFIX.

---

### 5.9 PERF-1008 — `apply_datamark` list allocation overhead

**Item:** 0.27ms per `handle()` call for 10-HumanMessage history. Caching is not
applicable because the marker must be random per call.

**Rationale for deferral:** The proposed `re.sub` callback optimization is correct but
provides only marginal savings given the security requirement that markers be random per
call. At 1000 messages/hour the accumulated overhead is ~270ms, not a user-perceptible
latency. Schedule as a low-priority cleanup if the assistant mode sees sustained load
above 10,000 messages/hour.

---

## 6. Conflict Matrix

No file is edited by both agents. Confirmed by inspection:

| File | Agent |
|------|-------|
| `src/assistant/session.py` | A |
| `src/assistant/service.py` | A |
| `src/assistant/handler.py` | A |
| `src/assistant/guardrails.py` | A |
| `src/assistant/knowledge.py` | A |
| `src/mcp_client.py` | B |
| `src/tools/file_ops.py` | B |
| `src/orchestration/graph.py` | B |
| `src/prompt/optimizer.py` | B |
| `cogtrix.py` | B |
| `src/memory/factory.py` | B |
| `src/config.py` | B |
| `src/agent/safety.py` | B |
| `src/tools/http_request.py` | B |

---

## 7. Implementation Order Within Each Sprint

**Sprint A — recommended order:**

1. A8 (one-liner log level — lowest risk, confirm file structure)
2. A4 (hoist `unicodedata` import — one line)
3. A3 (remove `check()` method)
4. A5 (replace O(N) scan in `check_and_record()`)
5. A6 (move disk I/O outside lock in `record_violation()`)
6. A1 (snapshot sessions in `save_all()`)
7. A7 (replace `_shutdown` private-API check)
8. A2 (remove `session_state` parameter from `MessageHandler`)

A2 last because it touches two files (`service.py` + `handler.py`) and requires a grep
audit of all `session_state` usages before proceeding.

**Sprint B — recommended order:**

1. B8 (one-line import change in `config.py`)
2. B9 (one-line WARNING log in `safety.py`)
3. B3 (hoist `cwd` in `file_ops.py` — two lines)
4. B7 (guard `clear_registry()`)
5. B4 (wire compression config fields in `graph.py`)
6. B10 (rate-limit stale scan in `http_request.py`)
7. B6 (add lock to `MemoryFactory`)
8. B1 (`asyncio.gather` `return_exceptions=True` in `mcp_client.py`)
9. B2 (LRU eviction loop fix in `file_ops.py`)
10. B5 (progress callback in `optimizer.py` + `cogtrix.py`)

B5 last because it touches `cogtrix.py`, which is large (4500+ lines) and requires
locating the exact startup section where `set_progress_callback` for `deep_think` is
registered.

---

## 8. Verification Commands

Run after each agent completes all items in its batch:

```bash
# Format
uv run black .

# Lint
uv run ruff check .

# Type check
uv run pyright cogtrix.py src/

# All unit tests (fast — excludes slow agent workflow test)
uv run pytest tests/ -q -k "not test_agent_workflow"

# Confirm no remaining print() calls in library modules under src/
grep -rn '^\s*print(' src/ | grep -v '__pycache__' | grep -v 'test_'

# Confirm no remaining private-API attribute access patterns flagged in this sprint
grep -n '_shutdown' src/assistant/knowledge.py
grep -n 'return_exceptions=False' src/mcp_client.py

# Confirm save_all no longer holds registry lock during per-session saves
grep -A 10 'def save_all' src/assistant/session.py
```

After both agents complete and their worktrees are merged:

```bash
# Full test suite including integration tests
uv run pytest tests/ -q
```

---

## 9. Consequences

**Positive:**
- ARCH-040-01 / BUG-088 eliminates the deadlock that causes multi-second shutdown
  hangs with concurrent sessions.
- ARCH-040-02 removes a structural trap that could cause cross-chat state bleeding in
  future development.
- ARCH-040-03 removes a dead method that confuses future maintainers of the guardrail API.
- BUG-083 ensures a single failing MCP server no longer disables all MCP tools.
- BUG-084 closes a memory exhaustion vector in adversarial assistant-mode deployments.
- BUG-085 removes a dependency on undocumented CPython internals.
- ARCH-040-05 brings `optimizer.py` into conformance with the established callback pattern
  already used in `deep_think.py`.
- PERF-1001 through PERF-1003 collectively reduce per-message guardrail overhead under
  high assistant-mode load.
- ARCH-040-10 ensures user config for `context_compression_min_age` and
  `context_compression_min_chars` is actually respected.

**Risks:**
- A2 (removing `session_state` parameter) touches `handler.py` and requires a grep audit.
  If any third-party or future code passes `session_state=` to `MessageHandler`, it will
  break at construction time (good — fail fast rather than silent contamination).
- B6 (adding a lock to `MemoryFactory`) changes all five classmethods. The lock is
  `RLock` to avoid re-entrancy deadlocks. Any test calling `clear_registry()` now also
  needs the lock, which is handled by item B7.
- B5 touches `cogtrix.py` (large file). The change is minimal (two lines in the startup
  section) but requires careful location of the existing `set_progress_callback` call site
  to add the optimizer registration immediately after it.

**No new public interfaces are introduced.** All changes are internal. Module boundaries
and the existing `AgentRunConfig` / `SessionState` contracts are preserved.
