# ADR-0047: Performance Audit Round 5 — TTFT and Total Request Latency

**Date:** 2026-03-07
**Status:** Proposed
**Author:** architect (Performance Engineer mode)

---

## Context

This audit targets Time To First Token (TTFT) and total request processing time
across the four critical paths:

- API request path: WebSocket → turn_runner → session_bridge
- Agent execution path: runner → graph → compression
- Assistant path: handler → service

Four previous optimization rounds have already addressed the obvious wins:
per-session bound-cache isolation, module-level thread pool reuse
(`_COMPRESSION_POOL`, `_get_tool_executor()`), async memory save, parallel
channel initialization, and the streaming LRU cache merge fix. This audit
identifies the next tier of issues.

---

## Findings

### PERF-5001 — Deferred Import of `run_message_turn` Inside the Hot Turn Path (per-request, TTFT)

**Location:** `src/api/routes/messages.py:177`, `messages.py:507`

**Problem:** Every time a `user_message` arrives — both from REST (`send_message`)
and from the WebSocket receive loop — the module does a guarded import:

```python
from src.api.turn_runner import run_message_turn
```

This import is inside the `async with sess.turn_lock:` block, meaning Python
acquires the GIL, looks up the module in `sys.modules`, and resolves the
attribute before the turn task can even be created. On a cold worker process
the cost is negligible, but under concurrent load each coroutine pays a
`sys.modules` dict lookup on every single turn. More critically, the import
is inside the lock — holding the lock across any blocking operation is an
anti-pattern that unnecessarily serializes turn creation.

The same pattern applies to `AsyncSessionLocal` in the `_run()` closure
(line 180) and `run_message_turn` in the WS path (line 507).

**Fix:** Move both imports to module level in `messages.py`:

```python
# At module top, after existing imports
from src.api.turn_runner import run_message_turn
from src.api.db.engine import AsyncSessionLocal
```

Remove the deferred imports inside `send_message` and `session_websocket`.

**Estimated impact:** ~0.5–2 ms per turn on a warm process. Under high concurrency
with lock contention the GIL acquisition inside the lock can add unbounded
serialization overhead.

**Classification:** per-request, TTFT-critical (affects turn task creation latency).

---

### PERF-5002 — `dataclasses.replace` + Two `dict()`/`list()` Copies on Every Turn (per-request, TTFT)

**Location:** `src/api/turn_runner.py:276–283`

**Problem:** Every agent turn creates three copies of the session-level run config:

```python
run_config = dataclasses.replace(
    run_config,
    confirmation_ui=confirmation_ui,
    active_tools_list=(
        list(run_config.active_tools_list) if run_config.active_tools_list else []
    ),
    available_tools=dict(run_config.available_tools) if run_config.available_tools else {},
)
```

For sessions with a large on-demand tool catalogue (100+ tools), `dict(run_config.available_tools)`
copies a dict of 100+ `{str: StructuredTool}` entries. The `list()` copy is safe
and cheap, but the `dict()` copy with a large tool catalogue can be
measurably slow. More importantly, `dataclasses.replace` on an
`AgentRunConfig` with 15+ fields calls `__init__` again, which re-validates
and re-assigns every field including immutable ones like `llm`,
`max_context_tokens`, and `bound_cache`.

Since the only fields that actually change per-turn are `confirmation_ui`,
`active_tools_list`, and `available_tools`, two of the three copies are needed
for isolation — but the full `dataclasses.replace` is heavier than necessary.

**Fix:** Introduce a `_TurnRunConfig` named tuple or a lightweight per-turn
wrapper that holds only the three mutable fields plus a reference to the shared
`AgentRunConfig`. Alternatively, avoid copying `available_tools` at construction
time and instead use copy-on-write inside `process_tools` when a tool is first
popped from the dict. The tool-expansion path (`available_tools.pop(match)`) is
the only write site, and it already runs serially.

If a full redesign is too invasive, at minimum gate the `dict()` copy on
whether the available_tools dict is non-empty (it already is) and replace
`dataclasses.replace` with a targeted `object.__setattr__` approach on a
pre-copied object, or extract a `_PerTurnOverride` dataclass with only the three
fields.

**Estimated impact:** 1–5 ms per turn for large tool catalogs (100+ tools);
the `dataclasses.replace` overhead is ~0.1–0.5 ms even for small catalogs.

**Classification:** per-request, TTFT-critical (this runs before `run_agent` is dispatched).

---

### PERF-5003 — `build_tool_catalog` Called at Every Session Warm (cold-start, per-session)

**Location:** `src/api/session_bridge.py:263`

**Problem:** `_build_run_config` calls `build_tool_catalog(available_tools)` and
`create_request_tools_tool(available_tools, catalog)` on every `warm_session`
call. `build_tool_catalog` iterates every tool in the registry, parses
descriptions with two `.split()` calls, and truncates. For a 50-tool registry
this is ~50 string operations per warm. The resulting catalog is identical for
every session that uses the default tool set.

The tool registry (`app.state.tool_registry`) is process-global and changes
only when tools are loaded or unloaded at runtime. The catalog should be
precomputed and cached on `app.state` when the registry is initialized, and
only invalidated on tool mutations.

**Fix:** Cache the catalog on `app_state`:

```python
# In app lifespan or after tool registry init:
app.state.tool_catalog = build_tool_catalog(app.state.tool_registry.tools)

# In _build_run_config:
catalog = getattr(app_state, "tool_catalog", None) or build_tool_catalog(available_tools)
```

The `request_tools` tool should also be cached on `app.state` and cloned
(shallow-copied) per session rather than rebuilt.

**Estimated impact:** Reduces session warm time by ~5–20 ms for large registries.
For the default 50-tool setup this is ~2–5 ms.

**Classification:** cold-start, per-session warm.

---

### PERF-5004 — `run_coroutine_threadsafe` + Coroutine Allocation Per Token in `WebSocketCallbackHandler` (per-token)

**Location:** `src/api/callbacks.py:58–67`

**Problem:** `_enqueue` is called for every streaming token:

```python
future = asyncio.run_coroutine_threadsafe(
    self._put_nowait({"type": msg_type, "payload": payload}),
    self._loop,
)
```

Each call:
1. Allocates a new coroutine object (`self._put_nowait(...)`)
2. Wraps it in a `concurrent.futures.Future`
3. Schedules it on the event loop via `call_soon_threadsafe`
4. Discards the future without awaiting it

The coroutine allocation plus `run_coroutine_threadsafe` overhead is
approximately 10–30 µs per token. For a 2,000-token response this
adds 20–60 ms of overhead that runs concurrently with the LLM streaming.

Additionally, `_put_nowait` is an `async def` that does one `put_nowait`
call with a try/except — it does not need to be a coroutine at all.
`asyncio.Queue.put_nowait` is a synchronous method that is safe to call
from any thread via `loop.call_soon_threadsafe`.

**Fix:** Replace the coroutine round-trip with a direct synchronous enqueue:

```python
def _enqueue(self, msg_type: str, payload: dict[str, Any]) -> None:
    item = {"type": msg_type, "payload": payload}
    try:
        self._loop.call_soon_threadsafe(self._queue.put_nowait, item)
    except Exception as exc:
        log.debug("WebSocketCallbackHandler._enqueue failed: %s", exc)
```

`loop.call_soon_threadsafe` posts a callback to the event loop's I/O thread
without allocating a coroutine or a `Future`. This reduces per-token overhead
to ~1–3 µs (the cost of the C-level thread-safe wakeup mechanism).

Remove `_put_nowait` entirely.

**Estimated impact:** 15–50 ms reduction per turn for long responses (2,000+ tokens).
For short responses (200 tokens) the saving is ~3–6 ms.

**Classification:** per-token, directly contributes to perceived streaming latency.

---

### PERF-5005 — `import json as _json` Inside `on_tool_start` Hot Path (per-tool-call)

**Location:** `src/api/callbacks.py:142`

**Problem:**

```python
def on_tool_start(self, serialized, input_str, *, run_id=None, **kwargs):
    ...
    try:
        import json as _json
        parsed = _json.loads(input_str)
```

This pattern — importing `json` inside a function body — forces a
`sys.modules` lookup on every tool invocation. Although CPython caches
the module object after the first import, the lookup itself (dict get +
attribute resolution) adds ~0.1–0.5 µs per call. More importantly, it is
an easily avoidable anti-pattern: `json` is a stdlib module and has no
side effects.

**Fix:** Add `import json` at the module level in `callbacks.py` and use it
directly:

```python
import json
...
parsed = json.loads(input_str)
```

**Estimated impact:** <1 ms per turn, but it is trivially fixed and signals
a pattern that should not be replicated.

**Classification:** per-tool-call.

---

### PERF-5006 — OrderedDict Snapshot in `run_agent` on Every Turn (per-request)

**Location:** `src/orchestration/runner.py:611–628`

**Problem:** In API mode (`use_per_session_caches=True`), `run_agent` takes
a full snapshot of both per-session caches at turn start:

```python
local_bound_cache = OrderedDict(config.bound_cache)
local_compression_cache = OrderedDict(config.compression_cache)
```

For `bound_cache` this is cheap (max 16 entries). For `compression_cache`
this copies up to 256 `{tool_call_id: compressed_text}` entries, where each
compressed text can be thousands of characters. The copy is `O(n)` in the
number of cache entries, but for a session with a long multi-tool history
this snapshot can copy megabytes of text.

The snapshot exists to allow the `build_agent_graph` closure to use a local
copy and then merge back after the graph run. However, since the per-session
cache is already session-scoped (not shared across sessions), there is no
concurrent writer — the merge-back in the `finally` block is the only writer.
The snapshot is only needed if `build_agent_graph` could mutate the cache
in a way that needs to be rolled back on error. In practice, compression cache
entries are never invalidated — they accumulate monotonically. The snapshot
is unnecessary for the compression cache.

**Fix:** For the compression cache in API mode, pass `config.compression_cache`
directly to `build_agent_graph` instead of snapshotting it:

```python
if use_per_session_caches:
    local_bound_cache = OrderedDict(config.bound_cache)  # keep: small, needed for graph closure
    local_compression_cache = config.compression_cache   # pass directly: no rollback needed
```

Remove the compression-cache merge-back from the `finally` block when
`use_per_session_caches` is True (the dict is already the same object).

**Estimated impact:** For a session with a moderate history (30 tool calls, average
2,000 chars each), the snapshot copies ~60 KB. At `O(n)` dict copy this is
~0.1–0.5 ms per turn. For large sessions (100+ tool calls) it is ~1–3 ms.

**Classification:** per-request.

---

### PERF-5007 — `_build_run_config` Builds `OrderedDict()` for Caches That Are Shared Across Turns (per-session, warm)

**Location:** `src/api/session_bridge.py:301–302`

**Problem:**

```python
return AgentRunConfig(
    ...
    bound_cache=OrderedDict(),
    compression_cache=OrderedDict(),
)
```

This allocates fresh empty caches on every `warm_session` call. That is
correct — caches must be per-session. However, the caches are then shallow-
copied inside `run_agent` at the start of every turn (PERF-5006 above) and
merged back at the end. The warm-time allocation is fine; the per-turn snapshot
is the real cost.

This finding reinforces PERF-5006: the compression cache snapshot is the
primary fix target.

---

### PERF-5008 — `json.dumps({"text": body.content})` / `json.dumps({"text": text})` Called Before Turn Task Is Created (per-request, TTFT)

**Location:** `src/api/routes/messages.py:172`, `messages.py:528`

**Problem:** Both the REST and WebSocket paths persist the user message to the
database before launching the agent turn:

```python
content_json=json.dumps({"text": body.content}),
```

This serialization is on the critical TTFT path. The `json.dumps` call is
trivial, but the DB write (`msg_repo.create` + `db.commit()`) adds a full
round-trip to SQLite/PostgreSQL before the agent turn task is even created.
This DB write is done inside the `async with sess.turn_lock:` block, holding
the turn lock across a DB I/O operation.

The agent turn task (`sess.turn_task = asyncio.create_task(...)`) is only
created after the DB commit completes. This means TTFT includes the latency
of the DB write.

**Fix:** Create the agent task immediately after validating the input, then
persist the message asynchronously from within the turn task (before calling
`run_agent`). The turn task already has access to the DB session; the user
message can be persisted at the start of `_run_message_turn_inner` before
`run_agent` is dispatched, without holding `turn_lock`.

Alternatively, release `turn_lock` before awaiting the DB commit by setting
`turn_task` to a sentinel (`asyncio.Event`) immediately:

```python
async with sess.turn_lock:
    # validation only
    if sess.turn_task is not None and not sess.turn_task.done():
        raise HTTPException(...)
    # Set placeholder immediately so concurrent requests see a turn in progress
    ready = asyncio.Event()
    sess.turn_task = asyncio.ensure_future(_placeholder(ready))

# Persist message OUTSIDE the lock
user_msg = await msg_repo.create(...)
await db.commit()

# Launch real turn and mark ready
sess.turn_task = asyncio.create_task(_run())
ready.set()
```

A simpler approach: move the DB persistence inside the turn runner at the
start of `_run_message_turn_inner`, before `_enqueue_agent_state("thinking")`.
The user message record will be created slightly later, but TTFT (first token)
is unaffected because the agent does not produce tokens until after the first
LLM call.

**Estimated impact:** Reduces turn creation latency by the DB write round-trip
time, typically 1–10 ms for SQLite, 5–20 ms for PostgreSQL.

**Classification:** per-request, TTFT-critical.

---

### PERF-5009 — `_run_agent` in `handler.py` Constructs `AgentRunConfig` and `SessionState` on Every Message (per-request, assistant path)

**Location:** `src/assistant/handler.py:293–307`

**Problem:** Every incoming message in assistant mode calls `_run_agent`, which
constructs a fresh `SessionState(no_confirm=True)` and a full `AgentRunConfig`:

```python
call_session_state = SessionState(no_confirm=True)
run_config = AgentRunConfig(
    llm=self._llm,
    system_prompt=effective_prompt,
    available_tools=dict(self._available_tools),
    active_tools_list=active_tools,
    ...
)
```

`dict(self._available_tools)` copies the entire available_tools dict on every
message (same issue as PERF-5002 in the API path). For an assistant with 50
on-demand tools, this is 50-entry dict copy per message. Under high load
(many concurrent chats), this multiplies across `max_concurrent` threads.

Additionally, `AgentRunConfig` is a dataclass with 15+ fields — constructing
it fresh on every call re-allocates all those fields even though `llm`,
`max_context_tokens`, `compression_llm`, `tool_call_guard`, and
`parallel_tool_execution` are session-constant (set at `MessageHandler.__init__`
time).

**Fix:** Store a template `AgentRunConfig` on `MessageHandler.__init__` with all
session-constant fields pre-populated, then derive a per-call config using
`dataclasses.replace` with only the fields that change per message
(`system_prompt`, `active_tools_list`, `available_tools`, `session_state`).
This avoids re-constructing the stable fields and reduces the object
allocation from 15 field assignments to 4.

For `available_tools`, apply copy-on-write: pass the original dict and let
`process_tools` pop from it in place (which is already what it does — the
copy in `_run_agent` is defensive but unnecessary since `process_tools`
already mutates a copy of `available_tools` via `config.available_tools`
which is itself a shallow copy). Actually the copy IS needed for isolation
between concurrent chat sessions; the fix is to delay the copy until
`build_agent_graph` creates its closure, rather than doing it at `AgentRunConfig`
construction time.

**Estimated impact:** ~1–3 ms per message for a 50-tool catalog, up to 5–10 ms
for a 150-tool catalog. Multiplied by `max_concurrent` parallel sessions.

**Classification:** per-request, assistant path.

---

### PERF-5010 — `_enqueue_agent_state` Awaits a Queue Put Before the Agent Thread Starts (TTFT, marginal)

**Location:** `src/api/turn_runner.py:68–74`, `258`

**Problem:** `_run_message_turn_inner` starts with:

```python
await _enqueue_agent_state(session, "thinking")
```

This puts an item in the bounded `asyncio.Queue(maxsize=10_000)`. If the
queue is not full, `put` completes immediately. The cost is negligible.
However, if the WS drain task is not running (REST-only session), the queue
accumulates items that are never consumed. The `maxsize=10_000` bound means
a long-running REST session can fill the queue, at which point `put` blocks
the event loop until the drain task clears space.

**This is a correctness issue masquerading as a performance issue.** The
`_enqueue_agent_state` call uses `await session.ws_queue.put(...)`, which
is a blocking put. If the queue fills up (10,000 messages with no drain task),
this will deadlock the event loop coroutine permanently.

**Fix:** Change `_enqueue_agent_state` to use `put_nowait` with a try/except
for `QueueFull`, consistent with how `WebSocketCallbackHandler._enqueue`
handles queue fullness. State-change messages are important but should never
block the agent turn.

```python
async def _enqueue_agent_state(session: ApiSession, state: str) -> None:
    session.agent_state = state
    try:
        session.ws_queue.put_nowait({"type": "agent_state", "payload": {"state": state}})
    except asyncio.QueueFull:
        log.debug("WS queue full for session %s — agent_state %s dropped", session.id, state)
    except Exception as exc:
        log.debug("Could not enqueue agent_state for session %s: %s", session.id, exc)
```

**Estimated impact:** Prevents a potential event loop deadlock in high-volume
REST-only sessions. No latency impact under normal conditions.

**Classification:** correctness + per-request safety.

---

### PERF-5011 — `get_logger()` Called on Every Tool Invocation Inside Graph Closures (per-tool-call)

**Location:** `src/orchestration/graph.py` (multiple sites), `src/orchestration/compression.py:68`

**Problem:** The inner functions `_invoke_one`, `process_tools`, `handle_phantom`,
and `compress_tool_message` call `get_logger()` on every invocation rather
than caching the logger at graph construction time. `get_logger()` ultimately
calls `logging.getLogger("cogtrix")` which performs a dict lookup in
`logging.Manager.loggerDict` on every call. Under heavy parallel tool
execution (8 workers), this adds contention on the logging module's internal
lock.

**Fix:** Hoist `log = get_logger()` to the top of `build_agent_graph` and
capture it in the closure. All inner functions (`call_model`, `process_tools`,
`handle_phantom`, `_invoke_one`, `_check_duplicate`, `_store_call_result`)
can reference the captured `log` variable. Similarly, hoist logger acquisition
in `compress_tool_message` to module level.

```python
# At module level in compression.py
log = get_logger()

# In build_agent_graph:
log = get_logger()
# inner functions use the closed-over log
```

**Estimated impact:** ~1–5 µs per tool call. Under 8-way parallel execution
with logging contention this can serialize briefly; the fix eliminates the
contention entirely.

**Classification:** per-tool-call.

---

### PERF-5012 — `secrets.token_hex(8)` Called on Every Compression Pass (per-compression)

**Location:** `src/orchestration/compression.py:70`

**Problem:** `compress_tool_message` calls `secrets.token_hex(8)` to generate
an injection-resistance nonce. `secrets.token_hex` reads from `/dev/urandom`
(or the OS CSPRNG equivalent). This is a syscall. For a compression pass that
compresses 10 messages in parallel across 4 workers, that is 10 syscalls
simultaneously.

While each syscall is ~1–5 µs, this is avoidable: the nonce purpose is to
prevent the compressed content from "escaping" the delimiters in the prompt.
A per-compression-pass nonce (shared across all messages compressed in the
same `apply_message_compression` call) provides the same protection with one
syscall per pass.

**Fix:** Generate the nonce once in `apply_message_compression` and pass it to
`compress_tool_message`:

```python
# In apply_message_compression:
nonce = secrets.token_hex(8)
...
return idx, compress_tool_message(content, tool_name, llm, nonce=nonce)

# In compress_tool_message:
def compress_tool_message(content: str, tool_name: str, llm: Any, nonce: str | None = None) -> str:
    if nonce is None:
        nonce = secrets.token_hex(8)
    ...
```

**Estimated impact:** Reduces nonce generation from N syscalls to 1 per
compression pass. For N=10 messages: saves ~40–50 µs per compression pass.
Minor but trivially correct.

**Classification:** per-compression pass.

---

### PERF-5013 — `_correct_tool_args` Accesses `schema.model_fields` on Every Tool Call (per-tool-call)

**Location:** `src/orchestration/graph.py` (`_correct_tool_args` function)

**Problem:** `_correct_tool_args` is called for every tool invocation in the
serial-first path (tool auto-expansion) and inside `_invoke_one`. It accesses
`schema.model_fields` (Pydantic v2) or `schema.__fields__` (Pydantic v1) via
`getattr` on every call. Pydantic field introspection is not expensive, but
for tools that are invoked repeatedly (e.g., `write_file`, `read_file`) with
correct argument names, the function does unnecessary schema parsing work.

The function returns `args` unchanged whenever there are no unknown arguments.
The early exit on `not (unknown and missing)` is correct, but the schema
lookup happens before this check.

**Fix:** Cache the expected field names per tool class at the time the tool is
registered in `_tool_lookup`:

```python
# At tool registration time in build_agent_graph:
_tool_expected_fields: dict[str, set[str]] = {}
for t in active_tools_list:
    schema = getattr(t, "args_schema", None)
    if schema is not None:
        if hasattr(schema, "model_fields"):
            _tool_expected_fields[getattr(t, "name", "")] = set(schema.model_fields.keys())

# In _correct_tool_args: use pre-computed set instead of accessing model_fields
```

This avoids `getattr` + Pydantic introspection on every invocation.

**Estimated impact:** ~0.05–0.2 ms per tool call. For a turn with 10 tool
calls, this saves ~0.5–2 ms. More significant under parallel execution where
8 workers simultaneously introspect schemas.

**Classification:** per-tool-call.

---

## Options Considered

1. **Address all findings** — Comprehensive fix; maximizes performance gain.
2. **Focus only on PERF-5001, 5004, 5008** — Address the highest-impact TTFT
   issues and ignore micro-optimizations.
3. **No action** — Accept current performance; focus on correctness work.

## Decision

Recommend addressing findings in the following priority order:

| Priority | Finding | Reason |
|----------|---------|--------|
| P0 | PERF-5010 | Correctness: potential event loop deadlock |
| P1 | PERF-5004 | ~15–50 ms per-turn saving; trivial one-line fix |
| P1 | PERF-5001 | Removes import inside lock; prevents GIL serialization |
| P1 | PERF-5008 | Removes DB write from TTFT critical path |
| P2 | PERF-5002 | Reduces turn setup overhead |
| P2 | PERF-5003 | Reduces session warm time |
| P2 | PERF-5009 | Reduces assistant path per-message overhead |
| P3 | PERF-5005 | Trivial lint fix |
| P3 | PERF-5006 | Reduces compression cache snapshot size |
| P3 | PERF-5011 | Reduces logger contention under parallel tools |
| P3 | PERF-5012 | Reduces syscall count per compression pass |
| P3 | PERF-5013 | Reduces Pydantic schema introspection per tool call |

## Consequences

- PERF-5010 fix changes `_enqueue_agent_state` from `async def` with `await put`
  to sync `put_nowait`; the function signature changes to synchronous. All callers
  must be updated to remove `await`.
- PERF-5004 removes `_put_nowait` coroutine; `_enqueue` becomes non-async.
  No callers of `_enqueue` need updating (it is private).
- PERF-5001 introduces module-level imports of `run_message_turn` and
  `AsyncSessionLocal` in `messages.py`; this creates a module-level import
  cycle risk that must be verified before merging (run `pyright` and import-
  order checks).
- PERF-5008 restructures the turn creation flow; the user message DB record
  will be created ~10–50 ms later than currently. The API response (202) still
  returns the user message ID, so either the ID must be pre-generated (UUID)
  or the response body must be adjusted.
