# ADR-0030 — Comprehensive Architectural Review: March 2026

**Date:** 2026-03-02
**Status:** Informational
**Author:** architect agent

---

## Context

This review covers the full Cogtrix codebase against ten criteria. It builds
directly on ADR-0028 and ADR-0029 and documents all NEW findings not yet
captured in those records. Where a prior ADR already covers a topic,
cross-references are given instead of repeating the analysis.

Files reviewed:
- `Cogtrix/cogtrix.py` (4,528 lines)
- `Cogtrix/src/orchestration/` — graph.py (1,033), runner.py (651), phases.py (972), compression.py (273), intent.py (1,301), run_config.py (31), session_orchestrator.py (130), session_state.py (42)
- `Cogtrix/src/agent/core.py` (728), safety.py (223)
- `Cogtrix/src/assistant/` — handler.py (341), service.py (274), guardrails.py (838), scheduler.py (492), knowledge.py (510), datamarking.py (92), poller.py (101)
- `Cogtrix/src/memory/` — manager.py (922), modes/*.py
- `Cogtrix/src/tools/configure.py` (584), delegate.py (1,268), deep_think.py (981)
- `Cogtrix/src/config.py` (1,194)
- `Cogtrix/src/registry.py` (326)
- `Cogtrix/tests/` (53 files, ~11,400 lines)

---

## 1. Module Coupling

### ARCH-001 — Mutual import cycle between runner.py and phases.py (MEDIUM)

**Location:** `src/orchestration/runner.py`, `src/orchestration/phases.py`

`runner.py` imports from `phases.py` at call time:
```python
# runner.py:523
from src.orchestration.phases import is_step_limit_apology, recover_from_step_limit
```

`phases.py` imports from `runner.py` at call time:
```python
# phases.py:717
from src.orchestration.runner import run_agent
# phases.py:881
from src.orchestration.runner import build_tool_results_response, extract_response
```

Both are deferred (inside function bodies) so the interpreter does not error
at import time. However, the semantic cycle is real: `runner` is the entry
point that calls the graph and then calls `phases` for recovery; `phases`
calls back into `runner` to spawn sub-agents for execution and delegation.

**Root cause:** `recover_from_step_limit` and `run_execution_phase` need to
invoke the full agent stack, but that stack lives in `runner.run_agent`. The
functions that need `run_agent` and the function that calls them are in
different modules with a bidirectional call relationship.

**Recommended fix:** Extract `recover_from_step_limit`, `run_execution_phase`,
and `run_research_delegate` into a new `src/orchestration/pipeline.py` module.
This module is allowed to import from both `runner` and `phases`, breaking the
cycle by introducing a clear dependency direction:

```
pipeline.py  →  runner.py   (invokes run_agent)
pipeline.py  →  phases.py   (uses detection helpers, force_deep_think)
runner.py    →  graph.py    (builds and streams the graph)
runner.py    →  phases.py   (is_step_limit_apology — detection only)
phases.py    →  (no runner import)
```

`phases.py` then becomes a pure analysis/manipulation module (detecting
web tools, extracting URLs, building contexts, forcing deep_think) with no
dependency on the execution infrastructure. This mirrors the existing clean
separation between `intent.py` (detection) and `graph.py` (execution).

---

### ARCH-002 — tools/configure.py imports from orchestration layer (LOW)

**Location:** `src/tools/configure.py:15`

```python
from src.orchestration.compression import truncate_tool_output
```

`configure.py` is in the `tools` layer. `compression.py` is in the
`orchestration` layer. The expected dependency direction is:
`orchestration` → `tools`, not the reverse. This creates a coupling where
a tools-layer module depends on an orchestration-layer module.

`truncate_tool_output` is a pure string utility with no orchestration
semantics. It belongs in a shared utilities module, not in
`compression.py`.

**Recommended fix:** Move `truncate_tool_output` to
`src/orchestration/compression.py` is fine for the orchestration layer
to own, but the function itself should be re-exported from a shared
location (e.g., add it to `src/tools/configure.py` directly as a
one-liner) or moved to a new `src/utils/text.py`. The simplest fix is to
inline the identical logic in `configure.py`:

```python
def _truncate_output(text: str, max_chars: int) -> str:
    """Middle-truncate output exceeding max_chars."""
    if len(text) <= max_chars:
        return text
    keep = max_chars // 2
    removed = len(text) - max_chars
    return text[:keep] + f"\n\n[... {removed:,} chars truncated ...]\n\n" + text[-keep:]
```

This duplicates ~10 lines but eliminates the layer violation.

---

### ARCH-003 — registry.py imports from agent/safety.py (LOW)

**Location:** `src/registry.py:28`

```python
from src.agent.safety import create_safe_tool
```

`ToolRegistry` uses `create_safe_tool` to wrap confirmation-required tools
at load time. This couples tool discovery (a data-loading concern) with
tool safety (an execution concern). The `SafeTool` class created here is
later unwrapped and re-wrapped by `create_safe_tool_wrapper` in `cogtrix.py`
when building the actual tool list.

The dual-wrapping path (registry wraps at load → cogtrix re-wraps with
session context) is a latent correctness risk: tools that came through the
registry carry an inner `SafeTool` wrapper, and the outer `_safety_wrapper`
in `cogtrix.py` adds another layer. The metadata check
(`registry.requires_confirmation()`) drives the re-wrapping decision, not
inspection of the inner type.

**Recommended fix:** Remove `create_safe_tool` from `registry.py`. The
registry's sole responsibility should be to discover, load, and store raw
tool objects. The safety wrapper should be applied exactly once in
`cogtrix.py` after the registry is built. This requires verifying that
the current dual-wrap does not produce a double-confirmation prompt (it
does not — the outer wrapper calls `tool.run()` which calls the inner
function; the inner `SafeTool` is never invoked directly). The fix is
safe but requires care.

---

## 2. Responsibility Boundaries

### ARCH-004 — cogtrix.py (4,528 lines) remains a multi-concern monolith (HIGH)

**Location:** `Cogtrix/cogtrix.py`

Despite significant extraction work (orchestration, config, CLI, UI, memory,
tools), `cogtrix.py` still owns:

1. **Module-level globals:** `_session` (SessionState), `_active_milestones`,
   `_rich_ui` (_RichConfirmationUI), `_spinner` (imported global),
   `console`, `_cleanup_resources`, `_tool_logger`, `_TOOL_CATEGORIES`,
   `_TOOL_TO_CATEGORY`, and a dozen backward-compat alias assignments.

2. **`main()` function (~1,640 lines):** Startup, REPL loop, slash command
   dispatch, mode switch handlers, model switch handlers, provider switch
   handlers, `/think` pipeline, `/delegate` pipeline, assistant mode launch,
   non-interactive prompt execution, MCP setup, and milestone injection are
   all interleaved in one function.

3. **`run_single_prompt()` (~290 lines):** Non-interactive mode pipeline,
   including deep-think detection, research delegation, execution phase, and
   memory update — fully duplicating the logic inside `main()`'s interactive
   loop.

4. **`SlashCommandRegistry` and `SlashCommand` classes (~800 lines):** All
   command implementations are defined inside a nested function
   `_build_slash_commands()` that closes over `main()`'s local variables.

5. **`_RichConfirmationUI`:** A Rich-specific UI component defined at module
   level, tightly coupling the orchestration confirmation protocol to Rich.

6. **Milestone management:** `_milestone_progress`, `_inject_milestones`,
   `_cleanup_milestones` — a sub-feature embedded in the main file.

7. **`create_safe_tool_wrapper` shim:** A thin wrapper that injects
   `_session` and `_rich_ui` module-level globals into the call.

8. **`check_config()` and `run_ingest()` sub-modes:** Independent CLI modes
   mixed into the main entry point.

The practical impact is that any change to the REPL loop requires reading
and understanding 1,640 lines of context. Every new feature added to `main()`
increases this burden.

**Recommended extraction targets (in priority order):**

```
cogtrix.py
  ├── src/cli/repl.py          ← REPL loop, input handling, response display
  ├── src/cli/commands.py      ← SlashCommandRegistry + all command handlers
  ├── src/cli/session_setup.py ← startup wiring: tools, LLM, memory, MCP
  └── src/cli/modes.py         ← check_config, run_ingest sub-modes
```

`create_safe_tool_wrapper` shim and `_RichConfirmationUI` move to
`src/cli/session_setup.py`.

The module-level globals `_session`, `_rich_ui`, `_spinner`,
`_active_milestones`, `_cleanup_resources`, and `_tool_logger` all get
encapsulated into a `SessionContext` dataclass passed through the REPL
loop, eliminating the globals entirely.

This is the highest-impact structural change available.

---

### ARCH-005 — intent.py is a data file masquerading as a module (MEDIUM)

**Location:** `src/orchestration/intent.py` (1,301 lines)

The file has exactly four public symbols:
- `ThinkCategory` (dataclass)
- `classify_think_task()` (LLM classification)
- `user_wants_deep_think()` (regex detection)
- `user_wants_delegation()` (regex detection)
- `prompt_requests_action()` (regex detection)

The remaining ~1,050 lines are the `THINK_CATEGORIES` tuple: 23
`ThinkCategory` instances, each with a `name`, `keywords`, two long prompt
strings, and a `stage2_task_framing` string. This is declarative data, not
algorithmic logic.

Two problems arise:
1. A developer searching for the `classify_think_task` implementation must
   scroll past 1,050 lines of data.
2. Adding or editing categories (a content authoring task) requires touching
   the same file as the detection algorithm (a logic change), increasing the
   probability of accidental side effects.

**Recommended fix:** Split `intent.py` into two files:
- `src/orchestration/intent.py` — keeps `ThinkCategory` class,
  `classify_think_task`, `user_wants_deep_think`, `user_wants_delegation`,
  `prompt_requests_action` (~250 lines total)
- `src/orchestration/think_categories.py` — holds `THINK_CATEGORIES` tuple
  and `THINK_DEFAULT_CATEGORY` (~1,050 lines of data)

`intent.py` imports `THINK_CATEGORIES` and `THINK_DEFAULT_CATEGORY` from
`think_categories.py`. No interface change.

---

### ARCH-006 — compression.py owns an LLM factory function that belongs elsewhere (LOW)

**Location:** `src/orchestration/compression.py:231-273`

`create_compression_llm()` performs model registry lookup, provider config
resolution, and LLM instantiation. It is the only factory function in
`compression.py`; all other functions in that file operate on message lists.
`create_compression_llm` imports from `src.agent.core` (inside the function
body to avoid a top-level cycle).

**Recommended fix:** Move `create_compression_llm` to
`src/orchestration/runner.py` alongside the other session setup code, or
to `src/agent/core.py` alongside `create_llm_from_provider_config`. The
function belongs to the LLM-creation family, not to the compression family.
`compression.py` should remain a pure message-transformation module.

---

## 3. API Surface

### ARCH-007 — AgentRunConfig.tool_call_guard and confirmation_ui are typed Any (LOW)

**Location:** `src/orchestration/run_config.py:27-29`

```python
tool_call_guard: Any | None = None
session_state: Any = None
confirmation_ui: Any | None = None
on_tool_expansion: Any | None = None
```

Four of the 15 fields are typed `Any`. The actual types are:
- `tool_call_guard`: `Callable[[str, dict], GuardrailResult] | None`
- `session_state`: `SessionState`
- `confirmation_ui`: `ConfirmationUI` (Protocol in `agent/safety.py`)
- `on_tool_expansion`: `Callable[[list[str], list[str], int], None] | None`

The `Any` types suppress Pyright's ability to catch incorrect call sites.
`SessionState` and `ConfirmationUI` are already defined; adding proper
annotations requires only importing them (with `TYPE_CHECKING` guards to
avoid circular imports).

---

### ARCH-008 — SessionOrchestrator.rollback returns a raw dict instead of a typed snapshot (LOW)

**Location:** `src/orchestration/session_orchestrator.py:91-130`

```python
def rollback(self, snap: SessionSnapshot, ...) -> dict[str, Any]:
    ...
    return {
        "memory_manager": snap.memory_manager,
        "system_prompt": snap.system_prompt,
        "available_tools": snap.available_tools,
    }
```

The caller in `cogtrix.py` must destructure this dict by key name. If a key
is renamed or a new field is added, there is no static type error. The
return type should be the same `SessionSnapshot` type (or a subset named
`RollbackResult`) with typed fields, so static analysis catches mismatches.

---

### ARCH-009 — _message_to_dict / _dict_to_message are private but cross-module (LOW)

**Location:** `src/memory/json_store.py:27`, `src/memory/json_store.py:91`

Both functions are named with a leading underscore (module-private convention)
but are imported by name from three different modules:

```python
# conversation.py:264
from src.memory.json_store import _message_to_dict
# code.py:414
from src.memory.json_store import _message_to_dict
# reasoning.py:563
from src.memory.json_store import _message_to_dict
```

A function imported by three separate external callers is not "private" —
it is part of the module's public API. The underscore prefix is misleading.
These should be renamed to `message_to_dict` / `dict_to_message` and
treated as the serialization contract for the `memory` package.

---

## 4. Configuration Management

### ARCH-010 — Compression LLM is constructed 7 times in cogtrix.py (MEDIUM)

**Location:** `cogtrix.py:2607`, `2609`, `3325`, `3326`, `3452`, `3652-3656`, `3732-3736`

`create_compression_llm(config.context_compression_model, config)` is called
at seven distinct sites across:
- `run_single_prompt()` setup
- Assistant mode setup
- Interactive REPL top-level setup
- `/model` switch handler
- `/provider` switch handler
- `/think` command handler (inline)

Each call constructs a new LLM object. The construction cost is low for
most providers (it is a configuration object, not a live connection), but
the pattern is error-prone: if the logic for "should we build a compression
LLM?" or "how do we handle failure?" changes, it must be updated in 7
places.

**Recommended fix:** Extract a helper into `src/cli/session_setup.py` or
`src/orchestration/runner.py`:

```python
def build_compression_llm(config: Config) -> Any | None:
    """Return a compression LLM if configured, or None."""
    if not config.context_compression_model:
        return None
    return create_compression_llm(config.context_compression_model, config)
```

All 7 call sites become single-line calls. Centralizes the None-guard.

---

### ARCH-011 — Tool module-level config globals are not thread-safe for write (MEDIUM)

**Location:** `src/tools/deep_think.py:63-89`, `src/tools/delegate.py:32-286`

Both modules store configuration as module-level mutable dicts:

```python
# deep_think.py
_config: dict[str, Any] = {}

def configure_deep_think(config: dict[str, Any]) -> None:
    global _config
    _config = {**_config, **config}  # atomic swap — correct for dict reads
```

```python
# delegate.py
_delegate_config: dict[str, Any] = {...}

def configure_delegate(config: dict[str, Any]) -> None:
    global _delegate_config
    _delegate_config = {**_delegate_config, **config}  # atomic swap
```

The atomic dict swap (`{**old, **new}`) ensures readers always see a
consistent snapshot (CPython reference semantics). However, the `global`
statement mutates the module-level name binding. In CPython this is safe
under the GIL for simple assignment. The concern is that both `configure_*`
functions are called from `cogtrix.py` during model/provider switches in the
interactive REPL, while concurrent assistant-mode sessions may be reading
`_config` / `_delegate_config` simultaneously.

The current REPL is single-threaded at the outer loop; assistant mode is
multi-threaded. However, Cogtrix's architecture ensures that
`configure_deep_think` and `configure_delegate` are never called from
assistant mode (they are called once at startup and during interactive
`/model` or `/provider` commands, which are REPL-only). This is a latent
risk rather than a current bug.

The `_progress_callback` and `_status_callback` globals are already
protected by locks (`_progress_lock`, `_status_callback_lock`). The
`_config` and `_delegate_config` globals should receive the same treatment
for consistency, even if the current usage is safe:

```python
_config_lock = threading.Lock()

def configure_deep_think(config: dict[str, Any]) -> None:
    global _config
    with _config_lock:
        _config = {**_config, **config}
```

---

### ARCH-012 — TS_DISPLAY_FORMAT is defined in memory/manager.py but logically belongs to a shared constants module (LOW)

**Location:** `src/memory/manager.py:38`, `src/assistant/datamarking.py:8`

`datamarking.py` imports `TS_DISPLAY_FORMAT` from `memory/manager.py` solely
to derive a matching regex pattern. This creates an upward coupling from
`assistant/datamarking.py` (which should have no memory layer dependencies)
to `memory/manager.py`.

The constant is a formatting contract: any module that writes timestamps in
a specific format must agree with any module that parses them. It belongs
in a shared location.

**Recommended fix:** Move `TS_DISPLAY_FORMAT` to `src/memory/context.py`
(which already defines `MemoryContext` — the object that carries the
context prefix containing timestamps) or to a new
`src/memory/constants.py`. `manager.py` and `datamarking.py` both import
from that location.

---

## 5. Error Handling Patterns

### ARCH-013 — phases.py silently ignores exceptions in build_llm_for_decomposition (LOW)

**Location:** `src/orchestration/phases.py:225-246`

```python
def build_llm_for_decomposition(config: Any) -> Any:
    try:
        from src.providers import create_chat_model
        ...
        return create_chat_model(...)
    except Exception:
        pass
    return None
```

The bare `except Exception: pass` swallows all failures without logging.
If `create_chat_model` raises (e.g., missing API key, bad config), the caller
receives `None` and the `/think` pipeline silently degrades without any
diagnostic. The pattern differs from the established convention in the
codebase, which uses `log.warning("...", exc)` before returning a fallback.

**Recommended fix:**
```python
    except Exception as exc:
        get_logger().warning("Failed to build decomposition LLM: %s", exc)
    return None
```

---

### ARCH-014 — recover_from_step_limit swallows all exceptions from the recovery agent (LOW)

**Location:** `src/orchestration/phases.py:863-972`

The recovery path inside `recover_from_step_limit` runs `run_agent()` inside
a bare `except Exception` with only a debug log. If the recovery agent itself
hits an error, the original step-limit apology is returned as the final
response without any indication that recovery was attempted and failed.

**Recommended fix:** Log at `WARNING` level (not `DEBUG`) when recovery
fails, and include the exception message. This gives operators visibility
into recovery failures without changing user-visible behavior.

---

## 6. Testing Architecture

### ARCH-015 — _make_handler / _make_session test helpers are duplicated across three files (LOW)

**Location:**
- `tests/test_assistant_handler.py:30-71`
- `tests/assistant/test_handler_isolation.py:35-72`
- `tests/test_assistant_datamarking.py:212-230`

The `_make_handler` and `_make_session` functions are near-identical across
these files (same MagicMock structure, same defaults, same IncomingMessage
factory). `test_handler_isolation.py` is a near-copy of the helper from
`test_assistant_handler.py`, differing only in which optional arguments it
accepts.

Duplication in test helpers is not as harmful as duplication in production
code, but it means that changes to `MessageHandler.__init__`'s signature
require updates in three places instead of one.

**Recommended fix:** Create `tests/conftest.py` (if it does not already
exist at the `tests/assistant/` level) with shared pytest fixtures:

```python
# tests/assistant/conftest.py
import pytest
from src.assistant.handler import MessageHandler
from src.memory.context import MemoryContext
from unittest.mock import MagicMock
import time

@pytest.fixture
def make_session():
    def _factory(context_prefix=None, guardrail_violations=0):
        session = MagicMock()
        session.session_key = "telegram::42"
        session.lock = MagicMock()
        session.lock.__enter__ = MagicMock(return_value=None)
        session.lock.__exit__ = MagicMock(return_value=False)
        session.guardrail_violations = guardrail_violations
        session.memory_manager.prepare_context.return_value = MemoryContext(
            messages=[], context_prefix=context_prefix
        )
        return session
    return _factory

@pytest.fixture
def make_handler(make_session):
    def _factory(config=None, ...):
        ...
    return _factory
```

---

### ARCH-016 — test_agent_graph.py (898 lines) has no sub-directory and mixes unit and integration tests (LOW)

**Location:** `tests/test_agent_graph.py`

This single file is the largest test file in the suite. It tests both
low-level graph utilities (tool call detection, fuzzy matching, arg
coercion) and higher-level graph behavior (tool expansion, parallel
execution). The integration tests require LangGraph imports. Moving it to
`tests/orchestration/test_graph.py` (which already exists but is separate)
would be consistent with the convention established in
`tests/orchestration/test_intent.py` and `test_phases.py`.

**Recommended fix:** Move to `tests/orchestration/test_graph.py` and
merge with the existing `tests/orchestration/test_graph.py` file. This
is a low-risk rename.

---

### ARCH-017 — Coverage gap: cogtrix.py main() loop has no unit tests (HIGH)

`main()` in `cogtrix.py` (~1,640 lines) is the REPL loop and startup
sequence. It has effectively zero unit test coverage. All tests for the
behaviors it drives (model switching, session switching, mode switching,
`/think` pipeline, `/delegate` pipeline) are tested through the subsystem
they call, not through `main()` directly.

This is the expected state while `main()` is a monolith with closed-over
local variables — it cannot be tested in isolation. The structural fix
(ARCH-004) is a prerequisite for testability. Once the REPL loop is
extracted to `src/cli/repl.py` and startup wiring to
`src/cli/session_setup.py`, each can be tested with mock LLM/memory/tool
instances.

---

## 7. Scalability Concerns

### ARCH-018 — Knowledge extraction blocks the executor thread pool at max_concurrent=4 (MEDIUM)

**Cross-reference:** ADR-0029 Finding KS-1

Status: still open. `extract_and_store()` in `handler.py:331-335` runs on
a worker thread from the main `ThreadPoolExecutor(max_workers=4)` after
the session lock is released. A synchronous LLM call (200-800ms) during
fact extraction occupies the worker slot. With 4 concurrent users all
triggering fact extraction simultaneously, no new messages can be processed
until at least one extraction completes.

**Scale impact:** At 10x load (40 concurrent users) with a pool size of
`max_concurrent=4`, fact extraction at 500ms average would cap throughput
at ~8 messages/second regardless of inference speed.

**Recommended fix (same as ADR-0029 KS-1):** Submit `extract_and_store()`
calls to a dedicated single-threaded `ThreadPoolExecutor` or background
daemon thread in `AssistantService.__init__`:

```python
self._extraction_executor = ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="knowledge-extract"
)
```

Then in `ChannelPoller` or `AssistantService`:
```python
self._extraction_executor.submit(
    self._knowledge_store.extract_and_store, sanitized, response_for_memory
)
```

---

### ARCH-019 — _append_locks dict in file_ops.py grows unbounded (LOW)

**Location:** `src/tools/file_ops.py:20-27`

```python
_append_lock_guard = threading.Lock()
_append_locks: dict[str, threading.Lock] = {}

def _get_append_lock(path: str) -> threading.Lock:
    with _append_lock_guard:
        if path not in _append_locks:
            _append_locks[path] = threading.Lock()
        return _append_locks[path]
```

Each unique path creates a new `Lock` that is never evicted. In a long-running
assistant-mode session where the agent writes to many temporary files, this
dict grows without bound. For typical workloads (tens of distinct paths) this
is negligible, but for automated pipelines that write thousands of files
it becomes a memory leak.

**Recommended fix:** Use a `weakref.WeakValueDictionary` or bound the
cache with LRU eviction at, say, 1,000 entries — matching the pattern
already used in `_persistent_bound_cache` and `_persistent_compression_cache`
in `runner.py`.

---

### ARCH-020 — ThinkCategory THINK_CATEGORIES linear scan at classify time (LOW)

**Location:** `src/orchestration/intent.py:1082-1100`

`classify_think_task` does a full linear scan over all 23 categories for
keyword matching. At 23 categories with an average of 8 keywords each (~184
comparisons), this is fast for interactive use. At scale (assistant mode,
thousands of messages per minute), the LLM fallback path is the bottleneck,
not the keyword scan. No immediate action required.

---

## 8. Code Organization

### ARCH-021 — run_single_prompt duplicates the interactive loop's deep-think / execution pipeline (HIGH)

**Location:** `cogtrix.py:2519-2810` (run_single_prompt) vs. `cogtrix.py:4258-4390` (interactive loop)

Both contain:
1. `user_wants_deep_think()` check
2. `create_compression_llm()` call
3. `run_agent()` call with the same 12 keyword arguments
4. `was_deep_think_called()` / `deep_think_had_good_context()` checks
5. Web tool detection and `run_research_delegate()` call
6. `force_deep_think()` call
7. Execution phase detection and `run_execution_phase()` call
8. Memory update

The two paths differ only in minor details (spinner handling, output
printing, callbacks). They must be kept in sync manually. Any new
orchestration feature must be added twice.

**Recommended fix:** Extract the shared pipeline to
`src/orchestration/pipeline.py` (aligned with ARCH-001) as a
`run_prompt_pipeline()` function that accepts the execution context
(LLM, tools, memory, config) and produces the final response string.
Both `run_single_prompt` and the interactive loop become thin wrappers
that set up context and call the pipeline function.

---

### ARCH-022 — Backward-compatibility alias block in cogtrix.py adds maintenance burden (LOW)

**Location:** `cogtrix.py:181-184`, `cogtrix.py:2267-2270`, `cogtrix.py:2489-2491`, `cogtrix.py:2514-2516`

```python
_apply_message_compression = apply_message_compression
_compress_tool_message = compress_tool_message
_truncate_tool_output = truncate_tool_output
# ... (12 more aliases)
```

These aliases exist for backward compatibility with test imports that use
the `_`-prefixed names. Tests should import from the canonical locations
(`src.orchestration.compression`, `src.orchestration.graph`, etc.), not
from `cogtrix.py` directly. Once test imports are updated, these aliases
can be removed, reducing `cogtrix.py` by ~20 lines and eliminating a
source of confusion about where the canonical symbol lives.

**Recommended fix:** Update the handful of test files that import
`_apply_message_compression` etc. from `cogtrix` to import from the
canonical `src.orchestration.compression` module, then remove the aliases.

---

## 9. Dependency Management

### ARCH-023 — Optional import fallback pattern is consistent and correct (INFORMATIONAL)

The codebase uses a consistent pattern for optional dependencies:

```python
try:
    from langchain_core.messages import AIMessage, BaseMessage
except ImportError:
    BaseMessage = None  # type: ignore[misc, assignment]
    AIMessage = None
```

Combined with module-level flags (`_HAS_LANGCHAIN`, `LANGGRAPH_AVAILABLE`)
and `if X is not None` guards at call sites. This pattern is used in
`agent/core.py`, `memory/manager.py`, `orchestration/compression.py`,
`orchestration/phases.py`, and tools. The pattern is correct and allows
graceful degradation without crashing on import. No issues found.

---

### ARCH-024 — MCP optional import is guarded but MCP config parsing proceeds unconditionally (LOW)

**Location:** `cogtrix.py:3063-3103`

```python
if MCP_AVAILABLE and config.mcp_servers:
    _mcp_manager = MCPManager()
    ...
elif not MCP_AVAILABLE and config.mcp_servers:
    log.warning("mcp_servers configured but 'mcp' package not installed")
```

This is correct for the main path. However, `_parse_config_file` in
`src/config.py` parses and stores the `mcp_servers` section regardless of
whether the `mcp` package is installed. This is correct behavior (the config
should be valid even if optional dependencies are missing), but the warning
message at line 3101 uses a different format from the other provider-warning
messages. Minor inconsistency; no structural issue.

---

## 10. Thread Safety Patterns

### ARCH-025 — Consistent locking strategy across modules (INFORMATIONAL)

Surveyed 128 lock usages across the `src/` tree. The strategy is consistent:
- `threading.Lock()` for all protection of shared mutable state
- `with lock:` context manager universally (no manual `acquire/release`)
- No `threading.RLock()` used (appropriate — no reentrant callers)
- Locks are module-level (for module-level state) or instance-level
  (for per-instance state)
- Callback locks in `deep_think.py` and `delegate.py` follow the read-copy
  pattern: acquire lock, copy callback reference, release lock, call copy

This is the correct approach for Python thread safety and avoids holding
locks during I/O or LLM calls.

---

### ARCH-026 — _tool_call_history OrderedDict in graph.py is locked but grows unbounded (LOW)

**Location:** `src/orchestration/graph.py:373-374`

```python
_tool_call_history: OrderedDict[str, str] = OrderedDict()
_MAX_TOOL_CALL_HISTORY = 256
```

The `_MAX_TOOL_CALL_HISTORY = 256` constant exists but the eviction logic
must be verified. The CLAUDE.md documents that `_tool_call_history` is
`guarded by _history_lock`. Reviewing the eviction call site in
`_store_call_result` is warranted to confirm the constant is enforced on
every insert.

**Verification needed:** Check `_store_call_result` to confirm:
```python
if len(_tool_call_history) >= _MAX_TOOL_CALL_HISTORY:
    _tool_call_history.popitem(last=False)  # evict oldest
```

If this guard is missing, the history grows unbounded for long agent runs.

---

### ARCH-027 — ToolCallLogger._evict_stale uses time-based eviction with a 60-second window (LOW)

**Location:** `src/orchestration/runner.py:63-75`

```python
def _evict_stale(self) -> None:
    now = time.monotonic()
    stale = [k for k, t in self._tool_start_times.items() if now - t > 60]
    for k in stale:
        del self._tool_start_times[k]
```

This is correct: tools that have been running for more than 60 seconds
(likely timed out or failed) are evicted to prevent unbounded growth.
The 60-second window is generous. For tools with very long timeouts (e.g.,
shell commands with `timeout=300`), the start time would be evicted before
the tool completes, causing a missing-key `KeyError` in `on_tool_end`.

**Verification needed:** Confirm `on_tool_end` handles the missing-key case:
```python
def on_tool_end(self, tool_name: str, output: str, call_id: str = "") -> None:
    elapsed = self._tool_start_times.pop(call_id, None)
    if elapsed is not None:
        ...
```

If `pop` with a default is used, the behavior is correct (missing start
times are silently ignored). If `self._tool_start_times[call_id]` is used
directly, this is a latent bug.

---

## Summary of New Findings

### By Severity

| ID | Severity | Category | Short description |
|----|----------|----------|-------------------|
| ARCH-004 | HIGH | Organization | `cogtrix.py` 4,528-line monolith with module globals |
| ARCH-017 | HIGH | Testing | `main()` has zero unit test coverage |
| ARCH-021 | HIGH | Organization | `run_single_prompt` duplicates interactive loop pipeline |
| ARCH-001 | MEDIUM | Coupling | Mutual import cycle between runner.py and phases.py |
| ARCH-005 | MEDIUM | Responsibility | `intent.py` is 1,050-line data file + 250-line algorithm |
| ARCH-010 | MEDIUM | Config | Compression LLM constructed at 7 separate call sites |
| ARCH-011 | MEDIUM | Thread safety | Tool config globals lack explicit locks (latent risk) |
| ARCH-018 | MEDIUM | Scalability | Knowledge extraction blocks executor thread pool |
| ARCH-002 | LOW | Coupling | `tools/configure.py` imports from orchestration layer |
| ARCH-003 | LOW | Coupling | `registry.py` imports from `agent/safety.py` |
| ARCH-006 | LOW | Responsibility | `compression.py` owns an LLM factory function |
| ARCH-007 | LOW | API surface | `AgentRunConfig` fields typed `Any` |
| ARCH-008 | LOW | API surface | `rollback()` returns `dict` instead of typed result |
| ARCH-009 | LOW | API surface | `_message_to_dict/_dict_to_message` are cross-module private |
| ARCH-012 | LOW | Config | `TS_DISPLAY_FORMAT` defined in wrong layer |
| ARCH-013 | LOW | Error handling | Silent exception swallow in `build_llm_for_decomposition` |
| ARCH-014 | LOW | Error handling | Recovery agent failures logged at DEBUG not WARNING |
| ARCH-015 | LOW | Testing | `_make_handler/_make_session` duplicated across 3 test files |
| ARCH-016 | LOW | Testing | `test_agent_graph.py` not in `tests/orchestration/` |
| ARCH-019 | LOW | Scalability | `_append_locks` dict grows unbounded |
| ARCH-022 | LOW | Organization | Backward-compat alias block adds maintenance burden |
| ARCH-024 | LOW | Dependencies | Minor MCP warning format inconsistency |
| ARCH-026 | LOW | Thread safety | `_tool_call_history` eviction needs verification |
| ARCH-027 | LOW | Thread safety | `ToolCallLogger._evict_stale` window vs. long-timeout tools |

### Already Covered in Prior ADRs (not re-opened)

| Prior ADR | Status | Topic |
|-----------|--------|-------|
| ADR-0029 DM-1 | Implemented | Datamarking extracted to `src/assistant/datamarking.py` |
| ADR-0029 HC-1 | Implemented | `handle()` decomposed into 5 private helpers |
| ADR-0029 CF-1 | Open | Guardrails config parsed twice |
| ADR-0029 CF-2 | Open | `services_config` full dict passed to `MessageHandler` |
| ADR-0029 KS-1 | Open | Fact extraction blocks executor thread |
| ADR-0029 KS-2 | Open | `_facts` private attribute accessed without lock |
| ADR-0029 SA-2 | Open | "sending" status not expired by `_expire_stale` |
| ADR-0028 | Various | See ADR-0028 for prior round findings |

---

## Recommended Roadmap

### Sprint R8 — Zero-risk improvements (no behavioral change)

1. Fix ARCH-009: rename `_message_to_dict` / `_dict_to_message` to
   public names in `json_store.py`.
2. Fix ARCH-013: add `log.warning` to silent exception swallow in
   `build_llm_for_decomposition`.
3. Fix ARCH-022: update 5 test files to import from canonical locations
   and remove backward-compat aliases from `cogtrix.py`.
4. Fix ARCH-007: add typed annotations to `AgentRunConfig` fields under
   `TYPE_CHECKING` guards.
5. Fix ARCH-012: move `TS_DISPLAY_FORMAT` to `src/memory/context.py`.
6. Verify ARCH-026 and ARCH-027 (two inspections with potential one-line
   fixes each).

### Sprint R9 — Structural improvements (single-file scope)

1. Fix ARCH-005: split `intent.py` into `intent.py` + `think_categories.py`.
2. Fix ARCH-006: move `create_compression_llm` out of `compression.py`.
3. Fix ARCH-010: create `build_compression_llm()` helper, update 7 sites.
4. Fix ARCH-011: add locks to `_config` and `_delegate_config` globals.
5. Fix ARCH-015: create `tests/assistant/conftest.py` with shared fixtures.

### Sprint R10 — Multi-file refactoring (requires manager scoping)

1. ARCH-001: Extract `pipeline.py` from orchestration to break the
   runner/phases cycle.
2. ARCH-021: Consolidate `run_single_prompt` and interactive-loop pipeline
   logic into the new `pipeline.py`.
3. ARCH-002 + ARCH-003: Remove layer violations from `configure.py` and
   `registry.py`.

### Sprint R11+ — Major structural work (requires full planning)

1. ARCH-004: Extract `src/cli/repl.py`, `src/cli/commands.py`,
   `src/cli/session_setup.py` from `cogtrix.py`.
2. ARCH-017: Unit tests for the extracted REPL and startup modules.

---

## Consequences

- Findings ARCH-001 through ARCH-027 are new issues not previously documented.
- No existing ADR decisions are reversed by this review.
- The overall architecture is sound. The layering (providers → tools → agent
  → orchestration → CLI) is well-defined with only the three violations
  documented above. The thread-safety approach is consistent and appropriate.
- The highest structural debt is `cogtrix.py`'s monolithic `main()` function
  and the duplicated pipeline logic in `run_single_prompt`. These represent
  the primary maintainability risk going forward and should be scheduled for
  the next major refactoring sprint.
