# ADR-0016: Architectural Review — February 2026

## Status

Accepted (standing review record)

## Context

A comprehensive architectural review was conducted against the Cogtrix codebase at
the `feature/32-separate-models-from-providers` branch. The tool activation workflow
had recently undergone heavy refactoring (ADR-0015). This review examined all other
areas: `cogtrix.py`, `src/orchestration/`, `src/agent/`, `src/memory/`,
`src/providers/`, `src/tools/`, and `src/assistant/`.

---

## Findings

### 1. `cogtrix.py` — Still the Ambient State Owner (HIGH IMPACT)

`cogtrix.py` is 4,257 lines. Despite significant extraction work, it remains the
process-level owner of four categories of ambient state that bleed into library
modules:

**A. `_session` (SessionState) is accessed directly from slash-command handlers**

The slash command handlers — `_cmd_tools`, `_cmd_approve`, etc. — reference the
module-level `_session` object by name through closures over the module global,
rather than receiving it as an argument or through the `SlashCommandRegistry`
context object. This means `SlashCommandRegistry` (which is otherwise a clean
standalone class) silently depends on the `cogtrix.py` process state being in scope.

Specifically:
- `_cmd_tools` at line 698 calls `_session.denials.discard(...)` directly
- `_cmd_approve` at line 1145 toggles `_session.no_confirm`
- `_tool_status_tag` at line 1427 reads `_session.denials`, `_session.loaded_tools`, `_session.no_confirm`

`_session` is passed nowhere — it is captured implicitly. `SlashCommandRegistry`
cannot be tested in isolation or reused without the full `cogtrix.py` module loading.

**B. `_rich_ui` and `_spinner` are process singletons without injection points**

`_RichConfirmationUI` at line 313 calls `_spinner.pause()` / `_spinner.resume()`
directly, creating a hidden dependency on `src/ui/spinner._spinner`. The
`create_safe_tool_wrapper` in `cogtrix.py` hard-codes `ui=_rich_ui` at line 2471.
This is the last survivor of the pattern ADR-0011 documented — the spinner coupling
was removed from `process_tools` but reintroduced one level up in the entry point.

**C. `_TokenAccumulator` and `_format_stats_line` live in `cogtrix.py`**

These are display-layer concerns but carry callback logic. They are instantiated at
lines 2553 and 4016 inside `run_single_prompt` and the interactive loop respectively.
They have no natural test surface because they are not importable from a stable path.

**D. `preserve_tables_for_markdown` is in `src/orchestration/phases.py`**

This is a pure rendering utility — it knows nothing about orchestration phases,
messages, or the agent pipeline. Its only callers are in `cogtrix.py`. It belongs
in `src/ui/` or `src/cli/`.

---

### 2. `SlashCommandRegistry` — Context Object Pattern is Half-Done (MEDIUM)

`SlashCommandRegistry` holds context references (`config`, `memory_manager`,
`registry`, `approvals`, `available_tools`, `system_prompt`, `mcp_manager`) that
are set by `main()` before the loop starts. This is a reasonable pattern but:

- The registry also relies on `_session` being a module global (see above).
- `SessionOrchestrator.rollback()` mutates the registry's own attributes
  (`sc.system_prompt`, `sc.memory_manager`, `sc.available_tools`) at lines 120-124
  in `session_orchestrator.py`, creating bidirectional coupling between the
  orchestrator and the registry's internal state.

The `SessionOrchestrator` is described in its docstring as "does not perform the
switches itself — it only captures and restores state. All switch logic stays in
`cogtrix.py`." But by mutating `slash_cmds_ref` it is performing a switch on the
registry, contradicting its stated responsibility.

---

### 3. `src/orchestration/graph.py` — `process_tools` Node Complexity (MEDIUM)

`build_agent_graph` returns a compiled LangGraph `StateGraph`. The `process_tools`
closure is 335 lines (lines 319-653). It handles six distinct concerns in one
function body:

1. Tool call dispatch (known tools)
2. Tool call guard evaluation (two separate call sites — lines 350-369 and 441-460)
3. Auto-expansion of unknown tools from the available pool
4. `request_tools` explicit add/remove management
5. Request-tools no-op circuit breaker
6. Tool release back to available pool with original unwrapping

The guard check is **duplicated**: once for known tools (line 350) and again for
auto-expanded tools (line 441) with identical logic. This duplication will diverge
over time.

The closure-over-mutable-lists pattern (`active_tools_list`, `available_tools`) is
intentional and documented, but it makes the function impossible to unit-test
without constructing a full graph.

---

### 4. `src/orchestration/phases.py` — Mixed Responsibilities (MEDIUM)

`phases.py` (894 lines) hosts functions from three distinct domains:

- **Pipeline coordination**: `run_execution_phase`, `run_research_delegate`,
  `force_deep_think`, `force_delegation`, `was_deep_think_called`,
  `agent_performed_writes`, etc.
- **Rendering utility**: `preserve_tables_for_markdown` (pure string transformation)
- **Message analysis utilities**: `extract_turn_messages`, `extract_fetched_urls`,
  `collect_tool_outputs`, `agent_used_web_tools`

The message-analysis utilities are stateless and have no orchestration dependencies.
They would be more appropriately placed in a `src/orchestration/message_utils.py`
module, or alongside the graph message types.

`force_deep_think` imports from `src/tools/deep_think` and
`force_delegation` imports from `src/tools/delegate`. Both call into tool
implementations directly, bypassing the tool invocation machinery. This creates
a tight coupling between the orchestration layer and tool internals, specifically
the private `_create_llm`, `_delegate_tools`, `_resolve_defaults`, and
`_resolve_model_alias` names from `delegate.py`.

---

### 5. `src/tools/delegate.py` and `src/tools/deep_think.py` — Module-Level Mutable Config (HIGH)

Both tools use module-level mutable dicts/lists as runtime configuration:

```python
# delegate.py
_delegate_config: dict[str, Any] = {...}
_delegate_tools: list[Any] = []

# deep_think.py
_config: dict[str, Any] = {}
_progress_callback: Callable[[str], None] | None = None
```

These are set via `configure_delegate(config)` / `configure_deep_think(config)` and
`set_delegate_tools()` calls from `cogtrix.py` at startup. This is a
process-global singleton pattern: two concurrent assistant-mode sessions that use
different providers would share the same `_delegate_config`. The research delegate
pipeline in `phases.py` also reads `_delegate_tools` directly (line 448).

The correct pattern is a `DelegateConfig` and `DeepThinkConfig` dataclass passed at
invocation time (or injected at construction time into a class). The module-level
approach was necessary as a quick solution when these were standalone tools but it
has not been upgraded as the architecture matured.

---

### 6. `src/agent/core.py` — Two Separate Agent Builders (LOW-MEDIUM)

`core.py` exports both `build_agent_executor` (ReAct via `create_react_agent`)
and the infrastructure for the custom `build_agent_graph` (which lives in
`graph.py`). `build_agent_executor` is marked with legacy comments but is still
called from `src/tools/delegate.py` line 748 for delegate sub-agents:

```python
response_text = _run_delegate_agent(llm, research_prompt, "", delegate_tools)
```

`_run_delegate_agent` uses the LangGraph ReAct prebuilt (via `build_agent_executor`)
whereas the main agent uses the custom graph. This means delegates do not benefit
from the phantom-call recovery, tool-expansion, or compression that the main agent
has. This is an acceptable trade-off for lightweight delegates but should be made
explicit rather than accidental.

The `AgentRunner` protocol in `core.py` (line 624) mirrors the full signature of
`run_agent` in `runner.py`, including all the keyword arguments. If `run_agent`'s
signature evolves, the protocol must be kept in sync manually. The `AgentRunConfig`
dataclass partially solves this but the protocol has not been updated to use it as
the primary parameter.

---

### 7. `src/memory/manager.py` — `_ERROR_PREFIXES` Coupling (LOW-MEDIUM)

`_ERROR_PREFIXES` (line 66 of `manager.py`) is a tuple of Markdown-formatted error
string prefixes that `_is_bad_ai_content()` uses to avoid persisting error responses
to history. These strings are the exact output of `format_agent_error()` in
`runner.py`. There is a semantic dependency: if `format_agent_error` changes its
output format, `_ERROR_PREFIXES` must be updated manually. This is not enforced by
any contract.

`phases.py` references this dependency explicitly in comments at lines 766 and 887
("deliberately avoids _ERROR_PREFIXES so that _is_valid_response() returns True"),
which confirms the coupling is understood but not structurally enforced.

The fix is to expose a predicate function from `runner.py` rather than having
`manager.py` match against hardcoded strings — or to canonicalize error responses
so they can be detected by type rather than string content.

---

### 8. `src/orchestration/runner.py` — `run_agent` Parameter Count (LOW-MEDIUM)

`run_agent` has 22 parameters (lines 408-432), most of which are individually
optional, with the `AgentRunConfig` dataclass as the preferred bundled form. The
function still accepts individual kwargs for backward-compatibility (the "fallback
when config is None" path). This produces a misleading interface: callers that omit
`config=` and pass individual kwargs will work, but callers that pass `config=` plus
individual kwargs will have the config values win (the individual kwargs are
silently ignored once `config` is set).

The backward-compat shim should be deprecated and removed with a one-release
migration window so the public surface is `run_agent(user_input, history, registry,
approvals, *, config, ...)`.

---

### 9. `src/memory/` — Hierarchy is Correct, One Internal Concern (LOW)

The memory system is architecturally sound:
- `BaseMemoryStore` (ABC for persistence)
- `BaseMemoryManager` (ABC for memory strategy)
- `MemoryFactory` (registry + factory)
- `ConversationMemoryManager`, `CodeMemoryManager`, `ReasoningMemoryManager` (modes)

The sole concern is that `BaseMemoryManager._hybrid_meta_path` (line 200) builds a
file path by calling `getattr(self.store, "base_path", Path("data/history"))`. This
is a duck-type probe into the concrete store class — specifically
`JsonFileMemoryStore` — rather than a declared interface method on `BaseMemoryStore`.
If a different store implementation doesn't expose `base_path`, the hybrid meta
silently defaults to the hardcoded `data/history/` path, which could silently
co-locate files from multiple store backends.

---

### 10. `src/providers/` — Clean, Extensible (PASS)

The provider registry is well-structured. `_MODULES` dict dispatch, lazy
`importlib.import_module`, `CHAT_AVAILABLE` / `EMBEDDINGS_AVAILABLE` flags per
module, and dual factory functions (`create_chat_model` / `create_chat_model_from_config`)
are all clean patterns. Adding a new provider requires only one module plus one
`_MODULES` entry.

The `num_ctx` gating (only passed for Ollama) and `max_tokens` kwarg aliasing
(`num_predict` / `max_output_tokens`) live correctly in `create_chat_model` rather
than in caller code.

---

### 11. `src/assistant/` — Guardrail Pipeline is Well-Designed (PASS with one note)

The `GuardrailPipeline` composition is clean. Guards are independent, fail-open,
and ordered correctly. `ViolationTracker` persists to disk correctly.

One note: `AssistantService.__init__` receives `available_tools` and `active_tools`
as `dict` / `list` but these are the **same objects** that were constructed in
`main()` and are still referenced there. If the service modifies them (which it does
through agent execution), the `main()` caller's references are silently mutated.
This is the same shared-mutable-reference pattern that was documented in ADR-0009
for the memory background thread. In assistant mode there is no `main()` loop to
observe these mutations, so the impact is low, but it would become problematic if
assistant mode and interactive mode were ever co-resident in the same process.

---

## Prioritized Improvement Backlog

| Priority | Finding | Effort | Impact |
|----------|---------|--------|--------|
| 1 | Extract `_TokenAccumulator` + `_format_stats_line` to `src/cli/stats.py` | S | Test coverage for token display; removes CLI logic from entry point |
| 2 | Move `_session` reference out of slash-command handlers — pass `SessionState` as an explicit argument through `SlashCommandRegistry` context object | M | `SlashCommandRegistry` becomes independently testable |
| 3 | Deduplicate tool-guard check in `process_tools` — extract `_run_guarded_tool(call, tool, guard)` helper | S | Eliminates ~20-line duplication; single place to change guard semantics |
| 4 | Replace module-level `_delegate_config` / `_delegate_tools` in `delegate.py` with a `DelegateRuntime` dataclass injected at call time | L | Enables per-session delegate config; eliminates shared mutable singleton; prerequisite for safe multi-session assistant mode |
| 5 | Move `preserve_tables_for_markdown` from `src/orchestration/phases.py` to `src/ui/markdown.py` (new file) or `src/cli/` | XS | Correct layering; phases.py does not own rendering |
| 6 | Extract stateless message-analysis helpers (`extract_fetched_urls`, `collect_tool_outputs`, `extract_turn_messages`, `agent_used_web_tools`) from `phases.py` into `src/orchestration/message_utils.py` | S | Reduces phases.py from 894 to ~600 lines; improves testability of message analysis |
| 7 | Deprecate individual-kwarg path in `run_agent`; require `config=AgentRunConfig(...)` | S | Eliminates misleading dual-path interface; reducing signature from 22 to ~8 params |
| 8 | Add `hybrid_meta_path(session_id)` as a declared method on `BaseMemoryStore` so `BaseMemoryManager` does not duck-probe for `base_path` | S | Completes the storage abstraction; prevents silent path co-location |
| 9 | Expose an `is_error_response(text: str) -> bool` predicate from `runner.py` (wrapping `_ERROR_PREFIXES`) and import it in `manager.py` instead of duplicating the prefix list | XS | Eliminates the silent format-coupling between runner and memory |
| 10 | Update `AgentRunner` protocol to accept `config: AgentRunConfig` as its primary parameter, deprecating the keyword-argument sprawl | S | Protocol and implementation stay in sync; protocol-based injection becomes practical |
| 11 | Clarify `force_delegation` and `force_deep_think` dependency on tool internals — either promote `_create_llm` / `_delegate_tools` to a stable `DelegateRuntime` API (see item 4) or move the force-* functions into the tools package | M | Eliminates orchestration-to-tool-internals coupling |
| 12 | Clarify that delegate sub-agents use the prebuilt ReAct graph (no phantom recovery or compression) in a code comment and CLAUDE.md note | XS | Prevents future confusion when debugging delegate failures |

Effort key: XS = <30 min, S = 1-3 hours, M = half-day, L = 1-2 days.

---

## Decision

No structural reversals are warranted. The extraction work completed through
ADR-0008 to ADR-0015 is directionally correct and should continue along the
priority order above.

Items 1-3 and 5-6 are refinements within the existing module structure and carry
no API-break risk. Items 4 and 7-10 require cross-module coordination and should
be scoped as discrete sprint tasks.

## Consequences

- Items 1-6 and 9 can be implemented by `developer` independently in any order.
- Item 4 (DelegateRuntime) must be designed by `ai_designer` first because the
  delegate tool's prompt strategy and tool-set selection are intertwined with its
  runtime config.
- Item 7 (run_agent signature) requires a deprecation notice in CLAUDE.md and
  updating all call sites (`run_single_prompt`, `run_execution_phase`,
  `AssistantService`).
- Items 8 and 10 require touching `BaseMemoryStore` and the `AgentRunner` protocol
  respectively — both are defined in stable locations and have no external consumers
  outside this codebase.
