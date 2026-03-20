# ADR 0012 — Extract Live-Session Switching Logic from cogtrix.py into a SessionManager

- **Status:** Implemented
- **Date:** 2026-02-26
- **Deciders:** Architect
- **Relates to:** Module responsibility, cogtrix.py size reduction, testability

---

## Context

`cogtrix.py` contains four independent inline `elif isinstance(result, str) and
result.startswith(...)` blocks inside the `main()` interactive REPL loop that
implement live-switching of mode, model, provider, and session:

| Block | Lines (approx) | Action |
|---|---|---|
| `switch_mode:` | 3380–3475 | Saves memory, rebuilds memory manager, re-applies tool presets, rebuilds system prompt, rolls back on failure |
| `switch_model:` | 3477–3545 | Resolves model alias, creates new LLM, updates provider config, reconfigures delegate/deep_think tools, rolls back on failure |
| `switch_provider:` | 3547–3616 | Similar to switch_model but also resets active model |
| `switch_session:` | 3618–3690 | Saves session, creates new memory manager, resets `_session` state, reconfigures python exec tool |

Each block is approximately 60–100 lines of logic embedded directly inside the
`while True` REPL loop of `main()`. Together they account for roughly 300 lines
of `main()` and share a common pattern:

1. Snapshot current state into `_prev_*` local variables.
2. Attempt the switch (may raise).
3. On success: update `slash_cmds.*` references, log, print confirmation.
4. On failure: restore `_prev_*` snapshots, log error, print failure.

This pattern is repeated four times with no shared abstraction.

### Why this is a structural problem

**Single-responsibility violation.** `main()` currently holds:
- The interactive REPL input/output loop (its legitimate purpose)
- Live-switching state machines for four different session dimensions
- MCP server lifecycle management
- Startup sequence (tool loading, LLM creation, memory init)
- Non-interactive prompt dispatch

**Untestable.** The switching logic is embedded 1,500+ lines into `main()`, making
it inaccessible to unit tests without running the full CLI loop. There are currently
no tests for live model/provider/session switching. A regression in rollback logic
could silently corrupt session state.

**Coupling to module-level globals.** Each switch block directly mutates:
- `llm` (local variable in `main()`)
- `system_prompt` (local variable in `main()`)
- `provider_config` (local variable in `main()`)
- `memory_manager` (local variable in `main()`)
- `available_tools`, `tools`, `registry` (local variables in `main()`)
- `slash_cmds.*` references
- `_session` (module-level `SessionState` singleton)
- `_cleanup_resources` (module-level list)

This wide mutation surface makes each switch block a source of subtle
ordering bugs (e.g. forgetting to update `slash_cmds.available_tools` after
a mode switch, which was a real bug in an earlier version).

**Duplicated LLM lifecycle.** The "create new LLM / close old LLM / register
for cleanup" pattern appears identically in `switch_model:`, `switch_provider:`,
and `run_setup:` (three times). The `_close_llm()` + `_cleanup_resources`
manipulation should be a single function.

---

## Options Considered

### Option A — Extract into a `SessionOrchestrator` class in `src/orchestration/`

Create `src/orchestration/session_orchestrator.py` with a `SessionOrchestrator`
class that holds references to all mutable session state and exposes:

```python
class SessionOrchestrator:
    def switch_mode(self, new_mode: str) -> None: ...
    def switch_model(self, new_model: str) -> None: ...
    def switch_provider(self, new_provider: str) -> None: ...
    def switch_session(self, new_session: str) -> None: ...
    def reload_config(self) -> None: ...
    def replace_llm(self, new_llm: Any) -> None: ...  # shared LLM lifecycle
```

`main()` constructs one `SessionOrchestrator` at startup and delegates all
`switch_*:` dispatch results to it. The REPL loop shrinks to ~100 lines of
input handling and output rendering.

**Advantage:** each switch method is independently unit-testable; rollback logic
is co-located with the switch logic it protects; the shared `replace_llm`
method eliminates the LLM lifecycle duplication.

**Disadvantage:** introduces a new class that holds many references — careful
design is needed to avoid turning it into a second global-state bag.

### Option B — Extract into module-level functions in cogtrix.py

Move each switch block into a top-level `_do_switch_mode(...)`,
`_do_switch_model(...)`, etc. function that accepts all the mutable state it
needs as parameters and returns updated values.

**Advantage:** no new module; easier to do incrementally.

**Disadvantage:** function signatures would require 8–12 parameters each (all
the mutable locals from `main()`). The calling code in the loop still carries
the entire mutation surface. Unit testing remains difficult (functions live in
`cogtrix.py`, not a proper `src/` module). The LLM lifecycle duplication is not
addressed.

### Option C — Functional switch helpers returning updated state bundles

Each switch operation returns an immutable `SwitchedState` dataclass:

```python
@dataclass
class SwitchedState:
    llm: Any
    system_prompt: str
    memory_manager: Any
    provider_config: Any
    # ...
```

**Advantage:** eliminates implicit mutation; easy to unit test.

**Disadvantage:** the `SwitchedState` bundle would need to carry 10+ fields,
effectively reproducing `main()`'s local variable scope as a dataclass. Also
rollback becomes awkward — the caller must detect failure and ignore the
returned bundle, which is effectively the same pattern as today.

---

## Decision

Implement **Option A** — introduce `SessionOrchestrator` in
`src/orchestration/session_orchestrator.py`.

The class should hold references to the mutable session objects (not copies),
and each `switch_*` method should:

1. Snapshot before the switch.
2. Attempt the switch.
3. On success: update all dependent references and emit a log message.
4. On failure: restore snapshots and re-raise (the caller in `main()` prints
   the friendly error message).

The `replace_llm(new_llm)` helper consolidates the three identical LLM
lifecycle sequences (`_close_llm` + `_cleanup_resources.remove/append` +
`memory_manager.set_llm`).

The `SlashCommandRegistry` references (`slash_cmds.memory_manager`,
`slash_cmds.system_prompt`, etc.) are updated inside the orchestrator because
they are part of the session state, not the UI.

---

## Proposed Structure

```
src/orchestration/session_orchestrator.py
    class SessionOrchestrator:
        __init__(config, session_state, memory_store, registry, ...)
        replace_llm(new_llm) -> None
        switch_mode(new_mode: str) -> None  # raises on failure
        switch_model(new_model: str) -> None  # raises on failure
        switch_provider(new_provider: str) -> None  # raises on failure
        switch_session(new_session_id: str) -> None  # raises on failure
        reload_config(args) -> None  # post-setup wizard reload

cogtrix.py main():
    orch = SessionOrchestrator(...)
    ...
    elif result.startswith("switch_mode:"):
        try:
            orch.switch_mode(new_mode)
            print/console confirmation
        except Exception as exc:
            print/console error
```

The `SessionOrchestrator` does **not** own any UI output. Print/console calls
for success and failure messages remain in `main()` because they are rendering
concerns. The orchestrator only mutates state and raises on failure.

---

## Consequences

### Positive

- `main()` shrinks by ~300 lines (from ~1,470 to ~1,170).
- Each `switch_*` operation is independently unit-testable.
- LLM lifecycle duplication (3 identical sequences) is replaced by one
  `replace_llm()` method.
- Rollback logic is co-located with the switch logic it protects.
- `SessionOrchestrator` can be reused by the setup-wizard reload path
  (`run_setup` result handler) without code duplication.

### Negative / Risks

- `SessionOrchestrator` touches many mutable objects. Its constructor will
  carry a broad dependency list. This should be documented clearly and kept
  stable — it is not a general-purpose service, only a session-lifecycle
  coordinator.
- The `slash_cmds` reference update (e.g. `slash_cmds.memory_manager = ...`)
  currently happens inside the switch blocks. The orchestrator will need a
  reference to `slash_cmds`, which is a UI object, slightly widening its
  dependency set. An alternative is to return a `changed_refs` dict that
  `main()` applies — but this brings back the mutation surface concern.
  Preferred mitigation: document that `slash_cmds` is treated as a state
  sink, not a UI component, for this specific purpose.
- `_cleanup_resources` is a module-level list in `cogtrix.py`. The
  orchestrator will need a reference to it. When `cogtrix.py` is
  eventually refactored further, this reference can be replaced with a
  proper lifecycle manager.

---

## Files to Change

| File | Change |
|---|---|
| `src/orchestration/session_orchestrator.py` | New file: `SessionOrchestrator` class |
| `cogtrix.py` | Replace the four `switch_*:` inline blocks with `orch.switch_*(...)` calls; replace three LLM lifecycle sequences with `orch.replace_llm(...)`; construct `orch` early in `main()` |
| `tests/test_session_orchestrator.py` | New file: unit tests for each switch method using stubs |
