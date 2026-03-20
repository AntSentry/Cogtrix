# ADR 0034 — Sprint Audit Fixes (March 2026)

**Status:** Accepted
**Date:** 2026-03-03
**Author:** Architect
**Scope:** Eight items from the ProjectForge AI audit — performance, concurrency, and correctness

---

## Context

The ProjectForge AI audit identified eight issues of varying severity across five source files.
All are targeted, surgical fixes — none require a new abstraction or cross-module contract change.
This ADR records the exact changes required, edge cases, risks, and test strategy for each item
so that the developer can implement them without ambiguity.

---

## Item 1 — ARCH-033-06 (Medium): Parallelize channel initialization in `service.py`

### Problem

`_discover_channels()` in `Cogtrix/src/assistant/service.py`
initialises WhatsApp then Telegram sequentially. The WhatsApp readiness loop at lines 231-235
sleeps up to 60 s (12 × 5 s) before it falls through. Telegram init follows after. Total worst-
case startup delay is therefore 60+ seconds of blocking the constructor thread.

```python
# lines 231-235 — sequential, blocks up to 60 s
for attempt in range(1, 13):
    time.sleep(5)
    if wa.is_ready():
        break
```

### Decision

Replace the sequential construction in `_discover_channels()` with a parallel
`ThreadPoolExecutor` that runs the WhatsApp and Telegram initialisation branches concurrently.
The method returns the collected ready channels exactly as before; callers are unaffected.

### Exact Change

Extract the WhatsApp block (lines 223–242) and the Telegram block (lines 244–256) each into a
private helper function — `_init_whatsapp(config)` and `_init_telegram(config)` — that returns
a `Channel | None`. Then replace the body of `_discover_channels()` with:

```python
def _discover_channels(self, config: Any) -> list[Channel]:
    asst_cfg = config.services.get("assistant", {}) if hasattr(config, "services") else {}
    ch_cfgs = asst_cfg.get("channels", {})

    init_fns = []
    if ch_cfgs.get("whatsapp", {}).get("enabled", True):
        init_fns.append(lambda: self._init_whatsapp(config))
    if ch_cfgs.get("telegram", {}).get("enabled", True):
        init_fns.append(lambda: self._init_telegram(config))

    channels: list[Channel] = []
    if not init_fns:
        return channels

    with ThreadPoolExecutor(max_workers=len(init_fns), thread_name_prefix="ch-init") as pool:
        futures = [pool.submit(fn) for fn in init_fns]
        for f in futures:
            ch = f.result()   # re-raises any unhandled exception
            if ch is not None:
                channels.append(ch)

    return channels
```

The WhatsApp readiness loop logic stays unchanged inside `_init_whatsapp`; only the outer
sequencing changes. The `ThreadPoolExecutor` import is already present at line 14 of the file.

### Edge Cases and Risks

- **Exception propagation.** `_init_whatsapp` and `_init_telegram` already catch all exceptions
  internally and log a warning, returning `None` on failure. `f.result()` therefore never raises
  in practice. The outer `try/except` wrapping the helper bodies must remain.
- **Channel ordering.** If both channels initialise successfully, WhatsApp will generally append
  before Telegram because Telegram init is fast. This ordering has no functional consequence.
  If the order must be deterministic, collect future results in the same order as `init_fns`.
  The recommended implementation (iterate `futures` in declaration order) already preserves this.
- **`time.sleep` in worker threads.** `time.sleep(5)` in the WhatsApp loop is safe in threads;
  it yields the GIL between iterations.
- **Single channel configured.** When only one channel is enabled, the pool has `max_workers=1`
  and is equivalent to a direct call. No behaviour change.

### Test Strategy

- Add a test to `tests/test_assistant_service.py` that mocks `_init_whatsapp` and `_init_telegram`
  to simulate both completing after a short delay. Verify both channels are returned and that
  total elapsed wall time is less than the sum of individual delays (proving concurrency).
- Add a test that mocks one init to raise an exception that is caught inside the helper (returns
  `None`). Verify the other channel is still returned.
- Verify no existing `test_assistant_service.py` tests break (they patch `_discover_channels`
  at the whole-method level).

---

## Item 2 — ARCH-033-07 (Medium): Release session registry lock before disk I/O on eviction

### Problem

`get_or_create()` in `Cogtrix/src/assistant/session.py` holds
`self._lock` (the registry RLock) for the entire duration of `oldest.memory_manager.save()` at
lines 83-84. That save involves JSON serialisation and a file write. While that disk I/O is in
progress, every other thread calling `get_or_create()` for *any* session is blocked on the
registry lock.

The same concern applies to `evict_idle()` (lines 141-163) which also holds `self._lock`
across `session.memory_manager.save()` at line 155. The timer-driven eviction loop calls
`evict_idle()` from a background thread, not from `get_or_create()`, but the lock contention
is the same.

```python
# get_or_create lines 78-93 — disk I/O under registry lock
if oldest.lock.acquire(blocking=False):
    try:
        oldest.memory_manager.save()      # <- file write under _lock
    ...
    del self._sessions[oldest_key]
```

```python
# evict_idle lines 149-162 — disk I/O under registry lock
if not session.lock.acquire(blocking=False):
    ...
try:
    session.memory_manager.save()         # <- file write under _lock
...
del self._sessions[key]
```

### Decision

In both eviction paths, remove the session from `self._sessions` (the mutation that requires
the registry lock) before calling `save()`. The save itself runs outside the registry lock
but still inside the per-session lock, which is the natural owner of session-scoped I/O.

### Exact Change — `get_or_create` forced-eviction path (lines 78-93)

```python
if oldest.lock.acquire(blocking=False):
    del self._sessions[oldest_key]   # remove under registry lock — fast
# Registry lock is held until the 'with self._lock' block exits.
# Save is called AFTER the registry lock is released.
```

Because `get_or_create` is entirely inside a `with self._lock:` block, the `del` and the
`oldest.lock.release()` must both stay inside that block. The save cannot move outside without
restructuring the `with` block. The correct fix here is:

1. Remove the session from the registry dict under the lock (so no new thread can obtain it).
2. Release the registry lock.
3. Call `save()` under the per-session lock, then release the per-session lock.

This requires refactoring the `with self._lock:` block so the `save()` + session lock release
happen after `__exit__`. Use an "eviction candidate" variable:

```python
def get_or_create(self, msg: Any) -> ChatSession:
    key = msg.session_key
    evict_candidate: tuple[str, "ChatSession"] | None = None

    with self._lock:
        if key in self._sessions:
            return self._sessions[key]

        if len(self._sessions) >= self._max_sessions:
            evicted = self.evict_idle()   # evict_idle also fixed (see below)
            if evicted == 0 and self._sessions:
                oldest_key = min(self._sessions, key=lambda k: self._sessions[k].last_activity)
                oldest = self._sessions[oldest_key]
                if oldest.lock.acquire(blocking=False):
                    del self._sessions[oldest_key]   # remove under registry lock
                    evict_candidate = (oldest_key, oldest)   # save after lock
                else:
                    log.debug("Skipping eviction of busy session %s; allowing over cap", oldest_key)

        session = self._create_session(msg)
        self._sessions[key] = session
        log.info("Created session %s", key)

    # Registry lock released. Now perform disk I/O outside it.
    if evict_candidate is not None:
        evict_key, evict_session = evict_candidate
        try:
            evict_session.memory_manager.save()
        except Exception as exc:
            log.warning("Failed to save session %s before eviction: %s", evict_key, exc)
        finally:
            evict_session.lock.release()
        log.warning("Session cap reached; evicted oldest session %s", evict_key)

    return session
```

### Exact Change — `evict_idle` (lines 134-163)

The same pattern: collect eviction candidates under the lock (remove from dict), then save
outside. Because `evict_idle` is called from `get_or_create` (which already holds
`self._lock`), and `self._lock` is an `RLock`, re-entry is safe. But the save must still
move outside both lock scopes:

```python
def evict_idle(self) -> int:
    to_save: list[tuple[str, "ChatSession"]] = []

    with self._lock:
        now = time.monotonic()
        to_evict = [
            key
            for key, session in self._sessions.items()
            if (now - session.last_activity) > self._idle_timeout
        ]
        for key in to_evict:
            session = self._sessions[key]
            if not session.lock.acquire(blocking=False):
                log.debug("Skipping eviction of busy session %s", key)
                continue
            del self._sessions[key]           # remove under registry lock
            to_save.append((key, session))    # save outside

    # Registry lock released. Disk I/O outside the registry lock.
    for key, session in to_save:
        try:
            session.memory_manager.save()
        except Exception as exc:
            log.warning("Failed to save session %s on eviction: %s", key, exc)
        finally:
            session.lock.release()
        log.info("Evicted idle session %s", key)

    return len(to_save)
```

### Edge Cases and Risks

- **Re-entry via `get_or_create`** — `self._lock` is `RLock`, so `evict_idle()` called from
  inside the `get_or_create` `with self._lock:` block re-enters safely. After this refactor,
  `evict_idle()` no longer holds the registry lock during saves, so there is no deadlock.
- **Session re-use after removal from dict.** After `del self._sessions[key]`, no new caller
  can get a reference to `evict_session`. The only thread holding a reference is the one that
  called `get_or_create`, which will call `save()` then `lock.release()`. There is no
  concurrent access to the session object.
- **`save_all()` concurrency.** `save_all()` acquires `self._lock` at line 171. The refactored
  `evict_idle()` and `get_or_create()` now release the registry lock before disk I/O, so
  `save_all()` can enter freely. No deadlock with the new code.
- **`evict_idle` return value.** The count is now `len(to_save)` (sessions actually removed
  from the dict), which is the same as the old `evicted` counter. Behaviour is preserved.

### Test Strategy

- Add a test that confirms `get_or_create` does not hold the registry lock while
  `memory_manager.save()` runs. Use a threading.Barrier or an Event to synchronise the mock
  `save()` call with a concurrent `get_or_create()` call on a different session key, and assert
  the concurrent call completes without blocking.
- Add a test that confirms `evict_idle()` removes the session from `_sessions` before `save()`
  is called (i.e., a concurrent `get_or_create` for the same key during save creates a new
  session rather than waiting for the eviction save to finish).

---

## Item 3 — ARCH-033-01 (Low): Cache `importlib.import_module` in provider registry

### Problem

`_load_provider()` in `Cogtrix/src/providers/__init__.py` calls
`importlib.import_module(module_path)` on every invocation (line 68). It is called from
`create_chat_model`, `create_embeddings`, `is_chat_available`, and `is_embeddings_available`.
Python's `importlib.import_module` does check `sys.modules` internally and short-circuits when
the module is already loaded, but it still acquires the import lock and does a dictionary lookup
on every call. Over a long session with many LLM invocations this is unnecessary overhead.

```python
def _load_provider(provider_type: str) -> Any:
    module_path = _MODULES.get(provider_type)
    if module_path is None:
        raise ValueError(...)
    return importlib.import_module(module_path)   # called on every LLM invocation
```

### Decision

Decorate `_load_provider` with `@functools.lru_cache(maxsize=None)`. The function's inputs
are a small fixed set of strings (`"openai"`, `"ollama"`, `"anthropic"`, `"google"`). The
returned module objects are immutable singletons in `sys.modules`. Caching is safe and correct.

### Exact Change

```python
import functools

@functools.lru_cache(maxsize=None)
def _load_provider(provider_type: str) -> Any:
    module_path = _MODULES.get(provider_type)
    if module_path is None:
        supported = ", ".join(sorted(PROVIDER_TYPES))
        raise ValueError(f"Unknown provider type: '{provider_type}'. Supported: {supported}")
    return importlib.import_module(module_path)
```

Add `import functools` to the imports at the top of the file. `importlib` is already imported.

### Edge Cases and Risks

- **`lru_cache` caches exceptions.** `lru_cache` does NOT cache exceptions — a `ValueError` or
  `ImportError` raised on the first call is not cached; the next call will attempt the import
  again. This is the desired behaviour for `is_chat_available()` / `is_embeddings_available()`.
- **Module hot-reload.** Cogtrix does not perform runtime module reloading of provider modules.
  If a future feature required it, `_load_provider.cache_clear()` would need to be called. No
  concern today.
- **Thread safety.** `lru_cache` is thread-safe in CPython (uses the GIL around dict operations).
  Concurrent first-call races are benign — both threads compute the same result and one caches it.
- **`is_chat_available` / `is_embeddings_available` catch `ValueError`.** The inner `try/except
  ValueError` still works correctly because a bad `provider_type` raises `ValueError` before the
  cached result is stored.

### Test Strategy

- Add a test in `tests/test_provider_config.py` or a new `tests/test_providers_registry.py`:
  patch `importlib.import_module` to return a mock and call `_load_provider` twice with the same
  provider type. Assert `import_module` was called exactly once.
- Verify that calling with an unknown type still raises `ValueError` on every call (no caching
  of errors).
- After each test, call `_load_provider.cache_clear()` in teardown to prevent state bleed.

---

## Item 4 — BUG-066 (Low): Add LRU eviction to `_append_locks` dict

### Problem

`_append_locks` in `Cogtrix/src/tools/file_ops.py` is a plain
`dict[str, threading.Lock]` (line 21) that grows by one entry per unique absolute path ever
passed to `append_file()`. In a long-running assistant-mode session where many files are
appended over time, this dict grows without bound and is never reclaimed.

```python
_append_locks: dict[str, threading.Lock] = {}

def _get_append_lock(path: str) -> threading.Lock:
    with _append_lock_guard:
        if path not in _append_locks:
            _append_locks[path] = threading.Lock()
        return _append_locks[path]
```

### Decision

Replace `_append_locks: dict` with an `OrderedDict` and add LRU eviction capped at 256
entries. 256 is a safe ceiling: a healthy agent session writes to far fewer than 256 distinct
paths, and a Lock object is ~56 bytes on CPython.

### Exact Change

```python
from collections import OrderedDict

_APPEND_LOCK_MAX = 256
_append_lock_guard = threading.Lock()
_append_locks: OrderedDict[str, threading.Lock] = OrderedDict()


def _get_append_lock(path: str) -> threading.Lock:
    with _append_lock_guard:
        if path in _append_locks:
            _append_locks.move_to_end(path)   # LRU: move to most-recent end
            return _append_locks[path]
        lock = threading.Lock()
        _append_locks[path] = lock
        if len(_append_locks) > _APPEND_LOCK_MAX:
            _append_locks.popitem(last=False)  # evict least-recently-used
        return lock
```

Add `from collections import OrderedDict` to the imports (already has `import threading`).

### Edge Cases and Risks

- **Evicted lock while in use.** A lock is only evicted when a NEW path is inserted that pushes
  the count over the cap. An evicted lock may still be held by a concurrent `append_file` call
  if:
  1. Thread A calls `_get_append_lock("/tmp/a.txt")` — gets lock, not yet acquired.
  2. 256 other distinct paths are appended (extremely unlikely in practice).
  3. Thread B calls `_get_append_lock("/tmp/a.txt")` — `/tmp/a.txt` was evicted, creates a NEW
     lock, returns it.
  4. Thread A acquires the OLD lock; Thread B acquires the NEW lock. They don't mutually exclude.

  This is a theoretical race that requires 256 distinct concurrent append paths. The cap of 256
  is large enough to make this scenario negligible in all realistic usage. If absolute correctness
  is required, a `WeakValueDictionary` would be a stronger solution, but that adds import
  complexity and is not warranted here.

- **`move_to_end` on existing paths** — O(1) for `OrderedDict`; no performance concern.
- **`popitem(last=False)`** — removes the LEAST-recently-used entry (the head). Correct for LRU.

### Test Strategy

The existing audit regression test for `append_file` locking (mentioned in `CLAUDE.md`) should
still pass. Add a new test:

- Call `_get_append_lock` with 257 distinct path strings. Assert that `len(_append_locks) == 256`
  after all calls.
- Assert that the first path was evicted (not present in `_append_locks`).
- Assert that the 257th path is present.
- Assert that `_get_append_lock` called with an existing path (before cap is reached) returns the
  same lock object as the first call (identity check), and moves it to the most-recent end.

---

## Item 5 — ARCH-033-03 (Low): Hoist `str.maketrans` table to module level in `guardrails.py`

### Problem

`_skeleton()` in `Cogtrix/src/assistant/guardrails.py` iterates
over the text character by character using a `dict.get()` lookup from `_CONFUSABLE_MAP` (line
154). This is equivalent to calling `str.maketrans(_CONFUSABLE_MAP)` and then `str.translate`,
but `str.translate` with a pre-built table is faster because it runs in C.

The `_CONFUSABLE_MAP` dict is already a module-level constant. The missing step is building the
`str.maketrans` translation table once at module load time.

```python
# Current — per-character dict lookup in Python
def _skeleton(text: str) -> str:
    import unicodedata
    text = unicodedata.normalize("NFKC", text)
    return "".join(_CONFUSABLE_MAP.get(ch, ch) for ch in text)
```

### Decision

Add a module-level constant `_CONFUSABLE_TRANS = str.maketrans(_CONFUSABLE_MAP)` immediately
after `_CONFUSABLE_MAP`. Replace the generator expression in `_skeleton` with a single
`str.translate` call.

### Exact Change

After the closing brace of `_CONFUSABLE_MAP` (around line 146), add:

```python
_CONFUSABLE_TRANS: dict[int, str] = str.maketrans(_CONFUSABLE_MAP)
```

Replace the body of `_skeleton`:

```python
def _skeleton(text: str) -> str:
    """Reduce text to a Latin skeleton for confusable-resistant matching."""
    import unicodedata
    text = unicodedata.normalize("NFKC", text)
    return text.translate(_CONFUSABLE_TRANS)
```

The `import unicodedata` remains inside the function (lazy import) or can be hoisted to the
top of the module alongside the other imports — either is acceptable; lazy avoids the import-
time cost if the module is imported in a context where guardrails are never used.

### Edge Cases and Risks

- **`str.maketrans` with string values.** `_CONFUSABLE_MAP` maps single Unicode characters to
  single Latin characters. `str.maketrans` accepts a `dict[str, str]` and correctly converts it
  to a `dict[int, str]` keyed by code point. No issue.
- **Characters not in the table.** `str.translate` leaves unmapped characters unchanged, which
  is the same behaviour as `_CONFUSABLE_MAP.get(ch, ch)`. Semantically identical.
- **Module-level side effects.** `str.maketrans` is a pure C call with no side effects. Safe at
  module level.
- **Test isolation.** `_CONFUSABLE_TRANS` is computed once at import time. Tests that monkey-
  patch `_CONFUSABLE_MAP` after import will NOT affect `_CONFUSABLE_TRANS`. This is acceptable
  because no existing test patches `_CONFUSABLE_MAP` at runtime.

### Test Strategy

- Verify `_skeleton` behaviour is unchanged: existing `test_assistant_guardrails.py` tests that
  exercise `InputGuard.check()` with confusable characters (Cyrillic lookalikes) should pass
  without modification.
- Add a direct unit test for `_skeleton`: assert that a string containing `"\u0430"` (Cyrillic
  `а`) is translated to `"a"`, and that ASCII characters are unchanged.
- Assert `_CONFUSABLE_TRANS` is a `dict` (the type returned by `str.maketrans`) and that its
  length equals `len(_CONFUSABLE_MAP)`.

---

## Item 6 — ARCH-033-02 (Low): Sort `scan_tools` glob results for deterministic order

### Problem

`scan_tools()` in `Cogtrix/src/registry.py` iterates over
`self.tools_directory.glob("*.py")` (line 75). `Path.glob()` returns results in filesystem-
dependent, OS-dependent order — typically inode order on Linux ext4 but alphabetical on macOS
HFS+. This means the order in which tool modules are discovered (and therefore the order they
appear in the tool catalog) differs between environments and can change after filesystem
operations like file creation or deletion.

### Decision

Sort the glob results by filename before iteration. This is a one-line change.

### Exact Change

Replace line 75:

```python
for file_path in self.tools_directory.glob("*.py"):
```

with:

```python
for file_path in sorted(self.tools_directory.glob("*.py")):
```

`sorted()` on `Path` objects uses the full path string for comparison, giving alphabetical
order by filename.

### Edge Cases and Risks

- **Performance.** The tools directory contains ~20–30 `.py` files. Sorting 30 `Path` objects
  is negligible.
- **`TOOL_CONFIGS` ordering.** Tools within a single module are registered in the order they
  appear in `TOOL_CONFIGS`. Sorting only affects the order modules are processed, not tools
  within a module. No functional impact since tools are accessed by name.
- **Test determinism.** Tests that assert specific tool discovery order will now pass
  consistently across environments. No existing test asserts discovery order.

### Test Strategy

- Add a test that creates a temporary directory with three dummy `.py` tool modules named
  `c_tool.py`, `a_tool.py`, `b_tool.py`. Call `scan_tools()` and assert the returned list is
  `["a_tool", "b_tool", "c_tool"]` (alphabetical).
- Alternatively: run `scan_tools()` twice on the real tools directory and assert both calls
  return the same list in the same order (idempotency check).

---

## Item 7 — ARCH-033-08 (Medium): Optimize `total_chars` computation in `compression.py`

### Problem

`apply_message_compression()` in
`Cogtrix/src/orchestration/compression.py` computes `total_chars`
at line 133 and `new_total` at line 221:

```python
total_chars = sum(len(str(getattr(m, "content", "") or "")) for m in messages)
```

The `str()` call is redundant because:
1. The function is only reached when `_HAS_LANGCHAIN` is `True` (line 124 gate).
2. All `LangChain` message objects have a `content` attribute.
3. Non-string content (multimodal lists) is explicitly skipped by the `isinstance(raw_content, str)`
   check on line 166 for the eligible-message pass. However, the `total_chars` computation
   runs BEFORE that pass and must handle non-string content too — it is a trigger threshold
   check, not an eligibility check.

The `or ""` coerces `None` to `""` which is good, but `str("")` is a no-op (returns the same
empty string). For string content, `str(some_str)` is the same object in CPython but still
incurs a type check and a function call.

A cleaner and faster pattern uses `isinstance` branching:

```python
def _content_len(m: Any) -> int:
    c = getattr(m, "content", None)
    if isinstance(c, str):
        return len(c)
    if isinstance(c, list):
        return sum(len(s) for s in c if isinstance(s, str))
    return 0
```

### Decision

Replace the redundant `str(getattr(...) or "")` pattern with a dedicated `_content_len()`
helper at module level. This makes the intent explicit and avoids the unnecessary `str()`
wrapper. Apply the helper at both call sites (line 133 and line 221).

### Exact Change

Add after the module-level imports:

```python
def _content_len(msg: Any) -> int:
    """Return the character count of a message's content without redundant str() conversion."""
    c = getattr(msg, "content", None)
    if isinstance(c, str):
        return len(c)
    if isinstance(c, list):
        return sum(len(s) for s in c if isinstance(s, str))
    return 0
```

Replace line 133:

```python
total_chars = sum(_content_len(m) for m in messages)
```

Replace line 221:

```python
new_total = sum(_content_len(m) for m in result)
```

### Edge Cases and Risks

- **Multimodal messages.** The original `str(list_value)` would compute the length of the Python
  repr of the list (e.g., `"['hello', 'world']"`), which is not the actual text length. The
  new implementation sums only the string elements, which is semantically more correct for
  context-size estimation.
- **`None` content.** `getattr(m, "content", None)` returns `None` when the attribute is absent;
  the function returns `0`. Same as `len(str(None or ""))` = `len("")` = 0. Semantically
  identical.
- **Existing tests.** `tests/test_compression.py` uses `_TRIGGER_CONTEXT = 16_384` and
  threshold = `16_384 * 4 * 0.72 = 47,186 chars`. The helper produces identical character
  counts for string content (all test messages use string content). Tests should pass unchanged.

### Test Strategy

- All existing `tests/test_compression.py` tests serve as regression coverage for this change.
- Add a targeted unit test for `_content_len`:
  - String content: `_content_len(mock_with_content("hello"))` == 5.
  - List content: `_content_len(mock_with_content(["hello", " world"]))` == 11.
  - `None` content: `_content_len(mock_with_content(None))` == 0.
  - Missing attribute: `_content_len(object())` == 0.

---

## Item 8 — PERF-705 (Low): Read `_summary` and `_summary_msg_idx` under `_hybrid_lock` in `to_dict()`

### Problem

`to_dict()` in `Cogtrix/src/memory/manager.py` at lines 917-919
reads `self._summary` and `self._summary_msg_idx` without holding `self._hybrid_lock`:

```python
def to_dict(self) -> dict[str, Any]:
    d: dict[str, Any] = { ... }
    # Hybrid state — read WITHOUT _hybrid_lock
    if self._summary is not None:
        d["_summary"] = self._summary
        d["_summary_msg_idx"] = self._summary_msg_idx
    return d
```

The background `_run_slow_path()` thread writes both fields atomically under `_hybrid_lock`
(lines 434-436):

```python
with self._hybrid_lock:
    self._summary = new_summary
    self._summary_msg_idx = unsummarized_end
```

Without the lock in `to_dict()`, the main thread may observe `_summary` as the new value but
`_summary_msg_idx` as the old value (or vice versa) on a non-TSO architecture (ARM). On CPython
with the GIL, individual attribute reads are atomic, but the two-field consistency check
(`if self._summary is not None` + both reads) is not atomic. A torn read is technically possible
between the `if` check and the read of `_summary_msg_idx`.

### Decision

Wrap the two-field read in `to_dict()` under `self._hybrid_lock` to match the write pattern.

### Exact Change

Replace lines 916-919:

```python
# Before
if self._summary is not None:
    d["_summary"] = self._summary
    d["_summary_msg_idx"] = self._summary_msg_idx
```

with:

```python
with self._hybrid_lock:
    summary = self._summary
    summary_idx = self._summary_msg_idx
if summary is not None:
    d["_summary"] = summary
    d["_summary_msg_idx"] = summary_idx
```

This is the same two-step pattern already used in `_save_hybrid_meta()` (lines 247-249) and
`_build_hybrid_prefix()` (lines 477-478). It keeps the dict construction outside the lock to
minimise contention.

Note also that `_save_mode_meta()` at line 296 calls `self.to_dict()`, which means it will
now transitively hold `_hybrid_lock` briefly. This is safe because `_save_mode_meta()` does
not hold `_hybrid_lock` itself at its call site.

### Edge Cases and Risks

- **`_save_mode_meta()` calls `to_dict()`.** With this fix, `to_dict()` acquires `_hybrid_lock`
  momentarily. `_save_mode_meta()` is called from the main thread and from `save()`. Neither
  call site holds `_hybrid_lock` on entry, so no deadlock.
- **`_hybrid_lock` is a `threading.Lock` (not RLock).** No re-entrancy. Any code path that
  calls `to_dict()` while holding `_hybrid_lock` would deadlock. Check: `_run_slow_path()`
  (the background thread) does NOT call `to_dict()`. `_save_hybrid_meta()` also does NOT call
  `to_dict()`. No deadlock risk.
- **`clear()` calls `join_background()` and then directly sets `self._summary = None`.** After
  `join_background()` the background thread has stopped; no concurrent write. Setting the field
  directly without the lock in `clear()` remains safe.
- **`from_dict()` sets `self._summary` directly (lines 943-944).** This is only called from
  `load()`, which runs before any background thread is started. No race.

### Test Strategy

- Add a test to `tests/test_memory_integration.py` or a new
  `tests/test_memory_manager_threadsafety.py`:
  - Create a `BaseMemoryManager` subclass (or use `ConversationMemoryManager`).
  - Start a background thread that rapidly writes `_summary` and `_summary_msg_idx` under
    `_hybrid_lock` in a loop.
  - Call `to_dict()` 1000 times from the main thread concurrently.
  - Assert that whenever `to_dict()` returns a non-`None` `_summary`, the `_summary_msg_idx`
    value is consistent (the test would need to detect torn reads via a sentinel pattern, e.g.,
    writing paired values and verifying they match).
  - A simpler smoke test: just call `to_dict()` concurrently with a background write and assert
    no `AttributeError` or `RuntimeError` is raised.

---

## Interactions Between Items

| Item | Interacts With | Notes |
|------|---------------|-------|
| 1 (channel parallelism) | None | Self-contained to `service.py`; no shared state with other items |
| 2 (session lock) | None | `evict_idle` is internal to `session.py` |
| 3 (lru_cache) | None | `_load_provider` has no side effects; cache is per-process |
| 4 (append locks) | None | Module-level state in `file_ops.py` only |
| 5 (maketrans) | None | Pure computation change in `guardrails.py` |
| 6 (sort glob) | None | Single-line change in `registry.py` |
| 7 (content_len) | None | Refactors two call sites in `compression.py` |
| 8 (hybrid lock) | None | `to_dict()` is not called from any path that holds `_hybrid_lock` |

None of these items interact with each other. All eight can be implemented and tested
independently. The recommended delivery order is by risk: items 1, 2, 7, 8 (medium/race-
related) first, then 3, 4, 5, 6 (low/performance).

---

## Consequences

**Positive:**
- Items 1 and 2 eliminate concrete thread contention paths that can cause multi-second latency
  spikes in assistant mode under load.
- Item 3 removes a redundant lock acquisition on every LLM invocation.
- Items 4, 5, 6, 7, 8 are small correctness and performance improvements with no observable
  behaviour change to end users.

**Negative / Risks:**
- Item 2 is the most structurally significant change (refactoring lock scope). Incorrect
  implementation could introduce a session-reference leak if `evict_candidate` is not properly
  handled. The test strategy above covers this.
- Items 3 and 5 change module-level state (LRU cache, translation table). Both are safe but
  require `cache_clear()` in test teardown for item 3.

**No new abstractions are introduced.** All changes are contained within their respective
modules. No module boundaries are crossed; no new public APIs are added.
