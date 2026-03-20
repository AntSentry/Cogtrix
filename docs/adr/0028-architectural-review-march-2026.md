# ADR-0028 — Architectural Review: March 2026

**Date:** 2026-03-01
**Status:** Informational
**Author:** architect agent

---

## Context

This is a comprehensive structural review of the Cogtrix codebase covering the
feature branch `feature/32-separate-models-from-providers`. The review examines
module boundaries, data flow, thread safety, scalability, error propagation, and
configuration complexity. It supersedes and consolidates findings from ADR-0027.

---

## 1. Dependency Graph

```
cogtrix.py (entry point, REPL)
    |
    +-- src/cli/           (args, banner, input)           [leaf]
    |
    +-- src/orchestration/
    |       runner.py      -> agent/core, agent/safety, orchestration/graph,
    |                         orchestration/phases, orchestration/compression,
    |                         memory/manager (_is_bad_ai_content)
    |       graph.py       -> agent/core, agent/safety, orchestration/compression,
    |                         tools/configure, tools/resolver, orchestration/session_state
    |       phases.py      -> agent/safety, providers, orchestration/runner (circular!),
    |                         tools/delegate, tools/deep_think, tools/http_request
    |       compression.py -> agent/core (create_llm_from_provider_config)
    |       run_config.py  [leaf]
    |       session_state.py [leaf]
    |       intent.py      [leaf]
    |
    +-- src/agent/
    |       core.py        -> providers, config (TYPE_CHECKING only)
    |       safety.py      -> orchestration/session_state
    |
    +-- src/assistant/
    |       service.py     -> assistant/handler, poller, scheduler, session,
    |                         knowledge, guardrails, orchestration/session_state
    |       handler.py     -> agent/core, assistant/channel, guardrails, scheduler,
    |                         orchestration/session_state
    |       poller.py      -> assistant/channel
    |       session.py     -> memory/* (via MemoryFactory)
    |       scheduler.py   -> assistant/channel
    |       knowledge.py   -> providers (via create_extraction_llm), config
    |       guardrails.py  [mostly self-contained]
    |
    +-- src/providers/     -> src/providers/defaults, per-provider modules [leaf]
    |
    +-- src/memory/        -> memory/base, memory/context, memory/recall,
    |                         memory/summarizer, memory/factory, memory/modes/*
    |
    +-- src/tools/         -> providers, config (lazy), orchestration/compression (configure.py)
    |       configure.py   -> orchestration/compression (LAYERING VIOLATION — see below)
    |       delegate.py    -> providers
    |       deep_think.py  -> providers
    |
    +-- src/config.py      -> providers (TYPE_CHECKING import in __post_init__)
    +-- src/registry.py    [mostly leaf]
```

### Circular Dependencies

**C1. `phases.py` <-> `runner.py` (deferred import, runtime cycle)**

```
phases.py line 717:  from src.orchestration.runner import run_agent
phases.py line 881:  from src.orchestration.runner import build_tool_results_response, extract_response
runner.py line 523:  from src.orchestration.phases import is_step_limit_apology, recover_from_step_limit
```

Both are deferred (inside function bodies) so Python does not raise `ImportError`,
but the cycle remains a structural problem: `phases.py` cannot be statically type-checked
from `runner.py`'s perspective without risk. Changes to either module's public surface
propagate in both directions.

**C2. `orchestration/compression.py` -> `agent/core.py`**

`compression.py:244` calls `create_llm_from_provider_config` from `agent/core`.
`agent/core` does not import `compression`, so this is one-directional, not circular.
However it means the compression layer has a hard dependency on the agent layer —
a lower layer depends on a higher layer.

**C3. `tools/configure.py` -> `orchestration/compression.py`**

`configure.py:15` imports `truncate_tool_output` from `orchestration/compression`.
The `tools` package is conceptually a peer or lower layer to `orchestration`. Pulling
in an `orchestration` module for what is a pure string-truncation utility creates
an unnecessary upward coupling.

---

## 2. Module Responsibility Audit

| Module | Single Responsibility? | Issues |
|--------|----------------------|--------|
| `orchestration/graph.py` | Mixed | Builds graph AND executes tool expansion logic (550+ line `process_tools`) |
| `orchestration/phases.py` | Mixed | Pipeline stages + table formatting (`preserve_tables_for_markdown`) |
| `orchestration/runner.py` | Reasonable | Module-level globals (`_persistent_bound_cache`) make it non-reentrant for multiple concurrent interactive sessions |
| `agent/core.py` | Mixed | System prompt builder + LLM factory + message trimming |
| `tools/configure.py` | Orchestration concern | Acts as wiring harness for startup configuration — closer to orchestration than tools |
| `cogtrix.py` | Monolith | Retains ~4300 lines despite extractions |

### process_tools God Function

`build_agent_graph` creates a nested `process_tools` closure of approximately 420
lines. This function performs:

1. Parallel/serial tool call classification
2. Tool expansion (auto-load from available pool)
3. Tool removal (release back to pool)
4. `request_tools` circuit-breaker
5. Duplicate call detection
6. Tool call guard enforcement
7. Tool argument correction
8. SystemMessage guidance injection

This should be decomposed into collaborating objects or at least separate named
functions even if they remain closures.

---

## 3. Data Flow: Hot Path Analysis

### 3a. Interactive Mode (cogtrix.py)

```
User keystroke
  -> read_multiline() [blocks on stdin — single thread, no issue]
  -> optimize_prompt()            [sync LLM call, ~200-500ms if enabled]
  -> memory.prepare_context()     [sync, reads from memory manager]
  -> run_agent()
        -> prepare_messages_with_context()   [sync, pure]
        -> build_agent_graph()               [sync, closure alloc ~1ms]
        -> graph.stream()                    [BLOCKING — LLM network I/O]
              -> call_model()               [sync, bind_tools + LLM invoke]
              -> apply_message_compression() [may spawn ThreadPoolExecutor with up to 4 workers]
              -> process_tools()            [may spawn ThreadPoolExecutor with up to 8 workers]
  -> memory.update()              [sync, history append]
  -> memory.save()                [sync, disk write]
  -> background summarization     [daemon thread, non-blocking]
```

**Blocking points:**
- `optimize_prompt()`: full LLM round trip before the main agent starts. This is a
  100-500ms pause experienced by the user on every prompt above 400 chars. It is
  synchronous and cannot be overlapped with any other work.
- `graph.stream()` loop: the main LLM call. Expected, unavoidable.
- `apply_message_compression()` inside `call_model`: runs a `ThreadPoolExecutor`
  synchronously before every LLM call when the threshold is exceeded. Each worker
  makes its own LLM call. With 4 workers and 4 eligible messages this can add
  400-1500ms of latency before the main inference begins.
- `memory.save()`: disk write after every turn. Currently synchronous.

### 3b. Assistant Mode

```
ChannelPoller thread (per channel)
  -> channel.poll()              [HTTP to Waha/Telegram — blocking, per-interval]
  -> executor.submit(handler.handle, msg, channel)   [submit to ThreadPoolExecutor]
     [worker thread from pool]
        -> session_mgr.get_or_create()   [acquires RLock; may call evict_idle()]
        -> session.lock.acquire()        [serializes same-chat messages]
        -> guardrails.check_input()      [sync, regex — fast]
        -> memory.prepare_context()      [sync]
        -> knowledge_store.recall()      [sync; may block on FAISS index if not ready]
        -> runner(…)                     [full agent execution — BLOCKING]
        -> guardrails.sanitize_output()  [sync, regex — fast]
        -> channel.send()                [HTTP — blocking]
        -> knowledge_store.extract_and_store()  [sync LLM call for fact extraction]
        -> memory.update() + memory.save()
```

**Critical observation:** `knowledge_store.extract_and_store()` is called
synchronously after the agent response, inside `session.lock`. It makes an LLM
call. For 100 concurrent chats, each fact-extraction call blocks the session lock
for that chat for an additional 200-800ms. This is a correctness issue: the session
lock is held longer than necessary.

---

## 4. Thread Safety Analysis

### 4a. Module-Level Mutable Globals

The following module-level mutable objects are shared across all threads:

| Location | Name | Protected? | Risk |
|----------|------|------------|------|
| `runner.py:30-34` | `_persistent_bound_cache`, `_persistent_compression_cache`, `_cached_llm_id`, `_llm_generation` | Yes — `_cache_lock` | Low |
| `runner.py:102` | `_tool_logger` (ToolCallLogger) | Yes — internal `_lock` | Low |
| `tools/delegate.py:32` | `_delegate_config` | No (atomic dict replace via `{**old, **new}`) | Low — atomic swap is safe for CPython but not guaranteed on all runtimes |
| `tools/delegate.py:189` | `_circuit_breakers` | Yes — `_circuit_breaker_lock` (RLock) | Low |
| `tools/deep_think.py:63,74` | `_config`, `_progress_callback` | Atomic replace only | Low for `_config`; `_progress_callback` is set once at startup |
| `tools/tavily_search.py:53` | `_tavily_config` | Atomic replace | Low |
| `tools/exa_search.py:59` | `_exa_config` | Atomic replace | Low |
| `tools/brave_search.py:49` | `_brave_config` | Atomic replace | Low |
| `tools/serpapi_search.py:61` | `_serpapi_config` | Atomic replace | Low |
| `tools/google_search.py:47` | `_google_config` | Atomic replace | Low |

**Finding T1 — Module-level tool configs are process-global singletons.**
In assistant mode with multiple concurrent chats all sharing the same process,
`configure_delegate()`, `configure_deep_think()` etc. overwrite the module-level
dicts for the entire process. If the interactive CLI allows runtime model/provider
switching while assistant mode is processing concurrent messages, there is a window
where a chat uses a half-updated config. This is low-risk in current usage (config is
set once at startup and not changed during assistant operation) but becomes a problem
if live config reloading is ever added.

### 4b. `ChatSessionManager`

`ChatSessionManager._sessions` is protected by `_lock` (RLock). The lock is
acquired for the duration of `get_or_create()` which may call `_create_session()`
(which in turn calls `mm.load()` — a disk read). For 100 concurrent incoming
messages to different chats, all arriving near-simultaneously, all workers will
contend on `_lock` to create their sessions. The disk read inside the lock is the
bottleneck.

**Finding T2 — Session creation holds the registry lock across disk I/O.**
`_create_session` calls `mm.load()` inside the `_lock` scope. Under load spikes
this serializes all new session creation.

### 4c. `SharedKnowledgeStore`

Two locks: `_lock` (fact list) and `_index_lock` (FAISS vector store). The
`recall()` path takes `_lock` briefly (snapshot), then queries FAISS without
holding any lock. The `extract_and_store()` path takes `_lock` (for list mutation),
then calls `_index_facts()` (which acquires `_index_lock`) outside `_lock`. This
two-lock protocol is correct; there is no deadlock risk because the locks are never
nested.

However, `recall()` and `extract_and_store()` are both called on the hot path
inside `session.lock` in `handler.py`. The fact extraction call makes a full LLM
round trip. This means for every assistant mode response, the session lock is held
for the entire LLM extraction duration.

**Finding T3 — `knowledge_store.extract_and_store()` is called synchronously
inside session.lock, adding an unbounded LLM latency to every session response.**

### 4d. `BaseMemoryManager._bg_thread`

The background slow-path thread (`memory-slow-path`) is a daemon thread. The
`_bg_thread` reference is written by the main thread inside `_schedule_slow_path()`
without a lock. The check `self._bg_thread.is_alive()` on the next turn reads the
same attribute from the main thread without a lock. Because `threading.Thread` is a
reference-counted Python object and CPython's GIL protects reference assignment,
this is safe in CPython but is technically a data race on the reference itself if
two threads could concurrently call `_schedule_slow_path()`. In practice only one
thread calls it (single-session interactive mode, or the session-locked handler),
so the risk is currently zero. However, the pattern is fragile.

### 4e. `confirmation_lock` in safety.py

`_confirmation_lock` in `agent/safety.py` is a module-level `threading.Lock`.
In assistant mode, `session_state.no_confirm = True` is set so the lock path is
never reached. In interactive mode there is only one active agent at a time. This
is safe.

---

## 5. Scalability Ceiling Analysis

### 5a. `ThreadPoolExecutor` in AssistantService

Default `max_concurrent = 4`. This caps throughput at 4 simultaneous LLM calls.
Each call may spawn its own inner `ThreadPoolExecutor` (up to 8 workers for parallel
tool execution and up to 4 workers for compression). At `max_concurrent = 100`:

- Outer pool: 100 threads (all waiting on LLM network I/O — acceptable for I/O-bound work)
- Inner tool pool: up to 100 * 8 = 800 additional threads (short-lived, per-LLM-step)
- Inner compression pool: up to 100 * 4 = 400 additional threads (per-call)

Peak: ~1300 threads. Python's threading overhead and OS scheduler limits typically
degrade around 200-500 active threads on most Linux configurations.

**Finding S1 — The nested ThreadPoolExecutor pattern does not scale beyond ~20
concurrent chats without configuring per-step pool sizes.** The per-step pool
creation (not reused across calls) also adds object allocation overhead.

### 5b. ChatSessionManager eviction under pressure

`evict_idle()` is called from two places: the evictor background thread (every 60s)
and `get_or_create()` when the session cap is reached. When `get_or_create()` calls
`evict_idle()` under the `_lock`, it iterates all sessions calling
`memory_manager.save()` (disk write) for each evicted session. Under load with 50
sessions at cap, all incoming messages to new chats will serialize through this path.

**Finding S2 — Session cap eviction is O(N) and holds the registry lock while
performing disk I/O for all evicted sessions.**

### 5c. `SharedKnowledgeStore` keyword-based recall fallback

The `_recall_keyword()` fallback does a full linear scan through `self._facts` for
each query (called for every message before embeddings are ready or if FAISS setup
failed). At 10,000 facts (the configured maximum), this is a 10K-iteration loop
on every message. This blocks the worker thread and the session lock.

**Finding S3 — Keyword recall is O(N) across all facts, unacceptable at 10K+ facts.**

### 5d. `MessageScheduler` queue scan

`_dispatch_due()` acquires `_lock` and iterates the entire queue to collect due
messages. After collecting, it releases the lock and sends each message. The
`cancel_pending()` path also iterates the full queue under the lock. If the queue
accumulates thousands of entries (e.g. repeated failures), this becomes slow.

At typical usage (dozens of scheduled messages) this is not a problem. It becomes
a bottleneck if the backlog grows unboundedly, which the `_cleanup_old()` method
prevents (24-hour cleanup). This is acceptable.

### 5e. `knowledge_store.extract_and_store()` — synchronous LLM on every message

At 100 concurrent chats with all generating knowledge, there are 100 concurrent
LLM fact-extraction calls. These are independent calls (no shared lock held during
the LLM call itself), but the main session lock is still held. Each extraction
delays that session's lock release by 200-800ms.

---

## 6. Error Propagation Analysis

### 6a. Tool errors are swallowed in `_invoke_one`

```python
# graph.py:563-569
except Exception as exc:
    log.warning("Tool %s raised: %s", tool_name, exc, exc_info=True)
    return ToolMessage(content=f"Error executing {tool_name}: {exc}", ...)
```

This converts all exceptions to ToolMessage errors. The agent then decides whether
to retry or proceed. This is intentional and appropriate — tools should not crash
the graph. However, it means infrastructure failures (disk full, OOM) are indistinct
from tool logic failures at the agent level.

### 6b. `force_deep_think` and `run_research_delegate` silently fall back

Both functions catch `Exception` broadly and return `agent_response` unchanged.
The caller in `cogtrix.py` receives the original response with no indication that
the enhancement failed. This is correct fail-safe behavior but produces misleading
responses (user requested deep thinking, got the original shallow response).

### 6c. `recover_from_step_limit` catches `Exception` in retry

The retry inside `recover_from_step_limit` (phases.py:946) catches `Exception`
broadly. If the retry raises `UserCancelledRun`, this would be swallowed.
**However**, the code correctly re-raises `UserCancelledRun` specifically
(phases.py:943) before the broad catch. The ordering is correct.

### 6d. Memory `save()` failure in handler

`handler.py:267-271` catches `Exception` from `memory.update()` and `memory.save()`,
logs a warning, and continues. The response is already sent at this point so the
user is unaffected. However, if the underlying storage fails persistently, all
subsequent turns for that session will attempt to load stale state on the next
startup, potentially replaying the context from the failed save point.

### 6e. Session creation failure is not caught in `get_or_create`

`ChatSessionManager.get_or_create()` calls `_create_session()` which can throw
(e.g., if `JsonFileMemoryStore` cannot create its directory). The exception would
propagate up through `handler.handle()`, which catches `Exception` generically.
This is acceptable: the user would see the generic error response.

### 6f. `phases.py` imports `_delegate_config` from `tools.delegate`

`phases.py:109` imports the module-level dict `_delegate_config` directly:
```python
from src.tools.delegate import _delegate_config, delegate_parallel
```
This imports the dict reference at the time of the deferred import. Because the
atomic-replace pattern (`_delegate_config = {**old, **new}`) rebinds the module
attribute rather than mutating the dict in-place, the imported reference in
`phases.py` could theoretically point to a stale dict if `configure_delegate()` is
called after the first execution of `force_delegation()`. In CPython this is safe
because each deferred `from ... import` re-resolves the name at call time. The
import is inside a function body, so it re-executes each time `force_delegation()`
is called, always fetching the current module attribute. This is correct but fragile
— it depends on the function-scoped import pattern.

---

## 7. Configuration Complexity Analysis

`src/config.py` defines a four-level hierarchy:

```
CLI args > env vars > config file > defaults
```

The `Config` dataclass is large (~600 lines including logic), with:
- Top-level scalar fields (provider, model, temperature, etc.)
- Nested `providers: dict[str, ProviderConfig]`
- Nested `models: dict[str, ModelConfig]`
- Nested `services: dict[str, Any]` (opaque dict for assistant/whatsapp/telegram)
- Nested `mcp_servers: dict[str, Any]`
- Computed properties (`get_provider_config()`, `get_model_config()`,
  `resolve_embedding_config()`)

**Finding CF1 — `services` is an opaque `dict[str, Any]` passed raw throughout
assistant code.** `AssistantService`, `MessageHandler`, `ChatSessionManager`, and
`SharedKnowledgeStore` all receive the full config and navigate `config.services`
directly. This means the assistant subsystem has an untyped dependency on the
config schema. Any schema change silently breaks assistant mode.

**Finding CF2 — Provider config resolution duplicates in two paths.** A provider
can be resolved via:
1. `Config.get_provider_config(name)` — from the `providers` section
2. `Config.resolve_embedding_config()` — from `rag.model` -> `models[name]` -> `providers`
3. `phases.build_llm_for_decomposition()` — directly calls `config.get_provider_config()`
4. `compression.create_compression_llm()` — calls `config.get_model_config()` then
   copies `ProviderConfig` and mutates the copy

The mutation pattern in `create_compression_llm()` (copying a ProviderConfig and
then setting `prov_cfg.model` directly) bypasses `ProviderConfig.__post_init__`
validation because `copy()` on a dataclass does not re-invoke `__post_init__`.

**Finding CF3 — `AgentRunConfig` has a dual-path API.** The dataclass accepts 14
fields and `build_agent_graph()` / `run_agent()` also accept all 14 as individual
kwargs for backward compatibility. The backward-compat shim in `build_agent_graph`
is 30 lines that manually unpacks `config` fields, creating a maintenance risk
where adding a new field to `AgentRunConfig` requires updating the shim.

---

## 8. Summary of Findings

### Critical (must fix before scaling)

| ID | Finding | Impact |
|----|---------|--------|
| T3 | `knowledge_store.extract_and_store()` called inside `session.lock` synchronously | Every assistant response delayed by full LLM fact-extraction round-trip |
| S1 | Nested `ThreadPoolExecutor` per LLM step; not reused | Thread explosion beyond ~20 concurrent chats |

### High

| ID | Finding | Impact |
|----|---------|--------|
| C1 | `phases.py` <-> `runner.py` circular import | Static analysis blind spot; fragile change surface |
| C3 | `tools/configure.py` imports `orchestration/compression` | Layering violation; tools layer should not depend on orchestration |
| S3 | `_recall_keyword()` is O(N) linear scan | Unacceptable latency at 10K facts without FAISS |
| T2 | Session creation holds registry lock across disk I/O | Serializes all new-session creation under load |
| CF1 | `services` config is `dict[str, Any]` throughout assistant code | Silent breakage on schema changes |

### Medium

| ID | Finding | Impact |
|----|---------|--------|
| C2 | `compression.py` imports `agent/core` (upward dependency) | Compression is a utility; should not depend on agent layer |
| S2 | Session cap eviction holds registry lock during multi-session save | O(N) disk I/O under lock at session cap |
| CF2 | `copy()` of ProviderConfig bypasses `__post_init__` validation | Malformed compression LLM config goes undetected |
| CF3 | `AgentRunConfig` dual-path API (dataclass + individual kwargs) | 30-line shim must be kept in sync with every field addition |

### Low / Structural Debt

| ID | Finding | Impact |
|----|---------|--------|
| CF6 | `phases.py` imports `_delegate_config` from inside function | Correct but fragile; depends on deferred import re-evaluation |
| T1 | Module-level tool configs are process-global | Prevents live config reload in assistant mode |
| D1 | `process_tools` closure is ~420 lines with 8 distinct responsibilities | Untestable in isolation; high change risk |
| D2 | `agent/core.py` conflates system prompt building, LLM factory, and message trimming | Inhibits testing individual concerns |

---

## 9. Refactoring Proposals

### R1 — Move `extract_and_store()` off the session lock [T3]

Move `knowledge_store.extract_and_store()` outside `session.lock` in `handler.py`,
or run it in a fire-and-forget daemon thread (like background summarization).

**Location:** `Cogtrix/src/assistant/handler.py:261-265`

Before:
```python
with session.lock:
    ...
    if self._knowledge_store and session.guardrail_violations == 0:
        try:
            self._knowledge_store.extract_and_store(msg.text, response_for_memory)
        except Exception:
            pass
```

After: release the lock first, then call `extract_and_store()` — or better,
submit it to the executor as a background task. The knowledge store already
has its own internal `_lock` protecting `_facts`, so the call is safe outside
`session.lock`.

**Expected impact:** Removes 200-800ms from the critical path per message.

### R2 — Break circular import between phases.py and runner.py [C1]

Extract the functions that `runner.py` needs from `phases.py` into a new module
`src/orchestration/recovery.py`:

- `is_step_limit_apology()`
- `recover_from_step_limit()`
- `extract_partial_results()`

`runner.py` imports from `recovery.py`. `phases.py` imports from `recovery.py`.
Neither imports from the other.

**Files affected:** `src/orchestration/runner.py`, `src/orchestration/phases.py`,
new `src/orchestration/recovery.py`.

### R3 — Move `truncate_tool_output` out of orchestration/compression.py [C3]

`truncate_tool_output` is a pure string utility. Move it to
`src/tools/text_utils.py` (or a new `src/utils/text.py`). Update
`tools/configure.py` to import from the new location. `orchestration/compression.py`
also uses it internally — have it import from the same new location.

**Files affected:** `src/orchestration/compression.py`, `src/tools/configure.py`,
new `src/utils/text.py`.

### R4 — Decompose `process_tools` closure [D1]

Extract the 8 responsibilities from the `process_tools` closure into named
helpers that can be unit-tested independently:

- `_classify_tool_calls(calls, serial_triggers)` — returns `(serial, parallel)`
- `_handle_serial_call(call, tool_lookup, session_state, ...)` — single serial invocation
- `_handle_tool_expansion(call, available_tools, ...)` — auto-load logic
- `_process_request_tools_result(mgmt_req, ...)` — add/remove from active set
- `_build_guidance_message(tools_activated, tools_released, guidance_lines)` — SystemMessage

These can remain as closures or become module-level functions with explicit
parameters.

### R5 — Introduce typed `AssistantConfig` dataclass [CF1]

Replace `dict[str, Any]` propagation for assistant config with a typed dataclass:

```python
@dataclass
class AssistantConfig:
    max_concurrent: int = 4
    max_sessions: int = 50
    idle_timeout: float = 3600.0
    max_response_length: int = 4000
    excluded_tools: list[str] = field(default_factory=list)
    parallel_tool_execution: bool = True
    guardrails: GuardrailsConfig = field(default_factory=GuardrailsConfig)
    knowledge: KnowledgeConfig = field(default_factory=KnowledgeConfig)
    ...
```

**Location:** `src/assistant/config.py` (new file). Parse from `Config.services`
in `AssistantService.__init__`.

### R6 — Deprecate individual-kwarg path in AgentRunConfig [CF3]

Add a deprecation warning in `run_agent()` when called without `config=` and
individual kwargs are provided. Set a target removal sprint. Once removed, delete
the 30-line shim in `build_agent_graph()`.

### R7 — Fix ProviderConfig copy bypassing __post_init__ [CF2]

In `compression.create_compression_llm()`, replace:
```python
prov_cfg = copy(config.get_provider_config(provider_name))
prov_cfg.model = model_name
```
with:
```python
prov_cfg_orig = config.get_provider_config(provider_name)
prov_cfg = ProviderConfig(
    name=prov_cfg_orig.name,
    type=prov_cfg_orig.type,
    base_url=prov_cfg_orig.base_url,
    model=model_name,
    api_key=prov_cfg_orig.api_key,
    temperature=mc.temperature if mc and mc.temperature is not None else prov_cfg_orig.temperature,
    num_ctx=mc.num_ctx if mc and mc.num_ctx is not None else prov_cfg_orig.num_ctx,
    max_tokens=prov_cfg_orig.max_tokens,
)
```

This re-invokes `__post_init__` validation.

**Location:** `Cogtrix/src/orchestration/compression.py:259-266`

---

## 10. Priority Order for Implementation

1. **R1** (T3 — `extract_and_store` off session lock): pure handler change, minimal
   risk, immediate latency improvement for every assistant message.

2. **R7** (CF2 — ProviderConfig copy bypasses validation): single-function change,
   closes a silent correctness hole.

3. **R2** (C1 — circular import): requires a new file; low risk, improves
   static analysis and module isolation.

4. **R3** (C3 — layering violation in configure.py): extract one utility function;
   straightforward.

5. **R5** (CF1 — typed AssistantConfig): moderate effort; reduces silent breakage
   surface for assistant mode.

6. **R4** (D1 — decompose process_tools): highest effort; improves testability
   but no runtime behavior change.

7. **R6** (CF3 — deprecate AgentRunConfig dual-path): low risk, long tail
   cleanup; coordinate with any active feature branches.

---

## Consequences

Accepting this ADR authorizes the developer to implement R1, R2, R3, and R7 as
individual focused PRs. R4, R5, and R6 require separate sprint scoping by the
manager.

No immediate action is required on findings rated "Low" — these are accepted
technical debt to be addressed opportunistically.
