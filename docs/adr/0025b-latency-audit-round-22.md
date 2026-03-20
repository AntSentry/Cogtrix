# ADR-0025: Latency Audit — Round 22 (PERF-500+)

**Status:** Accepted
**Date:** 2026-02-28
**Author:** Architect

---

## Context

Round 22 is a post-implementation audit of the hot path from user input to first
LLM token (TTFT) and total end-to-end response time.  Rounds 19–21 (captured in
ADR-0023 and ADR-0024) delivered:

- PERF-400: persistent `_persistent_bound_cache` and `_persistent_compression_cache`
  across graph rebuilds (`runner.py`)
- PERF-401: concurrent `optimize_prompt` + `prepare_context` via `ThreadPoolExecutor`
  (`cogtrix.py`)
- PERF-402: tool-fingerprint version counter — skip recomputation when tool set
  unchanged (`graph.py`)
- PERF-403: conditional list copy in `call_model` (`graph.py`)
- PERF-404: inlined phantom check in `route_after_model` (`graph.py`)
- PERF-416: module-level imports in `runner.py`
- Parallel tool execution: `ThreadPoolExecutor` fan-out for independent tool calls
  (`graph.py`)

The following audit confirms implementation status, identifies residual gaps where
planned work from ADR-0023 was not completed, and documents seven new findings not
covered by the previous plan.

---

## Implementation Status of Previous Plan (ADR-0023)

### Confirmed as implemented

- **PERF-402**: `_tool_version` / `_last_tool_version` / `_cached_fingerprint`
  pattern is present at `graph.py:272–294`, with increment at `graph.py:721`.
- **PERF-403**: `call_model` at `graph.py:303–316` uses a conditional branch:
  `[_sys_msg] + list(state["messages"])` only when compression is enabled, and
  `[_sys_msg, *state["messages"]]` otherwise.  The unconditional `list()` copy
  before the branch (described in ADR-0023 as the old code) is gone.
- **PERF-404**: `route_after_model` at `graph.py:778–799` is fully inlined with
  no import of `has_phantom_tool_call`.
- **PERF-401**: Both call sites in `cogtrix.py` (lines 2556–2563 and 4103–4111)
  use `ThreadPoolExecutor(max_workers=2)` to run `prepare_context` and
  `optimize_prompt` concurrently.
- **PERF-416**: `prepare_messages_with_context`, `UserCancelledRun`, `get_logger`,
  `log_tool_call`, `COMPRESSION_MIN_AGE_CYCLES`, `COMPRESSION_MIN_CHARS`,
  `DEFAULT_RECURSION_LIMIT`, and `build_agent_graph` are all module-level imports
  in `runner.py`.
- **Parallel tool execution**: `process_tools` at `graph.py:578–623` uses a
  `ThreadPoolExecutor` with up to `_PARALLEL_TOOL_WORKERS = 8` workers for
  independent parallel calls.
- **PERF-400 (partial)**: `_persistent_bound_cache` and
  `_persistent_compression_cache` at `runner.py:28–30` survive across `run_agent`
  calls.  The graph itself is **still rebuilt** on every call — Phase 3 from
  ADR-0023 (`RunState` dataclass, graph cache key, `_graph_cache` dict) was **not
  implemented**.

### Not yet implemented (residual gap)

- **PERF-405** (ADR-0023 Phase 2): `apply_message_compression` at
  `compression.py:118` still recomputes `total_chars` by scanning all messages
  on every `call_model` cycle.  The `total_chars_hint` optional parameter
  described in ADR-0023 was not added.

- **ADR-0023 Phase 3 — persistent graph** (`run_state.py`, `_graph_cache`,
  `RunState.reset()`): `build_agent_graph` is called fresh on every `run_agent`
  invocation at `runner.py:559`.  LangGraph `StateGraph.compile()` is not
  free — it allocates a new graph, re-validates edge tables, and reconstructs
  all closure state (counter boxes, `compression_cache`, `_bound_cache` *shadow*
  inside the new closure, even though `_persistent_bound_cache` is passed in).
  This is the single largest fixed TTFT overhead that survived the previous
  rounds.

---

## New Findings (PERF-500+)

---

### PERF-500: `tool_list = list(active_tools_list)` is an unused copy on the cache-hit path

**File:** `src/orchestration/graph.py:295`

```python
tool_list = list(active_tools_list) if active_tools_list else []
```

**Problem:** This line runs unconditionally on every `call_model` cycle, copying
the entire active tool list into a new Python list object.  It was the input to
`bind_tools(tool_list)` before PERF-402 added the version-counter cache.  On the
**cache-hit path** (the common case after the first cycle: same tool set),
`tool_list` is only used as the argument to `llm.bind_tools(tool_list)` at
`graph.py:301`.  But when the fingerprint is found in `_bound_cache` (line 296),
`bind_tools` is not called at all — the cached model is used directly at line 302.
`tool_list` is therefore allocated and immediately discarded on every non-expansion
cycle.  For 20 active tools across 50 graph cycles this is 1000 unnecessary list
allocations per turn.

**Impact:** ~0.3–0.8% TTFT (pure allocation overhead, not I/O bound).
Classification: **total-time** (affects every `call_model` cycle).

**Fix:** Move `tool_list` construction inside the cache-miss branch:

```python
# graph.py:285 call_model()
fingerprint = _cached_fingerprint[0]
if fingerprint in _bound_cache:
    _bound_cache.move_to_end(fingerprint)
else:
    if len(_bound_cache) > 8:
        _bound_cache.popitem(last=False)
    tool_list = list(active_tools_list) if active_tools_list else []
    _bound_cache[fingerprint] = llm.bind_tools(tool_list) if tool_list else llm
model = _bound_cache[fingerprint]
```

**Files:** `src/orchestration/graph.py:285–302`

---

### PERF-501: `ThreadPoolExecutor` constructed and torn down on every interactive turn

**File:** `cogtrix.py:2557–2563`, `cogtrix.py:4104–4111`

```python
with _cf.ThreadPoolExecutor(max_workers=2, thread_name_prefix="prep") as _pool:
    _ctx_future = _pool.submit(memory_manager.prepare_context, user_input)
    _opt_future = _pool.submit(optimize_prompt, user_input, llm)
    context = _ctx_future.result()
    user_input = _opt_future.result()
```

**Problem:** `ThreadPoolExecutor.__init__` and `__exit__` (which calls
`shutdown(wait=True)`) both have non-trivial overhead: thread creation/teardown
on first use per executor instance, plus Python object allocation.  Python's
`concurrent.futures` thread pool creates OS threads lazily, but OS thread
creation is expensive (~1–3 ms on Linux).  On CPython the first `submit()` to
a fresh executor spawns a new thread from scratch each turn because the `with`
block destroys the pool at the end.

**Impact:** ~2–5 ms TTFT when the optimizer fires (one new thread per turn).
Classification: **TTFT** (happens before the LLM call).

**Fix:** Use a module-level or session-level persistent `ThreadPoolExecutor` with
`max_workers=2` that is created once and reused across turns.  The executor must
be shut down at process exit (register via `atexit`).

```python
# cogtrix.py — module level (after imports)
import atexit
import concurrent.futures as _cf

_prep_pool: _cf.ThreadPoolExecutor | None = None

def _get_prep_pool() -> _cf.ThreadPoolExecutor:
    global _prep_pool
    if _prep_pool is None:
        _prep_pool = _cf.ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="prep"
        )
        atexit.register(_prep_pool.shutdown, wait=False)
    return _prep_pool

# At each call site, replace the `with` block:
_pool = _get_prep_pool()
_ctx_future = _pool.submit(memory_manager.prepare_context, user_input)
_opt_future = _pool.submit(optimize_prompt, user_input, llm)
context = _ctx_future.result()
user_input = _opt_future.result()
```

**Files:** `cogtrix.py:2557–2563`, `cogtrix.py:4104–4111`

---

### PERF-502: `save_history` serializes the entire message list on every turn (O(n) JSON write)

**File:** `src/memory/json_store.py:180–199`

```python
def save_history(self, session_id: str, messages: list[Any]):
    serializable = [_message_to_dict(m) for m in messages]
    ...
    json.dump(serializable, f, ensure_ascii=False, indent=2)
```

**Problem:** Every turn serializes every stored message (not just the new ones)
to JSON and rewrites the entire history file.  For a session with 200 stored
messages (common after 10–15 multi-tool turns storing the full agent chain), this
is a full-list serialization + disk write on the critical path.  `memory_manager.save()`
is called **synchronously** immediately after `memory_manager.update()` at
`cogtrix.py:2765` and `cogtrix.py:4327`, which means this JSON I/O blocks the
REPL before returning control to the user.

In the common case (no background slow-path thread running), `save()` in
`BaseMemoryManager.save()` calls:
1. `self.store.save_history(self.session_id, self._messages)` — full JSON rewrite
2. `self._save_hybrid_meta()` — writes a second JSON file for summary state

**Impact:** ~5–30 ms per turn at 200 messages (disk throughput).
Classification: **total-time** (happens after the user receives the response,
but still blocks the REPL loop before the next prompt is shown).

**Fix (preferred):** Offload `save_history` to a background thread or append
only the new messages.  The cleanest architectural approach is to make
`save()` non-blocking by running it on the existing `memory-slow-path` daemon
thread.  Since `_schedule_slow_path` already checks `_bg_thread.is_alive()`
and skips if busy, a separate "save-only" task could be scheduled when there
is nothing to summarize.

**Alternative (simpler, lower risk):** Append new messages to the JSON file
incrementally using a line-delimited JSON format (JSONL).  `load_history` reads
all lines; `save_history` appends only the new entries.  Requires a migration
path for existing `.json` files.

**Files:** `src/memory/json_store.py:180–199`, `src/memory/manager.py:718–730`

---

### PERF-503: `_inject_timestamps` creates a new message list copy on every `prepare_context` call

**File:** `src/memory/manager.py:652–714`

```python
def _inject_timestamps(messages: list[Any]) -> list[Any]:
    result: list[Any] = []
    for msg in messages:
        ...
        result.append(msg)   # or a copy with timestamp prefix
    return result
```

**Problem:** This method is called in `prepare_context` for all three memory
modes (`conversation.py:125`, `reasoning.py:309`, `code.py:213`).  It iterates
the working-memory window (up to 30 messages) and builds a new list.  For messages
with no stored timestamp (the common case for intermediate tool messages and
AI step messages), it passes through unchanged.  However, even the pass-through
path constructs a new list and appends each element individually.

For a 30-message window with 28 pass-through entries, this is:
- 1 list allocation
- 30 `append` calls
- Multiple `isinstance` checks per message (`HumanMessage`, `AIMessage`, `dict`)

The method is called once per user turn, so this is **TTFT overhead** when the
optimizer is disabled (sequential path) or adds marginal overhead on the
concurrent path.

**Impact:** ~0.1–0.3 ms per turn (pure Python list operations).
Classification: **TTFT** (on the critical path before `run_agent`).

**Fix option A (minimal):** Return the input list directly if no messages have
timestamps — add an early-exit check:

```python
@staticmethod
def _inject_timestamps(messages: list[Any]) -> list[Any]:
    # Fast path: check if any message has a timestamp before allocating.
    if not any(BaseMemoryManager._get_msg_ts(m) for m in messages):
        return messages  # no copy needed
    ...
```

**Fix option B (structural):** Store timestamps as a parallel list rather than
embedding them in `additional_kwargs`.  During `prepare_context`, pass timestamps
separately to the LLM via the context prefix rather than injecting them inline
into message content.  This is a more invasive change and belongs to the
`ai_designer` for review before implementation.

**Files:** `src/memory/manager.py:652–714`

---

### PERF-504: `log_tool_calls_from_result` is an O(n) scan of the full message history per turn

**File:** `src/orchestration/runner.py:392–439`

```python
def log_tool_calls_from_result(result: dict) -> None:
    messages = result["messages"]
    for msg in messages:      # full history, not just new messages
        if isinstance(msg, AI):
            ...
        elif isinstance(msg, Tool):
            ...
```

**Problem:** `result["messages"]` contains the full accumulated conversation
(history + current turn's tool call chain).  For a session with 100 history
messages plus 20 new tool-call messages, this scans all 120 messages to find
the 20 new ones.  The loop runs once per turn at `runner.py:583` and is not on
the inner cycle path, but it adds unnecessary overhead that grows linearly with
conversation length.

**Impact:** ~0.5–2 ms per turn at 100 messages.  Grows linearly.
Classification: **total-time** (runs after agent completes, before `save()`).

**Fix:** Pass only the new messages from the current turn, not the full history.
The `run_agent` caller already tracks new messages via `result_messages` (the
optional output list at `runner.py:585–586`).  Alternatively, pass a
`start_idx: int` derived from the input message count:

```python
# runner.py — inside run_agent():
input_len = len(input_messages)
...
# after graph.stream():
log_tool_calls_from_result(result, start_idx=input_len)

# Update signature:
def log_tool_calls_from_result(result: dict, start_idx: int = 0) -> None:
    messages = result.get("messages", [])
    for msg in messages[start_idx:]:   # only new messages
        ...
```

**Files:** `src/orchestration/runner.py:392–439`, `runner.py:583`

---

### PERF-505: Compression pass scans all messages twice (age O(n) + size O(n)) even when threshold is not met

**File:** `src/orchestration/compression.py:118–131`

```python
total_chars = sum(len(str(getattr(m, "content", "") or "")) for m in messages)
context_chars = max_context_tokens * 4
threshold_chars = int(context_chars * _COMPRESSION_THRESHOLD_RATIO)

if total_chars < threshold_chars:
    return messages
```

**Problem (1):** The `total_chars` scan runs on **every** `call_model` cycle via
`apply_message_compression`.  This is the issue identified as PERF-405 in
ADR-0023 but not yet implemented.  For 80 messages averaging 500 chars each,
this is 40,000 string operations per cycle that usually return early because
the threshold is not met.

**Problem (2, new):** Even when the threshold is met and the function proceeds,
it performs a second full-list scan to compute `msg_age` (the reverse pass at
`compression.py:134–141`).  When the threshold is not met, only the first
`total_chars` scan runs.  When it is met, both run.  The second scan is
unavoidable but the first remains redundant if a running total is maintained.

**Impact:** ~0.5–3 ms per `call_model` cycle (grows with conversation length).
Classification: **total-time** (fires on every LLM cycle inside `call_model`).

**Fix:** Implement the `total_chars_hint` parameter described in ADR-0023
(PERF-405).  This ADR confirms the finding and escalates its priority since it
also applies to every inner cycle, not just TTFT.

Additionally, the `str(getattr(m, "content", "") or "")` pattern in the
threshold check is unnecessarily verbose for the common `str` content case.
A faster inner expression:

```python
total_chars = sum(
    len(c) if isinstance(c := (getattr(m, "content", "") or ""), str)
    else len(str(c))
    for m in messages
)
```

This avoids the `str()` call on the already-string majority case.

**Files:** `src/orchestration/compression.py:118`, `src/orchestration/graph.py`
(caller must maintain running total or dirty flag).

---

### PERF-506: `_is_bad_ai_content` performs a linear prefix scan against 15 strings inside `sanitize_history`

**File:** `src/memory/manager.py:121–134`

```python
def _is_bad_ai_content(content: Any) -> bool:
    text = _coerce_content(content)
    if not text or not text.strip():
        return True
    stripped = text.strip()
    for prefix in _ERROR_PREFIXES:      # 15-element tuple, linear scan
        if stripped.startswith(prefix):
            return True
    return False
```

**Problem:** `sanitize_history` is called during `load()` at session start
(`conversation.py:90`, `reasoning.py:290`, `code.py:194`).  For a session with
200 stored messages, this calls `_is_bad_ai_content` up to 200 times.  Each call
iterates up to 15 prefix strings.  In the common case (no error messages in
history), all 15 prefixes are checked for every AI message before returning
`False`.

This is a startup-only cost, not a per-turn cost, but it affects initial session
load time (which contributes to TTFT on the first turn of a new process invocation).

**Impact:** ~0.2–1 ms at session load (200 messages × 15 prefix checks).
Classification: **TTFT** (first-turn only; session load is on the TTFT path for
the first message).

**Fix:** Replace the linear scan with a single `str.startswith` call using a
tuple of prefixes (Python's built-in multi-prefix overload):

```python
_ERROR_PREFIXES_TUPLE: tuple[str, ...] = tuple(_ERROR_PREFIXES)

def _is_bad_ai_content(content: Any) -> bool:
    text = _coerce_content(content)
    if not text or not text.strip():
        return True
    return text.strip().startswith(_ERROR_PREFIXES_TUPLE)
```

Python's `str.startswith(tuple)` uses an optimized internal loop that is
substantially faster than a Python-level `for` loop with individual
`startswith` calls.  This also avoids the redundant `text.strip()` double
evaluation.

**Files:** `src/memory/manager.py:77–134`

---

### PERF-507: `_evict_stale` iterates `_tool_start_times` on every `on_tool_start` call

**File:** `src/orchestration/runner.py:47–58`

```python
def _evict_stale(self) -> None:
    cutoff = time.time() - self._STALE_TIMEOUT
    stale_keys = [k for k, ts in self._tool_start_times.items() if ts < cutoff]
    for k in stale_keys:
        self._tool_start_times.pop(k, None)

def on_tool_start(self, tool_name: str, tool_input: dict, call_id: str = "") -> None:
    self._evict_stale()   # called on every tool invocation
    key = call_id or tool_name
    self._tool_start_times[key] = time.time()
```

**Problem:** `_evict_stale` scans the entire `_tool_start_times` dict on every
`on_tool_start` invocation.  In a parallel tool execution turn with 8 concurrent
tools, this runs 8 times.  The eviction is only necessary to prevent unbounded
growth from stale entries (leaked starts with no corresponding end).  In practice,
the dict rarely has more than 8–10 entries, but the scan itself creates a
temporary list comprehension (`stale_keys`) on every call.

**Impact:** ~0.05 ms per tool invocation (trivial individually but accumulates
across 50+ tool calls per long session).
Classification: **total-time** (in tool execution hot path).

**Fix:** Rate-limit the eviction to once per N calls or time-based:

```python
_EVICT_INTERVAL = 60  # seconds

def __init__(self) -> None:
    self._tool_start_times: dict[str, float] = {}
    self._last_evict: float = 0.0

def _evict_stale(self) -> None:
    now = time.time()
    if now - self._last_evict < _EVICT_INTERVAL:
        return
    self._last_evict = now
    cutoff = now - self._STALE_TIMEOUT
    stale_keys = [k for k, ts in self._tool_start_times.items() if ts < cutoff]
    for k in stale_keys:
        self._tool_start_times.pop(k, None)
```

This makes eviction a time-gated check (`if now - self._last_evict < 60`) that
costs only one float comparison on the hot path.

**Files:** `src/orchestration/runner.py:34–77`

---

## Options Considered

### Option A: Prioritize TTFT findings only

Address PERF-501 (pool teardown), PERF-503 (timestamp copy), PERF-506
(prefix scan), PERF-500 (unused list copy in `call_model`).  These are all on
the TTFT path and are individually small but cumulative.

### Option B: Prioritize total-time and growing-cost findings

Address PERF-502 (save I/O), PERF-504 (log scan), PERF-505 (compression scan),
PERF-507 (eviction).  These affect tail latency and memory-pressure scenarios
more than median TTFT.

### Option C: Complete the residual Phase 2/3 items from ADR-0023 first

Implement PERF-405 (total_chars_hint) and the persistent-graph plan (Phase 3)
before addressing the new findings.  Phase 3 (persistent graph) is still the
single largest unimplemented latency reduction from the previous plan — estimated
at 10–30 ms TTFT savings from eliminating `StateGraph.compile()` per turn.

---

## Decision

Implement in two batches ordered by impact-to-risk ratio:

**Batch A — Low risk, high ratio (delegate to developer immediately):**

| ID | Finding | Impact | Risk |
|----|---------|--------|------|
| PERF-506 | Single `startswith(tuple)` for error prefix scan | TTFT (first turn) | Trivial |
| PERF-507 | Rate-limited eviction in `ToolCallLogger` | Total-time | Trivial |
| PERF-500 | Move `tool_list` copy inside cache-miss branch | Total-time | Trivial |
| PERF-503 | Early-exit in `_inject_timestamps` (Option A) | TTFT | Low |
| PERF-504 | `start_idx` for `log_tool_calls_from_result` | Total-time | Low |
| PERF-501 | Persistent `_prep_pool` in `cogtrix.py` | TTFT | Low |

**Batch B — Medium risk, requires design coordination:**

| ID | Finding | Impact | Risk |
|----|---------|--------|------|
| PERF-505 / PERF-405 | `total_chars_hint` + dirty-flag in `graph.py` | Total-time per-cycle | Medium |
| PERF-400 Phase 3 | Persistent graph (`RunState`, `_graph_cache`) | TTFT dominant | High |
| PERF-502 | Async or incremental `save_history` | Post-response latency | Medium |

PERF-502 (async save) must be coordinated with the `ai_designer` because offloading
to the background thread changes the ordering guarantees between
`memory_manager.save()` and the next `prepare_context()` call.

PERF-400 Phase 3 (persistent graph) is already fully specified in ADR-0023.  It
should be delegated to the developer once Batch A is merged and tests pass.

---

## Consequences

### Positive

- Batch A eliminates several small but cumulative allocations and scans on the hot
  path.  Combined, they reduce TTFT by an estimated 3–8 ms and per-cycle overhead
  by 0.5–2 ms.
- PERF-506 is a pure no-behavior-change refactor with a measurably faster
  `startswith` path.
- PERF-504 fixes a latency that grows linearly with conversation length — it will
  continue saving time as sessions grow.

### Negative / Watch Points

- PERF-501 (persistent thread pool) introduces module-level mutable state in
  `cogtrix.py`.  The pool must be shut down cleanly on process exit; use
  `atexit.register`.
- PERF-503 Option A (early-exit) changes `_inject_timestamps` to return the
  input list unchanged when no timestamps are present.  Callers that mutate the
  returned list would then mutate the original.  Audit all three `prepare_context`
  call sites before merging — none currently mutates the returned list after the
  call.

### Non-Goals

- This ADR does not address compression parallelization (the serial comment in
  `compression.py:163–176` is architecturally correct: concurrent LLM `invoke()`
  calls on the same instance are not safe for all providers).
- Network I/O for tool calls (web search, HTTP) is not addressable at the
  orchestration layer — the parallel tool executor already maximizes concurrency
  there.

---

## Files to be Modified

**Batch A:**

| File | Finding |
|------|---------|
| `Cogtrix/src/orchestration/graph.py` | PERF-500 |
| `Cogtrix/cogtrix.py` | PERF-501 |
| `Cogtrix/src/memory/manager.py` | PERF-503, PERF-506 |
| `Cogtrix/src/orchestration/runner.py` | PERF-504, PERF-507 |

**Batch B (subsequent):**

| File | Finding |
|------|---------|
| `Cogtrix/src/orchestration/compression.py` | PERF-505 / PERF-405 |
| `Cogtrix/src/orchestration/graph.py` | PERF-505 caller, PERF-400 Phase 3 |
| `Cogtrix/src/orchestration/runner.py` | PERF-400 Phase 3 |
| `Cogtrix/src/orchestration/run_state.py` | PERF-400 Phase 3 (new file) |
| `Cogtrix/src/memory/json_store.py` | PERF-502 |
| `Cogtrix/src/memory/manager.py` | PERF-502 |
