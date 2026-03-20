# ADR-0049: Holistic Architecture Review — March 2026

**Status:** Active
**Date:** 2026-03-08
**Author:** Architect agent (ProjectForge holistic audit)

---

## Context

This ADR documents findings from an exhaustive architectural review of the core
Cogtrix modules conducted as part of the ProjectForge holistic audit.  Nine core
files were analysed in depth: the orchestration pipeline
(`graph.py`, `runner.py`, `compression.py`, `phases.py`, `session_state.py`,
`run_config.py`), the agent core (`src/agent/core.py`, `src/agent/safety.py`),
the provider registry (`src/providers/__init__.py`), and the API layer
(`app.py`, `session_bridge.py`, `turn_runner.py`, `callbacks.py`), plus the
assistant-mode components (`service.py`, `handler.py`, `workflows.py`,
`session.py`).

---

## Findings

### ARCH-HIGH-01: Dual Cache-Management Code Paths in `runner.py`

**File:** `Cogtrix/src/orchestration/runner.py`
**Lines:** 604–735

`run_agent` contains two completely separate code paths for managing the bound
and compression caches — one for API mode (per-session `OrderedDict` fields on
`AgentRunConfig`) and one for CLI mode (module-level globals protected by two
separate locks).  The distinction is detected at runtime by checking
`config.bound_cache is not None`.

The consequence is that every future change to cache eviction policy, merge
logic, or invalidation must be applied in two places.  Both paths already
diverge: the CLI path checks `_cached_llm_id` twice (once inside
`_bound_cache_lock`, once inside `_compression_cache_lock`) to detect a
concurrent `invalidate_llm_caches()`, while the API path has no equivalent
guard.

**Recommendation:** Extract a `CacheBundle` class (or a thin wrapper around
two `OrderedDict` instances plus an optional generation counter) and make
`AgentRunConfig` always carry one.  CLI mode creates a process-singleton
`CacheBundle`; API mode creates one per session.  `run_agent` reads and writes
a single `CacheBundle` interface, eliminating the branching.

---

### ARCH-HIGH-02: `run_agent` Accepts 16 Flat Parameters Plus an `AgentRunConfig` Bundle

**File:** `Cogtrix/src/orchestration/runner.py`
**Lines:** 488–513

The function signature retains 16 explicit keyword arguments solely for
backward-compatibility alongside the `config: AgentRunConfig` parameter.
When `config is None`, an `AgentRunConfig` is synthesised from the flat
kwargs.  This means:

- The call contract is not enforceable by the type system — callers that omit
  both `config` and the flat kwargs get `None` fields and a silent runtime
  failure.
- `run_execution_phase` in `phases.py` (lines 708–795) duplicates the same
  dual-path dispatch, forwarding either `config` or 10 explicit kwargs to
  `run_agent`.
- `AgentRunner` Protocol in `core.py` (line 671) declares only `config`,
  meaning callers that use the Protocol cannot pass flat kwargs at all — an
  implicit contract that is invisible to users of the flat-kwargs path.

**Recommendation:** Remove all flat kwargs from `run_agent` except `user_input`,
`history_messages`, `registry`, `approvals`, `context_prefix`,
`recursion_limit`, `callbacks`, and `result_messages` (the genuinely
per-call parameters).  Make `config: AgentRunConfig` required (not
`Optional`).  Phase the deprecation by keeping a shim for one sprint.  Update
`run_execution_phase` to always build an `AgentRunConfig` copy instead of
forwarding kwargs.

---

### ARCH-HIGH-03: `phases.py` Has an Implicit Upward Dependency on `runner.py`

**File:** `Cogtrix/src/orchestration/phases.py`
**Lines:** 736, 903

`run_execution_phase` imports `run_agent` from `runner.py` at call time (line
736: `from src.orchestration.runner import run_agent`).  `recover_from_step_limit`
imports `build_tool_results_response` and `extract_response` from `runner.py`
(line 903).

The intended dependency direction in the orchestration package is:

```
runner.py → graph.py → phases.py (for recovery helpers)
```

But the actual direction is cyclical:

```
runner.py → graph.py
runner.py → phases.py (for is_step_limit_apology, recover_from_step_limit)
phases.py → runner.py (for run_agent, extract_response)
```

Python avoids an import error only because the imports in `phases.py` are
deferred to function scope.  This is a latent fragility: any refactor that
moves a phase function to module scope will produce a circular import failure.

**Recommendation:** Break the cycle by extracting `extract_response`,
`build_tool_results_response`, and `extract_ai_content` into a new
`src/orchestration/message_utils.py` module that neither `runner.py` nor
`phases.py` imports from the other.  `runner.py` and `phases.py` both import
from `message_utils.py`.

---

### ARCH-HIGH-04: `AgentRunConfig` Carries Infrastructure Fields Alongside Execution Policy

**File:** `Cogtrix/src/orchestration/run_config.py`

`AgentRunConfig` bundles two conceptually distinct concerns:

1. **Execution policy** — `llm`, `system_prompt`, `available_tools`,
   `active_tools_list`, `max_context_tokens`, `preset_tools`,
   `context_compression`, `compression_min_age`, `compression_min_chars`,
   `compression_llm`, `parallel_tool_execution`.
2. **Infrastructure/lifecycle** — `bound_cache`, `compression_cache`,
   `session_state`, `confirmation_ui`, `on_tool_expansion`, `tool_call_guard`.

The infrastructure fields are mutable at runtime (`bound_cache` and
`compression_cache` are mutated in-place by the cache merge logic in
`runner.py`; `session_state` accumulates denials during a turn; `confirmation_ui`
is swapped per-turn in `turn_runner.py`).  The policy fields are supposed to be
session-constant (the docstring calls them "session-constant parameters").  This
blurs the invariant the dataclass was designed to provide.

`turn_runner.py` already works around this by calling `dataclasses.replace` to
make a per-turn shallow copy.  However it only copies `active_tools_list` and
`available_tools`; `session_state` and `confirmation_ui` still alias the
session-level objects in most callers.

**Recommendation:** Split into two dataclasses:
- `AgentRunConfig` — immutable snapshot of execution policy; all fields frozen.
- `AgentTurnContext` — mutable per-turn infrastructure; holds
  `session_state`, `confirmation_ui`, `on_tool_expansion`, `tool_call_guard`,
  `bound_cache`, `compression_cache`.

`run_agent` and `build_agent_graph` accept both.  The turn runner constructs a
fresh `AgentTurnContext` each turn without needing `dataclasses.replace`.

---

### ARCH-MEDIUM-01: `compression.py` Embeds a Hard-Coded LLM Prompt

**File:** `Cogtrix/src/orchestration/compression.py`
**Lines:** 83–106

The compression LLM prompt is a 20-line string literal inside
`compress_tool_message`.  Changing the compression strategy (e.g., tightening
preservation rules for a different domain) requires editing the orchestration
layer.  This belongs in a configurable prompt template, consistent with how the
assistant system prompt is already externalised via `system_prompt_file`.

**Recommendation:** Extract the prompt to a named constant
`_COMPRESS_PROMPT_TEMPLATE` at module scope, or load it from a file path
specified by a `compression_prompt` config key, with the current text as the
default.  This is a low-effort change with no architectural side effects.

---

### ARCH-MEDIUM-02: `handler.py` Constructs `AgentRunConfig` Inside `_run_agent` on Every Message

**File:** `Cogtrix/src/assistant/handler.py`
**Lines:** 320–350

`MessageHandler._run_agent` builds a fresh `AgentRunConfig` on every call.
Most fields (`llm`, `system_prompt`, `available_tools`, `max_context_tokens`,
`compression_llm`, `parallel_tool_execution`, `tool_call_guard`) are constant
for the lifetime of the handler.  Only `active_tools_list` and
`session_state` vary per call.

This means `build_agent_graph` (called inside `run_agent`) creates a new
`SessionState` and new `AgentRunConfig` for every message across every
concurrent chat.  The cached LRU graph structure in `graph.py` partially
compensates, but the object allocation overhead accumulates.

**Recommendation:** Pre-build a base `AgentRunConfig` in `MessageHandler.__init__`
for the constant fields.  In `_run_agent`, produce a per-call shallow copy
(`dataclasses.replace`) that overrides only `active_tools_list`,
`session_state`, and `available_tools`.  This matches the pattern already
used in `turn_runner.py`.

---

### ARCH-MEDIUM-03: `ApiSession.config` Is a Raw `dict` With No Schema

**File:** `Cogtrix/src/api/session_bridge.py`
**Lines:** 56, 109–115, 190–220

`ApiSession.config` is typed as `dict` and populated from
`json.loads(record.config_json)`.  All consumers (`_build_llm`,
`_build_run_config`) perform `config.get(key, default)` lookups with string
keys.  There is no Pydantic or dataclass schema enforcing the shape.

Consequences:
- A renamed or misspelled key silently returns the default value;
  no validation error is raised.
- The valid key set is scattered across `_build_llm` and `_build_run_config`
  with no single authoritative source.
- `_build_run_config` re-calls `app_cfg.resolve_llm_config_for(session_model)`
  a second time (line 307–309) to get `max_context_tokens`, repeating work
  already done in `_build_llm`.

**Recommendation:** Introduce a `SessionConfig` Pydantic model with all valid
keys and their defaults.  `warm_session` deserializes `config_json` into
`SessionConfig` once; `_build_llm` and `_build_run_config` receive a typed
object.  Remove the repeated `resolve_llm_config_for` call by having
`_build_llm` return both the LLM and the resolved `ModelConfig` so
`_build_run_config` can read `mc.num_ctx` directly.

---

### ARCH-MEDIUM-04: `AssistantService.__init__` Is a 130-Line Constructor

**File:** `Cogtrix/src/assistant/service.py`
**Lines:** 77–282

The constructor performs: phonebook merging, workflow registry construction,
channel discovery (in a thread pool), knowledge-store setup, guardrail
pipeline construction, session manager construction, executor creation,
scheduler construction, deferral manager construction, handler construction,
and finally reprocess-callback wiring.  This is 12 distinct responsibilities
in a single `__init__`, making it difficult to test components independently,
to mock individual sub-systems, or to add conditional initialisation without
the method growing further.

The `_build_system_prompt` static method (lines 383–435) is further evidence
of scope creep: it contains file-system I/O, path-containment checks, and size
limits — behaviour that belongs in a separate loader.

**Recommendation:** Extract a factory function `build_assistant_service(config,
llm, registry, ...) -> AssistantService` that performs the construction steps
in a readable sequence and returns a fully initialised service.  The
`AssistantService` constructor itself accepts only already-constructed
sub-systems.  Extract `_build_system_prompt` to `src/assistant/prompt_loader.py`.

---

### ARCH-MEDIUM-05: Module-Level `_tool_logger` in `runner.py` Is a Shared Singleton

**File:** `Cogtrix/src/orchestration/runner.py`
**Line:** 120

`_tool_logger = ToolCallLogger()` at module scope is shared by all concurrent
`run_agent` invocations.  `ToolCallLogger` is thread-safe internally (it holds
`self._lock`), but its eviction logic (`_evict_stale`) is rate-limited globally:
if two sessions are active simultaneously, the eviction interval is shared
between them.  More importantly, `on_tool_start` logs the call before acquiring
any lock, so the log entry and the `_tool_start_times` write are not atomic.

For CLI mode (single session) this is fine.  For API mode with many concurrent
sessions it produces inaccurate duration measurements: two sessions calling the
same tool concurrently will collide on the `call_id`-keyed dict.

`ToolCallLogger.on_tool_start` uses `call_id = call_id or tool_name` as the
dict key.  LangChain does supply unique run IDs at the graph level but these
are not plumbed through to `log_tool_calls_from_result`; the fallback to
`tool_name` means two concurrent `web_search` calls from different sessions
will collide.

**Recommendation:** Make `ToolCallLogger` a per-`run_agent`-invocation object
rather than a module singleton.  Pass it into `run_agent` as a parameter
(defaulting to a fresh instance) so API mode sessions have isolated loggers.

---

### ARCH-MEDIUM-06: `app.py` Reads `os.environ` Directly for `COGTRIX_JWT_SECRET` and `COGTRIX_DEBUG`

**File:** `Cogtrix/src/api/app.py`
**Lines:** 107, 118

The module docstring states "All environment variables are read via src.config
to participate in the hierarchical configuration system. Never read os.environ
directly in this file."  Lines 107 and 118 violate this stated contract by
reading `COGTRIX_DEBUG` and `COGTRIX_JWT_SECRET` directly from `os.environ`.

The implication is that these two values cannot be overridden via the config
file or CLI flags — only via environment variables — in contrast to all other
settings.

**Recommendation:** Add `jwt_secret` and `debug` fields to the `Config` class
(or a dedicated `ApiConfig` sub-section) and read them through the standard
`load_config()` path.  The JWT secret minimum-length validation should then
live in `Config.__post_init__` where it is consistently enforced.

---

### ARCH-MEDIUM-07: `phases.py::preserve_tables_for_markdown` Is Misplaced in the Orchestration Layer

**File:** `Cogtrix/src/orchestration/phases.py`
**Lines:** 336–393

`preserve_tables_for_markdown` is a pure text-rendering utility that wraps
ASCII tables in code fences for Rich's Markdown renderer.  It has no dependency
on LangChain messages, agent state, or the orchestration pipeline.  Its
presence in the orchestration layer creates an unnecessary import dependency
from UI code into the orchestration package.

**Recommendation:** Move `preserve_tables_for_markdown` (and its three module-level
regex constants `_TABLE_SEP_RE`, `_COL_GAP_RE`, `_PIPE_TABLE_RE`) to
`src/cli/formatting.py` or a new `src/utils/markdown.py`.

---

### ARCH-LOW-01: `safety.py::create_safe_tool` Is Dead Code

**File:** `Cogtrix/src/agent/safety.py`
**Lines:** 34–70

`create_safe_tool` exists alongside `create_safe_tool_wrapper`.  Only
`create_safe_tool_wrapper` is used in the codebase.  `create_safe_tool` wraps a
function in a no-op `implementation` closure that simply calls `func(*args, **kwargs)`
and then creates a `SafeTool` using `SafeTool.from_function`.  The function
achieves nothing that passing `func` directly would not achieve; the
`SafeTool.requires_confirmation` tag can be set on any tool.

**Recommendation:** Remove `create_safe_tool` and the `SafeTool` class.  The
confirmation requirement is more cleanly represented as a boolean field on any
`StructuredTool` (checked via `registry.requires_confirmation()`) rather than a
subclass.

---

### ARCH-LOW-02: `build_agent_executor` in `core.py` Is Legacy Dead Code

**File:** `Cogtrix/src/agent/core.py`
**Lines:** 86–148

`build_agent_executor` creates a LangGraph `create_react_agent` and is marked
"Legacy parameters (deprecated)" in its docstring.  The custom `StateGraph` in
`graph.py` has completely superseded this function.  No call site outside tests
uses `build_agent_executor`.  Retaining it requires maintaining the
`create_react_agent` import and keeping `LANGGRAPH_AVAILABLE` guard logic that
is now only needed for this function.

**Recommendation:** Remove `build_agent_executor` and the `LANGGRAPH_AVAILABLE`
guard.  If `create_react_agent` is used in tests via the delegate path, the
import can be moved to `src/tools/delegate.py` where it actually belongs.

---

### ARCH-LOW-03: `_provider_cache` in `src/providers/__init__.py` Is Shadowed by `functools.cache` Comment in CLAUDE.md

**File:** `Cogtrix/src/providers/__init__.py`
**Lines:** 58–77

CLAUDE.md states "`_load_provider()` is decorated with `@functools.cache`".
The actual implementation uses a hand-rolled dict-plus-lock pattern
(`_provider_cache` / `_provider_cache_lock`) rather than `@functools.cache`.
The hand-rolled approach is thread-safe (which `functools.cache` is not by
default in Python < 3.12 where the GIL is not guaranteed to protect cache
writes across threads), so the implementation is correct — but the
documentation is misleading and could lead a developer to incorrectly add
`@functools.cache` during a refactor.

**Recommendation:** Update CLAUDE.md to accurately describe the thread-safe
dict-plus-lock pattern.  Optionally replace with `@functools.cache` if Python
3.12+ is the minimum target (the GIL protects dict writes on CPython for cache
hits; for cache misses under high concurrency the worst case is a duplicate
import, which is safe).

---

## Data Flow Issues Summary

1. **Token for context budget is duplicated**: `_build_run_config` in
   `session_bridge.py` resolves `mc.num_ctx` via a second
   `resolve_llm_config_for` call (lines 304–314) even though `_build_llm`
   already resolved the same `ModelConfig`.  The two calls may diverge if the
   active model alias is mutable between them.

2. **`approvals` is copied defensively in `turn_runner.py` but not in
   `handler.py`**: `turn_runner.py` line 322 does `set(getattr(..., 'approvals', set()))`.
   `handler.py` line 329 does `set(self._approvals)`.  Both are correct but
   the asymmetry is surprising and one-sided documentation would help.

3. **`all_tool_originals` is populated from `available_tools` before
   `request_tools` is removed from it**: `_build_run_config` populates
   `session_state.all_tool_originals = dict(available_tools)` at line 231,
   then immediately pops `query_knowledge_base` from `available_tools`
   (line 245) if RAG auto-activates.  The originals dict therefore contains
   `query_knowledge_base` while `available_tools` does not.  Subsequent
   `request_tools(remove=["query_knowledge_base"])` would fail to restore it
   from `all_tool_originals` because the tool has been moved to
   `active_tools_list`.  The same issue applies in CLI mode where RAG
   auto-activation is handled identically.

---

## Scalability Concerns

1. **Module-level `ThreadPoolExecutor` singletons never shut down cleanly in
   test suites**: `_get_tool_executor()` (`graph.py`), `_get_compression_pool()`
   (`compression.py`), and the knowledge-extraction pool in
   `src/assistant/knowledge.py` all register `atexit` handlers.  In a long-lived
   pytest session, these pools accumulate across module reimports and may produce
   thread leaks.  Recommend adding a `shutdown()` function to each module that
   tests can call in `teardown_module`, mirroring the `atexit` registration.

2. **`ApiSessionRegistry` eviction check holds `_lock` while iterating
   `self._sessions` only during snapshot collection, but the save loop
   acquires `_lock` again per-session**: `evict_idle` (lines 469–488 of
   `session_bridge.py`) first snapshots `to_evict` inside `_lock`, then iterates
   the list and re-acquires `_lock` per session to pop it.  If a concurrent
   `get_or_warm` inserts a new session between the snapshot and the pop, the pop
   will silently remove a just-warmed session.  The probability is low but the
   consequence (silent data loss) is high.  The fix is to check
   `now - sess.last_activity > max_age_seconds` again inside the per-pop lock
   acquisition.

---

## Decision

These findings are recorded as inputs to the developer sprint.  Priority order
for implementation:

1. **ARCH-HIGH-01** (dual cache paths) — highest ongoing maintenance risk.
2. **ARCH-HIGH-02** (flat kwargs alongside `AgentRunConfig`) — reduces callers
   surface area and prevents silent misconfiguration.
3. **ARCH-HIGH-03** (circular import `phases.py` ↔ `runner.py`) — latent
   breakage risk on any refactor.
4. **ARCH-HIGH-04** (`AgentRunConfig` blending policy and infrastructure) —
   enables clean per-turn mutation semantics.
5. **ARCH-MEDIUM** findings — sprint 2.
6. **ARCH-LOW** findings — opportunistic cleanup.

The scalability concerns in section 4 (eviction race and thread pool cleanup)
should be fixed alongside **ARCH-HIGH-01** since they live in the same files.

---

## Consequences

- Extracting `message_utils.py` breaks the cyclic import and enables
  independent unit tests for response extraction without importing the full
  graph machinery.
- Freezing `AgentRunConfig` requires `turn_runner.py` and `handler.py` to
  construct a separate `AgentTurnContext`, adding one object per turn but
  making state mutation explicit.
- Removing `build_agent_executor` and `create_safe_tool` reduces dead code
  surface and eliminates the `LANGGRAPH_AVAILABLE` guard from `core.py`.
- All changes are backward-compatible if the flat-kwargs shim in `run_agent`
  is kept for one sprint before removal.
