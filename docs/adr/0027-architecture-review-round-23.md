# ADR-0027: Architecture Review — Round 23

**Status:** Accepted
**Date:** 2026-02-28
**Author:** Architect (Software Architect agent)

---

## Scope

This is the Round 23 architecture quality review. It covers:

1. Verification of all Round 22 findings (ADR-0025) — which are fixed, which persist
2. `process_tools` decomposition assessment
3. `run_agent` signature design
4. Circular dependency pattern in `runner.py` ↔ `phases.py`
5. Error handling consistency
6. `cogtrix.py` monolith — next extraction target
7. New findings

Findings are classified as:

- **ARCH-xxx** — Structural improvement opportunity (no current breakage)
- **DEBT-xxx** — Technical debt that should be addressed before further growth
- **RISK-xxx** — Architectural risk that could cause problems at scale

---

## Part 1: Round 22 Finding Status

### RISK-201 — FIXED

`parallel_tool_execution` is now propagated from `AssistantService` to `MessageHandler`
at `service.py:124–128`. Verified: the fix matches the recommendation exactly.

### RISK-301 — FIXED

The auto-expansion cancellation path at `graph.py:541–543` now sets
`cancel_requested = True` and appends a synthetic `ToolMessage` rather than
re-raising bare. All four `UserCancelledRun` catch sites in `process_tools`
now follow the same pattern. ARCH-301 is therefore also resolved.

### ARCH-401 — FIXED

`set_delegate_tools` in `src/tools/delegate.py:48` now uses `threading.local`
(`_delegate_tools_tls`) for per-thread storage. The ARCH-401 global-state race
is resolved. `get_delegate_tools()` returns `_delegate_tools_tls.tools` for the
current thread.

### DEBT-501 — STILL OPEN

`_persistent_compression_cache` in `runner.py:29` is still a plain unbounded
`dict[str, str]`. The Round 22 recommendation to convert it to a bounded
`OrderedDict` has not been implemented. See DEBT-501 below for updated guidance.

### DEBT-601 — STILL OPEN

Anthropic (`src/providers/anthropic.py`) and Google (`src/providers/google.py`)
providers still have no `max_retries` parameter. Only OpenAI has `"max_retries": 3`
at `openai.py:56`. See DEBT-601 below for updated guidance.

### ARCH-701 — STILL OPEN

`get_message_count` in `src/memory/manager.py:767` remains a concrete method
that returns 0, not an `@abstractmethod`. All three concrete subclasses
(conversation, code, reasoning) already override it correctly, so there is no
active bug. The risk is forward-looking: a future fourth memory mode that omits
the override will silently corrupt `_summary_msg_idx`. See ARCH-701 below.

### RISK-801 — STILL OPEN

`approvals={"*"}` remains at `service.py:115`. This is confirmed dead code —
the actual bypass is via `session_state.no_confirm = True`. No functional
impact, but still misleads readers.

### RISK-802 — STILL OPEN (low risk confirmed)

`apply_output_cap` is idempotent (it stores `_uncapped_func` on first call and
always re-wraps from it, `configure.py:107–115`). The cross-shallow-copy
mutation is therefore safe under current single-budget assistant mode. The risk
remains theoretical if per-session context budgets are ever introduced.

---

## Part 2: `process_tools` Decomposition Assessment

**File:** `src/orchestration/graph.py`, lines 408–793

`process_tools` is 386 lines, the longest function in the codebase. It has five
distinct responsibilities:

1. **Classification** — sort tool calls into `serial_first` / `parallel_calls`
   based on availability and identity (lines 429–441)
2. **Serial-first execution** — run unknown/expansion-requiring calls sequentially,
   including tool activation into the live closure (lines 443–584)
3. **Parallel execution** — run known tools via `ThreadPoolExecutor` (lines 586–640)
4. **Tool management** — process `request_tools` add/remove requests, enforce
   circuit-breaker (lines 645–735)
5. **Notification** — rebuild `request_tools` descriptor, call `configure_delegate_tools`,
   emit `SystemMessage` guidance (lines 736–792)

### ARCH-1001: `process_tools` has exceeded the single-responsibility threshold

A 386-line function with five distinct phases is a maintainability risk. Each
phase is already internally cohesive — the boundaries are clear. The current
structure works because all phases share closure access to `_tool_lookup`,
`_active_names`, `active_tools_list`, `available_tools`, and mutable counters.
This shared closure is what holds the function together and what makes
decomposition non-trivial.

**Assessment of decomposition options:**

Option A — Extraction into private helper functions within the closure

Extract phases 1, 4, and 5 into named helpers that close over the same
variables:

```python
def _classify_calls(tool_calls, snapshot_names): ...
def _apply_tool_management(mgmt_req, ...): ...
def _rebuild_request_tools(): ...
```

Phase 2 (serial-first execution) and phase 3 (parallel) stay in
`process_tools` as they are the core dispatch logic. This reduces the main
body from 386 to roughly 180 lines with no change to the closure-sharing
pattern.

Option B — Extract `ToolExecutor` class

Convert the closure variables into an instance and `process_tools` phases into
methods. Cleaner long-term but requires threading the class instance through
`build_agent_graph` as a return value, which is a non-trivial refactor.

**Recommendation:** Option A. Extract `_classify_calls`, `_apply_tool_management`,
and `_rebuild_request_tools_tool` as inner helpers inside `build_agent_graph`.
This is the minimal change that crosses the single-responsibility threshold
without restructuring the closure pattern. The developer should NOT decompose
phases 2 and 3 separately — doing so would require passing mutable lists as
function arguments, which removes the closure guarantee and creates aliasing
confusion.

**Priority:** Medium — no current bug, but the function is approaching the
complexity threshold where subtle bugs are introduced during maintenance.

---

## Part 3: `run_agent` Signature Design

**File:** `src/orchestration/runner.py`, lines 441–467

`run_agent` has 22 parameters (4 positional + 18 keyword). The `AgentRunConfig`
dataclass was introduced precisely to reduce this, and the migration is
partially complete: when `config` is provided the individual kwargs are ignored.
However, all 18 individual kwargs are still present in the signature for
backward compatibility.

### ARCH-1002: Dual-path signature is a maintenance trap

The current design has two distinct calling conventions:

```python
# New convention (preferred)
run_agent(..., config=AgentRunConfig(...))

# Legacy convention (still accepted)
run_agent(..., llm=..., system_prompt=..., active_tools_list=..., ...)
```

The legacy path exists because the `_cmd_think` and `_cmd_delegate` handlers in
`cogtrix.py` still construct explicit kwargs. The `AgentRunner` Protocol
(`core.py:654–685`) mirrors the full dual signature, doubling the maintenance
surface. Any new parameter added to `AgentRunConfig` must also be added to the
Protocol, `run_agent`, `run_execution_phase`, and all `_cmd_*` call sites.

**Recommendation:** Deprecate individual kwargs at the next convenient sprint.
The migration path is:

1. Add a deprecation warning in `run_agent` when individual kwargs are used
   without a `config` object.
2. Update `cogtrix.py` call sites (primarily `main()`, `run_single_prompt()`,
   `_cmd_think`, `_cmd_delegate`) to construct `AgentRunConfig` and pass it.
3. In the sprint after that, remove the individual kwargs from `run_agent` and
   the Protocol.

**Priority:** Low — no current bug, pure API hygiene. Schedule for when
`cogtrix.py` slash-command extraction is done.

---

## Part 4: Circular Dependency — `runner.py` ↔ `phases.py`

**Files:** `src/orchestration/runner.py`, `src/orchestration/phases.py`

There is a circular import between these two modules:

- `runner.py:494` — `from src.orchestration.phases import is_step_limit_apology, recover_from_step_limit`
  (deferred, inside `run_agent` function body)
- `phases.py:685` — `from src.orchestration.runner import run_agent`
  (deferred, inside `run_execution_phase` function body)
- `phases.py:845` — `from src.orchestration.runner import build_tool_results_response, extract_response`
  (deferred, inside `recover_from_step_limit` function body)

Python resolves these via deferred imports (imported inside function bodies
rather than at module top). This works at runtime but has two costs:

1. The import machinery runs on every call to `run_agent`, `run_execution_phase`,
   and `recover_from_step_limit` until the module is cached. After first import,
   `sys.modules` lookup is cheap, but the pattern obscures the dependency
   structure.
2. Static analysis tools (pyright, mypy) cannot resolve deferred imports and
   cannot type-check the imported symbols at their use sites.

### ARCH-1003: `runner.py` ↔ `phases.py` circular dependency should be broken by extracting shared symbols

The circular dependency exists because:
- `runner.py` needs `is_step_limit_apology` and `recover_from_step_limit` to
  complete the main agent loop.
- `phases.py` needs `run_agent` (for the execution phase) and
  `build_tool_results_response` / `extract_response` (for recovery).

The correct fix is a layered extraction:

Layer 1 — `src/orchestration/response.py` (new module):

Move `extract_response`, `extract_ai_content`, `build_tool_results_response`,
`has_phantom_tool_call`, and `format_agent_error` out of `runner.py` into a new
`response.py` module. These functions have no dependency on `run_agent` or
`phases.py`.

Layer 2 — `runner.py` imports from `response.py` and `phases.py` at module
top level.

Layer 3 — `phases.py` imports `run_agent` from `runner.py` and response
helpers from `response.py` at module top level.

This eliminates both circular imports. `runner.py` and `phases.py` then form a
clean linear dependency: `response.py` → `runner.py` ← `phases.py`.

**Priority:** Medium — the deferred imports work but suppress static analysis
and indicate a structural problem that will grow as more phases are added.

---

## Part 5: Layer Violation — `src/tools/configure.py` imports from `src/orchestration/`

**File:** `src/tools/configure.py:16`

```python
from src.orchestration.compression import truncate_tool_output
```

The dependency graph should be:

```
src/orchestration/ depends on src/tools/
src/tools/ depends on src/agent/, src/providers/, src/logging_config
```

`configure.py` importing from `src/orchestration/compression` inverts this
dependency. `graph.py` already imports from `src/tools/configure` — the current
state is:

```
graph.py (orchestration) → configure.py (tools) → compression.py (orchestration)
```

This is a layering violation: `tools` depends on `orchestration` which depends
on `tools`.

### ARCH-1004: `truncate_tool_output` should live in `src/tools/` or a shared utility module

`truncate_tool_output` in `compression.py` is a pure string utility with no
dependency on compression logic. It is imported by `configure.py` and also used
internally in `compression.py`. The correct home is `src/tools/resolver.py`
(which already contains tool name resolution utilities) or a new
`src/tools/utils.py` module.

**Fix:**

1. Move `truncate_tool_output` (and the related `TOOL_OUTPUT_CAP_MIN_CHARS`,
   `compute_tool_output_cap` constants) to `src/tools/utils.py`.
2. Update `configure.py` to import from `src/tools/utils.py`.
3. Update `compression.py` to import `truncate_tool_output` from
   `src/tools/utils.py`.
4. `graph.py` already imports `TOOL_OUTPUT_CAP_MIN_CHARS` and
   `compute_tool_output_cap` from `configure.py` — these should also be
   re-exported from `configure.py` (imported from `utils.py`) to avoid
   changing `graph.py` call sites.

**Priority:** Medium — active layering violation, not just technical debt.

---

## Part 6: `cogtrix.py` Monolith — Next Extraction Target

`cogtrix.py` is 4,388 lines. The previous round identified the
`SlashCommandRegistry` block as the next extraction target.

### Confirmed extraction target — `src/cli/commands/`

The `SlashCommandRegistry` class and its 19 `_cmd_*` handlers span lines
526–1383 (858 lines). The registration block (`_build_slash_commands`) runs
lines 1849–2258 (further 409 lines). Combined, the slash-command machinery
represents approximately 1,267 lines (29% of the file).

### DEBT-1001: `SlashCommandRegistry._cmd_*` handlers have hidden dependencies on `cogtrix.py` module-level state

Before extraction can happen, the handler dependencies must be mapped. A quick
grep reveals the handlers reference:

- `_session` (module-level `SessionState` instance)
- `_rich_ui` (module-level `_RichConfirmationUI` instance)
- `console` (module-level Rich console)
- `_spinner` (module-level `ActivityIndicator`)
- The full live session variables: `llm`, `memory_manager`, `config`,
  `available_tools`, `active_tools_list`, `registry`

The handlers are defined as methods on `SlashCommandRegistry` but receive these
dependencies via closure capture (they access module-level names directly rather
than via `self`). This is what makes the class impossible to extract as-is — it
is not a standalone component but a namespace that happens to use class syntax.

**Recommendation (two-sprint plan):**

Sprint A — Dependency injection refactor (in `cogtrix.py`):

Introduce a `CommandContext` dataclass:

```python
@dataclass
class CommandContext:
    session: SessionState
    ui: _RichConfirmationUI
    console: Any
    config: Any
    memory_manager: Any
    registry: Any
    llm_ref: list  # single-element list so handlers can rebind llm
    available_tools: dict
    active_tools_list: list
```

Pass `CommandContext` to `SlashCommandRegistry.__init__` and store as
`self._ctx`. Rewrite each `_cmd_*` handler to access `self._ctx.*` instead of
the module-level names. This makes the dependencies explicit and the class
self-contained.

Sprint B — Physical extraction to `src/cli/commands/`:

Once `CommandContext` is the only external dependency, move
`SlashCommandRegistry`, `SlashCommand`, `_build_slash_commands`, and the
`_help_*`, `_tools_*`, `_mode_*`, `_info_*`, `_session_*` display helpers to
`src/cli/commands/`. `cogtrix.py` imports the class and calls
`_build_slash_commands(ctx)`. Estimated reduction: 1,200–1,300 lines.

**Priority:** Medium — the extraction is the next natural step after the
`src/cli/` and `src/orchestration/` extractions.

---

## Part 7: New Findings

### RISK-1001: `_persistent_compression_cache` last-writer-wins in concurrent `run_agent` calls

**File:** `src/orchestration/runner.py:608–610`

The cache merge at the end of every `run_agent` call is:

```python
with _cache_lock:
    _persistent_bound_cache.update(local_bound_cache)
    _persistent_compression_cache.update(local_compression_cache)
```

Under concurrent assistant-mode execution, two calls running in parallel both
take a snapshot of the global cache at entry (`local_compression_cache = dict(...)`),
then both merge their local mutations back at exit. If both calls compressed
different tool messages, their writes are preserved (different keys). If both
calls compressed the same `tool_call_id` (impossible with UUID-scheme IDs in
practice), the last writer wins.

This is the same as DEBT-501 from Round 22 — the unbounded growth risk — but
with an additional subtlety: the `update()` call replaces all entries in the
local cache, including entries that were in the global cache at snapshot time
but were evicted by another concurrent call. Because `local_compression_cache`
is a full copy of the global at snapshot time, the merge effectively resurrects
evicted entries. Over time, this means evictions from one concurrent call are
reversed by another, preventing any net bound from being enforced.

**Recommendation:** Implement the LRU cap on `_persistent_compression_cache`
as recommended in Round 22:

```python
_persistent_compression_cache: OrderedDict[str, str] = OrderedDict()
_COMPRESSION_CACHE_MAX = 1000

# In the merge block:
_persistent_compression_cache.update(local_compression_cache)
while len(_persistent_compression_cache) > _COMPRESSION_CACHE_MAX:
    _persistent_compression_cache.popitem(last=False)
```

**Priority:** Medium — memory growth risk in long-running assistant mode. No
correctness risk (compressions are idempotent).

---

### ARCH-1101: `configure_delegate_tools` called inside `process_tools` couples orchestration to tool-layer state

**File:** `src/orchestration/graph.py:756`

```python
configure_delegate_tools(active_tools_list, available_tools)
```

This call happens inside the LangGraph node `process_tools`, which executes on
every tool expansion. `configure_delegate_tools` (in `src/tools/configure.py`)
calls `set_delegate_tools` which writes to `_delegate_tools_tls` (thread-local).

The thread-local fix (ARCH-401 resolved) means concurrent assistant-mode
sessions on different threads do not corrupt each other. However, the call
inside `process_tools` means the delegate tool list is rebuilt on every single
tool expansion, not just once at session start. For a session that expands
tools 10 times, this rebuilds the delegate list 10 times. Each rebuild merges
`active_tools_list + available_tools`, which is O(n) in the number of tools.

With 51 built-in tools this is negligible. At scale (many MCP tools), it could
be measurable. More importantly, rebuilding inside a graph node couples the
orchestration layer to tool-layer state mutation, violating the principle that
graph nodes should be pure state transformers.

**Recommendation:** Move `configure_delegate_tools` to be called from the
`on_tool_expansion` callback in `cogtrix.py`, not inside the graph node. The
callback already receives `(tools_activated, tools_released, visible_count)` —
the host can rebuild delegate tools there. This decouples the graph node from
tool-layer state and eliminates redundant rebuilds when `on_tool_expansion` is
not set (assistant mode).

**Priority:** Low — no current correctness issue, but a coupling violation.

---

### DEBT-1101: `force_delegation` in `phases.py` hard-codes a JSON-parsing strategy that is fragile

**File:** `src/orchestration/phases.py:155–188`

`force_delegation` asks the LLM to output one JSON object per line, then
parses it by iterating `content.splitlines()` and calling `json.loads` on
lines that start with `{`. It has a second fallback for JSON arrays. This
multi-fallback parser is a sign that the LLM output format is unreliable.

The function exists as a fallback when the agent fails to invoke delegation
itself. It is already isolated and rarely triggered (only when the agent
ignores an explicit delegation request). However, the fragile JSON parser
means that when it does fire, it may silently produce zero subtasks
(`if not tasks: return agent_response`), giving the user the original response
without any indication that forced delegation was attempted and failed.

**Recommendation:** Add a `log.warning` at the zero-tasks branch to make
silent failures visible in logs. The structural fix (using a structured output
schema via `with_structured_output`) belongs to the `ai_designer` to specify.

**Priority:** Low — observability improvement, not a structural fix.

---

### ARCH-1201: `run_single_prompt` in `cogtrix.py` duplicates the main loop's prompt/memory/agent cycle

**File:** `cogtrix.py:2502–2813`

`run_single_prompt` (337 lines) and the interactive loop inside `main()`
(1,576 lines) both implement a prompt → memory.prepare_context →
run_agent → memory.update → display cycle. The interactive loop adds
slash-command dispatch, spinner management, and session switching on top.

The duplication means that bug fixes to one path (e.g., token accumulation,
deep-think detection, execution-phase triggering) must be applied to both.
Recent sprints added deep-think and delegation detection to the interactive loop
but not to `run_single_prompt` — it is now an inferior fork.

**Recommendation:** Extract a `PromptCycle` class or function in a new
`src/orchestration/prompt_cycle.py` module that encapsulates the
prompt-to-response pipeline. Both `run_single_prompt` and the interactive loop
thin-wrap it, adding only their mode-specific behaviour (file output, spinner,
slash-command dispatch). This is a medium-complexity refactor that would also
reduce `cogtrix.py` by ~500 lines.

**Priority:** Medium — current duplication causes divergence in feature
completeness between interactive and non-interactive modes.

---

## Summary Table

| ID | Status | Area | Severity | Primary File(s) |
|---|---|---|---|---|
| ARCH-101 | **Open** (from R22) | Write-tool parallel classification gap | Low | `graph.py` |
| DEBT-501 | **Open** (from R22) | `_persistent_compression_cache` unbounded | Medium | `runner.py` |
| DEBT-601 | **Open** (from R22) | No `max_retries` on Anthropic/Google | Medium | `providers/anthropic.py`, `providers/google.py` |
| ARCH-701 | **Open** (from R22) | `get_message_count` not `@abstractmethod` | Medium | `memory/manager.py` |
| RISK-801 | **Open** (from R22) | `approvals={"*"}` dead code | Low | `service.py` |
| RISK-802 | **Open** (from R22) | `apply_output_cap` cross-copy mutation (confirmed safe) | Low | `handler.py`, `graph.py` |
| RISK-201 | **Fixed** | `parallel_tool_execution` not in `MessageHandler` | — | `service.py` |
| RISK-301 | **Fixed** | `UserCancelledRun` bare re-raise in auto-expansion | — | `graph.py` |
| ARCH-401 | **Fixed** | `set_delegate_tools` global state race | — | `delegate.py` |
| ARCH-1001 | **New** | `process_tools` 386-line single function | Medium | `graph.py` |
| ARCH-1002 | **New** | `run_agent` dual-path 22-parameter signature | Low | `runner.py`, `core.py` |
| ARCH-1003 | **New** | `runner.py` ↔ `phases.py` circular dependency | Medium | `runner.py`, `phases.py` |
| ARCH-1004 | **New** | Layer violation: `tools/configure.py` imports `orchestration/compression.py` | Medium | `configure.py`, `compression.py` |
| DEBT-1001 | **New** | `SlashCommandRegistry` closure-captures module globals | Medium | `cogtrix.py` |
| RISK-1001 | **New** | Cache eviction reversal under concurrent `run_agent` | Medium | `runner.py` |
| ARCH-1101 | **New** | `configure_delegate_tools` called inside graph node | Low | `graph.py`, `configure.py` |
| DEBT-1101 | **New** | `force_delegation` JSON parser silent failure | Low | `phases.py` |
| ARCH-1201 | **New** | `run_single_prompt` and interactive loop diverging duplicate | Medium | `cogtrix.py` |

---

## Recommended Immediate Actions (by priority)

1. **DEBT-501 / RISK-1001** — Add LRU cap to `_persistent_compression_cache`
   in `runner.py`. The cache-eviction-reversal issue discovered in this round
   makes the urgency higher than Round 22 assessed.

2. **DEBT-601** — Add `max_retries=2` to Anthropic and Google providers.
   Two-line fix; affects production reliability.

3. **ARCH-701** — Promote `get_message_count` to `@abstractmethod` in
   `BaseMemoryManager`. Zero-risk change that prevents future regression.

4. **ARCH-1004** — Move `truncate_tool_output` (and associated constants) out
   of `compression.py` into `src/tools/utils.py` to break the
   `tools → orchestration → tools` layering violation.

5. **ARCH-1003** — Extract `src/orchestration/response.py` to break the
   circular import between `runner.py` and `phases.py`.

6. **ARCH-1001** — Decompose `process_tools` by extracting classification,
   tool-management, and notification phases as inner helpers (Option A).

7. **RISK-801** — Remove `approvals={"*"}` from `service.py`, replace with
   `approvals=set()`.

8. **DEBT-1001 + ARCH-1201** — Schedule as a dedicated sprint: `CommandContext`
   injection refactor + `PromptCycle` extraction.
