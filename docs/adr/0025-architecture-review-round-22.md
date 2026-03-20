# ADR-0025: Architecture Review — Round 22

**Status:** Accepted
**Date:** 2026-02-28
**Author:** Architect (Software Architect agent)

---

## Scope

This review covers eight focus areas following the merge of ADR-0024
(parallel tool execution). Findings are classified as:

- **ARCH-xxx** — Structural improvement opportunity (no current breakage)
- **DEBT-xxx** — Technical debt that should be addressed before further growth
- **RISK-xxx** — Architectural risk that could cause problems at scale

---

## 1. Parallel Execution Architecture

**Files:** `src/orchestration/graph.py`

### ARCH-101: Serial-first classification is sound but has a blind spot for write tools

The classification pass at `graph.py:429–438` correctly routes `request_tools`
and any call whose name is absent from `snapshot_names` into the serial-first
bucket. This prevents concurrent mutations to the shared `_tool_lookup` /
`_active_names` / `active_tools_list` closures.

However, the classification has no concept of *write-safety*. When the LLM
batches a `write_file` call alongside a `read_file` call that reads the same
path, both land in the parallel pool. The `ThreadPoolExecutor` may start the
write and the read concurrently; file ordering depends on OS scheduling.
This is unlikely in practice (LLMs rarely batch conflicting file operations),
but the architecture offers no structural guarantee.

**Recommendation:** Introduce a small declarative `_WRITE_TOOL_NAMES` frozenset
mirroring `ACTION_TOOL_NAMES` from `phases.py`. Any call whose name is in that
set gets moved to `serial_first`, regardless of whether it is already in
`snapshot_names`. This is a single-line addition to the classification predicate:

```python
if name == "request_tools" or name not in snapshot_names or name in _WRITE_TOOL_NAMES:
    serial_first.append(call)
```

**Priority:** Low — the LLM does not typically batch conflicting write calls.

---

### RISK-101: `_invoke_one` imports `UserCancelledRun` on every invocation in the parallel pool

`_invoke_one` (line 358) runs inside worker threads. The first line of the
function body is:

```python
from src.agent.safety import UserCancelledRun
```

Python's import system holds the Global Import Lock (`_imp_lock`) during the
`from ... import` statement. With up to 8 concurrent worker threads all calling
`_invoke_one` simultaneously, they all race for `_imp_lock` on the very first
call batch. After the first resolution Python caches the import in `sys.modules`
and subsequent calls are essentially free (a dict lookup). The risk is
a stall on the very first parallel batch if the module is not yet imported.

**Recommendation:** Hoist the `UserCancelledRun` import to the `process_tools`
function scope (it already imports `UserCancelledRun` at line 409), or move it
to module level. Either eliminates the per-invocation import inside worker
threads.

**Priority:** Low — only affects the first parallel batch, not steady state.

---

### ARCH-102: `snapshot_names` is re-materialized from `tool_lookup_ref` after serial-first mutates it

The classification pass calls `set(tool_lookup_ref.keys())` at line 430 to
take a snapshot of active tools before classifying. Serial-first calls may
then expand new tools into `tool_lookup_ref` (lines 496–500). The `parallel_calls`
list was already frozen at classification time, so a newly-expanded tool that was
in `serial_first` will *also* appear in `parallel_calls` if the LLM called it
twice in the same batch. But since the second call was classified as
`not in snapshot_names`, it went into `serial_first` too, so this case does not
arise for the same name.

The design is correct as written. No action required, but the comment at line 428
("Classification pass") should note that `snapshot_names` is frozen before
serial-first runs, and that post-expansion tools in `tool_lookup_ref` are only
visible to subsequent graph iterations, not to `parallel_calls` in this step.

**Priority:** Documentation only.

---

### DEBT-101: `_PARALLEL_TOOL_WORKERS = 8` is a hardcoded constant not exposed in config

The parallelism ceiling for the `ThreadPoolExecutor` is compiled-in at line 36
of `graph.py`. Users with rate-limited API providers (e.g., Groq free tier, Anthropic
Tier 1) may want to lower this to 2–3 to avoid HTTP 429 errors from tool-side
HTTP clients. There is no config-file key for this.

**Recommendation:** Add `parallel_tool_max_workers: int = 8` to `Config`
(alongside `parallel_tool_execution`) and thread it through `AgentRunConfig`
and `build_agent_graph`. This is a small, additive change. The default of 8
preserves current behaviour.

**Priority:** Medium — affects users on rate-limited providers.

---

## 2. Config Propagation Chain

**Files:** `src/config.py`, `cogtrix.py`, `src/orchestration/runner.py`,
`src/orchestration/run_config.py`, `src/orchestration/graph.py`,
`src/orchestration/phases.py`, `src/agent/core.py`,
`src/assistant/handler.py`, `src/assistant/service.py`

### RISK-201: `AssistantService` never passes `parallel_tool_execution` to `MessageHandler`

`AssistantService.__init__` (service.py line 109) constructs `MessageHandler`
without the `parallel_tool_execution` kwarg. `MessageHandler.__init__` defaults
it to `True` (handler.py line 74). The `config` object is available in
`AssistantService.__init__` as `self._config`, and `asst_cfg` (the assistant
subsection) is also in scope.

Result: a user who sets `parallel_tool_execution: false` in their config file
to work around a thread-safety issue (e.g., a stateful MCP tool) finds the
setting silently ignored in assistant mode.

**Fix:**

```python
# service.py, inside __init__, when constructing MessageHandler:
parallel_tool_execution=bool(
    asst_cfg.get(
        "parallel_tool_execution",
        getattr(config, "parallel_tool_execution", True),
    )
),
```

This is the last unresolved gap from the propagation chain identified in
`docs/bugs/2026-02-28-round-21.md` BUG-1102 / BUG-1103. BUG-1103 was resolved
(the `AgentRunner` Protocol now includes `parallel_tool_execution` at
`core.py:684`). BUG-1102 was resolved in `phases.py` (the kwarg-path now passes
the flag). The `AssistantService → MessageHandler` gap remains.

**Priority:** High — the flag has no effect in assistant mode.

---

### DEBT-201: `config.parallel_tool_execution if config else True` guard repeated five times in cogtrix.py

`cogtrix.py` has the pattern `parallel_tool_execution=config.parallel_tool_execution if config else True`
at five call sites. `config` is never `None` in the interactive loop (it is
built at startup from `Config.load()`). The guard exists as a defensive
fallback but adds noise and obscures that the value always comes from the
same config object.

**Recommendation:** Build the `AgentRunConfig` object once per session at
startup (when the LLM and tool list are first created) and reuse it at all
call sites, rather than spelling out each field individually. This is
consistent with the intent of `AgentRunConfig` as documented in CLAUDE.md.
The current pattern mixes `config=...` (preferred) and explicit-kwarg
(legacy) call styles at the same level.

**Priority:** Low — readability debt, no correctness risk.

---

## 3. Error Handling Consistency

**Files:** `src/orchestration/graph.py`, `src/orchestration/runner.py`,
`src/orchestration/phases.py`

### RISK-301: `UserCancelledRun` in the auto-expansion path is re-raised bare, not collapsed to `cancel_requested`

The serial-first loop (lines 445–576) wraps `_invoke_one` in a
`try/except UserCancelledRun` that sets `cancel_requested = True` and appends
a synthetic `ToolMessage` (line 451–458). However, the *auto-expansion invocation*
block (lines 528–551) re-raises `UserCancelledRun` bare at line 542:

```python
except UserCancelledRun:
    raise
```

This means a cancellation during the *first invocation of a newly-expanded tool*
escapes the serial-first loop entirely, bypasses the `cancel_requested` flag
path, and propagates as an unhandled exception out of `process_tools`. The graph
node's exception propagates through LangGraph into `runner.py` line 605 where it
is re-raised — which is correct from the user's perspective (the run is
cancelled). But the other tool calls in `serial_first` that have not yet been
executed produce no `ToolMessage`, which violates LangGraph's 1:1
`tool_call_id` requirement.

This is unlikely to cause a visible crash (LangGraph tolerates missing
ToolMessages in many versions) but it is architecturally inconsistent with how
the confirmed-tool cancellation path works.

**Recommendation:** Change the auto-expansion invocation at line 542 to the
same pattern used at line 451:

```python
except UserCancelledRun:
    cancel_requested = True
    result_msgs.append(
        ToolMessage(
            content="User cancelled agent workflow",
            tool_call_id=call["id"],
            name=match,
        )
    )
```

Then break out of the serial-first loop. This ensures every `tool_call_id`
receives a `ToolMessage` before `UserCancelledRun()` is raised at line 626.

**Priority:** Medium — correctness gap in an edge path.

---

### ARCH-301: The four `UserCancelledRun` catch sites in `process_tools` follow three different patterns

Reviewing all catch sites in `process_tools`:

1. **Lines 451–458** (serial-first, known tool): sets `cancel_requested`, appends
   ToolMessage, continues loop.
2. **Lines 541–542** (serial-first, auto-expansion): re-raises immediately (see RISK-301).
3. **Lines 582–590** (parallel, single call): sets `cancel_requested`, appends
   ToolMessage.
4. **Lines 604–612** (parallel pool, future.result()): sets `cancel_requested`,
   appends ToolMessage.

Patterns 1, 3, and 4 are consistent. Pattern 2 is inconsistent and is the source
of RISK-301. Normalizing to a single helper or an explicit policy comment would
reduce maintenance risk.

**Priority:** Medium (via RISK-301 fix).

---

## 4. Module Boundaries

**Files:** `cogtrix.py`, `src/orchestration/`, `src/tools/configure.py`

### DEBT-401: `cogtrix.py` at ~4300 lines remains the largest extraction target

The CLAUDE.md architecture section documents that `src/orchestration/`,
`src/cli/`, and `src/ui/` were all extracted from `cogtrix.py`. The next
natural extraction target is the **slash-command registry** (`SlashCommandRegistry`
and its ~20 command handlers). Based on the pattern, this would yield a
`src/cli/commands/` package with one module per command group
(session, tools, model, memory, etc.).

**Recommendation (future sprint):** Extract `SlashCommandRegistry` and its
handlers to `src/cli/commands/`. Each command group (e.g., `/tools`, `/model`,
`/session`) becomes a module. `cogtrix.py` becomes a thin dispatcher that wires
the registry. This reduces cogtrix.py by an estimated 600–900 lines.

**Priority:** Low — the current structure works; extraction is pure
maintainability improvement.

---

### ARCH-401: `configure_delegate_tools` in `src/tools/configure.py` mutates shared delegate state on every tool expansion

`configure_delegate_tools` (configure.py line 186) is called inside
`process_tools` at graph.py line 739 after every tool activation or release.
It calls `set_delegate_tools(tools, available_tools)` which presumably updates
a module-level config dict inside `src/tools/delegate.py`. In single-session
interactive mode this is fine. In assistant mode (concurrent chats), every tool
expansion in any session triggers a global reconfiguration of the delegate tool
list. Because the mutation is not guarded by any lock, two concurrent chat
sessions expanding different tools could race on the delegate module state.

**Recommendation:** The delegate tool list should be session-scoped or read from
the graph closure at dispatch time, not stored in a module-level global. If the
delegation module is not refactored, the `configure_delegate_tools` call inside
`process_tools` should be guarded by a module-level lock, and assistant mode
should document this as a known limitation.

**Priority:** Medium — data race in assistant mode under concurrent tool
expansion.

---

## 5. State Management

**Files:** `src/orchestration/graph.py`, `src/orchestration/runner.py`,
`src/orchestration/session_state.py`

### DEBT-501: Module-level persistent caches in `runner.py` break assistant-mode session isolation

`runner.py` declares three module-level mutable globals:

```python
_persistent_bound_cache: OrderedDict = OrderedDict()
_persistent_compression_cache: dict[str, str] = {}
_cached_llm_id: int | None = None
```

These are shared across all concurrent agent invocations in assistant mode.
The `_cache_lock` guards writes, so the bound cache update is race-free.
However, `_persistent_compression_cache` maps `tool_call_id → compressed_text`.
LangChain generates `tool_call_id` values using a UUID scheme; collisions are
theoretically impossible. In practice this means the compression cache is safe
even when shared. But the design intention in `SessionState` is explicit
per-session isolation. Sharing the compression cache across sessions means
session A's compressed tool outputs could be reused in session B if a
`tool_call_id` collision ever occurred (however unlikely).

More importantly, the module-level cache is never bounded in the assistant
long-running scenario. `_persistent_bound_cache` is LRU-bounded at 8 entries
(graph.py line 299), but `_persistent_compression_cache` is unbounded — it
grows for the lifetime of the process. With 50 active sessions each running
multiple tool calls, this cache could accumulate thousands of entries.

**Recommendation:**
1. Move `_persistent_compression_cache` to a bounded `OrderedDict` with an
   LRU cap (e.g., 1000 entries), mirroring the `_bound_cache` pattern.
2. In assistant mode, consider passing a per-session `compression_cache_in`
   dict from `SessionState` rather than the shared module-level dict. This
   would require plumbing `compression_cache_in` through `AgentRunConfig`,
   but would provide true session isolation for compression.

**Priority:** Medium — memory growth risk in long-running assistant mode.

---

### ARCH-501: `tool_lookup_ref` and `active_names_ref` are aliases, not copies — the naming implies they are safe to hand off

`process_tools` assigns:

```python
tool_lookup_ref = _tool_lookup
active_names_ref = _active_names
```

These are reference aliases to the closure's `_tool_lookup` dict and
`_active_names` set. All mutations through `tool_lookup_ref` and
`active_names_ref` directly mutate the closure state. The `_ref` suffix
may mislead future maintainers into thinking these are independent copies
that could be safely passed to concurrent code.

**Recommendation:** Rename to `tool_lookup` and `active_names` (removing the
`_ref` suffix) within `process_tools`, or add a comment making the aliased
nature explicit. The current naming introduces a false sense of independence.

**Priority:** Low — naming/documentation clarity.

---

## 6. Provider Registry

**Files:** `src/providers/__init__.py`, `src/providers/openai.py`,
`src/providers/anthropic.py`, `src/providers/ollama.py`, `src/providers/google.py`

### DEBT-601: `max_retries: 3` is hardcoded only in the OpenAI provider

`src/providers/openai.py` line 56 injects `"max_retries": 3` into the
`ChatOpenAI` constructor. No equivalent retry policy is set for Anthropic,
Google, or Ollama providers. `ChatAnthropic` and `ChatGoogleGenerativeAI`
both accept a `max_retries` parameter. This creates inconsistent resilience
behaviour across providers: OpenAI silently retries transient HTTP failures
three times; Anthropic and Google fail on the first error.

**Recommendation:** Add `max_retries=2` (or make it configurable via
`ProviderConfig`) to the Anthropic and Google provider `create_chat_model`
calls. Ollama is local and does not benefit from retry (connection refused is
not transient).

**Priority:** Medium — affects production reliability for Anthropic and Google
users.

---

### ARCH-601: Provider abstraction leaks `num_ctx` (Ollama-only) as a first-class parameter in `create_chat_model`

`create_chat_model` in `src/providers/__init__.py` accepts `num_ctx` as an
explicit parameter (line 116) and gates it to Ollama-only via a conditional at
line 150. Anthropic-style `thinking` tokens and Google's `candidate_count` are
provider-specific parameters that do not appear at the abstraction boundary at
all — they would have to flow through `**kwargs`.

The `num_ctx` special case is justified because it is central to Ollama
configuration and appears in many call sites. However, if similar provider-
specific parameters need first-class treatment in the future, the pattern does
not scale gracefully (each new provider-specific parameter requires a new
keyword argument with a conditional gate).

**Recommendation (future consideration):** Accept a `provider_kwargs: dict`
parameter that is passed through directly to the underlying constructor without
validation. This provides an escape hatch for provider-specific parameters
without polluting the common interface. The existing `**kwargs` mechanism
already does this but is undocumented.

**Priority:** Low — current design is acceptable for the four supported
providers. Revisit when adding a fifth provider.

---

## 7. Memory Architecture

**Files:** `src/memory/manager.py`, `src/memory/modes/`

### ARCH-701: `BaseMemoryManager` is a well-designed ABC with one missing abstract method

The ABC defines `mode_name`, `prepare_context`, and `update` as abstract. The
`save`, `clear`, `load`, `get_stats`, and `get_message_count` methods have
concrete default implementations that subclasses override.

`get_message_count` returns 0 by default (line 776). Three concrete subclasses
(conversation, code, reasoning) all maintain a `self._messages` list, so they
should all override this. Checking whether all three actually do so is
important because `_clamp_summary_idx` (line 275) calls `get_message_count()`
and incorrect return values would silently corrupt the summary index.

If any subclass fails to override `get_message_count`, the hybrid memory
machinery silently uses 0, which means `_summary_msg_idx` is always clamped
to 0, wiping the summary coverage index on every load. This should be
`@abstractmethod` to make omission a class-definition-time error.

**Recommendation:** Promote `get_message_count` to `@abstractmethod`. All
three concrete subclasses already implement it (verified in reasoning.py which
tracks `self._messages`). Making it abstract prevents silent regression if a
new memory mode is added.

**Priority:** Medium — silent correctness risk for future memory mode authors.

---

### DEBT-701: `_ERROR_PREFIXES` tuple in `manager.py` duplicates error strings from `runner.py`

`manager.py` lines 77–93 define `_ERROR_PREFIXES` matching strings that
`format_agent_error` in `runner.py` produces. These two lists must stay in
sync: if `runner.py` adds a new error pattern, `manager.py` must also add the
corresponding prefix. There is no test that validates this relationship.

**Recommendation:** Define `_ERROR_PREFIXES` once (in `runner.py` or a shared
`src/errors.py` module) and import it into `manager.py`. This eliminates the
synchronization requirement.

**Priority:** Low — easy to add a test instead if moving the constant is too
disruptive.

---

### ARCH-702: Background thread `_bg_thread` is never joined on `save()` if a background task is running

`save()` (manager.py line 718) checks whether the background thread is alive
before calling `_save_hybrid_meta()`:

```python
def save():
    t = self._bg_thread
    if t is None or not t.is_alive():
        self._save_hybrid_meta()
    if self._vector_store is not None:
        self._vector_store.save()
```

If `_bg_thread` is alive (summarization in progress), `_save_hybrid_meta()`
is skipped. This is intentional — the background thread will call
`_save_hybrid_meta()` itself when it completes. However, `_vector_store.save()`
is called unconditionally, which may interleave with the background thread's
`_vector_store.add_messages()` and subsequent `_vector_store.save()` (line 377).
If `SessionVectorStore.save()` is not thread-safe against concurrent calls,
this is a data race.

**Recommendation:** Verify that `SessionVectorStore.save()` is safe to call
concurrently with `add_messages()`. If not, wrap the `_vector_store.save()`
call in the same `_hybrid_lock` used by the background thread.

**Priority:** Medium — potential data race on the vector store in high-
frequency conversation scenarios.

---

## 8. Assistant Mode

**Files:** `src/assistant/service.py`, `src/assistant/handler.py`,
`src/assistant/session.py`

### RISK-801: `approvals={"*"}` wildcard bypasses the `tool_name in approvals` check in `safety.py` incorrectly

`AssistantService.__init__` passes `approvals={"*"}` to `MessageHandler`
(service.py line 115). The approval check in `create_safe_tool_wrapper`
(safety.py line 166) tests `if tool_name in approvals`. The string `"*"`
will never equal a real tool name such as `"write_file"`, so this wildcard
is non-functional — no tool is ever auto-approved by it. The actual bypass
of confirmation in assistant mode is achieved via `session_state.no_confirm = True`
(service.py line 108), which takes precedence at safety.py line 159. The
`approvals={"*"}` is dead code that could mislead maintainers.

**Recommendation:** Remove `approvals={"*"}` from the `MessageHandler`
constructor call in `service.py` and replace it with `approvals=set()`.
Document clearly that assistant-mode confirmation bypass is solely via
`no_confirm=True`. This eliminates a misleading pattern.

**Priority:** Low — no functional impact, but clear code quality issue.

---

### RISK-802: `MessageHandler.handle()` re-uses `self._available_tools` and `self._active_tools` directly

`MessageHandler.handle()` (handler.py lines 142–143) passes:

```python
available_tools=dict(self._available_tools),   # shallow copy
active_tools_list=list(self._active_tools),     # shallow copy
```

The shallow copy of `available_tools` is a new dict, but its values (tool
objects) are the same references. `run_agent` → `build_agent_graph` then
calls `available_tools.pop(rname)` (graph.py line 483) which removes the
tool from the per-call shallow-copied dict — correct. However,
`apply_output_cap(tool_obj, output_cap)` (graph.py line 484) mutates the tool
object in-place (presumably setting an attribute on it). Because the tool
object is shared across the shallow copy boundary, this mutation is visible
to `self._available_tools` and to all subsequent sessions that receive a
copy of the same tool object.

If `apply_output_cap` is idempotent (same cap applied each time), this is
harmless. If the cap value changes between sessions (e.g., different
`max_context_tokens` per session), the last writer wins and earlier sessions
see incorrect caps.

**Recommendation:** Verify whether `apply_output_cap` is idempotent across
sessions. If `max_context_tokens` is the same for all assistant-mode sessions
(it is passed once to `AssistantService`), this is safe. Document this
assumption explicitly. If per-session context budgets are ever introduced,
deep-copy the tool objects before applying the cap.

**Priority:** Low — harmless under current single-budget assistant mode, but
fragile if per-session budgets are introduced.

---

### ARCH-801: Per-session `SessionState` in `handle()` is not preserved across calls for the same chat

`MessageHandler.handle()` creates a new `SessionState` on every invocation
(handler.py line 131–133):

```python
call_session_state = SessionState(
    no_confirm=self._session_state.no_confirm if self._session_state else True,
)
```

This means `denials`, `approvals`, and `loaded_tools` are reset on every
message within the same chat session. In the interactive CLI, these persist
across turns within a session. The architectural contract of `SessionState`
(per-session, not per-call) is violated in assistant mode.

In practice, since `no_confirm=True` in assistant mode, confirmations never
fire and `denials`/`approvals` are never populated — so this is currently
harmless. However, if a future sprint adds operator-configured tool restrictions
for specific chats, the per-call reset would silently discard them.

**Recommendation:** Store one `SessionState` per chat session in
`ChatSession` (or similar) and pass it through to `handle()`. This aligns
assistant mode with the documented contract of `SessionState`.

**Priority:** Low — currently harmless, but violates the stated data-lifetime
contract in `session_state.py` docstring.

---

## Summary Table

| ID | Area | Severity | File(s) |
|---|---|---|---|
| ARCH-101 | Parallel write-tool classification gap | Low | `graph.py` |
| RISK-101 | Import lock contention in parallel pool | Low | `graph.py` |
| ARCH-102 | `snapshot_names` comment gap | Documentation | `graph.py` |
| DEBT-101 | `_PARALLEL_TOOL_WORKERS` not configurable | Medium | `graph.py`, `config.py` |
| RISK-201 | `parallel_tool_execution` not passed to `MessageHandler` | High | `service.py` |
| DEBT-201 | Repeated `config.parallel_tool_execution if config else True` | Low | `cogtrix.py` |
| RISK-301 | `UserCancelledRun` re-raised bare in auto-expansion path | Medium | `graph.py` |
| ARCH-301 | Inconsistent `UserCancelledRun` catch patterns | Medium | `graph.py` |
| DEBT-401 | `cogtrix.py` slash-command extraction backlog | Low | `cogtrix.py` |
| ARCH-401 | `configure_delegate_tools` global state race in assistant mode | Medium | `configure.py`, `delegate.py` |
| DEBT-501 | `_persistent_compression_cache` unbounded in long-running assistant | Medium | `runner.py` |
| ARCH-501 | Misleading `_ref` suffix on closure aliases | Low | `graph.py` |
| DEBT-601 | `max_retries` only in OpenAI provider | Medium | `providers/anthropic.py`, `providers/google.py` |
| ARCH-601 | Provider-specific params leaking through abstraction | Low | `providers/__init__.py` |
| ARCH-701 | `get_message_count` should be `@abstractmethod` | Medium | `memory/manager.py` |
| DEBT-701 | `_ERROR_PREFIXES` duplicated across `manager.py` and `runner.py` | Low | `manager.py`, `runner.py` |
| ARCH-702 | `_vector_store.save()` may race with background thread | Medium | `memory/manager.py` |
| RISK-801 | `approvals={"*"}` is dead code in assistant mode | Low | `service.py` |
| RISK-802 | `apply_output_cap` tool-object mutation crosses shallow-copy boundary | Low | `handler.py`, `graph.py` |
| ARCH-801 | `SessionState` reset per-call in assistant mode | Low | `handler.py` |

---

## Recommended Immediate Actions (by priority)

1. **RISK-201** — Pass `parallel_tool_execution` from `AssistantService` to
   `MessageHandler`. One-line fix in `service.py`.

2. **RISK-301** — Normalize `UserCancelledRun` handling in the auto-expansion
   path to set `cancel_requested = True` instead of re-raising. Ensures all
   `tool_call_id` values get a `ToolMessage`.

3. **DEBT-501** — Cap `_persistent_compression_cache` with an LRU bound to
   prevent unbounded growth in long-running assistant mode.

4. **ARCH-401** — Investigate whether `set_delegate_tools` in `delegate.py`
   uses a module-level global; if so, add a lock or move to session scope.

5. **DEBT-601** — Add `max_retries=2` to Anthropic and Google providers.

6. **ARCH-701** — Promote `get_message_count` to `@abstractmethod` in
   `BaseMemoryManager`.
