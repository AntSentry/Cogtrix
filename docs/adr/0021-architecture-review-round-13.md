# ADR-0021: Architecture Review — Round 13

**Date:** 2026-02-27
**Status:** Informational
**Author:** architect (Claude Sonnet 4.6)

---

## Context

This is the thirteenth cross-cutting architecture review of the Cogtrix codebase.
Previous rounds identified ARCH-001 through ARCH-112 (documented in ADR-0016 through
ADR-0020) and PERF findings up to PERF-114.

This round:
1. Verifies the three targeted Round 12 fixes.
2. Performs a deep-dive on five previously unexplored areas.
3. Identifies new architecture findings ARCH-200 through ARCH-214.
4. Identifies new performance findings PERF-200 through PERF-203.

Files read: `src/tools/delegate.py`, `src/orchestration/graph.py`,
`src/orchestration/compression.py`, `src/orchestration/runner.py`,
`src/orchestration/phases.py` (header), `src/orchestration/session_orchestrator.py`,
`src/agent/core.py`, `src/tools/configure.py`, `src/mcp_client.py`,
`src/memory/manager.py`, `cogtrix.py` (targeted sections), `tests/` (structure survey).

---

## Section 1: Round 12 Fix Verification

### 1A — `threading.local()` for `_delegate_tools` — CORRECT with one residual note

**Fix assessed.** `delegate.py` replaced the module-level `_delegate_tools` list with
`_delegate_tools_tls: threading.local` and `set_delegate_tools()` now writes
`_delegate_tools_tls.tools = merged` (line 105). `_get_delegate_tools()` reads
`getattr(_delegate_tools_tls, "tools", [])`.

**Correctness in ThreadPoolExecutor context.** The concern raised was that thread pools
reuse threads, causing stale TLS values to persist into the next task. The fix is
correct because `configure_delegate_tools()` is called inside the `process_tools`
graph node (graph.py:620) before any delegate tool invocation occurs. Both the set and
the get happen synchronously on the same thread within a single `process_tools`
execution — no interleaving is possible. Thread reuse does not cause a problem because
the TLS value is overwritten at the start of each `process_tools` call.

**Residual concern (documented, not a regression).** `_delegate_config` is still a
module-level dict (not per-thread). Two concurrent assistant-mode sessions configured
with different providers share one `_delegate_config`. This was the pre-existing
concern identified in ADR-0016; the R12 fix addressed the tools list only.

**Verdict:** The TLS fix is correct. The `_delegate_config` global is a pre-existing,
separate issue (now ARCH-200 below).

---

### 1B — `_sys_msg` pre-creation in `graph.py` — CONDITIONALLY SAFE with a latent hazard

**Fix assessed.** `graph.py:266` pre-creates `_sys_msg = SystemMessage(content=system_prompt)`
once during `build_agent_graph()`. `call_model` prepends it to every invocation:
`full_messages = [_sys_msg] + list(state["messages"])`.

**LangChain mutability check.** `SystemMessage` is a Pydantic v1/v2 model with
`frozen=False`. Direct attribute assignment (`msg.content = "new"`) succeeds at
runtime. LangChain does NOT enforce immutability.

**Is the hazard real?** Within the current graph implementation, `_sys_msg` is never
mutated. `apply_message_compression` returns a new list and creates new `ToolMessage`
objects for compressed messages; non-compressed messages (including `_sys_msg`) are
re-appended by reference but never written to. No code path inside `call_model`,
`process_tools`, or `handle_phantom` modifies any message in-place. The hazard is
therefore latent: a future contributor who calls `_sys_msg.content = ...` inside the
graph would silently corrupt the system prompt for all subsequent calls.

**Verdict:** The optimization is safe today. Recommend adding a comment at the definition
site warning that `_sys_msg` must not be mutated after construction. The stronger fix
would be a copy-on-read (`SystemMessage(content=system_prompt)` inside `call_model`),
but the single-object overhead is negligible and the current approach is correct.

---

### 1C — Compression for-loop replacement — SEMANTICALLY IDENTICAL, CORRECT

**Fix assessed.** The former concurrent `ThreadPoolExecutor` compression was replaced with
a sequential `for i in list(eligible): idx, compressed = _compress_one(i)` loop
(compression.py:175-180).

**Semantic equivalence.** Each `_compress_one(i)` call reads from `eligible[idx]` (a
local tuple) and writes to `compressed_results[idx]` and `compression_cache[tcid]`.
No iteration reads a result written by another iteration. The sequential version
produces identical output to the parallel version because each compression is
independent. The `compression_cache` dict write is now sequential (race-free by
construction).

**Verdict:** The replacement is semantically equivalent. Correct.

---

## Section 2: New Architecture Findings

### ARCH-200 — `_delegate_config` is a module-level global shared across all concurrent sessions (Medium)

**Concern.** `delegate.py:32-42` declares `_delegate_config` as a process-global dict.
In assistant mode, multiple concurrent sessions can originate from different users, and
in theory from different provider configurations. `configure_delegate()` (called from
`configure_delegate_tool()` in `cogtrix.py`) overwrites `_delegate_config` globally.
If two sessions attempt to switch providers simultaneously, or if the main thread
configures while a worker thread reads, a torn configuration is possible.

In practice, `configure_delegate()` is called only at startup and on `/provider` and
`/model` switches (both of which are interactive, single-threaded operations). Assistant
mode calls `configure_delegate_tool()` at startup only, then runs. The risk window is
narrow. However, there is no lock protecting reads of `_delegate_config` during
delegation execution.

**Impact.** Low in the current single-provider-per-process architecture. If a future
feature allows per-session provider override, this becomes a correctness bug.

**Recommendation.** Add `_delegate_config` to the same TLS pattern as `_delegate_tools`,
or pass provider configuration as an argument to `delegate_task()` directly rather than
reading from a module-level global at call time.

**Files:** `Cogtrix/src/tools/delegate.py` (line 32)

---

### ARCH-201 — No API-level retry logic for 429/500 errors — silent pass-through (Medium)

**Concern.** `runner.py:format_agent_error()` recognizes `RateLimitError` (429) and
`InternalServerError` (500) and returns user-friendly error strings. However, there is
NO automatic retry logic: when a 429 or 500 occurs, `run_agent()` catches the exception
at line 587 (`except Exception as e: return format_agent_error(e)`), formats it, and
returns the error string to the user. The agent turn ends immediately.

Neither the provider modules (`src/providers/`) nor LangChain's default configuration
inject exponential back-off or retry. A transient API outage fails the entire user turn.

**Impact.** Medium for interactive mode: users must re-type their input after a transient
429. High for assistant mode: the message is lost with no retry queued. The user-facing
message "Please wait a moment and try again" is accurate but requires the user to
re-send.

**Recommendation.** Add optional retry with exponential back-off directly in `run_agent()`
for the narrow class of retriable errors (429, 503, network timeouts). The standard
`tenacity` library (already a transitive dependency through LangChain) can wrap the
`graph.stream()` call. A simple initial policy: 3 retries with 2-4-8s delays, covering
common rate-limit windows. Non-retriable errors (401, 400, 404) should pass through
immediately.

**This requires coordination with `ai_designer` on retry semantics for in-progress
tool calls** (if tools have already run, retrying the LLM call from scratch re-runs them).
The safe approach is to retry only on the initial LLM invocation, before any tool calls.

**Files:** `Cogtrix/src/orchestration/runner.py` (line 552)

---

### ARCH-202 — MCP server death mid-request fails gracefully but permanently (Low-Medium)

**Concern.** When an MCP server dies during a tool call, `mcp_client.py:call_tool()`
at line 473 catches the exception and returns `f"Error: {exc}"`. The tool call returns
an error string, which the LLM sees as a ToolMessage containing an error. The agent
typically tries again or gives up.

The MCP connection is not automatically restarted. The `_connections[server_name]`
entry remains in the manager (the `MCPConnection` object survives), but the underlying
session (`conn._session`) is dead. Subsequent calls to the same tool will also fail
with connection errors until `/mcp restart` is invoked manually or the process restarts.

**Dead-session detection.** There is no health check or keep-alive for MCP connections.
The `MCPConnection.close()` method (line 232) only cleans up on explicit call. No
background thread monitors connection liveness.

**Impact.** An MCP server that crashes mid-session silently degrades: all tools from
that server return errors, but no automatic recovery occurs. In assistant mode, the
degradation is permanent until the process restarts.

**Recommendation.** On `call_tool()` failure, attempt one automatic reconnect:
```python
except Exception as exc:
    if "connection" in str(exc).lower():
        # Attempt single reconnect
        try:
            self._run(conn.connect(), timeout=cfg.timeout)
            return self._run(conn.call_tool(...), timeout=timeout)
        except Exception:
            pass
    return f"Error: {exc}"
```
This is a best-effort reconnect and should not retry on logic errors (e.g., tool not
found). Distinguish connection errors from application errors by exception type.

**Files:** `Cogtrix/src/mcp_client.py` (line 472)

---

### ARCH-203 — Memory background thread failure is silent beyond a single `log.warning` (Low)

**Concern.** `_run_slow_path()` (manager.py:335) wraps the entire body in a broad
`except Exception as exc: log.warning("Background memory update failed: %s", exc)`.
If summarization or vector embedding fails, the failure is logged at `WARNING` level
and the thread exits. The caller (main thread) has no way to detect the failure:
`join_background()` returns normally (the thread finished), and `_bg_thread` is not
cleared after the exception path.

**Secondary effect.** The failed background thread leaves `_bg_thread` pointing to a
dead thread. The next call to `_should_start_background()` checks
`self._bg_thread is not None and self._bg_thread.is_alive()` — `is_alive()` returns
False for a dead thread, so a new background thread will be started. This is correct
behavior. However, the caller has no feedback that the previous summarization failed,
so summaries silently stop accumulating without any visible degradation to the user.

**Impact.** Low for interactive mode (summarization failure is benign — the agent still
works, just without hybrid memory). Medium for long assistant-mode conversations where
memory accumulation failure means context degrades over time.

**Recommendation.** Track summarization failures with a counter and surface them in
`/info` output. A simple `self._bg_failure_count: int = 0` field incremented on
`except Exception` in `_run_slow_path()` allows `/cmd_info` to display
`"Memory summarization: N failures"` when non-zero. No behavioral change needed.

**Files:** `Cogtrix/src/memory/manager.py` (line 367)

---

### ARCH-204 — `/provider` and `/model` switches do not reconfigure `compression_llm` (Low-Medium)

**Concern.** When the user runs `/model` or `/provider`, `cogtrix.py` creates a new
`llm` via `create_llm_from_provider_config()` and calls `configure_delegate_tool()` and
`configure_deep_think_tool()`. However, `compression_llm` (the optional dedicated LLM
for context compression, created at line 3350 in `main()`) is never updated. It
continues to use the old provider/model until the process restarts.

If the user switches from `anthropic/claude-sonnet-4-5` to `ollama/qwen3:8b`, the
compression LLM remains on Anthropic (using the Anthropic API key). If the session had
configured `context_compression_model: "fast-ollama"`, the alias still resolves to the
old provider's fast model.

**Impact.** Low when the compression LLM is `None` (falls back to the main LLM, which
does get updated). Medium when a dedicated compression model is configured: the stale
`compression_llm` will fail if the original provider's API key is revoked, or produce
subtly different compression outputs after a provider switch.

**Recommendation.** After a successful model/provider switch, recreate `compression_llm`
if `config.context_compression_model` is set:
```python
if config.context_compression_model:
    compression_llm = create_compression_llm(config.context_compression_model, config)
```
This should be placed after `llm = new_llm` at both the `/model` and `/provider` switch
paths in `main()`.

**Files:** `Cogtrix/cogtrix.py` (approximately lines 3530, 3600)

---

### ARCH-205 — Message reference aliasing: `_sys_msg` appears in the graph state indirectly (Low)

**Concern.** In `call_model`, the statement `full_messages = [_sys_msg] + list(state["messages"])`
creates a new list but the first element is the same object as `_sys_msg`. This list is
then passed to `apply_message_compression()`. The compression function returns a new
list; the first element of that new list is still `_sys_msg` (since SystemMessage is never
a ToolMessage and never gets compressed). The final `full_messages` list passed to
`model.invoke()` contains a direct reference to `_sys_msg`.

If LangChain's `invoke()` internally mutates the message objects (e.g., to attach
`id` fields or `response_metadata`), `_sys_msg` would be mutated in place. Testing
confirms LangChain does not mutate message inputs during inference — it creates new
AIMessage objects for responses.

**Impact.** Negligible under current LangChain behavior. If a future LangChain version
begins annotating input messages in-place (which is an implementation detail, not a
contract guarantee), `_sys_msg` would accumulate mutations across calls.

**Recommendation.** Treat this as a documentation issue rather than a code change. Add a
comment near `_sys_msg = SystemMessage(content=system_prompt)` stating that the object
is passed by reference to each LLM invocation and must not be mutated.

**Files:** `Cogtrix/src/orchestration/graph.py` (line 266)

---

### ARCH-206 — `cogtrix.py` `main()` is 1,535 lines — largest single function in the codebase (Medium)

**Concern.** `main()` (cogtrix.py:2792) spans 1,535 lines and handles:
- Configuration loading and validation
- LLM, memory, and tool initialization
- `/model`, `/provider`, `/mode`, `/session` hot-switching logic (each ~60-100 lines)
- The main REPL loop (`while True:` at line 3353)
- Non-interactive (single-prompt) path delegation at line 4149
- Startup assistant-mode delegation at line 4290

This is the highest concentration of responsibilities in the codebase. Each switch path
(model, provider, mode, session) contains duplicated patterns: snapshot → try → create-new
→ commit → except → rollback. These four paths are structurally identical but not shared.

**Specific extraction candidates (no circular dependency risk):**

1. **Initialization block (lines 2877-3305):** LLM creation, memory setup, tool loading,
   MCP wiring, and slash command setup. Extract to `_initialize_session(config, args) ->
   SessionResources` (a simple dataclass holding `llm`, `memory_manager`, `tools`,
   `available_tools`, `registry`, `slash_cmds`, etc.). This makes the session startup
   testable in isolation.

2. **Switch handlers (lines 3396-3650+):** The four switch paths (`switch_mode:`,
   `switch_model:`, `switch_provider:`, `switch_session:`) share the snapshot/try/rollback
   pattern managed by `SessionOrchestrator`. Each could be extracted to a private
   function `_handle_mode_switch(...)`, `_handle_model_switch(...)`, etc. with a clear
   signature. These functions would live in `cogtrix.py` (not in `src/`) since they
   depend on `main()`'s local variables — but extracting them makes `main()` a
   dispatcher rather than an implementor.

3. **REPL dispatch block (lines 3353-4140):** The `while True:` loop body contains input
   reading, paste mode, shell shortcut, slash-command dispatch, deep-think detection, and
   agent invocation. This could be extracted to `_handle_input(user_input, context) ->
   str | None` where `context` is a dataclass holding all session state needed by the
   loop body.

**Impact.** High for maintainability. `main()` at 1,535 lines makes it impossible to
test individual behaviors (switch handlers, REPL dispatch) in isolation. Any new feature
that touches the REPL loop must navigate 1,500 lines to find the right insertion point.

**Recommendation.** As a first step, extract the four switch handlers to named private
functions in `cogtrix.py`. This is a pure refactor (no behavioral change, no new
modules) and reduces `main()` by ~400 lines with zero new import dependencies. A second
step would extract `_initialize_session()` to make startup testable.

**Files:** `Cogtrix/cogtrix.py` (lines 2792-4326)

---

### ARCH-207 — `SlashCommandRegistry` is an 832-line class in `cogtrix.py` — should be a package (Low-Medium)

**Concern.** `SlashCommandRegistry` (cogtrix.py:540-1372) spans 832 lines and contains:
- The registry and dispatch infrastructure (`SlashCommand` dataclass, `register`,
  `_resolve`, `dispatch` — ~75 lines)
- 18 static command handler methods (`_cmd_*` — ~700 lines)
- Two helper render functions (`_help_rich`, `_help_plain`, `_tools_rich`,
  `_tools_plain`, `_info_rich` — ~250 lines extracted at lines 1503-1762)

The handlers depend on the REPL's live state (`self.memory_manager`, `self.llm`,
`self.config`, `self.system_prompt`, `self.available_tools`). These are set as instance
attributes by `main()` after constructing the registry (cogtrix.py:3306-3316). This
pattern couples the registry tightly to `main()`'s mutable state.

**Extraction option.** Move `SlashCommandRegistry` to `src/cli/commands.py`, replacing
the direct attribute access with an explicit context object (a dataclass holding all
live state references). The handlers become methods on the context or standalone
functions called with the context. This separates the command dispatch mechanism
(reusable, testable) from the live REPL state (passed explicitly).

**Impact.** Low-Medium. No bugs result from the current structure. The concern is
testability: none of the 18 command handlers have unit tests because they depend on
`main()`'s wired-up state.

**Recommendation.** Define a `SessionContext` dataclass in `src/cli/commands.py`
holding all live references (`config`, `llm`, `memory_manager`, `registry`, etc.).
Move `SlashCommandRegistry` and all command handlers there. `main()` creates a
`SessionContext` and passes it to the registry. Each command handler receives the
context explicitly.

This is a medium-effort refactor and should be sequenced after the ARCH-206 extraction.

**Files:** `Cogtrix/cogtrix.py` (lines 522-1372)

---

### ARCH-208 — `_TOOL_CATEGORIES` dict in `cogtrix.py` is a UI concern living in the wrong layer (Low)

**Concern.** `cogtrix.py:194-262` defines `_TOOL_CATEGORIES` (mapping tool names to
display categories) and `_TOOL_TO_CATEGORY` (the reverse lookup). These are pure UI
data used only by `_tools_rich()` and `_tools_plain()`. They have no business living in
the 4,300-line entry point.

**Impact.** Negligible functionally. When new tools are added, developers must find this
buried dict to add the display category — an unnecessary navigation cost.

**Recommendation.** Move `_TOOL_CATEGORIES` and `_TOOL_TO_CATEGORY` to
`src/cli/commands.py` (when that module is created per ARCH-207), or immediately to
a standalone `src/cli/tool_display.py`. The `/tools` command display functions should
live alongside this data.

**Files:** `Cogtrix/cogtrix.py` (lines 194-262)

---

### ARCH-209 — Dead shim aliases for runner functions in `cogtrix.py` (Low)

**Concern.** `cogtrix.py:265-272` creates alias bindings for functions imported from
`src/orchestration/runner`:

```python
_tool_logger = ToolCallLogger()     # NEW dead instance (ARCH-106 from R12)
_is_valid_response = is_valid_response
_format_agent_error = format_agent_error
_extract_ai_content = extract_ai_content
_has_phantom_tool_call = has_phantom_tool_call
_extract_response = extract_response
_build_tool_results_response = build_tool_results_response
_log_tool_calls_from_result = log_tool_calls_from_result
```

The shims exist because old code inside `cogtrix.py` used these names before the
functions were extracted to `runner.py`. The shims allow old call sites to keep working.
But `_is_valid_response`, `_format_agent_error`, `_extract_ai_content`,
`_has_phantom_tool_call`, `_extract_response`, `_build_tool_results_response`, and
`_log_tool_calls_from_result` could be replaced by direct calls to the public names
(`is_valid_response`, etc.) at the 3-4 call sites that use the `_`-prefixed versions.

**Impact.** Low. Shims are not harmful but add reader confusion: a developer seeing
`_is_valid_response(output)` at line 2742 will search for the definition and find it is
just an alias. Replacing the aliases with direct imports clarifies the import graph.

**Recommendation.** In `cogtrix.py`, replace all `_is_valid_response(...)` call sites
with `is_valid_response(...)` (and similarly for the other aliases), then delete lines
265-272 entirely. The `_tool_logger` dead instance (ARCH-106) should also be deleted.

**Files:** `Cogtrix/cogtrix.py` (lines 265-272)

---

### ARCH-210 — `run_agent()` rebuilds the graph on every call (Medium)

**Concern.** `runner.py:run_agent()` calls `build_agent_graph(config=config, ...)` on
every invocation (line 541). `build_agent_graph()` compiles a new LangGraph
`StateGraph` each time, including:
- Creating new closure variables (`phantom_count`, `expansion_count`, `call_count`,
  `_bound_cache`, `compression_cache`, etc.)
- Calling `graph.compile()`
- Creating a new `SystemMessage` object (ARCH-205 noted this pre-creation)

The LangGraph `compile()` step involves graph topology analysis and conditional edge
resolution. For a graph with 3 nodes, this is fast but non-trivial. In interactive mode,
`run_agent()` is called once per user turn, so the overhead is negligible compared to
LLM latency.

**In assistant mode**, however, `run_agent()` is called from inside `MessageHandler.handle()`
(handler.py), which processes each message concurrently. For a system handling 10
messages per second, `build_agent_graph()` is called 10 times per second.

**The real cost:** the `_bound_cache` (which avoids redundant `bind_tools()` calls) is
per-graph-instance and does not persist across turns. This means every new user turn
calls `llm.bind_tools(tool_list)` at least once (on the first `call_model` invocation
for the new graph instance), even if the tool set has not changed from the previous turn.

**Impact.** Medium. `bind_tools()` involves JSON schema generation for all active tools.
For 30+ active tools this is measurable serialization work on every turn.

**Recommendation.** Cache the compiled graph and `_bound_cache` at the session level.
The graph can be reused across turns as long as the tool set, system prompt, and LLM
reference do not change. `build_agent_graph()` accepts `config: AgentRunConfig` which
holds all session-constant parameters — a fingerprint of these (or a version counter
incremented on configuration changes) could serve as a cache key.

For assistant mode specifically, `MessageHandler` should build the graph once during
session initialization and pass it to `run_agent()` rather than letting `run_agent()`
rebuild it. This requires `run_agent()` to accept a pre-built graph as an optional
argument.

**Files:** `Cogtrix/src/orchestration/runner.py` (line 541),
`Cogtrix/src/orchestration/graph.py`

---

### ARCH-211 — No coverage for `runner.py` error formatting or `core.py` trimming (Medium)

**Concern.** A survey of `tests/` reveals the following untested critical paths:

| Module | Functions with NO tests |
|---|---|
| `src/orchestration/runner.py` | `format_agent_error()`, `extract_response()`, `build_tool_results_response()`, `has_phantom_tool_call()`, `is_valid_response()` |
| `src/agent/core.py` | `_trim_to_token_budget()`, `prepare_messages_with_context()`, `_estimate_msg_tokens()` |
| `src/orchestration/session_orchestrator.py` | `snapshot()`, `rollback()` (full round-trip) |
| `src/orchestration/compression.py` | `truncate_tool_output()`, `compress_tool_message()` |
| `cogtrix.py` | `/model`, `/provider`, `/mode`, `/session` switch handlers |

`format_agent_error()` handles 9 distinct error categories. None of them have tests.
This function is the primary user-facing error surface — a regression in any category
would produce wrong error messages silently.

`_trim_to_token_budget()` was the site of the O(n²) bug fixed in R11/R12. The fix
has no test coverage: there are no tests for the function's correctness, the orphan-strip
logic, or the 25%-reserve calculation.

**Impact.** High for reliability. Critical error-handling and context-management functions
have zero test coverage, making regressions in these paths invisible until they reach
production.

**Recommendation.** Add a `tests/orchestration/test_runner.py` covering:
- `format_agent_error()`: one test per error category (9 tests)
- `extract_response()`: empty result, AIMessage with content, ToolMessage only,
  reasoning content in `additional_kwargs`
- `has_phantom_tool_call()`: finish_reason=tool_calls with empty tool_calls, normal case

Add `tests/agent/test_core.py` covering:
- `_trim_to_token_budget()`: zero history, history that fits, history that must be trimmed,
  orphan ToolMessage stripping, system prompt overflow
- `prepare_messages_with_context()`: with/without context prefix, with/without trim

**Files:** Tests missing for `src/orchestration/runner.py`, `src/agent/core.py`,
`src/orchestration/session_orchestrator.py`

---

### ARCH-212 — No tests for `threading.local()` behavior in `delegate.py` (Low)

**Concern.** The R12 fix converted `_delegate_tools` from a module-level list to TLS.
The existing tests in `TestSetDelegateTools` (`tests/tools/test_delegate.py:726-820`)
call `set_delegate_tools()` from the test thread and then read `mod._delegate_tools`
(via `__getattr__`). These tests do NOT verify:

1. That TLS isolation works: setting tools in thread A does not affect thread B.
2. That the default (empty list) is returned for a thread that never called
   `set_delegate_tools()`.
3. That thread pool reuse does not cause cross-task contamination.

The tests also access `mod._delegate_tools` via the module `__getattr__` shim
(delegate.py:1229-1231), which calls `_get_delegate_tools()`. This reads from the
calling thread's TLS — correct in a single-threaded test, but the tests do not
exercise the multi-threaded case.

**Impact.** Low for the fix itself (the analysis in 1A confirms correctness). Medium
for confidence: if the TLS pattern is modified in the future, there are no tests to
catch regressions.

**Recommendation.** Add tests:
```python
def test_tls_isolation_across_threads():
    """Tools set in thread A must not be visible in thread B."""
    import threading
    thread_b_tools = []
    set_delegate_tools([some_tool])  # set on current thread

    def thread_b():
        # Thread B has never called set_delegate_tools
        thread_b_tools.extend(_get_delegate_tools())

    t = threading.Thread(target=thread_b)
    t.start(); t.join()
    assert thread_b_tools == []  # TLS isolation verified
```

**Files:** `Cogtrix/tests/tools/test_delegate.py`

---

### ARCH-213 — `session_orchestrator.py` uses `logging.getLogger` instead of `get_logger()` (Low)

**Concern.** `session_orchestrator.py:9` uses `log = logging.getLogger("cogtrix")`,
bypassing the `CogtrixLoggerAdapter` that attaches `request_id` context. This was
identified as part of the general pattern documented in ARCH-108 (R12), but
`session_orchestrator` is noteworthy because all session-switch events (model, provider,
mode switches) are logged through it, and these are the events most useful to correlate
with a specific interactive session.

**Impact.** Low. Same as ARCH-108.

**Recommendation.** Replace `log = logging.getLogger("cogtrix")` with
`from src.logging_config import get_logger` called per-function (the preferred pattern
for modules with sparse logging) or at module level.

**Files:** `Cogtrix/src/orchestration/session_orchestrator.py` (line 9)

---

### ARCH-214 — Message lifecycle: `result_messages.extend()` aliases live graph state (Low)

**Concern.** In `runner.py:run_agent()` at line 565:

```python
if result_messages is not None:
    result_messages.extend(result.get("messages", []))
```

`result["messages"]` is the final state from the LangGraph stream. These message objects
are the same Python objects that were added to the graph state via `add_messages` — they
are shared by reference with the graph state dict (`result`). The caller
(`cogtrix.py` and `phases.py`) receives `result_messages` containing aliased references
to graph-internal message objects.

If `phases.py` subsequently builds a new graph invocation using these messages as input
(e.g., `recover_from_step_limit` at line 848 uses `result.get("messages", ...)`),
and LangGraph's `add_messages` later mutates those message objects (e.g., assigning
`id` fields), the `result_messages` list in the caller would silently see those changes.

LangChain currently does not mutate message objects after creation (it creates new
objects for each LLM response). However, this is an undocumented contract. The aliasing
creates a hidden coupling between `runner.py` and the graph internals.

**Impact.** Low currently, latent going forward. The safe pattern is to shallow-copy
the messages before extending: `result_messages.extend(list(result.get("messages", [])))`.
Since the list is already created as a new list by `result.get(...)`, this is already
one level of copying (the list is a new object; the message objects are shared).
A deep copy would be too expensive. The safer fix is to document the alias.

**Recommendation.** Add a comment at `result_messages.extend(...)` noting that the
extended objects are aliases to graph state. Callers must not mutate these objects. If
callers need to modify messages (e.g., for research delegation), they should use
`copy.copy(msg)` before modifying.

**Files:** `Cogtrix/src/orchestration/runner.py` (line 565)

---

## Section 3: Performance Findings

### PERF-200 — `DEFAULT_SYSTEM_PROMPT` is approximately 905 tokens — reasonable but auditable (Informational)

**Measurement.** `DEFAULT_SYSTEM_PROMPT` in `src/agent/core.py` is 3,621 characters,
estimating ~905 tokens at 4 chars/token. The breakdown:

| Section | Approx tokens |
|---|---|
| Core Principles (5 bullets) | ~120 |
| Accuracy and Grounding (5 bullets) | ~140 |
| Forbidden Behaviors (4 bullets) | ~70 |
| Tools section (request_tools workflow) | ~130 |
| Search and Research Persistence | ~170 |
| Context Budget | ~120 |
| Total | ~750-950 |

**Token cost per call.** The system prompt is prepended to every `call_model` invocation
via `_sys_msg`. For a session with 6 LLM calls (1 main + 1 per tool expansion round),
the system prompt contributes ~5,400-5,700 prompt tokens. This is reasonable for models
with 32K+ context windows.

**Sections that could be trimmed.** The "Search and Research Persistence" section
(~170 tokens) is specific to web-research tasks and is unnecessary for file-only or
code-only sessions. In future, this section could be injected conditionally by the
memory mode (similar to `mode_additions`) rather than always included.

**Verdict.** The system prompt size is appropriate. No immediate action required.
Flag for the `ai_designer` to consider conditional section injection in a future sprint.

---

### PERF-201 — `request_tools` dynamic description rebuilds on every tool expansion round (Low)

**Concern.** Each time tools are activated or released, `process_tools` node (graph.py:610-618)
calls `create_request_tools_tool(available_tools, build_tool_catalog(available_tools), ...)`
to rebuild the `request_tools` StructuredTool with an updated catalog. This involves:
1. `build_tool_catalog()`: iterates `available_tools` to build `{name: description}` dict.
2. `create_request_tools_tool()`: builds a multiline string listing all available tools
   and their descriptions, creates a new Pydantic `RequestToolsInput` class, and
   calls `StructuredTool.from_function()`.
3. The new `request_tools` tool is appended to `active_tools_list`.
4. The `_bound_cache` fingerprint changes (because `request_tools` is a new object),
   invalidating the cached `bind_tools()` result.

For 50 available tools, step 2 produces a description string of ~50 lines × ~40 chars
= ~2,000 chars. This happens on every tool expansion (every time the agent calls
`request_tools`). In a session with 5 tool expansions, `StructuredTool.from_function()`
is called 5 times unnecessarily.

**Impact.** Low in absolute time (milliseconds per rebuild). The downstream cost is
larger: `bind_tools()` must re-serialize all tool schemas each time `request_tools` is
replaced, because the fingerprint changes. For 30 active tools, this is ~30 JSON schema
serializations per expansion.

**Recommendation.** Cache the `request_tools` description string and only rebuild when
`available_tools` keys change. The description is deterministic given the same
`available_tools` keys, so a fingerprint of `frozenset(available_tools.keys())` can
serve as a cache key. Alternatively, use a stable tool name/object identity
(same `StructuredTool` instance across rounds) and update only the function closure
by storing `available_tools` as a mutable reference rather than closing over the
snapshot at creation time.

**Files:** `Cogtrix/src/tools/configure.py` (line 424),
`Cogtrix/src/orchestration/graph.py` (line 610)

---

### PERF-202 — `_trim_to_token_budget` and compression may both process history (Informational)

**Concern.** Both `_trim_to_token_budget()` in `core.py` (called by
`prepare_messages_with_context()` at run_agent start) and `apply_message_compression()`
in `compression.py` (called inside `call_model` on every LLM invocation) operate on
the message list. Their behaviors are complementary but their interaction is implicit:

1. `_trim_to_token_budget` runs ONCE before the graph starts: drops oldest messages
   to fit within `max_context_tokens`.
2. `apply_message_compression` runs EVERY `call_model` cycle: compresses large
   ToolMessages that accumulate during the graph run.

They do not conflict because (2) operates on messages added during the graph run
(new ToolMessages), which (1) never saw. But a message that was nearly at the budget
after trimming can grow beyond the budget once tool outputs are added during the run —
at which point compression kicks in. This is the intended design.

**Potential overlap:** If a session has a very large conversation history (pre-trimming)
AND generates many large tool outputs within one run, both mechanisms activate in the
same turn. The total token savings from compression may not be sufficient to stay under
the context limit, leading to `BadRequestError` (context overflow). There is no
mechanism to detect this before the LLM call fails.

**Recommendation.** No immediate code change needed. Document the intended interaction
in CLAUDE.md ("trimming handles history; compression handles new tool outputs within a
run"). For the `BadRequestError` case, the existing error handler (runner.py:165-177)
already catches it and directs the user to `/clear` or a larger context model.

---

### PERF-203 — Total tool description tokens per LLM call: ~1,084 tokens (Informational)

**Measurement.** A scan of all `description=` fields across `src/tools/*.py` found 114
parameter descriptions totaling 4,336 chars (~1,084 tokens). This includes both
tool-level descriptions and parameter-level descriptions embedded in Pydantic field
annotations. These are serialized into the `tools` JSON sent with every LLM call that
has `bind_tools()` applied.

For a session with 30 active tools, a rough estimate:
- Tool descriptions: ~600 tokens
- Parameter descriptions: ~500 tokens
- Tool names, types, JSON schema structure overhead: ~400 tokens
- **Total `tools` payload: ~1,500 tokens per LLM call**

This is a fixed overhead per call independent of conversation length. It is well within
normal bounds for modern models.

**No action required.** Individual tool descriptions are concise (averaging 38 chars).
No description exceeds 90 chars. The system is well-optimized in this regard.

---

## Section 4: Summary Tables

### Architecture Findings

| ID | Concern | Severity | Action Required |
|---|---|---|---|
| ARCH-200 | `_delegate_config` module-level global shared across sessions | Low-Med | Document; fix if per-session providers needed |
| ARCH-201 | No retry logic for 429/500 API errors | Medium | Yes — add tenacity retry (coordinate with ai_designer) |
| ARCH-202 | MCP server death fails permanently — no auto-reconnect | Low-Med | Yes — add single reconnect attempt |
| ARCH-203 | Memory background thread failures silent beyond warning | Low | Yes — add failure counter, surface in /info |
| ARCH-204 | `compression_llm` not updated on /model or /provider switch | Low-Med | Yes — recreate after switch |
| ARCH-205 | `_sys_msg` reference aliasing — latent mutation hazard | Low | Add comment, no code change needed |
| ARCH-206 | `main()` is 1,535 lines — largest function, 4 duplicated switch patterns | Medium | Yes — extract switch handlers, then _initialize_session |
| ARCH-207 | `SlashCommandRegistry` (832 lines) embeds command logic in entry point | Low-Med | Yes — move to `src/cli/commands.py` |
| ARCH-208 | `_TOOL_CATEGORIES` is UI data in the wrong layer | Low | Yes — move alongside `/tools` display helpers |
| ARCH-209 | Dead shim aliases `_is_valid_response`, `_format_agent_error`, etc. in cogtrix.py | Low | Yes — replace with direct imports |
| ARCH-210 | Graph rebuilt (and `bind_tools()` re-run) on every `run_agent()` call | Medium | Yes — cache graph at session level in assistant mode |
| ARCH-211 | `runner.py`, `core.py`, `session_orchestrator.py` have no tests | Medium | Yes — add test_runner.py, test_core.py |
| ARCH-212 | TLS isolation not tested for `_delegate_tools` | Low | Yes — add multi-thread test |
| ARCH-213 | `session_orchestrator.py` bypasses `get_logger()` adapter | Low | Yes — use `get_logger()` (part of ARCH-108 sweep) |
| ARCH-214 | `result_messages.extend()` aliases live graph state | Low | Document; callers must not mutate |

### Performance Findings

| ID | Concern | Severity | Action Required |
|---|---|---|---|
| PERF-200 | System prompt ~905 tokens; Search section could be conditional | Informational | Note for ai_designer; no immediate action |
| PERF-201 | `request_tools` StructuredTool rebuilt + `bind_tools()` re-run on each tool expansion | Low | Yes — cache by available_tools fingerprint |
| PERF-202 | Trim + compression interaction is implicit but correct | Informational | Document in CLAUDE.md |
| PERF-203 | Tool descriptions total ~1,084 tokens per call — acceptable | Informational | No action needed |

---

## Section 5: Priority Order

**Immediate (correctness / reliability):**
1. **ARCH-201** — Add retry logic for 429/500 (user experience: failed turns on transient errors)
2. **ARCH-204** — Update `compression_llm` on model/provider switch (stale reference bug)
3. **ARCH-211** — Add test coverage for `runner.py` and `core.py` (regression safety net)

**Near-term (maintainability / assistant mode reliability):**
4. **ARCH-202** — MCP server auto-reconnect
5. **ARCH-203** — Memory failure counter in `/info`
6. **ARCH-210** — Cache compiled graph across turns in assistant mode
7. **ARCH-206** — Extract switch handlers from `main()` (prerequisite for testing)

**Cleanup (low risk, low effort):**
8. **ARCH-209** — Remove dead shim aliases
9. **ARCH-207 + ARCH-208** — Move `SlashCommandRegistry` and `_TOOL_CATEGORIES` to `src/cli/`
10. **ARCH-212** — Add TLS isolation test
11. **ARCH-213** — Standardize on `get_logger()` in `session_orchestrator.py`
12. **ARCH-205 + ARCH-214** — Add documentation comments (no code change)

**Deferred (pre-existing, documented):**
13. **ARCH-200** — `_delegate_config` global (only matters if per-session provider override added)

---

## R12 Carry-overs Still Open

The following R12 findings remain unresolved:
- **ARCH-100** — `record_message` dead API
- **ARCH-101** — `create_safe_tool_wrapper` shim falls back to `_session`
- **ARCH-102** — Double `join_background()` in save()
- **ARCH-103** — `_BLOCKED_RESPONSE` cross-module private import
- **ARCH-104** — `ModelConfig` raises `ValueError` vs `ConfigError`
- **ARCH-106** — Dead `_tool_logger` alias in `cogtrix.py`
- **ARCH-107** — Disk I/O inside `ViolationTracker` lock
- **ARCH-108** — Logging style inconsistency (20+ modules)
- **ARCH-110** — `phases.py` 929-line mixed responsibilities
- **ARCH-112** — `AgentRunConfig` uses `Any` throughout
