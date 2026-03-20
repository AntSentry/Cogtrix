# ADR-0047: Architecture Review — Round 5 (March 2026)

**Status:** Accepted
**Date:** 2026-03-07
**Branch:** bugfix/2-projectforge-consolidated

---

## Context

This is the fifth holistic architecture review of the Cogtrix codebase. The
previous four rounds resolved 61 bugs and hardened the codebase significantly.
This review scans for new structural issues that survived those rounds, focusing
on contract violations, coupling violations, data-flow anti-patterns, and dead
code.

Files reviewed:
- `src/orchestration/graph.py`
- `src/orchestration/runner.py`
- `src/orchestration/phases.py`
- `src/orchestration/run_config.py`
- `src/orchestration/session_state.py`
- `src/api/session_bridge.py`
- `src/api/turn_runner.py`
- `src/assistant/handler.py`
- `src/assistant/service.py`
- `src/agent/safety.py`
- `src/agent/core.py`
- `src/tools/configure.py`

---

## Findings

---

### ARCH-047-01 — P0 Contract Violation: `force_delegation` / `build_llm_for_decomposition` Receives Wrong Config Type in API Mode

**Files:** `src/orchestration/phases.py:97-232`, `src/api/turn_runner.py:198`

**Description:**

`force_delegation(user_input, agent_response, tool_outputs, config, log)` is
called from two call sites:

1. `cogtrix.py:2732` — passes the application-level `Config` object.
2. `src/api/turn_runner.py:198` — passes `run_config`, which is an
   `AgentRunConfig` dataclass.

Inside `force_delegation`, the function delegates to
`build_llm_for_decomposition(config)`, which calls:

```python
provider_cfg = config.get_provider_config()
```

`AgentRunConfig` (defined in `src/orchestration/run_config.py`) has no
`get_provider_config()` method. When `force_delegation` is triggered in API mode
via `_run_delegate_pipeline`, this raises `AttributeError` at runtime, silently
caught by the broad `except Exception` in `_run_delegate_pipeline:202` and logged
as a warning. The user sees no delegation occur, with no actionable error.

**Fix:** `build_llm_for_decomposition` must not depend on the `Config` type.
Two options:

**Option A (preferred):** Pass the LLM directly. The `run_config` already
contains `config.llm`. Change `build_llm_for_decomposition` to accept an LLM
directly (it already creates one with the same parameters as `config.llm`), and
have `force_delegation` receive `llm: Any` instead of `config: Any`. The API
turn_runner already has `llm = getattr(run_config, "llm", None)`.

**Option B:** Extract a `ProviderConfig` from `AgentRunConfig`. Add an optional
`provider_config` field to `AgentRunConfig` and populate it from `_build_llm` in
`session_bridge.py`.

Option A is simpler and avoids coupling `AgentRunConfig` to `ProviderConfig`.

---

### ARCH-047-02 — P1 Coupling Violation: `src/tools/configure.py` Imports from `src/orchestration/`

**File:** `src/tools/configure.py:15`

```python
from src.orchestration.compression import truncate_tool_output
```

**Description:**

The layering rule for this codebase is:
```
providers → tools → agent → orchestration → api/assistant
```

`src/tools/configure.py` is in the `tools` layer. Importing from
`src/orchestration/compression` creates a **downward coupling** — a lower layer
reaching up into a higher layer. This is a direct violation of the dependency
rule and risks creating a circular import if `orchestration` ever needs to import
from `tools/configure.py` for any reason (it already imports
`build_tool_catalog`, `apply_output_cap`, etc. from `configure.py`).

The current import chain: `orchestration/graph.py` → `tools/configure.py` →
`orchestration/compression.py`. This is a circular dependency that works only
because Python caches partially-initialised modules during the cycle.

**Fix:** Move `truncate_tool_output` to a shared utility module such as
`src/utils/text.py` or `src/tools/output_cap.py` that has no imports from
`src/orchestration/`. Both `configure.py` and `compression.py` import from there.
Alternatively, inline the truncation logic in `configure.py` — it is a short
pure function that does not logically belong in the compression module.

---

### ARCH-047-03 — P1 Contract Violation: `handler.py` Imports `UserCancelledRun` from the Wrong Module

**File:** `src/assistant/handler.py:42`

```python
from src.orchestration.runner import UserCancelledRun
```

**Description:**

`UserCancelledRun` is defined in `src/agent/safety.py`. The canonical import in
all other modules (`runner.py`, `graph.py`, `phases.py`, `cogtrix.py`) is:

```python
from src.agent.safety import UserCancelledRun
```

`handler.py` imports it from `src.orchestration.runner`, which only re-exports
it because `runner.py` does `from src.agent.safety import UserCancelledRun` at
the top level. This works today but:

1. Creates a fragile re-export dependency — if `runner.py` ever changes its
   import to `from __future__ import annotations` + a `TYPE_CHECKING` guard,
   the re-export disappears at runtime.
2. Makes the handler layer depend on the orchestration layer just to get a
   sentinel exception class that belongs in the agent layer.
3. Misleads any future reader into thinking `UserCancelledRun` lives in `runner`.

**Fix:** Change `handler.py:42` to:
```python
from src.agent.safety import UserCancelledRun
```

---

### ARCH-047-04 — P1 Clock-Mixing Bug in `ToolCallLogger._evict_stale`

**File:** `src/orchestration/runner.py:86-93`

```python
def _evict_stale(self) -> None:
    now = time.monotonic()        # used for rate-limiting the eviction pass
    if now - self._last_evict < self._EVICT_INTERVAL:
        return
    self._last_evict = now
    cutoff = time.time() - self._STALE_TIMEOUT   # wall clock
    stale_keys = [k for k, ts in self._tool_start_times.items() if ts < cutoff]
```

`_last_evict` is compared using `time.monotonic()` but the entries in
`_tool_start_times` are stored with `time.time()` (wall clock, line 100).
`cutoff` is computed from `time.time()`. This is internally consistent for the
stale-check, but `_last_evict` uses a different clock than the timestamps it
guards against.

**The actual bug:** If system time is adjusted backward (NTP slew, DST, daylight
saving, VM clock drift), `time.time()` can move backward. A `cutoff` computed
from a backward-moved clock could be less than stored timestamps, making the
stale check always skip eviction until the clock catches up — the stale entries
accumulate indefinitely.

**Fix:** Store start times with `time.monotonic()` as well, or use `time.time()`
throughout (accepting that monotonic-based rate-limiting and wall-clock stale
checks are compared on different scales, which is safe but reads confusingly).
The cleanest fix is to store start times with `time.monotonic()` consistently:

```python
# on_tool_start:
self._tool_start_times[key] = time.monotonic()

# in _evict_stale:
cutoff = now - self._STALE_TIMEOUT
stale_keys = [k for k, ts in self._tool_start_times.items() if ts < cutoff]
```

Duration calculations in `on_tool_end` would also use `time.monotonic()`,
making durations clock-drift-safe.

---

### ARCH-047-05 — P1 Mutable Shared State: `_active_names` and `_tool_lookup` Are Aliased, Not Copied, in `process_tools`

**File:** `src/orchestration/graph.py:636-637`

```python
tool_lookup_ref = _tool_lookup   # alias, not copy
active_names_ref = _active_names  # alias, not copy
```

**Description:**

`_tool_lookup` and `_active_names` are closure-captured mutable references.
`process_tools` creates `tool_lookup_ref` and `active_names_ref` as *aliases*
(same object identity), then mutates them directly in the expansion path (lines
716-718, 915-917, 949-956).

This is intentional by design — mutations to the aliases propagate back to the
closed-over `_tool_lookup` and `_active_names`, which is how tool expansion
persists across graph steps.

**However**, when `parallel_tool_execution=True`, `_invoke_one` is called from
multiple worker threads (lines 667, 844). `_invoke_one` reads `_tool_lookup` via
closure (`tool = _tool_lookup.get(tool_name)` at line 595) while `process_tools`
can concurrently mutate `_tool_lookup` in the expansion block.

The expansion block is executed only in the serial-first path (after all parallel
calls complete), so the race window is: thread A executing a parallel `_invoke_one`
reads `_tool_lookup` while thread B processes an expansion triggered by a
`request_tools` in `serial_first`. This ordering should not occur simultaneously
by design — serial-first is executed before parallel — but the guard relies on
the programmer's sequencing discipline, not a lock. If future changes permute
the order or if a serial-first call triggers expansion that starts a parallel
batch, the dict is accessed without mutual exclusion.

**Fix:** Access to `_tool_lookup` inside `_invoke_one` should snapshot at call
time: `tool = dict(tool_lookup_ref).get(tool_name)` is too expensive, but a
single read under a short `threading.Lock` or a module-level `threading.RLock`
guarding `_tool_lookup` mutations would suffice. The simpler approach is to
pass `_tool_lookup` as an argument to `_invoke_one` rather than closing over it,
making the snapshot explicit.

---

### ARCH-047-06 — P2 Missing Abstraction: Repeated `asyncio.to_thread(mm.save)` Pattern Has No Canonical Helper in the API Layer

**Files:** `src/api/session_bridge.py:500-511`, `src/api/turn_runner.py:348-354`,
`src/api/routes/memory.py` (multiple locations)

**Description:**

The pattern `await asyncio.to_thread(mm.save)` with `except Exception` and a
`log.warning` appears at least four times across the API layer. Each call site
duplicates the error handling. When `_save_memory` in `session_bridge.py` wraps
this correctly but `turn_runner._update_and_save` wraps `update + save` instead,
there are two divergent error handling shapes for the same logical operation.

**Fix:** Add a single `_safe_memory_save(mm, session_id)` async helper in
`session_bridge.py` (alongside `_save_memory`) that both `session_bridge` and
`turn_runner` import. This helper encapsulates the `asyncio.to_thread` + logging
pattern and gives a single place to add future features (e.g., save timeouts,
retry logic, metrics).

---

### ARCH-047-07 — P2 God Parameter: `build_agent_graph` Has 18 Parameters with a Redundant Compatibility Layer

**File:** `src/orchestration/graph.py:324-346`

```python
def build_agent_graph(
    llm: Any = None,
    system_prompt: str = "",
    active_tools_list: list | None = None,
    available_tools: dict | None = None,
    registry: Any = None,
    approvals: set | None = None,
    max_context_tokens: int | None = None,
    preset_tools: set[str] | None = None,
    context_compression: bool = True,
    compression_min_age: int = ...,
    compression_min_chars: int = ...,
    compression_llm: Any = None,
    tool_call_guard: Any | None = None,
    session_state: SessionState | None = None,
    confirmation_ui: Any | None = None,
    on_tool_expansion: Any | None = None,
    parallel_tool_execution: bool = True,
    *,
    config: AgentRunConfig | None = None,
    bound_cache: OrderedDict | None = None,
    compression_cache_in: dict[str, str] | None = None,
) -> Any:
```

Lines 366-394 then re-unpack `config` back into the individual variables. This
means all 18 positional parameters exist solely for backward compatibility —
every real call site now passes `config=AgentRunConfig(...)`. The dual-interface
layer adds ~30 lines of conditional assignment noise that must be maintained in
sync with `AgentRunConfig` every time a new field is added.

**Description of risk:** When a new field is added to `AgentRunConfig` (e.g.,
`research_delegate_enabled`), it is easy to forget to add the corresponding
keyword parameter to `build_agent_graph` and the corresponding `if config.X`
extraction block. This has already caused `research_delegate_enabled` to be
ignored in `build_agent_graph` — it only appears in `turn_runner.py:129` via
`getattr(run_config, "research_delegate_enabled", True)`.

**Fix:** Deprecate the individual keyword parameters. Require callers to use
`config: AgentRunConfig`. Keep the keyword parameters for one release cycle with
a `DeprecationWarning`, then remove them. The internal extraction block becomes
unnecessary — just read `config.field` directly.

---

### ARCH-047-08 — P2 Dead Code: `AgentRunConfig` Has No `get_provider_config()` Method but One Call Site Depends on It

**File:** `src/orchestration/phases.py:235-257`

As documented in ARCH-047-01, `build_llm_for_decomposition` calls
`config.get_provider_config()`. When called from the API path, `config` is an
`AgentRunConfig` with no such method. The fallback `except Exception` hides the
failure. The `build_llm_for_decomposition` function is dead code for all API
callers — it always returns `None` via the exception handler. The subsequent
`if llm is None: return agent_response` silently degrades to returning the
unmodified response.

This means **forced delegation never works in API mode**. Users requesting the
`delegate` mode in the web frontend receive the original agent response silently,
with no error indicator.

This is a consequence of ARCH-047-01 and should be fixed together with it.

---

### ARCH-047-09 — P2 Missing Null Guard: `_build_run_config` Sets `system_prompt` to Empty String When Absent

**File:** `src/api/session_bridge.py:283`

```python
system_prompt = config.get("system_prompt") or ""
...
return AgentRunConfig(
    ...
    system_prompt=system_prompt or None,
    ...
)
```

This correctly resolves to `None` when empty. However, in `build_agent_graph`
at line 369:

```python
if config.system_prompt is not None:
    system_prompt = config.system_prompt
```

A session with an explicitly empty `system_prompt=""` in its config JSON would
result in `config.system_prompt = None` (correct) and thus fall back to the
default `system_prompt=""` passed to `build_agent_graph`. This is not a bug but
it is fragile: if the `or None` coercion is ever removed (e.g., by a developer
who finds it confusing), empty strings will silently override the default.

**Fix:** Document the invariant explicitly or add a validator to `AgentRunConfig`
that coerces `system_prompt=""` to `None`.

---

## Summary Table

| ID | Severity | Category | File(s) | Fix Complexity |
|----|----------|----------|---------|----------------|
| ARCH-047-01 | P0 | Contract Violation | `phases.py`, `turn_runner.py` | Low |
| ARCH-047-02 | P1 | Coupling Violation | `tools/configure.py`, `orchestration/compression.py` | Medium |
| ARCH-047-03 | P1 | Wrong Import Path | `assistant/handler.py` | Trivial |
| ARCH-047-04 | P1 | Clock-Mixing Bug | `orchestration/runner.py` | Low |
| ARCH-047-05 | P1 | Mutable Shared State | `orchestration/graph.py` | Medium |
| ARCH-047-06 | P2 | Missing Abstraction | `api/session_bridge.py`, `api/turn_runner.py` | Low |
| ARCH-047-07 | P2 | God Parameter | `orchestration/graph.py` | Medium |
| ARCH-047-08 | P2 | Dead Code (consequence of 01) | `orchestration/phases.py` | Low |
| ARCH-047-09 | P2 | Missing Null Guard | `api/session_bridge.py` | Trivial |

---

## Decision

All findings are accepted for remediation. Priority order:

1. **ARCH-047-01 + 08** (P0) — forced delegation silently broken in API mode.
   Fix `force_delegation` to accept `llm: Any` instead of `config: Any`.
2. **ARCH-047-03** (P1, trivial) — fix the wrong import in `handler.py`.
3. **ARCH-047-04** (P1) — fix clock mixing in `ToolCallLogger`.
4. **ARCH-047-02** (P1) — resolve circular import risk between `tools/configure`
   and `orchestration/compression`.
5. **ARCH-047-05** (P1) — assess actual race window; add a comment or a minimal
   guard if the current sequencing guarantee is insufficient.
6. **ARCH-047-06, 07, 09** (P2) — addressed in a follow-up cleanup sprint.

---

## Consequences

- Fixing ARCH-047-01 makes forced delegation functional in API mode for the
  first time.
- Fixing ARCH-047-02 eliminates a latent circular import that currently works
  only due to Python's module cache ordering.
- Fixing ARCH-047-03 is a one-line change with no risk.
- Fixing ARCH-047-04 makes tool-call duration logging clock-drift-safe.
- Fixing ARCH-047-07 in a future sprint will reduce `build_agent_graph`'s
  parameter count from 20 to 3 (`config`, `registry`, `approvals`), making the
  API surface match its actual usage.
