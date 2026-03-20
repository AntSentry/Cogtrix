# ADR-0019: Architecture Review — February 2026

**Date:** 2026-02-27
**Status:** Informational
**Author:** architect (Claude Sonnet 4.6)

---

## Context

A comprehensive cross-cutting architecture review of the Cogtrix codebase was
performed against the following areas:

1. Component boundaries and coupling
2. Data flow from user input to response
3. Session state management and thread safety
4. Tool system architecture
5. Memory system lifecycle
6. Error handling patterns
7. Scalability under long sessions

Files read in full: `cogtrix.py`, `src/config.py`, `src/orchestration/*.py`,
`src/agent/core.py`, `src/agent/safety.py`, `src/memory/manager.py`,
`src/tools/configure.py`, `src/providers/__init__.py`, `src/ui/spinner.py`,
`src/cli/escape_monitor.py`.

---

## Findings

### ARCH-001 — `_session` global in `cogtrix.py` leaks into module boundary (Medium)

**Concern.** `cogtrix.py` declares `_session = SessionState()` at module level
(line 320). The `create_safe_tool_wrapper` shim at line 2465 falls back to this
global when no `session_state` argument is supplied. `run_single_prompt` calls
`_session.reset_for_new_prompt()` directly. This makes the module-level global
an implicit singleton that assistant-mode callers bypass by passing their own
`SessionState`, but interactive-mode code reaches the global directly. The
global therefore has two lifetimes: "process-scoped" for interactive mode and
"per-call" for assistant mode, with no type-level enforcement of which is which.

**Impact.** The fallback path in `create_safe_tool_wrapper` (`session_state or _session`)
silently uses the global when a caller omits the argument. Any test that exercises
the shim without injecting a `SessionState` will pick up state from a previous
test. The `no_confirm` flag and `denials` set become shared across unrelated
invocations in the process lifetime.

**Recommendation.** Remove the fallback to the global `_session` inside
`create_safe_tool_wrapper` in `cogtrix.py`. Callers must always supply a
`SessionState` explicitly. The `cogtrix.py` shim should be updated to
always pass `session_state=_session` as a positional argument, making the
dependency explicit and the fallback path dead code. Then delete the fallback
line. This eliminates the hidden state channel.

---

### ARCH-002 — Module-level `_tool_logger` singleton in `runner.py` is shared across concurrent calls (Low-Medium)

**Concern.** `runner.py` creates a process-level `_tool_logger = ToolCallLogger()`
at line 67, and `log_tool_calls_from_result` reads from `_tool_logger`. This
singleton is also aliased as `_tool_logger = ToolCallLogger()` in `cogtrix.py`
line 264 (a *separate* instance — the alias name is the same but they are
distinct objects). The `ToolCallLogger._tool_start_times` dict is not
protected by a lock.

**Impact.** In assistant mode, the `ThreadPoolExecutor` runs multiple agent
calls concurrently. Each call invokes `log_tool_calls_from_result(result)`,
which in turn calls `_tool_logger.on_tool_start` / `on_tool_end`. Concurrent
writes to `_tool_start_times` without a lock are a data race. The impact is
limited to stale timer measurements and occasional `KeyError` in `pop`, not
data corruption, but the race is real on CPython where dict mutation is not
atomic under all patterns.

**Recommendation.** Add a `threading.Lock` to `ToolCallLogger._tool_start_times`
access, or (simpler) scope `ToolCallLogger` instances per `run_agent` call
rather than sharing a module-level singleton. The instance is cheap to create.

---

### ARCH-003 — `phases.py` imports a private module-level dict from a tool module (Medium)

**Concern.** `force_delegation` in `src/orchestration/phases.py` line 103 does:

```python
from src.tools.delegate import _delegate_config, delegate_parallel
```

`_delegate_config` is a leading-underscore module global that is part of
`delegate.py`'s internal state, not its public API. The orchestration layer
is reading tool-module internals directly.

**Impact.** This creates a coupling between `src/orchestration/` (which should
know nothing about specific tool implementations) and `src/tools/delegate.py`.
Any refactor of delegate config storage (e.g. moving it into a dataclass or
a `DelegateConfig` named object) breaks `phases.py` silently if the import
name changes.

**Recommendation.** Expose a public accessor in `delegate.py`, e.g.
`get_delegate_config() -> dict`. `phases.py` calls the accessor instead of
importing the private symbol. This contains the coupling to the public API
surface.

---

### ARCH-004 — `runner.py` imports from `src/memory/manager.py` private function (Low)

**Concern.** `is_valid_response` in `runner.py` line 82 does:

```python
from src.memory.manager import _is_bad_ai_content
```

`_is_bad_ai_content` is a leading-underscore module-private helper. The runner
(orchestration layer) depends on a private symbol in the memory layer to decide
whether a response is valid.

**Impact.** Layering violation: `src/orchestration/` should not have upward
dependencies into `src/memory/`. Any rename of `_is_bad_ai_content` silently
breaks `is_valid_response`. The `_ERROR_PREFIXES` constant is co-located in
`manager.py` but is equally relevant to the runner.

**Recommendation.** Move `_is_bad_ai_content` and `_ERROR_PREFIXES` to a
shared utility module, e.g. `src/agent/content_filter.py` or expose a public
`is_bad_response_content(text: str) -> bool` in `manager.py`'s `__all__`.
Both callers import from the same public location.

---

### ARCH-005 — `build_agent_graph` signature has 16 positional + keyword arguments with a dual-path compat layer (Medium)

**Concern.** `build_agent_graph` accepts both individual kwargs (legacy path)
and an `AgentRunConfig` object (preferred path). The function body has a 25-line
block that overlays config fields onto individual kwargs when `config is not None`.
This means the function has two effectively parallel calling conventions that
must both be maintained.

**Impact.** The dual-path makes it impossible to statically verify completeness.
If `AgentRunConfig` grows a new field, the overlay block must also be updated,
and a missing line silently uses the default kwarg value. `run_agent` does the
same construction-from-config-and-kwargs pattern. Combined, the two sites
duplicate the translation logic.

**Recommendation.** Declare a deprecation policy: the individual-kwarg path
should be removed after one release cycle. `build_agent_graph` should accept
only `AgentRunConfig`. `run_agent` is the only public entry point that needs
to accept both, and its existing adapter logic is sufficient. Once all callers
inside `src/` pass `AgentRunConfig`, the fallback in `build_agent_graph` can
be deleted and the function signature can shrink to `(config: AgentRunConfig,
registry, approvals, ...)`.

---

### ARCH-006 — `_TOOL_CATEGORIES` and `_TOOL_TO_CATEGORY` live in `cogtrix.py` (Low)

**Concern.** The `_TOOL_CATEGORIES` dict (lines 193–255 of `cogtrix.py`) and
its reverse lookup `_TOOL_TO_CATEGORY` are module-level structures in the entry
point. They are consumed exclusively by `_tools_rich`, `_tools_plain`, and
`_categorize_tools` — all UI-display functions. They reference tool names as
strings.

**Impact.** Any tool rename or addition requires editing both `src/tools/` and
`cogtrix.py`. The entry point is already 4 323 lines; tool categorization is a
display concern that does not belong there.

**Recommendation.** Move `_TOOL_CATEGORIES` to `src/cli/` (e.g. into
`src/cli/args.py` or a new `src/cli/tool_display.py`) alongside the display
functions that use it. `cogtrix.py` imports from there.

---

### ARCH-007 — `SessionOrchestrator` holds a direct reference to the `SlashCommandRegistry` mutable object (Low)

**Concern.** `SessionOrchestrator.__init__` accepts `slash_cmds_ref: Any`
and `rollback` mutates it directly:

```python
sc.system_prompt = snap.system_prompt
sc.memory_manager = snap.memory_manager
sc.available_tools = snap.available_tools
```

**Impact.** The orchestrator modifies the slash command registry's internal
fields. This is an inverted dependency — an orchestration class is reaching
into a CLI registry to update its state. The `slash_cmds_ref` parameter type
is `Any`, so there is no contract enforced at the type level. The result is
tight coupling between `src/orchestration/session_orchestrator.py` and
`cogtrix.py`'s internal `SlashCommandRegistry` structure.

**Recommendation.** Define a small `SessionStateHolder` protocol or dataclass
with only the three fields that `rollback` needs to update. `SlashCommandRegistry`
implements this protocol. This gives `SessionOrchestrator` a typed contract and
removes the dependency on a CLI-specific class.

---

### ARCH-008 — `compression.py` uses `ThreadPoolExecutor(max_workers=1)` but comments it as "future migration" (Low)

**Concern.** `apply_message_compression` (line 179) creates a
`ThreadPoolExecutor(max_workers=1)` and notes that LangChain LLM instances are
not thread-safe. The parallelism is zero — the executor runs each job in
sequence. The overhead of spawning the executor, wrapping the call in a
`lambda`, and using `pool.map` is incurred for every compression pass with no
concurrency benefit.

**Impact.** Minor performance overhead. More importantly, the comment "for
future migration" means this is intentionally incomplete code masquerading as
a working pattern. The lambda in `pool.map(lambda i: _compress_one(i), eligible)`
is also a Python anti-pattern (lambdas inside `map` calls are not picklable
and cannot be parallelised by `ProcessPoolExecutor` if the max_workers were
ever increased).

**Recommendation.** Replace the executor with a plain `for idx in eligible`
loop. When thread-safe LLM instances are available, reintroduce the executor
with `max_workers > 1` and remove the lambda by passing `_compress_one` directly
to `pool.map`.

---

### ARCH-009 — `process_tools` node in `graph.py` imports `create_safe_tool_wrapper` at call time (Low)

**Concern.** Inside the `process_tools` closure in `graph.py` line 329:

```python
from src.agent.safety import create_safe_tool_wrapper as _safe_wrap
```

This deferred import is repeated on every invocation of `process_tools` (i.e.
every tool call cycle). Python caches module imports, so the cost is a dict
lookup in `sys.modules` plus attribute resolution — not a module load.

**Impact.** Not a correctness issue, but it obscures the dependency: a reader
scanning the top of `graph.py` does not see that `safety` is an import. It
also defeats static analysis tools that track imports.

**Recommendation.** Move the import to the module level of `graph.py`.

---

### ARCH-010 — `TOOL_PRESETS` entries are all empty sets; the preset mechanism is a no-op for all current modes (Low)

**Concern.** `src/tools/configure.py` lines 392–396:

```python
TOOL_PRESETS: dict[str, set[str]] = {
    "reasoning": set(),
    "code": set(),
    "conversation": set(),
}
```

All three presets are empty. `apply_tool_preset` always puts every tool into
`available` and nothing into `active`. The `request_tools` meta-tool is
therefore always required even for tools that conceptually belong in the active
set for a given mode.

**Impact.** This is not a bug — the on-demand pattern works correctly — but it
means the preset infrastructure exists solely as a future extension point with
no current users. The code path that checks `if name in preset` always returns
False. The preset dict is referenced in `cogtrix.py` as `_preset_names` but
that variable is only used to build the `protected` set passed to
`create_request_tools_tool`, which means `protected` is always just
`{"request_tools"}`.

**Recommendation.** Either populate the presets with the tools that genuinely
belong in each mode's "always active" set (e.g. `read_file`, `list_directory`,
`write_file` for `code` mode) or document clearly that all modes use the
fully on-demand pattern and the preset structure is intentionally empty.
The latent complexity of an unused mechanism is a maintenance liability.

---

### ARCH-011 — Background summarisation thread holds a reference to a `_shallow_copy` of messages (Low)

**Concern.** In `BaseMemoryManager._schedule_slow_path` line 320:

```python
batch = [_shallow_copy(m) for m in messages[unsummarized_start:unsummarized_end]]
```

Shallow copies of LangChain `BaseMessage` objects share their `additional_kwargs`
dict. If the main thread mutates `additional_kwargs` on any of these message
objects after the background thread starts (e.g. via `_set_msg_ts`), the
mutation is visible to the background thread.

**Impact.** In practice `additional_kwargs` is only written at message-creation
time (via `_set_msg_ts`) and not subsequently mutated. The risk is therefore
low but the invariant is implicit and undocumented. If a future caller ever
mutates `additional_kwargs` post-creation, a race condition would appear with
no obvious cause.

**Recommendation.** Document the invariant explicitly in `_schedule_slow_path`
(e.g. "Messages passed to the background thread must not have their
`additional_kwargs` mutated after this point"), or use `copy.deepcopy` for
the batch slice to eliminate the shared-reference concern entirely.
Given that message batches are typically small (10–30 messages), the
performance cost of a deep copy is negligible.

---

### ARCH-012 — Long-session O(n) message scanning in multiple places (Medium)

**Concern.** Several functions in `phases.py` iterate the entire message list
on every invocation:

- `was_delegation_called(messages)` — O(n) scan of all messages × all tool calls
- `was_deep_think_called(messages)` — same pattern
- `agent_used_web_tools(messages)` — same pattern
- `agent_performed_writes(messages)` — same pattern
- `collect_tool_outputs(messages)` — same pattern

All of these are called from `cogtrix.py`'s main loop after each agent run.
In `runner.py`, `log_tool_calls_from_result` also does a full-pass scan.

In a 100-turn session where the agent processes 50 tool calls per turn, the
`result["messages"]` list passed to these functions grows to ~5,000 entries.
Each of the five functions does a full scan. The individual pass is O(n) but
five such scans on every turn means effective O(5n) work per turn, and the
total work across the session is O(n²) in the worst case.

Additionally, `_trim_to_token_budget` in `core.py` line 452 does a
`while history and total_history > history_budget` loop that pops from the
front of a list. Popping from the front of a Python list is O(n) per pop
(due to element shifting), so the entire trim is O(n²) for large histories.

**Impact.** For typical sessions (10–30 turns, 20–100 messages each), the
impact is negligible. For automated pipelines that run hundreds of turns
(assistant mode, long-running code tasks), this will cause perceptible slowdown.

**Recommendation.**

1. For `_trim_to_token_budget`: replace the front-pop `while` loop with a
   `collections.deque` or compute the drop index first (`bisect`) and slice
   once: `history = history[drop_count:]`. This reduces the trim from O(n²)
   to O(n).

2. For the boolean scan functions in `phases.py`: these are called on the
   agent result, which only contains the *current turn's* messages, not the
   full history. Verify at each call site that only the current-turn slice
   is passed (not the full history). If `result_messages` grows unboundedly
   across turns, scope the scans to the current turn only.

3. Consider consolidating the five boolean scans into a single
   `classify_agent_result(messages) -> AgentResultFlags` function that
   returns a dataclass with all five booleans set in one O(n) pass.

---

### ARCH-013 — `ConfirmationUI.pause_spinner` / `resume_spinner` methods couple the safety layer to UI concepts (Low)

**Concern.** `ConfirmationUI` protocol (in `src/agent/safety.py`) defines:

```python
def pause_spinner(self) -> None: ...
def resume_spinner(self) -> None: ...
```

These methods exist solely to manage the CLI spinner during a blocking input
prompt. The safety layer is part of the agent execution path (`src/agent/`)
and should have no awareness of whether there is an animated spinner in the
terminal.

**Impact.** Any non-CLI implementation of `ConfirmationUI` (tests, REST API,
assistant mode) must implement two no-op methods for a CLI-specific concern.
The protocol leaks terminal rendering concepts into the agent layer.

**Recommendation.** Remove `pause_spinner` / `resume_spinner` from
`ConfirmationUI`. The `create_safe_tool_wrapper` should call these via the
existing `ui.pause_spinner()` / `ui.resume_spinner()` only when the `ui`
object has those methods (using `hasattr` or an optional mixin protocol). This
keeps the core contract (`render_prompt`, `read_choice`, `show_message`) free
of rendering concerns.

---

### ARCH-014 — `configure_*` functions in `configure.py` serialize `ProviderConfig` to raw dicts (Low)

**Concern.** `configure_delegate_tool` and `configure_deep_think_tool` both
build a `providers_dict` by extracting fields from `ProviderConfig` into plain
`dict[str, Any]`, then pass the raw dict to `configure_delegate()` and
`configure_deep_think()`. The tool modules store these as their own internal
`_delegate_config` / `_deep_think_config` module globals.

**Impact.** The same provider/model resolution logic is duplicated across
`configure.py`, `delegate.py`, and `deep_think.py`. When a field is added to
`ProviderConfig` (e.g. a new `max_concurrency` field), it must be added to
each serialisation site manually. The raw dict also loses type information —
callers read `config.get("num_ctx")` instead of `config.num_ctx`.

**Recommendation.** Pass `ProviderConfig` objects directly to the configure
functions instead of serialising them to dicts. `delegate.py` and
`deep_think.py` would store a `dict[str, ProviderConfig]` rather than a
`dict[str, dict]`. This eliminates the serialisation round-trip and keeps
type information intact.

---

### ARCH-015 — `EscapeMonitor` and `ActivityIndicator` coupling is sound; no concern

**Concern addressed.** The `spinner.py` / `escape_monitor.py` composition was
identified as a review target.

**Assessment.** The composition is clean. `ActivityIndicator.set_escape_monitor`
accepts `Any` (duck-typed), so there is no import-time dependency from spinner
to escape monitor. The lifecycle wiring (`start` → `monitor.start`, `stop` →
`monitor.stop`, `pause` → `monitor.pause`, `resume` → `monitor.resume`) mirrors
the spinner's own lifecycle cleanly. The `_AVAILABLE` guard in `escape_monitor.py`
ensures the monitor is a no-op on non-tty environments. No concern.

---

### ARCH-016 — `AgentRunConfig` lacks default values for required fields; all fields default to `None` (Low)

**Concern.** `AgentRunConfig` (in `run_config.py`) declares all fields with
`= None`. This means a caller can create `AgentRunConfig()` with zero
arguments and pass it to `build_agent_graph`, which will proceed with
`llm=None`. The graph's `call_model` closure will then raise an `AttributeError`
at runtime when it calls `llm.bind_tools(...)`.

**Impact.** No static validation catches a partially constructed `AgentRunConfig`.
The error manifests at the first LLM call, not at construction time.

**Recommendation.** Mark `llm`, `system_prompt`, `available_tools`, and
`active_tools_list` as required fields without defaults (or use a
`__post_init__` validation that raises `ValueError` when `llm is None`).
This surfaces misconfiguration at the construction site with a clear message
rather than a downstream `AttributeError`.

---

### ARCH-017 — `UserCancelledRun` propagation is correct; no concern

**Concern addressed.** Whether `UserCancelledRun` is properly re-raised.

**Assessment.** All three major catch-all sites re-raise correctly:

- `runner.run_agent` line 585: `except UserCancelledRun: raise`
- `phases.run_execution_phase` line 737: `except UserCancelledRun: raise`
- `phases.recover_from_step_limit` line 898: `except UserCancelledRun: raise`
- `safety.create_safe_tool_wrapper`'s `try/finally` block guarantees `resume_spinner`
  is called even on `UserCancelledRun`.

The propagation chain is complete. No concern.

---

### ARCH-018 — `find_model_entry` is correctly placed on `Config`; no movement required

**Concern addressed.** Whether `find_model_entry` should live elsewhere.

**Assessment.** `find_model_entry` performs a multi-pass resolution over
`self.models` and `self.providers` — both of which are fields of `Config`.
It is logically a model-resolution query on the config object. Moving it to
a separate module would require passing the full `Config` as an argument,
gaining nothing in terms of cohesion. It belongs on `Config`. No concern.

---

### ARCH-019 — Provider modules are properly isolated; no concern

**Concern addressed.** Whether provider modules have proper isolation.

**Assessment.** Each provider module (`openai.py`, `ollama.py`, `anthropic.py`,
`google.py`) exposes exactly `create_chat_model(**kw)` and (where applicable)
`create_embeddings(**kw)`, with `CHAT_AVAILABLE` / `EMBEDDINGS_AVAILABLE`
flags. The registry in `__init__.py` dispatches via `importlib.import_module`,
so provider modules are not imported at startup — only when needed. There are
no cross-provider imports. The `ProviderConfig.__post_init__` import of
`PROVIDER_TYPES` from `src.providers` is a deferred import that avoids a
circular dependency at module load time. This is acceptable given the small
cost. No structural concern.

---

### ARCH-020 — Memory background thread lifecycle is not joined before session switch (Low-Medium)

**Concern.** When the user issues `/session <new>` or `/mode <new>`, the
`SessionOrchestrator.rollback` path replaces the `memory_manager` reference.
The old `memory_manager`'s background thread (`memory-slow-path`) may still
be running a summarisation LLM call. The new memory manager is created and
immediately used. The old thread writes to the old manager's `_summary` and
calls `_save_hybrid_meta()`, which writes to the session-specific JSON file.
There is no race on the new manager's state, but the old thread holds a
reference to the `_llm` object (which may have been replaced on a `/model`
switch), and writes to a file that may be in a partially consistent state.

**Impact.** In the common case (session switch with no concurrent summarisation
in progress), this is a no-op. The risk window is narrow: a long summarisation
LLM call that spans the session-switch command. The worst case is a stale
summary written to the old session's file after the session switch, which
would be loaded on the next session open. Not a data-corruption risk, but
a correctness risk for the old session's summary.

**Recommendation.** Add an explicit `old_memory_manager.join_background(timeout=10.0)`
call in the session-switch path in `cogtrix.py` before replacing the memory
manager reference. `join_background` already exists for this purpose; it just
is not called on session switch.

---

## Summary Table

| ID       | Area                 | Severity | Actionable? |
|----------|----------------------|----------|-------------|
| ARCH-001 | Session state        | Medium   | Yes         |
| ARCH-002 | Concurrency          | Low-Med  | Yes         |
| ARCH-003 | Layering             | Medium   | Yes         |
| ARCH-004 | Layering             | Low      | Yes         |
| ARCH-005 | API surface          | Medium   | Yes         |
| ARCH-006 | Modularity           | Low      | Yes         |
| ARCH-007 | Coupling             | Low      | Yes         |
| ARCH-008 | Performance/clarity  | Low      | Yes         |
| ARCH-009 | Import hygiene       | Low      | Yes         |
| ARCH-010 | Dead mechanism       | Low      | Yes (doc)   |
| ARCH-011 | Concurrency          | Low      | Yes (doc)   |
| ARCH-012 | Scalability          | Medium   | Yes         |
| ARCH-013 | Protocol coupling    | Low      | Yes         |
| ARCH-014 | Serialisation        | Low      | Yes         |
| ARCH-015 | Spinner/monitor      | None     | N/A         |
| ARCH-016 | Config validation    | Low      | Yes         |
| ARCH-017 | Error propagation    | None     | N/A         |
| ARCH-018 | Config placement     | None     | N/A         |
| ARCH-019 | Provider isolation   | None     | N/A         |
| ARCH-020 | Memory lifecycle     | Low-Med  | Yes         |

**Priority order for implementation:**

1. ARCH-012 — O(n²) trim in `_trim_to_token_budget` (correctness + perf, easy fix)
2. ARCH-001 — Remove fallback to global `_session` in `cogtrix.py` shim
3. ARCH-003 — Expose public accessor for `_delegate_config`
4. ARCH-020 — Join background thread before session switch
5. ARCH-005 — Deprecate dual-path in `build_agent_graph`
6. ARCH-002 — Lock `ToolCallLogger._tool_start_times`
7. ARCH-004 — Move `_is_bad_ai_content` to shared utility
8. Remaining low-severity items in any order

## Decision

No architectural rework is recommended at this time. The codebase is well-structured
with clear separation between providers, orchestration, memory, tools, and CLI.
The findings above are targeted improvements to an otherwise sound design.
Items ARCH-015, ARCH-017, ARCH-018, and ARCH-019 are explicitly confirmed as
non-issues.

## Consequences

Implementing the priority items (especially ARCH-012 and ARCH-001) will improve
correctness and scalability without requiring any public API changes. All
recommended changes are internal refactors.
