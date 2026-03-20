# ADR 0011 — Decouple UI Spinner from process_tools Graph Node

- **Status:** Implemented
- **Date:** 2026-02-26
- **Deciders:** Architect
- **Relates to:** Coupling, testability, assistant-mode correctness

---

## Context

`src/orchestration/graph.py` lines 654–673 contain:

```python
from src.ui.spinner import _spinner

_spinner.pause()
# ... print tool-expansion status ...
_spinner.resume()
```

This is inside the `process_tools` closure that runs as a LangGraph graph node
— an orchestration-layer component.  The import of a module-level singleton
(`_spinner`) from `src/ui/spinner.py` is a direct coupling from the
orchestration layer to the terminal UI layer.

### Why this is a problem

1. **Testability**: Any unit test that exercises `process_tools` indirectly
   triggers the spinner module.  If Rich is not installed in a test environment
   or if there is no terminal, `_spinner.pause()` / `_spinner.resume()` may
   produce unexpected side effects.

2. **Assistant mode**: `MessageHandler` in `src/assistant/handler.py` calls
   `run_agent()` which calls `build_agent_graph()`.  When tools are expanded in
   assistant mode, `_spinner.pause()` attempts to stop a spinner that is not
   running, which is a no-op — but the import of `src.ui.spinner` and the
   evaluation of its module-level code still occurs in every assistant-mode
   process.

3. **Layering violation**: The graph layer (`src/orchestration/`) should have
   no knowledge of terminal rendering primitives.  The spinner is a CLI
   concern.  The correct layering is:
   ```
   cogtrix.py (CLI) → src/orchestration/ → src/agent/ → src/tools/
   ```
   Importing from `src/ui/` inside `src/orchestration/` inverts this.

4. **Future portability**: If `build_agent_graph` is ever used from a web
   server, a Jupyter notebook, or a test harness, the spinner import and the
   `print()` call on line 672 will produce terminal output in contexts where
   it does not belong.

### Current scope

The only UI reference inside `src/orchestration/` is this one spinner import
block in `graph.py`.  The `print()` call on line 672 (outputting
`[tools] Added: ... (N total)`) is also a direct terminal write.

---

## Options Considered

### Option A — Status callback parameter on build_agent_graph

Add an optional `on_tool_expansion: Callable[[list[str], list[str], int], None] | None = None`
parameter to `build_agent_graph`.  The CLI wires it to a lambda that pauses
the spinner, prints the status, and resumes.  Assistant mode and tests pass
`None`.

```python
# In graph.py process_tools closure:
if on_tool_expansion is not None:
    on_tool_expansion(tools_activated, tools_released, visible_count)
else:
    log.info("Tool expansion: added=%s released=%s total=%d", ...)
```

```python
# In cogtrix.py run_agent call:
def _tool_expansion_ui(added, released, total):
    _spinner.pause()
    print(f"  [tools] ...")
    _spinner.resume()

build_agent_graph(..., on_tool_expansion=_tool_expansion_ui)
```

**Advantage:** clean inversion of control; no UI code in graph layer.

**Disadvantage:** adds one more parameter to `build_agent_graph` (already has
15 parameters — see Finding 4 in the audit report).

### Option B — Move the status output to the log layer only

Remove the `_spinner` import and the `print()` call.  Emit a structured log
message at `INFO` level.  The caller (interactive REPL) reads nothing extra,
but the tool-expansion event is still visible in `--debug` mode.

**Advantage:** zero new parameters; simplest change.

**Disadvantage:** users lose the real-time `[tools] Added: ...` feedback
during an agent run.  This feedback is currently visible between the spinner
frames and provides useful progress indication.

### Option C — StatusEmitter protocol (chosen)

Define a minimal `StatusEmitter` protocol in `src/orchestration/graph.py` (or
a new `src/orchestration/status.py`):

```python
from typing import Protocol

class StatusEmitter(Protocol):
    def tool_expansion(self, added: list[str], released: list[str], total: int) -> None: ...
```

Pass an optional `StatusEmitter | None` into `build_agent_graph`.  When
`None`, fall back to `log.info`.  The CLI provides a `_CliStatusEmitter` in
`cogtrix.py` that wraps the spinner and print.  Assistant mode and tests
use the default `None`.

**Advantage:** typed contract; the protocol can grow (e.g., `on_tool_blocked`)
without changing the graph signature again.

---

## Decision

Implement **Option A** as an immediately actionable simplification, using a
plain `Callable` rather than a full Protocol.  The callable signature
`(added: list[str], released: list[str], total: int) -> None` is simple
enough that a Protocol is premature.  If a second status event type emerges
in future, migrate to Option C.

The `print()` call on line 672 of `graph.py` is moved into the callback.
The `log.info()` call on lines 665–671 is retained unconditionally (it goes
to the log file, not the terminal).

---

## Consequences

### Positive

- `src/orchestration/graph.py` has zero imports from `src/ui/`.
- `process_tools` is testable without a terminal or a Rich installation.
- Assistant mode no longer imports spinner code unnecessarily.
- The terminal feedback is preserved for interactive mode.

### Negative / Risks

- `build_agent_graph` gains a 16th parameter.  This is noted in Finding 4
  (parameter proliferation on `build_agent_graph`) and is tracked as a Medium
  finding to refactor into a `GraphConfig` dataclass.
- The callback is `None` by default, so all existing callers that do not pass
  it continue to work unchanged.

---

## Files to Change

| File | Change |
|---|---|
| `src/orchestration/graph.py` | Add `on_tool_expansion: Callable | None = None` parameter to `build_agent_graph`; remove `from src.ui.spinner import _spinner`; move spinner+print block into callback invocation |
| `src/orchestration/runner.py` | Thread `on_tool_expansion` through `run_agent` to `build_agent_graph` |
| `cogtrix.py` | Construct a `_tool_expansion_ui` closure and pass it to `run_agent` |
