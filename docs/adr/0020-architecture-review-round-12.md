# ADR-0020: Architecture Review — Round 12

**Date:** 2026-02-27
**Status:** Informational
**Author:** architect (Claude Sonnet 4.6)

---

## Context

This is the twelfth cross-cutting architecture review of the Cogtrix codebase.
Previous rounds identified ARCH-001 through ARCH-020 (documented in ADR-0019).
This round verifies the quality of Round 11 fixes and searches for new structural
issues.

Files read: `src/assistant/guardrails.py`, `src/assistant/handler.py`,
`src/orchestration/runner.py`, `src/orchestration/graph.py`,
`src/orchestration/phases.py`, `src/orchestration/run_config.py`,
`src/orchestration/session_orchestrator.py`, `src/orchestration/session_state.py`,
`src/memory/manager.py`, `src/memory/modes/conversation.py`,
`src/memory/modes/reasoning.py`, `src/agent/core.py` (trim function),
`src/agent/safety.py`, `src/config.py`, `src/providers/__init__.py`,
`src/tools/configure.py`, `cogtrix.py` (targeted sections).

---

## Section 1: Round 11 Fix Verification

### 1A — `check_and_record()` pattern in `guardrails.py` — CLEAN

`ChatRateLimiter.check_and_record()` (lines 388–421) correctly holds the lock
across the full check-and-record sequence. The new `GuardrailPipeline.check_input()`
calls `check_and_record()` at line 722 instead of the two-phase `check()` +
`record()` pattern. The old `ChatRateLimiter.check()` method (lines 357–386)
is still present but is no longer called from `check_input()`.

**Residual issue (ARCH-100):** `ChatRateLimiter.check()` is now dead code inside
the pipeline path. `GuardrailPipeline.record_message()` (line 749) still calls
`self._rate_limiter.record()`, making the public `record_message` API misleadingly
suggest external callers must record separately — but `check_input` already records.
Tests at `test_assistant_guardrails.py:1146` call `pipeline.record_message()` as
if external recording is still required, which double-counts messages.

### 1B — `session_state=_session` threading in `cogtrix.py` — MOSTLY CLEAN

All six call sites in `cogtrix.py` where `session_state` is wired to agent
execution now pass `_session` explicitly (lines 2591, 2719, 3795, 4095, 4216).
The `create_safe_tool_wrapper` shim at line 2480 retains the old fallback
`session_state or _session`. Since all callers of the shim that originate from
`cogtrix.py` pass `session_state=None`, the fallback always activates and the
ARCH-001 concern (implicit global) technically persists in the shim.

The shim's fallback is not new regression — it was already documented in ARCH-001
— but it was not eliminated by the Round 11 work. See ARCH-101 below.

### 1C — Removal of `_wait_for_background()` — NO ORDERING ISSUE

All three memory mode `save()` methods call `self.join_background()` before
writing to disk (`conversation.py:97`, `code.py:201`, `reasoning.py:297`).
The base class `save()` also calls `join_background()` (manager.py:712), making
the join happen twice on a normal `save()` call. The second join is a no-op
(the thread is already joined), so there is no ordering issue, but it represents
minor redundancy documented in ARCH-102.

### 1D — O(n²) fix in `_trim_to_token_budget` — CORRECT

The fix at `src/agent/core.py:450–456` uses slice semantics correctly:

```python
token_costs = [_estimate_msg_tokens(m) for m in history]
total_history = sum(token_costs)
drop_count = 0
while drop_count < len(history) and total_history > history_budget:
    total_history -= token_costs[drop_count]
    drop_count += 1
history = history[drop_count:]
```

This is a single-pass accumulation with O(n) behavior. `token_costs[drop_count]`
correctly tracks costs in the same order as `history`. The subsequent slice
`history[drop_count:]` is semantically equivalent to the former `pop(0)` loop
but avoids the O(n²) worst case. The orphan-stripping loop that follows is also
O(n) via slicing. Fix is correct.

---

## Section 2: New Findings

### ARCH-100 — `ChatRateLimiter.check()` is dead code and `record_message` API is misleading (Low)

**Concern.** After the Round 11 fix, `GuardrailPipeline.check_input()` calls
`check_and_record()` which atomically checks and records. The legacy
`ChatRateLimiter.check()` method is no longer reachable from any production
pipeline path. However, `GuardrailPipeline.record_message()` still delegates to
`self._rate_limiter.record(chat_id)`, implying an external caller should call it
after a message passes. This creates a confusing dual-API: `check_input` already
records, so any subsequent `record_message` call double-counts the message.

The existing test suite does call `pipeline.record_message("chat1")` before
`check_input()`, which seeds the window with an extra entry, making rate-limit
tests non-representative of production flow.

**Impact.** Tests that assert rate limiting at threshold N may pass when production
behavior (with only `check_input`) would not block until N+1. The dead
`ChatRateLimiter.check()` method also creates maintenance confusion: a future
developer reading the class will not know which `check` variant is the live one.

**Recommendation.** Remove `GuardrailPipeline.record_message()` entirely (it
is unused in `handler.py`). Remove `ChatRateLimiter.check()`. Update tests to
call only `check_input()`. This collapses the split API to a single correct path.

**Files:** `Cogtrix/src/assistant/guardrails.py`

---

### ARCH-101 — `create_safe_tool_wrapper` shim in `cogtrix.py` still falls back to global `_session` (Low-Medium)

**Concern.** ARCH-001 recommended removing the `session_state or _session`
fallback in the `create_safe_tool_wrapper` shim at `cogtrix.py:2480`. This was
not done in Round 11. Every call site in `cogtrix.py` passes `session_state=None`
to the shim (the parameter has a default of `None`). The fallback therefore
silently activates every time, and the shim body never uses the supplied argument.
The explicit parameter is effectively dead.

**Impact.** Any unit test that calls `create_safe_tool_wrapper` without injecting
a `SessionState` will operate on the module-level global `_session`. The denials,
approvals, and `deny_all` state from previous test executions contaminates later
tests. In assistant mode, `handler.py` creates its own `SessionState` and passes
it to `run_agent`, bypassing the shim entirely — so assistant mode is not affected,
but the shim in interactive mode remains a hidden coupling.

**Recommendation.** Change the shim signature to require `session_state:
SessionState` (no default). Update all call sites in `cogtrix.py` to pass
`_session` explicitly. Delete the fallback `or _session`. This is a one-line
change per call site.

**Files:** `Cogtrix/cogtrix.py` (line 2480)

---

### ARCH-102 — Double `join_background()` on every `save()` call (Negligible)

**Concern.** Each memory mode subclass (`ConversationMemoryManager`,
`ReasoningMemoryManager`, `CodeMemoryManager`) calls `self.join_background()` at
the top of its `save()` override, then calls `super().save()` which calls
`join_background()` again (manager.py:712). For the common case where no
background thread is running, `join_background()` checks `self._bg_thread is not
None and self._bg_thread.is_alive()`, which is two attribute reads and a bool.
The overhead is negligible. When a background thread is running, `join()` is
called twice on a completed thread; `thread.join()` on a finished thread is
immediate.

**Impact.** No functional issue. The pattern is slightly inconsistent and may
confuse future contributors about who is responsible for joining.

**Recommendation.** Either remove the `join_background()` call from all subclass
`save()` overrides (trusting the base class to join), or remove it from the base
class `save()`. Option A (remove from subclasses) is preferred because the base
class is the natural owner of background-thread lifecycle.

**Files:** `Cogtrix/src/memory/modes/conversation.py:97`,
`Cogtrix/src/memory/modes/reasoning.py:297`,
`Cogtrix/src/memory/modes/code.py:201`

---

### ARCH-103 — `_BLOCKED_RESPONSE` imported from a private module-level name (Low)

**Concern.** `handler.py` line 17 imports `_BLOCKED_RESPONSE` from
`src.assistant.guardrails`:

```python
from src.assistant.guardrails import _BLOCKED_RESPONSE, GuardrailPipeline
```

`_BLOCKED_RESPONSE` is a module-level constant prefixed with `_`, signaling it
is intended as a private implementation detail of `guardrails.py`. Importing a
`_`-prefixed name across module boundaries violates Python convention and breaks
encapsulation. If the message text changes, it must change in one place — but
the import signals it is module-private.

**Impact.** Low. Static analysis tools (Pyright, ruff) treat `_`-prefixed names
as private and will warn on external imports in strict mode. The coupling itself
is benign since both files are in the same package.

**Recommendation.** Either rename `_BLOCKED_RESPONSE` to `BLOCKED_RESPONSE`
(making it a public constant of the guardrails module), or move it to a shared
`src/assistant/constants.py`. The former is simpler.

**Files:** `Cogtrix/src/assistant/guardrails.py` (line 171),
`Cogtrix/src/assistant/handler.py` (line 17)

---

### ARCH-104 — Inconsistent exception types between `ProviderConfig` and `ModelConfig` validation (Low)

**Concern.** `ProviderConfig.__post_init__()` raises `ConfigError` on invalid
fields (temperature, num_ctx, max_tokens, type). `ModelConfig.__post_init__()`
raises `ValueError` for the same categories of invalid input (temperature, num_ctx,
max_tokens). The two classes are used together in the config hierarchy and both
validated during config load. Callers that catch `ConfigError` to present
user-friendly messages will silently swallow `ValueError` from `ModelConfig`
as an unhandled exception, crashing the process.

**Impact.** Medium. The `_apply_config_file()` function in `config.py` (called
by `load_config()`) constructs both `ProviderConfig` and `ModelConfig` instances.
If a `ModelConfig` has an out-of-range temperature, it raises `ValueError`, which
propagates up without being caught by the `ConfigError`-catching wrapper that
formats errors for the user. Observed exception types: `ConfigError` (intended),
`ValueError` (unexpected escape from the config subsystem).

**Recommendation.** Change `ModelConfig.__post_init__()` to raise `ConfigError`
with a field path prefix (e.g., `models.<alias>.temperature`) consistent with
`ProviderConfig`. This makes the config subsystem emit one exception type.

**Files:** `Cogtrix/src/config.py` (lines 192–198)

---

### ARCH-105 — `_save_hybrid_meta` reads `_summary` under lock then writes outside lock (Theoretical Race) (Low)

**Concern.** `BaseMemoryManager._save_hybrid_meta()` (manager.py:217–247) reads
`_summary` and `_summary_msg_idx` inside `self._hybrid_lock` (lines 219–221),
then releases the lock and writes those values to disk. Between the lock release
and the disk write, the background thread (`_run_slow_path`) could acquire the
same lock and update `_summary`. The snapshot captured before the lock release
would then be stale at write time.

This is a read-copy-outside-lock pattern: the values are correctly snapshotted
under the lock (avoiding a torn read), but the snapshot may be behind what the
background thread has written by the time disk I/O completes.

**Impact.** The practical impact is low because `_save_hybrid_meta()` is always
called after `join_background()` in `save()`, which guarantees the background
thread has completed before the snapshot is taken. The one path where this could
race is `_run_slow_path` itself, which calls `self._save_hybrid_meta()` at
line 361 — but this runs inside the background thread, so the background thread
is by definition not racing with itself.

**Impact level:** Negligible in current control flow. However, if a future caller
ever invokes `_save_hybrid_meta()` without first joining the background thread,
the race would materialize.

**Recommendation.** Add a comment to `_save_hybrid_meta()` documenting the
precondition: "Must be called after `join_background()` or from within
`_run_slow_path()`." Alternatively, restructure to hold the snapshot inside the
lock all the way to the JSON serialization step (copying to a local variable
avoids holding the lock during I/O).

**Files:** `Cogtrix/src/memory/manager.py` (lines 217–247)

---

### ARCH-106 — `_tool_logger` module-level singleton in `runner.py` has a redundant alias in `cogtrix.py` (Low)

**Concern.** `runner.py:67` creates `_tool_logger = ToolCallLogger()` as a
process-level singleton. `cogtrix.py:264` creates a second separate instance:
`_tool_logger = ToolCallLogger()`. The `cogtrix.py` alias is a different object
than the one in `runner.py`. Both have the same name but are entirely independent.
`log_tool_calls_from_result()` uses the `runner.py` singleton exclusively; the
`cogtrix.py` alias is never used by any production code path (grep confirms zero
call sites in `cogtrix.py` that invoke `_tool_logger` directly).

This was identified as ARCH-002 in Round 11 (the singleton has no lock on
`_tool_start_times`) but the dead alias was not mentioned. The alias creates
confusion: a reader of `cogtrix.py` sees what appears to be a logger being
configured, but it has no effect.

**Impact.** Low. The alias is dead code. Removing it eliminates confusion. The
underlying lock absence on `_tool_start_times` (ARCH-002) remains open.

**Recommendation.** Delete the `_tool_logger = ToolCallLogger()` line from
`cogtrix.py:264`. It imports `ToolCallLogger` from `runner.py` only to create
a redundant instance. The shim aliases (`_format_agent_error`, `_is_valid_response`,
`_extract_ai_content`) at lines 265–267 are potentially used by tests and should
remain.

**Files:** `Cogtrix/cogtrix.py` (line 264)

---

### ARCH-107 — `ViolationTracker._save_snapshot()` calls disk I/O while holding the caller's lock (Low)

**Concern.** `ViolationTracker.record_violation()` (guardrails.py:480–486) holds
`self._lock` across the entire body, including a call to `self._save_snapshot()`
which performs file I/O (tempfile creation, JSON serialization, `os.replace`).
Disk I/O under a lock blocks all concurrent readers (e.g., `is_blacklisted()`)
for the duration of the write. On a slow filesystem or under I/O pressure, this
could stall all concurrent message handling threads for tens of milliseconds.

**Impact.** Medium in high-throughput assistant mode. Each new violation (injection
attempt, Unicode steganography, etc.) causes the violation-tracking lock to be
held across a full disk write. `is_blacklisted()` also acquires `_lock`, so
legitimate messages arriving concurrently are blocked.

**Recommendation.** Snapshot under lock, release lock, then write to disk. The
current `_save()` method (line 514) already does this correctly (acquires lock,
snapshots, releases, calls `_save_snapshot()`). Change `record_violation()` to
use the same pattern: acquire lock, mutate state and capture snapshot, release
lock, then call `_save_snapshot()` outside the lock.

```python
def record_violation(self, chat_id: str) -> None:
    with self._lock:
        if chat_id not in self._violations:
            self._violations[chat_id] = deque()
        self._violations[chat_id].append(time.time())
        snapshot = {cid: list(ts) for cid, ts in self._violations.items()}
    self._save_snapshot(snapshot)  # outside lock
```

**Files:** `Cogtrix/src/assistant/guardrails.py` (lines 480–486)

---

### ARCH-108 — Logging style inconsistency: `log =`, `_log =`, and `get_logger()` per-call (Low)

**Concern.** The codebase uses three distinct logging patterns with no enforced
standard:

1. Module-level `log = logging.getLogger("cogtrix")` — used in `guardrails.py`,
   `handler.py`, `session_orchestrator.py`, `manager.py`, `deep_think.py`,
   `summarizer.py`, `recall.py`, `config.py` (`_log`), `setup_wizard.py`, etc.
2. Module-level `log = get_logger()` — used in `intent.py`.
3. Per-call-site `log = get_logger()` — used in `graph.py`, `compression.py`,
   `runner.py`, `phases.py`, `agent/core.py`, `agent/safety.py`,
   `prompt/optimizer.py`, `tools/configure.py`, `tools/delegate.py`, etc.
4. Mixed `_log` (private alias) in `config.py`.

`get_logger()` returns a `CogtrixLoggerAdapter` that attaches a `request_id`
context variable. Modules using `logging.getLogger("cogtrix")` directly bypass
the adapter and never attach request IDs to their messages. This makes log
correlation across a request impossible for those modules.

**Impact.** Medium for observability. Modules that bypass `get_logger()` (notably
the assistant layer, memory layer, and config layer) emit log records with no
`request_id`, making it impossible to correlate a single assistant-mode message's
full lifecycle across modules. The `CogtrixFormatter` adds a `-` when no
request_id is present, so output is not broken — but it defeats the purpose of
the context variable.

**Recommendation.** Standardize all modules on `get_logger()` from
`src.logging_config`. Replace `logging.getLogger("cogtrix")` with
`get_logger()` as a module-level assignment where the logger is used frequently,
or keep it as a per-call import in modules with sparse logging. Eliminate the
`_log` alias in `config.py` in favor of `log`. This is a mechanical change with
no behavioral risk.

**Files:** Affects: `src/assistant/guardrails.py:23`, `src/assistant/handler.py:20`,
`src/orchestration/session_orchestrator.py:9`, `src/memory/manager.py:35`,
`src/memory/summarizer.py:15`, `src/memory/recall.py:23`, `src/memory/json_store.py:15`,
`src/config.py:65`, `src/tools/deep_think.py:51`, `src/tools/web_search.py` (no logger?),
`src/tools/exa_search.py:43`, `src/tools/serpapi_search.py:47`,
`src/tools/tavily_search.py:39`, `src/tools/google_search.py:43`,
`src/tools/brave_search.py:45`, `src/setup_wizard.py:45`,
`src/assistant/service.py:25`, `src/assistant/session.py:17`,
`src/assistant/poller.py:17`, `src/assistant/knowledge.py:23`,
`src/assistant/channels/telegram.py:16`, `src/assistant/channels/whatsapp.py:16`

---

### ARCH-109 — `process_tools` node rebuilds the `tool_lookup` dict on every invocation (Low)

**Concern.** Inside `build_agent_graph()` in `graph.py`, the `process_tools`
closure rebuilds `tool_lookup` at lines 338–340 on every call:

```python
tool_lookup = {getattr(t, "name", ""): t for t in active_tools_list}
active_names = set(tool_lookup.keys())
active_names.discard("")
```

`active_tools_list` is a mutable list that grows as tools are added via
`request_tools`. For a session with 30+ active tools the rebuild is O(n) per
LLM call. The `call_model` node uses a fingerprint cache (`_bound_cache`) to
avoid redundant `bind_tools()` calls, but `process_tools` has no equivalent
shortcut for the lookup dict.

**Impact.** Low in practice (dict construction of ~30 items is microseconds).
The pattern becomes notable only when `active_tools_list` grows very large
(100+ tools). The bigger architectural concern is that `tool_lookup` is a local
variable inside `process_tools` while `active_tools_list` is a captured mutable
reference — the two must be kept in sync manually, creating a subtle coupling.
If any path mutates `active_tools_list` without updating `tool_lookup`,
calls will route to stale tool objects.

**Recommendation.** Derive `tool_lookup` lazily (rebuild only when
`active_tools_list` changes) by keeping a cached `dict` alongside a version
counter or fingerprint. Alternatively, replace `active_tools_list` with a
`dict[str, tool]` throughout so there is a single source of truth and the
separate lookup is unnecessary. This is a medium-effort refactor but eliminates
the in/out-of-sync risk between the list and the dict.

**Files:** `Cogtrix/src/orchestration/graph.py` (lines 338–340)

---

### ARCH-110 — `phases.py` exceeds 900 lines with mixed responsibilities (Medium)

**Concern.** `src/orchestration/phases.py` is 929 lines and contains:
- Research delegate pipeline functions (`extract_fetched_urls`, `run_research_delegate`)
- Deep-think pipeline functions (`force_deep_think`, `was_deep_think_called`,
  `deep_think_had_good_context`)
- Execution phase functions (`run_execution_phase`, `agent_performed_writes`)
- Step-limit recovery (`recover_from_step_limit`, `is_step_limit_apology`,
  `extract_partial_results`)
- Delegation forcing (`force_delegation`, `build_llm_for_decomposition`)
- Text utility (`preserve_tables_for_markdown`, `collect_tool_outputs`)

These are four distinct sub-pipelines, a text formatter, and two message-scanning
utilities. The single-responsibility principle is stretched across the full file.

**Impact.** Medium for maintainability. The file is already the second largest
in `src/orchestration/` after cogtrix.py's orchestration section. Adding new
pipeline stages (e.g., a new agent delegation variant) will be difficult to locate.
The `preserve_tables_for_markdown` function has no business being in
`orchestration/` — it is a pure text-processing utility.

**Recommendation.** Split into:
- `src/orchestration/research.py` — research delegate pipeline
  (`extract_fetched_urls`, `run_research_delegate`, `extract_turn_messages`,
  `collect_tool_outputs`, `agent_used_web_tools`)
- `src/orchestration/recovery.py` — step-limit recovery
  (`recover_from_step_limit`, `is_step_limit_apology`, `extract_partial_results`)
- `src/orchestration/execution.py` — execution phase and deep-think forcing
  (`run_execution_phase`, `force_deep_think`, `agent_performed_writes`,
  `was_deep_think_called`, `deep_think_had_good_context`, `force_delegation`,
  `build_llm_for_decomposition`)
- Move `preserve_tables_for_markdown` to `src/cli/format.py` (pure text utility)
- Keep `phases.py` as a thin re-export shim for backward compatibility

This extraction follows the same pattern as the earlier extraction of
`session_orchestrator.py` and `session_state.py`.

**Files:** `Cogtrix/src/orchestration/phases.py`

---

### ARCH-111 — Thread inventory: no explicit documentation of all daemon threads (Low)

**Concern.** The system currently runs the following daemon threads (confirmed
by code scan):

| Thread name | Module | Purpose | Lock coverage |
|---|---|---|---|
| `escape-monitor` | `src/cli/escape_monitor.py` | Detects Escape key during agent run | `_lock`, `_terminal_lock`, `_stop_event` |
| `mcp-event-loop` | `src/mcp_client.py` | asyncio loop for MCP server comms | None (isolated loop) |
| `memory-slow-path` | `src/memory/manager.py` | Summarization + vector embedding | `_hybrid_lock` |
| Unnamed (spinner) | `src/ui/spinner.py` | Terminal animation | `_lock` |
| Channel pollers | `src/assistant/poller.py` | Per-channel message polling | `_stop_event` |
| Eviction thread | `src/assistant/poller.py` | Evicts idle sessions | (uses `_session_mgr._lock`) |
| Worker threads (N) | `src/assistant/service.py` | Concurrent message dispatch | Per-session `session.lock` |

No documentation of these threads exists in CLAUDE.md or any ADR. The thread
pool in `AssistantService` (`ThreadPoolExecutor`) is also not documented.

**Potential deadlock path:** `session.lock` (in `handler.py:98`) is a
`threading.Lock` held across the entire message handling pipeline. If
`memory_manager.save()` is called inside this lock (line 165 of handler.py),
and `save()` calls `join_background()` (which blocks waiting for
`memory-slow-path` to finish), and `memory-slow-path` attempts to acquire
any other lock held by the message handler, a deadlock would result. Currently
`_run_slow_path` only acquires `_hybrid_lock` (memory-internal), so no deadlock
exists today. However, if `_run_slow_path` were ever extended to call back into
a shared resource also locked by the handler thread, the cycle would close.

**Recommendation.** Document the full thread inventory in CLAUDE.md under
"Concurrency model." Add a comment in `handler.py` flagging that
`memory_manager.save()` is called under `session.lock` and documenting the
locking order: `session.lock -> _hybrid_lock`. This serves as a guard rail for
future contributors.

**Files:** `CLAUDE.md`, `Cogtrix/src/assistant/handler.py` (line 165)

---

### ARCH-112 — `AgentRunConfig` uses `Any` for all typed fields, defeating type safety (Low)

**Concern.** `AgentRunConfig` (run_config.py) declares all its fields as `Any`:
`llm: Any`, `available_tools: dict[str, Any] | None`, `active_tools_list: list[Any] | None`,
`session_state: Any`, `confirmation_ui: Any | None`, `on_tool_expansion: Any | None`, etc.
The concrete types are known — `llm` is a LangChain `BaseChatModel`,
`session_state` is `SessionState`, `confirmation_ui` implements `ConfirmationUI` —
but the dataclass provides no type enforcement. Pyright sees every field access on
these members as `Any`, defeating its inference for all downstream code.

**Impact.** Low. The code works at runtime. The risk is that a caller passing
the wrong type (e.g., `session_state=None` when a `SessionState` is required)
receives no static warning. Given that ARCH-001/ARCH-101 track a real bug caused
by exactly this pattern (passing `None` silently activating the global fallback),
stronger typing would prevent the next instance.

**Recommendation.** Use `TYPE_CHECKING` guards to annotate concrete types:
`llm: BaseChatModel | None`, `session_state: SessionState | None`,
`confirmation_ui: ConfirmationUI | None`. This avoids circular import issues at
runtime (the imports are only visible to the type checker) while giving Pyright
full inference.

**Files:** `Cogtrix/src/orchestration/run_config.py`

---

## Summary Table

| ID | Concern | Severity | Action Required |
|---|---|---|---|
| ARCH-100 | `record_message` dead API + double-counting in tests | Low | Yes — remove `record_message`, `check()` |
| ARCH-101 | `create_safe_tool_wrapper` shim still falls back to `_session` | Low-Med | Yes — remove fallback |
| ARCH-102 | Double `join_background()` on every `save()` | Negligible | Yes (cleanup) |
| ARCH-103 | `_BLOCKED_RESPONSE` cross-module import of private name | Low | Yes — rename to public |
| ARCH-104 | `ModelConfig` raises `ValueError`, `ProviderConfig` raises `ConfigError` | Medium | Yes — unify to `ConfigError` |
| ARCH-105 | `_save_hybrid_meta` reads under lock, writes outside | Negligible | Document precondition |
| ARCH-106 | Dead `_tool_logger` alias in `cogtrix.py` | Low | Yes — delete alias |
| ARCH-107 | Disk I/O inside `ViolationTracker` lock in `record_violation` | Medium | Yes — release lock before write |
| ARCH-108 | Three different logging patterns, adapter bypassed by 20+ modules | Medium | Yes — standardize on `get_logger()` |
| ARCH-109 | `tool_lookup` rebuilt every `process_tools` invocation | Low | Document; address when > 100 tools |
| ARCH-110 | `phases.py` mixes 4 distinct sub-pipelines in 929 lines | Medium | Yes — split into 3 modules |
| ARCH-111 | No thread inventory documented; potential future deadlock path | Low | Document in CLAUDE.md |
| ARCH-112 | `AgentRunConfig` uses `Any` throughout, defeats type inference | Low | Yes — add TYPE_CHECKING guards |

---

## Priority Order

1. **ARCH-104** — Unify validation exceptions (correctness risk: user-facing crash on ModelConfig errors)
2. **ARCH-107** — Release lock before disk I/O in `ViolationTracker` (thread safety in assistant mode)
3. **ARCH-101** — Remove `session_state or _session` fallback (carry-over from ARCH-001)
4. **ARCH-100** — Remove dead `record_message` and `check()` APIs
5. **ARCH-108** — Standardize on `get_logger()` (observability, mechanical change)
6. **ARCH-110** — Split `phases.py` (maintainability)
7. **ARCH-103, ARCH-106** — Dead code / naming cleanup

Items ARCH-102, ARCH-105, ARCH-109, ARCH-111, ARCH-112 are low-severity
and can be addressed opportunistically alongside other work.
