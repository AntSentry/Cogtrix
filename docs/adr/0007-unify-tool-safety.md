# ADR 007 — Unify Tool Safety into `src/agent/safety.py`

- **Status:** Proposed
- **Date:** 2026-02-25
- **Deciders:** Architect, Developer, AI Designer
- **Relates to:** Task #87, Sprint 8

---

## Context

Tool safety in Cogtrix encompasses two distinct but entangled concerns:

1. **Pre-execution human confirmation** — before a destructive tool (write_file, execute_shell_command, etc.) runs, the user is shown its parameters and must approve, deny, allow-all, disable, forbid-all, or cancel.
2. **Pre-dispatch automated security screening** — in assistant mode, tool arguments are inspected by `ToolCallGuard` (injection patterns, sensitive paths, exfiltration URLs) before the tool even reaches the confirmation layer.

Both concerns share the same conceptual boundary: "should this tool call be allowed to proceed, and under what conditions?" Yet the implementation is split across multiple files with no single authoritative module.

### Current distribution of safety logic

| Artifact | File | Line(s) | Responsibility |
|---|---|---|---|
| `create_safe_tool_wrapper()` | `cogtrix.py` | 2525–2689 | Core confirmation wrapper — pauses spinner, acquires lock, renders prompt, handles all six user choices, raises `UserCancelledRun` |
| `confirmation_lock` | `cogtrix.py` | 291 | `threading.Lock` that serialises concurrent confirmation prompts |
| `_LAST_KEYS` | `cogtrix.py` | 2693 | Set of parameter names whose values are displayed last in the confirmation panel (large content) |
| `UserCancelledRun` | `cogtrix.py` | 296–297 | Exception raised when the user chooses "Cancel" inside a confirmation prompt |
| `SafeTool` | `src/agent/safety.py` | 24–27 | `StructuredTool` subclass carrying a `requires_confirmation` flag |
| `create_safe_tool` | `src/agent/safety.py` | 30–67 | Factory that tags a tool with confirmation metadata; does NOT intercept execution |
| `ToolCallGuard` | `src/assistant/guardrails.py` | 510–612 | Automated argument inspection (injection, path, exfiltration); returns `GuardrailResult` |
| Confirmation call-sites | `cogtrix.py` | 3264–3269, 3618–3621, 3885–3890 | Three independent locations that wrap tools with `create_safe_tool_wrapper` |
| Graph call-sites | `src/orchestration/graph.py` | 391 (`import cogtrix as _cx`), 492–498, 590–596 | `process_tools` node calls `_cx.create_safe_tool_wrapper` via a deferred monolith import |
| Denial/approval checks | `src/orchestration/graph.py` | 478–486 | Reads `session_state.denials` to short-circuit before even wrapping |

### The core problem: the graph reaches back into the monolith

`src/orchestration/graph.py` is a `src/` module. It does `import cogtrix as _cx` inside the `process_tools` closure at line 391 purely to call two functions that live in the top-level monolith: `_cx.create_safe_tool_wrapper` and `_cx._create_request_tools_tool`. This deferred import is a deliberate layering violation introduced to avoid a circular-import deadlock. The workaround keeps `cogtrix.py` as the authority over safety logic even though `src/orchestration/graph.py` is architecturally its superior.

Additionally, `create_safe_tool_wrapper` directly references:
- `console` (Rich Console, module-level global in `cogtrix.py`)
- `_spinner` (from `src/ui/spinner`)
- `Text`, `Panel` (Rich classes)
- `input()` (blocking stdin)

This means safety business logic and CLI rendering are fused into one function, preventing the safety module from being reused in non-CLI contexts (assistant mode, testing).

---

## Decision

Move all tool-safety business logic into `src/agent/safety.py`. Split the confirmation function into two collaborating layers: a **pure business-logic layer** (in `src/agent/safety.py`) and a **UI renderer** (injected by the call site — `cogtrix.py` for CLI, a no-op or logger for assistant mode).

The `ToolCallGuard` stays in `src/assistant/guardrails.py` — it belongs to the assistant-mode security pipeline, not to the interactive confirmation flow. It is already integrated into `build_agent_graph` via the `tool_call_guard` callback parameter and requires no migration.

---

## Proposed Architecture

### Layer diagram (after migration)

```
cogtrix.py (CLI entry point)
  |
  |-- ConfirmationUI (Rich renderer, defined inline or in src/ui/)
  |-- create_safe_tool_wrapper(tool, tool_name, registry, approvals,
  |                            session_state, ui=ConfirmationUI)
  |     delegates to --> src/agent/safety.confirm_tool_call()
  |
src/agent/safety.py  (pure business logic, no Rich, no stdin)
  |-- SafeTool                    (unchanged)
  |-- create_safe_tool            (unchanged)
  |-- UserCancelledRun            (moved from cogtrix.py:296)
  |-- LAST_KEYS                   (moved from cogtrix.py:2693, renamed)
  |-- ConfirmationUI (Protocol)   (new: abstract renderer interface)
  |-- ConfirmationResult (enum)   (new: APPROVED | DENIED | DENY_ALL | DISABLE | CANCEL)
  |-- run_confirmation_prompt()   (new: pure logic, calls ui.render() + ui.read_choice())
  |-- create_safe_tool_wrapper()  (moved from cogtrix.py:2525)
  |-- _confirmation_lock          (moved from cogtrix.py:291)

src/orchestration/graph.py
  |-- import cogtrix as _cx       REMOVED
  |-- from src.agent.safety import create_safe_tool_wrapper  (new direct import)
  |-- from src.agent.safety import UserCancelledRun          (new direct import)

cogtrix.py
  |-- class _RichConfirmationUI   (new: implements ConfirmationUI Protocol)
  |-- from src.agent.safety import (
  |       create_safe_tool_wrapper, UserCancelledRun, LAST_KEYS
  |   )
  |-- backward-compat alias:
  |       create_safe_tool_wrapper = safety.create_safe_tool_wrapper (already same)
```

### New types in `src/agent/safety.py`

```python
# Protocol for the UI layer — allows CLI and assistant to inject their own renderer
class ConfirmationUI(Protocol):
    def render_prompt(
        self,
        tool_name: str,
        tool_input: dict,
        last_keys: frozenset[str],
        preview_limit: int,
    ) -> None: ...

    def read_choice(self) -> str: ...

    def render_message(self, message: str, style: str) -> None: ...


class ConfirmationResult(enum.Enum):
    APPROVED_ONCE = "approved_once"
    APPROVED_SESSION = "approved_session"
    DENIED_ONCE = "denied_once"
    DENIED_DISABLE = "denied_disable"
    DENIED_ALL = "denied_all"
    CANCELLED = "cancelled"
```

### `run_confirmation_prompt()` contract

```python
def run_confirmation_prompt(
    tool_name: str,
    tool_input: dict,
    ui: ConfirmationUI,
    last_keys: frozenset[str] = LAST_KEYS,
    preview_limit: int = 300,
) -> ConfirmationResult:
    """
    Display a confirmation prompt via `ui` and return the user's decision.
    Raises no exceptions — callers translate ConfirmationResult.CANCELLED to
    UserCancelledRun if appropriate.
    """
```

### `create_safe_tool_wrapper()` contract (after migration)

```python
def create_safe_tool_wrapper(
    tool: Any,
    tool_name: str,
    registry: ToolRegistry,
    approvals: set[str],
    session_state: SessionState | None = None,
    ui: ConfirmationUI | None = None,   # NEW: injected renderer
) -> Any:
    """
    Wrap tool with a pre-execution confirmation gate.

    When ui=None the wrapper silently denies (safe default for assistant mode
    where interactive prompts are impossible).  CLI callers pass a
    _RichConfirmationUI instance.
    """
```

The `_confirmation_lock` and spinner pause/resume are managed inside `create_safe_tool_wrapper`. Spinner access is injected via the `ui` interface (a `ui.pause_spinner() / ui.resume_spinner()` pair), keeping `src/agent/safety.py` free of direct `src/ui` imports.

---

## What Moves vs. What Stays

### Moves to `src/agent/safety.py`

| Item | Source location | Notes |
|---|---|---|
| `UserCancelledRun` exception | `cogtrix.py:296–297` | No dependencies — straightforward move |
| `_LAST_KEYS` set | `cogtrix.py:2693` | Renamed to `LAST_KEYS` (public constant) |
| `confirmation_lock` | `cogtrix.py:291` | Renamed `_confirmation_lock` (private) |
| `create_safe_tool_wrapper()` body | `cogtrix.py:2525–2689` | Refactored to use `ConfirmationUI` Protocol instead of direct `console` / `_spinner` references |
| `ConfirmationUI` Protocol | new | Decoupling interface |
| `ConfirmationResult` enum | new | Replaces magic string returns ("User denied execution") |
| `run_confirmation_prompt()` | new | Extracted from `safe_wrapper` inner closure |

### Stays in `cogtrix.py` (CLI layer)

| Item | Reason |
|---|---|
| `_RichConfirmationUI` class | Depends on Rich's `Console`, `Panel`, `Text` and on `_spinner` — CLI-only rendering |
| `input("Allow? ")` call | Blocking stdin — must remain in CLI context |
| `UserCancelledRun` catch at line 4416 | Exception handler in the interactive loop — stays |
| Three `create_safe_tool_wrapper` call-sites | Call-sites pass `ui=_rich_ui_instance`; no logic moves |

### Stays in `src/assistant/guardrails.py`

| Item | Reason |
|---|---|
| `ToolCallGuard` | Automated pre-dispatch screening, not human confirmation. Different concern, different lifecycle. |
| `GuardrailPipeline.check_tool_call()` | Wired into `build_agent_graph` via `tool_call_guard` callback already |

### Removes from `src/orchestration/graph.py`

| Item | Replacement |
|---|---|
| `import cogtrix as _cx` (deferred monolith import) | `from src.agent.safety import create_safe_tool_wrapper` (direct) |
| `_cx.create_safe_tool_wrapper(...)` calls (×2) | `create_safe_tool_wrapper(..., ui=None)` — no UI in graph context |
| `_cx._create_request_tools_tool(...)` call | This function is unrelated to safety; it belongs in a separate ADR. Interim: keep deferred import only for `_create_request_tools_tool` until that function is also migrated |

---

## Migration Strategy

### Step 1 — Introduce `ConfirmationUI` Protocol and `ConfirmationResult` enum in `src/agent/safety.py`

No functional change. New types only. All existing code continues to work.

Files changed: `src/agent/safety.py`

### Step 2 — Move `UserCancelledRun`, `LAST_KEYS`, `_confirmation_lock` to `src/agent/safety.py`

Add backward-compat re-export aliases in `cogtrix.py`:

```python
from src.agent.safety import UserCancelledRun, LAST_KEYS as _LAST_KEYS
confirmation_lock = safety._confirmation_lock  # alias for any external consumers
```

Files changed: `src/agent/safety.py`, `cogtrix.py`

### Step 3 — Refactor `create_safe_tool_wrapper` body into `src/agent/safety.py`

- Extract `run_confirmation_prompt()` as a standalone function taking `ConfirmationUI`.
- Move the full `create_safe_tool_wrapper` function body into `src/agent/safety.py`.
- `ConfirmationUI` parameter defaults to `None`; when `None`, denials are logged silently (fail-safe for non-interactive contexts).
- Keep a thin alias in `cogtrix.py` for backward compatibility:

```python
from src.agent.safety import create_safe_tool_wrapper as _safe_wrapper_impl

def create_safe_tool_wrapper(tool, tool_name, registry, approvals, session_state=None):
    return _safe_wrapper_impl(
        tool, tool_name, registry, approvals,
        session_state=session_state,
        ui=_rich_ui,  # module-level _RichConfirmationUI singleton
    )
```

Files changed: `src/agent/safety.py`, `cogtrix.py`

### Step 4 — Update `src/orchestration/graph.py`

Replace the deferred `import cogtrix as _cx` with direct imports:

```python
from src.agent.safety import create_safe_tool_wrapper, UserCancelledRun
```

The two `_cx.create_safe_tool_wrapper(...)` calls in `process_tools` pass `ui=None` (no interactive confirmation inside the graph; that is already handled when the tool was initially wrapped at startup).

The `_cx._create_request_tools_tool` call is NOT part of this ADR — it should be addressed separately (see Consequences below).

Files changed: `src/orchestration/graph.py`

### Step 5 — Update `cogtrix.py` call-sites

Three locations in `cogtrix.py` call `create_safe_tool_wrapper`. After Step 3, these call the alias which already passes `ui=_rich_ui`, so no change is needed at the call sites. Remove the original function body.

Files changed: `cogtrix.py` (function body deletion only)

### Step 6 — Update tests

Add unit tests in `tests/test_safety.py`:

- `UserCancelledRun` is importable from `src.agent.safety`
- `LAST_KEYS` is importable from `src.agent.safety`
- `run_confirmation_prompt` returns correct `ConfirmationResult` for each choice string, given a stub `ConfirmationUI`
- `create_safe_tool_wrapper` with `ui=None` silently denies when called without approval
- `create_safe_tool_wrapper` with `ui=None` executes the tool when `tool_name in approvals`

Files changed: `tests/test_safety.py` (new file)

---

## Risk Assessment

### Circular imports

`src/agent/safety.py` currently imports only `src.logging_config`. Adding `SessionState` (from `src.orchestration.session_state`) creates a potential cycle if `src.orchestration` imports from `src.agent`. Investigation shows:

- `src/orchestration/graph.py` imports `src.agent.core` (for `CogtrixState`) — not `src.agent.safety`
- `src/agent/safety.py` would import `src.orchestration.session_state`
- `src/orchestration/session_state.py` has no imports from `src.agent`

The cycle `src.agent.safety -> src.orchestration.session_state -> (nothing back)` is safe. No circular import risk.

The removal of `import cogtrix as _cx` from `src/orchestration/graph.py` eliminates the existing worst-case circular path: `cogtrix -> src.orchestration.graph -> cogtrix`.

### `ConfirmationUI` Protocol and `SessionState` as a type-only dependency

`create_safe_tool_wrapper` currently accepts `session_state: SessionState | None`. This already works because `SessionState` is in `src/orchestration/session_state.py` which has no upward dependencies. The dependency direction `src/agent/safety.py -> src/orchestration/session_state.py` is unusual (an `agent` module depending on an `orchestration` module) but not circular. If future refactoring causes tension here, `SessionState` could be extracted to `src/orchestration/types.py` or an abstract base accepted via Protocol — but this is out of scope for this ADR.

### Behavioral changes

None intended. The refactoring is a mechanical extraction. The only observable difference:

- `src/orchestration/graph.py` calls to `create_safe_tool_wrapper` will pass `ui=None`. This is correct behavior: the graph's `process_tools` node wraps tools that are activated on-demand during a running agent turn. Those tools do NOT get an interactive confirmation at wrap-time — the confirmation happens at the point of invocation, and the tool was already wrapped at startup (where the `ui` was provided). The `ui=None` calls in `graph.py` are for the structural `StructuredTool` wrapping only; they do not produce confirmation prompts.

### Test breakage

- Any test that imports `UserCancelledRun` or `_LAST_KEYS` directly from `cogtrix` will need updating. Current grep shows `UserCancelledRun` is only caught at `cogtrix.py:4416` and raised inside `create_safe_tool_wrapper`. No test directly imports it. Low risk.
- The `tests/test_agent_graph.py` may test `process_tools` behavior. If it mocks `cogtrix.create_safe_tool_wrapper`, the mock target changes to `src.agent.safety.create_safe_tool_wrapper`. Requires verification.

### `_create_request_tools_tool` residual dependency

After Step 4, `src/orchestration/graph.py` still uses `_cx._create_request_tools_tool` (line 639). This is a separate responsibility (tool catalog management, not safety). A follow-up task should migrate this function to `src/orchestration/graph.py` or `src/tools/configure.py`, at which point the `import cogtrix as _cx` can be deleted entirely. This ADR does not address that migration — it is blocked only on this residual function.

---

## Scope Estimate

| Category | Count |
|---|---|
| Files modified | 3 (`cogtrix.py`, `src/agent/safety.py`, `src/orchestration/graph.py`) |
| Files created | 1 (`tests/test_safety.py`) |
| Lines moved | ~170 (the `create_safe_tool_wrapper` body) |
| Lines added (new types, Protocol, alias) | ~60 |
| Lines removed from `cogtrix.py` | ~170 (function body) + 4 (lock, exception, constant) |
| Net change | Approximately neutral in `cogtrix.py`; `src/agent/safety.py` grows from 68 to ~300 lines |

---

## Consequences

### Positive

- `src/orchestration/graph.py` no longer imports the monolith (`import cogtrix as _cx`) for safety purposes. The deferred-import workaround is eliminated for the safety concern.
- `src/agent/safety.py` becomes the single authoritative location for tool confirmation policy. All three call-sites in `cogtrix.py` and the two in `graph.py` converge on one implementation.
- The `ConfirmationUI` Protocol enables testing the confirmation logic without a terminal, and enables future assistant-mode adaptations (e.g. a Telegram-based confirmation flow).
- `UserCancelledRun` is importable from a stable `src/` path rather than the monolith root.

### Negative / Trade-offs

- `src/agent/safety.py` gains a dependency on `src/orchestration/session_state.py`, which is a slight architectural awkwardness (agent depending on orchestration). Mitigated by the fact that `SessionState` is a pure data container with no behavior.
- The residual `import cogtrix as _cx` for `_create_request_tools_tool` must be tracked and completed in a follow-up task. Leaving the import partially in place risks future regressions where developers add more `_cx.` calls.
- Three call-sites in `cogtrix.py` change signature minimally (adding `ui=_rich_ui`). If any undiscovered external consumer calls `create_safe_tool_wrapper` without keyword arguments, the positional API remains identical — no breakage.

### Follow-up tasks created by this ADR

1. Migrate `_create_request_tools_tool` from `cogtrix.py` to `src/orchestration/graph.py` or a new `src/orchestration/tools.py`, eliminating the remaining `import cogtrix as _cx` entirely.
2. Consider whether `ConfirmationUI` should be extended to support async renderers (for a future web or API-driven confirmation flow).

---

## Alternatives Considered

### Alternative A: Keep everything in `cogtrix.py`, just add re-exports

Add `from cogtrix import create_safe_tool_wrapper` in `src/agent/safety.py` to allow graph.py to import from there.

Rejected: This moves the symbol but not the code, and creates a genuine circular import (`src.agent.safety -> cogtrix -> src.orchestration.graph -> src.agent.safety`).

### Alternative B: Move safety into `src/orchestration/graph.py`

Safety logic lives alongside the node that uses it.

Rejected: Confirmation logic is a cross-cutting concern used both at startup (wrapping the initial tool set in `cogtrix.py`) and at expansion time (wrapping on-demand tools in `graph.py`). Placing it in `graph.py` would force `cogtrix.py` to import from `orchestration`, inverting the current (intentional) dependency direction.

### Alternative C: Move `ToolCallGuard` into `src/agent/safety.py` alongside human confirmation

Unifies all "should this tool call proceed" logic in one module.

Rejected: `ToolCallGuard` is an automated security scanner that operates without human input. It uses regex patterns and heuristics specific to the assistant threat model. Merging it with the interactive human-confirmation flow would violate single-responsibility and make both features harder to test and configure independently. The existing `tool_call_guard` callback pattern in `build_agent_graph` is a clean integration point that requires no change.
