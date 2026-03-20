# ADR 0010 — Remove Reverse Import from Orchestration Layer into cogtrix.py

- **Status:** Implemented
- **Date:** 2026-02-26
- **Deciders:** Architect
- **Relates to:** Layering / coupling, session state isolation

---

## Context

`src/assistant/handler.py` line 129 contains:

```python
from cogtrix import run_agent
```

This is a **reverse import**: a library module inside `src/` imports from
the top-level entry-point script `cogtrix.py`.  The import is guarded by a
runtime condition (`if runner is None`) to make it optional, but the structural
violation exists regardless.

### Why this matters

`cogtrix.py` is not a library module.  It is the interactive REPL entry point
and it carries module-level singletons:

- `_session = SessionState()` (line 291) — mutable session state
- `_rich_ui = _RichConfirmationUI()` (line 368) — terminal UI singleton
- `_spinner` — animated spinner instance
- All slash command registrations
- `main()` — the CLI entry point

When `src/assistant/handler.py` imports `run_agent` from `cogtrix`, Python
evaluates the entire `cogtrix` module top level, including:

1. Importing Rich and constructing a terminal spinner.
2. Registering all slash commands.
3. Instantiating `_session`, `_rich_ui`.
4. Running any module-level code between imports and the `if __name__ == "__main__"` guard.

For an assistant-mode daemon running without a terminal, this is wasteful.
More importantly, it couples the assistant pipeline to the REPL's module-level
state.  If `create_safe_tool_wrapper` in `cogtrix.py` (line 2469) references
`_session` (the REPL singleton) as a default, and the assistant handler imports
`run_agent` from that module, any tool confirmation in assistant mode would
accidentally consult the REPL's `_session` rather than the per-chat
`SessionState` passed through `MessageHandler`.

### Current partial mitigation

`MessageHandler.__init__` accepts an `agent_runner: AgentRunner | None` parameter
and uses it when set.  The fallback to `from cogtrix import run_agent` only
fires when the runner is not injected.  The assistant service (`src/assistant/service.py`)
should always inject the runner.  However, the fallback path still exists, is
not tested for the import side-effect, and will cause a silent coupling violation
if the injection is accidentally skipped.

### Related coupling vector

`cogtrix.py` defines `create_safe_tool_wrapper` (line 2469) as a shim that
calls `src/agent/safety.create_safe_tool_wrapper` but injects the REPL-level
`_session` and `_rich_ui` as defaults.  `src/orchestration/graph.py` (line 393)
imports `create_safe_tool_wrapper` from `src.agent.safety` directly (no longer
from `cogtrix`), which is correct.

---

## Options Considered

### Option A — Remove the fallback import entirely

In `src/assistant/handler.py`, remove the `if runner is None` block and make
`agent_runner` a required constructor argument.  The `AgentRunner` Protocol is
already defined in `src/agent/core.py`.

```python
# handler.py __init__ — make agent_runner required
def __init__(
    self,
    ...
    agent_runner: AgentRunner,  # required, not Optional
    ...
```

Raise `TypeError` at construction time if not provided.  All callers
(`src/assistant/service.py`) already inject `run_agent` from
`src/orchestration/runner.py`.

**Advantage:** completely severs the layering violation; no runtime path to
the reverse import remains.

**Risk:** any future caller that forgets the argument gets a hard error at
construction time (a feature, not a bug).

### Option B — Guard with an assertion and improve the comment

Keep the optional fallback but assert the runner is always set and add a
`# noqa` comment explaining why the import is an accepted compromise.

**Rejected.** The import side-effect (evaluating all of `cogtrix.py`) is
not documented and would continue to occur in test or integration scenarios
that construct `MessageHandler` without an injected runner.

---

## Decision

Implement **Option A**: make `agent_runner` a required positional argument in
`MessageHandler.__init__`.

Additionally, delete `cogtrix.create_safe_tool_wrapper` (lines 2469–2486 of
`cogtrix.py`).  It is a shim that only exists to inject `_session` and
`_rich_ui` defaults; callers outside `cogtrix.py` should use
`src.agent.safety.create_safe_tool_wrapper` directly and supply `session_state`
and `ui` explicitly.

The `build_agent_graph` backward-compat alias (`_build_agent_graph`) at lines
2490–2491 of `cogtrix.py` should also be deleted once no internal caller
references it (a grep confirms no caller inside `src/` uses it).

---

## Consequences

### Positive

- `src/assistant/handler.py` no longer imports from `cogtrix.py`.
- The assistant daemon process does not evaluate REPL module-level code.
- `SessionState` singleton isolation is enforced: each `MessageHandler` uses
  the `SessionState` it is given, not the REPL global.
- The `AgentRunner` Protocol (already defined) becomes the single contract
  point — no implementation-level coupling.

### Negative / Risks

- Any future call site that constructs `MessageHandler` without `agent_runner`
  will fail at construction time.  This is the intended safety net.
- The `cogtrix.create_safe_tool_wrapper` shim removal means callers in
  `cogtrix.py` itself (`run_single_prompt`, etc.) must import from
  `src.agent.safety` and pass `_session` and `_rich_ui` explicitly.  This
  makes the dependency explicit rather than hidden — a positive outcome.

---

## Files to Change

| File | Change |
|---|---|
| `src/assistant/handler.py` | Make `agent_runner: AgentRunner` required; remove the `if runner is None: from cogtrix import run_agent` fallback |
| `cogtrix.py` | Delete `create_safe_tool_wrapper` shim (lines 2469–2486); update internal call sites to use `src.agent.safety.create_safe_tool_wrapper` with explicit `session_state=_session, ui=_rich_ui` |
| `cogtrix.py` | Delete backward-compat aliases `_build_agent_graph` and `_EMPTY_RESPONSE_MSG` (lines 2490–2491) once confirmed unused |
