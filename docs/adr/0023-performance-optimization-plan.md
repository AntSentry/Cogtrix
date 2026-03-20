# ADR-0023: Performance Optimization Plan — Round 20 Audit Findings

**Status:** Accepted
**Date:** 2026-02-28
**Author:** Architect

---

## Context

A Round 20 performance audit identified seven findings across
`src/orchestration/graph.py`, `src/orchestration/runner.py`,
`src/orchestration/compression.py`, and `src/prompt/optimizer.py`.
Findings were verified against the actual source before planning.
Findings range from pure refactors with zero behavior change (safe) to
structural changes to graph lifetime management (high risk).

Key constraints discovered during code reading:

1. **Circular import**: `runner.py` imports from `graph.py` inside `run_agent()`
   at line 480; `graph.py` imports from `runner.py` inside `route_after_model()`
   at line 672. Moving either to module level creates a real circular import.
   Both deferred imports must remain deferred, but the approach for PERF-404
   can be changed to avoid the import entirely.

2. **runner.py line 478 imports**: The three function-level imports in `run_agent()`
   (`prepare_messages_with_context`, `COMPRESSION_MIN_AGE_CYCLES`,
   `build_agent_graph`, `is_step_limit_apology`) cannot be moved to module level
   because `runner.py` and `graph.py` mutually import each other. However,
   `prepare_messages_with_context` (from `src.agent.core`) and
   `is_step_limit_apology` / `recover_from_step_limit` (from `src.orchestration.phases`)
   have no circular path and CAN be moved to module level safely.

3. **`build_agent_graph` is called every `run_agent()` invocation**: The graph,
   all closures, `_bound_cache`, and `compression_cache` are reconstructed per
   call. For a typical interactive session this is the dominant fixed cost per turn.

4. **`optimize_prompt` and `memory.prepare_context` are sequential**: In both
   the interactive loop (cogtrix.py ~line 4090) and the non-interactive path
   (~line 2549), `prepare_context` completes fully before `optimize_prompt` is
   invoked. The two operations are independent.

---

## Decisions

Three-phase plan ordered by impact-to-risk ratio.

---

## Phase 1 — Pure Refactors (PERF-402, PERF-403, PERF-404, PERF-416)

**Target files:** `src/orchestration/graph.py`, `src/orchestration/runner.py`
**Risk:** Low — no behavior change, no interface change, testable in isolation.

### PERF-404: Inline phantom check in `route_after_model`

**Current** (`graph.py` lines 667–681):
```python
def route_after_model(state: CogtrixState) -> str:
    msgs = state["messages"]
    if not msgs:
        return END

    from src.orchestration.runner import has_phantom_tool_call

    if has_phantom_tool_call({"messages": list(msgs)}):   # copies entire list
        return "handle_phantom"

    last = msgs[-1]
    if isinstance(last, AIMessage) and getattr(last, "tool_calls", None):
        return "process_tools"

    return END
```

**Problem:** `list(msgs)` copies the entire accumulated message history on every
`call_model` cycle just to pass it to `has_phantom_tool_call`, which only reads
the last `AIMessage` in reverse. The function-level import of `has_phantom_tool_call`
also allocates an import lookup object on every call.

**Fix:** Inline the phantom detection logic directly into `route_after_model`.
This eliminates the list copy, the deferred import, and the function call overhead.

```python
def route_after_model(state: CogtrixState) -> str:
    msgs = state["messages"]
    if not msgs:
        return END

    last = msgs[-1]

    # Inline phantom detection: last AIMessage has no content, no tool_calls,
    # but finish_reason == "tool_calls" (vLLM / inference server parse failure).
    if type(last).__name__ == "AIMessage":
        content = getattr(last, "content", "")
        has_content = isinstance(content, str) and bool(content.strip())
        tool_calls = getattr(last, "tool_calls", None)
        if not has_content and not tool_calls:
            meta = getattr(last, "response_metadata", None)
            if meta and isinstance(meta, dict) and meta.get("finish_reason") == "tool_calls":
                return "handle_phantom"
        if tool_calls:
            return "process_tools"

    return END
```

**Test impact:** `has_phantom_tool_call` in `runner.py` must remain — it is also
called from `recover_from_step_limit` in `phases.py` (line 843 area). Its
existing unit tests in `tests/test_agent_graph.py` (`test_phantom_detection_and_recovery`,
`test_phantom_exhaustion`) exercise the graph behavior and remain valid. No
changes to those tests are needed.

**New test needed:** Add `test_route_after_model_phantom_inline` in
`tests/orchestration/test_graph.py` — construct a phantom AIMessage directly
and assert `route_after_model` returns `"handle_phantom"` without importing
`has_phantom_tool_call`.

---

### PERF-403: Avoid message list copy in `call_model` when compression is inactive

**Current** (`graph.py` lines 283–295):
```python
full_messages = [_sys_msg] + list(state["messages"])
if context_compression:
    full_messages = apply_message_compression(
        full_messages,
        ...
    )
response = model.invoke(full_messages, config)
```

**Problem:** `list(state["messages"])` copies the full message history on every
`call_model` cycle. When compression fires, `apply_message_compression` builds
its own copy internally anyway (doc: "Does NOT mutate the input list. Returns a
new list"). So the copy here is doubly redundant when compression fires, and
wasteful when it does not.

**Fix:** Pass a lazy concatenation to `model.invoke`. Python's `itertools.chain`
produces an iterator, but `model.invoke` requires a list. The minimal safe fix
is to avoid the intermediate copy when compression is disabled, and allow
compression to receive the system message prepended directly:

```python
def call_model(state: CogtrixState, config: RunnableConfig) -> dict:
    call_count[0] += 1
    tool_list = list(active_tools_list)
    fingerprint = tuple(getattr(t, "name", "") for t in tool_list) if tool_list else ()
    if fingerprint in _bound_cache:
        _bound_cache.move_to_end(fingerprint)
    else:
        if len(_bound_cache) > 8:
            _bound_cache.popitem(last=False)
        _bound_cache[fingerprint] = llm.bind_tools(tool_list) if tool_list else llm
    model = _bound_cache[fingerprint]

    if context_compression:
        # Compression always returns a new list; prepend sys msg before passing.
        msgs_with_sys = [_sys_msg] + list(state["messages"])
        full_messages = apply_message_compression(
            msgs_with_sys,
            call_count=call_count[0],
            compression_cache=compression_cache,
            llm=compression_llm or llm,
            max_context_tokens=max_context_tokens,
            min_age_cycles=compression_min_age,
            min_chars=compression_min_chars,
        )
    else:
        # No copy needed: build the list directly for invocation.
        full_messages = [_sys_msg] + state["messages"]

    response = model.invoke(full_messages, config)
    return {"messages": [response]}
```

**Note:** When compression does not fire, `apply_message_compression` returns
the input list unchanged (`return messages`). In that path, `[_sys_msg] + list(state["messages"])`
was already creating a full copy anyway. The optimization only materializes
when compression is disabled entirely (i.e., `context_compression=False`), or
when `max_context_tokens` is `None`. In practice most users run with compression
enabled, so the primary gain is eliminating the extra `list()` call inside the
`if context_compression:` branch (the `[_sys_msg] + list(...)` at line 283 is
now only done once, inside the branch, rather than unconditionally before the
branch). For the `context_compression=False` case the gain is eliminating the
full list copy entirely.

**Test impact:** `TestMessageCompression` tests in `tests/test_agent_graph.py`
call `apply_message_compression` directly and are unaffected. The
`test_normal_response_flow` and `test_tool_execution` graph-level tests remain
valid. No new tests needed — the existing behavior contract is unchanged.

---

### PERF-402: Tool fingerprint computed only when tool set changes

**Current** (`graph.py` lines 273–282):
```python
def call_model(state: CogtrixState, config: RunnableConfig) -> dict:
    call_count[0] += 1
    tool_list = list(active_tools_list)
    fingerprint = tuple(getattr(t, "name", "") for t in tool_list) if tool_list else ()
    if fingerprint in _bound_cache:
        _bound_cache.move_to_end(fingerprint)
    else:
        ...
        _bound_cache[fingerprint] = llm.bind_tools(tool_list) if tool_list else llm
    model = _bound_cache[fingerprint]
```

**Problem:** `list(active_tools_list)` and `tuple(getattr(t, "name", "") ...)` both
iterate the full tool list on every `call_model` cycle even when the tool set
has not changed since the last cycle. For sessions with 20+ active tools this
is measurable overhead per cycle.

**Fix:** Add a `_tool_version` counter (a single-element list, same pattern as
`call_count`) to the `build_agent_graph` closure. Increment it in `process_tools`
whenever `tools_activated` or `tools_released` is non-empty (the same condition
that already triggers `expansion_count[0] += 1`). In `call_model`, only rebuild
`tool_list` and `fingerprint` when `_tool_version[0]` differs from `_last_tool_version[0]`.

```python
# In build_agent_graph closure (after line 258):
_tool_version = [0]          # increments when tool set changes
_last_tool_version = [-1]    # sentinel: forces compute on first call
_cached_tool_list: list = []
_cached_fingerprint: tuple = ()

# In call_model (replace lines 274-282):
def call_model(state: CogtrixState, config: RunnableConfig) -> dict:
    call_count[0] += 1
    if _tool_version[0] != _last_tool_version[0]:
        _cached_tool_list[:] = list(active_tools_list)
        _cached_fingerprint_ref = tuple(
            getattr(t, "name", "") for t in _cached_tool_list
        ) if _cached_tool_list else ()
        # Store via mutable container to allow closure mutation
        _cached_fingerprint_box[0] = _cached_fingerprint_ref
        _last_tool_version[0] = _tool_version[0]
    tool_list = _cached_tool_list
    fingerprint = _cached_fingerprint_box[0]
    ...

# In process_tools, after line 610 (existing expansion_count increment):
if tools_activated or tools_released:
    expansion_count[0] += 1
    _tool_version[0] += 1    # signal call_model to recompute fingerprint
    ...
```

**Implementation note:** Python closures cannot rebind a name from an enclosing
scope, so the pattern uses single-element lists (`[0]`) consistently, the same
way `call_count`, `phantom_count`, and `expansion_count` already work. Use two
boxes: `_cached_tool_list` (a list, mutated via `[:]`) and `_cached_fingerprint_box`
(a list holding the tuple).

**Test impact:** `test_call_model_binds_tools` asserts `bind_tools` is called
exactly once. With this change, `bind_tools` is still called exactly once for
a single-tool, single-call session. The test remains valid. Add a new test
`test_tool_fingerprint_not_recomputed_without_expansion` that runs two `call_model`
cycles with no tool expansion and asserts `bind_tools` was called only once.

---

### PERF-416: Move safe module-level imports in `runner.py`

**Current** (`runner.py` lines 478–481 inside `run_agent()`):
```python
from src.agent.core import prepare_messages_with_context
from src.orchestration.compression import COMPRESSION_MIN_AGE_CYCLES, COMPRESSION_MIN_CHARS
from src.orchestration.graph import DEFAULT_RECURSION_LIMIT, build_agent_graph
from src.orchestration.phases import is_step_limit_apology, recover_from_step_limit
```

**Circular import analysis:**

- `runner.py` ← `graph.py`: `graph.py` imports `has_phantom_tool_call` from
  `runner.py` at line 672 (deferred). Moving `build_agent_graph` to `runner.py`
  module level would create `runner → graph → runner`, a real cycle. **Must
  remain deferred.**

- `runner.py` ← `compression.py`: `compression.py` has no import of `runner.py`.
  Safe to move to module level.

- `runner.py` ← `agent.core`: `core.py` does not import `runner.py`. Safe to
  move to module level.

- `runner.py` ← `phases.py`: `phases.py` imports `run_agent` from `runner.py`
  at line 684 (deferred). If `runner.py` imports `phases.py` at module level,
  AND `phases.py` imports `runner.py` at module level, that is a cycle. But
  `phases.py` uses a deferred import. Python resolves this at first call, not
  at import time. However, to be conservative: verify that `phases.py` only
  imports `runner.py` inside functions (confirmed: line 684 and 843 are both
  inside function bodies). This means `runner.py` CAN import `phases.py` at
  module level safely — at the time `runner.py` is first imported, `phases.py`
  has not yet tried to import `runner.py`.

**Safe to move to module level in `runner.py`:**
- `from src.agent.core import prepare_messages_with_context`
- `from src.orchestration.compression import COMPRESSION_MIN_AGE_CYCLES, COMPRESSION_MIN_CHARS`
- `from src.orchestration.phases import is_step_limit_apology, recover_from_step_limit`

**Must remain deferred (keep inside `run_agent()`):**
- `from src.orchestration.graph import DEFAULT_RECURSION_LIMIT, build_agent_graph`

**Also for `graph.py` line 672:**
After applying PERF-404 (inline phantom check), the deferred import
`from src.orchestration.runner import has_phantom_tool_call` in `route_after_model`
is eliminated entirely. No residual circular import concern.

**Test impact:** None. Import mechanics are transparent to unit tests.

---

## Phase 2 — Medium-Risk Optimizations (PERF-401, PERF-405)

**Target files:** `src/orchestration/compression.py`, `cogtrix.py`
**Risk:** Medium — interface additions and concurrent execution. Both changes
are independently deliverable.

### PERF-405: Running total for compression trigger check

**Current** (`compression.py` line 118):
```python
total_chars = sum(len(str(getattr(m, "content", "") or "")) for m in messages)
```

This scans all messages every `call_model` cycle even when compression has not
fired and is unlikely to fire.

**Fix:** Add an optional `total_chars_hint: int | None = None` parameter to
`apply_message_compression`. When provided and non-None, skip the scan and use
the hint directly. The caller (`call_model` in `graph.py`) maintains a running
total.

**New signature:**
```python
def apply_message_compression(
    messages: list,
    call_count: int,
    compression_cache: dict[str, str],
    llm: Any,
    max_context_tokens: int | None,
    min_age_cycles: int = COMPRESSION_MIN_AGE_CYCLES,
    min_chars: int = COMPRESSION_MIN_CHARS,
    total_chars_hint: int | None = None,   # NEW
) -> list:
    ...
    if total_chars_hint is not None:
        total_chars = total_chars_hint
    else:
        total_chars = sum(len(str(getattr(m, "content", "") or "")) for m in messages)
```

**Caller changes in `graph.py`:** Add a `_total_chars` tracker to the
`build_agent_graph` closure (single-element list). Update it in `process_tools`
when tool results are appended (ToolMessage content lengths added) and in
`call_model` when a response is received (AIMessage content length added).
Pass `total_chars_hint=_total_chars[0]` to `apply_message_compression`.

**Correctness constraint:** The hint must be reset to `None` (forcing a rescan)
the first time compression fires, because compressed results reduce the running
total. After the first compression pass, update `_total_chars[0]` from the
returned compressed message list to re-sync. Alternatively, accept a small
over-count (hint always runs ahead); the threshold check is not safety-critical —
running compression a cycle early or late has no correctness impact.

**Simpler approach (recommended for first implementation):** Instead of a
running total, maintain a `_chars_dirty = [True]` flag. Set it True whenever
`process_tools` adds messages. In `call_model`, if `_chars_dirty[0]` is True,
recompute `total_chars` and cache it; set `_chars_dirty[0] = False`. This
avoids the complexity of incremental tracking while still avoiding redundant
scans on back-to-back `call_model` → `call_model` cycles when no tools ran
(which is the common case when the LLM is deliberating without calling tools).

**Test impact:** `apply_message_compression` gains a new optional parameter with
default `None`. All existing tests remain valid unchanged. Add
`test_compression_uses_total_chars_hint` to `tests/test_agent_graph.py`:
verify that when `total_chars_hint` is below threshold, no LLM compression call
is made even with large tool messages.

---

### PERF-401: Concurrent optimizer and memory preparation

**Current** (interactive loop, `cogtrix.py` lines 4088–4109):
```python
# Sequential — memory blocks optimizer
context = memory_manager.prepare_context(user_input)   # line 4090
...
_spinner.start()
if config.prompt_optimizer and not already_optimized:
    user_input = optimize_prompt(user_input, llm)       # line 4109
output = run_agent(user_input, context.messages, ...)
```

**Problem:** `memory_manager.prepare_context(user_input)` and
`optimize_prompt(user_input, llm)` are independent — neither reads the output
of the other. Both can run concurrently. Their combined latency (memory: disk/
vector reads; optimizer: one LLM round-trip) contributes directly to TTFT.

**Fix:** Run both concurrently using `concurrent.futures.ThreadPoolExecutor`
with two workers.

**Important precondition:** Verify that `prepare_context` and `optimize_prompt`
do not share mutable state:
- `optimize_prompt` takes `user_input` (str, immutable) and `llm`. It is
  stateless with respect to the memory manager.
- `prepare_context` reads from the memory manager's sliding window and summary
  store. It does not write (writing happens after the agent response, in the
  memory update path).
- Both are safe to run concurrently.

**Call sites that need the change:**

1. Interactive loop: `cogtrix.py` ~line 4088 (inside the `try:` block after
   `_session.reset_for_new_prompt()`)
2. Non-interactive path: `cogtrix.py` ~line 2549 (inside `run_single_prompt`)

**Code pattern for both call sites:**
```python
import concurrent.futures as _cf

_optimizer_enabled = config.prompt_optimizer and not already_optimized
if _optimizer_enabled:
    with _cf.ThreadPoolExecutor(max_workers=2) as _pool:
        _ctx_future = _pool.submit(memory_manager.prepare_context, user_input)
        _opt_future = _pool.submit(optimize_prompt, user_input, llm)
        context = _ctx_future.result()
        user_input = _opt_future.result()
else:
    context = memory_manager.prepare_context(user_input)
```

**Spinner consideration:** The spinner is started after `prepare_context`
returns in the current code (line 4106). With concurrent execution, start the
spinner before submitting to the pool, and stop it in the `finally` as before.
The spinner is already running when the user sees it; that is the intended UX.

**Thread safety of `llm.invoke`:** LangChain LLM instances may share HTTP
connection pools internally. `optimize_prompt` invokes `llm.invoke()` in a
thread. Verify that this does not conflict with the main thread, which does
not call `llm.invoke` until `run_agent` starts (after both futures complete).
There is no concurrent LLM call — only the optimizer future calls `llm.invoke`,
while the context future calls the memory manager. This is safe.

**Exception handling:** Both futures must be `.result()`-ed to propagate
exceptions. `optimize_prompt` is already fail-open (returns original on any
exception). `prepare_context` exceptions should propagate normally.

**Test impact:** The optimizer tests in `tests/test_agent_graph.py` test
`optimize_prompt` in isolation and are unaffected. No existing test covers the
concurrent path in `cogtrix.py` directly (the test_agent_workflow.py tests are
integration-level and mocked). Add a unit test in a new file
`tests/test_concurrent_prepare.py` that mocks both `prepare_context` and
`optimize_prompt` to verify they are called concurrently when the optimizer is
enabled.

---

## Phase 3 — High-Risk Structural (PERF-400)

**Target file:** `src/orchestration/runner.py`, `src/orchestration/graph.py`
**Risk:** High — changes the graph lifecycle, affects all session modes, and
touches the `active_tools_list` / `available_tools` mutation contract.

### PERF-400: Persistent graph across `run_agent` calls

**Current** (`runner.py` lines 536–542):
```python
graph = build_agent_graph(
    config=config,
    registry=registry,
    approvals=approvals,
    compression_min_age=_compression_min_age,
    compression_min_chars=_compression_min_chars,
)
```

`build_agent_graph` is called on every `run_agent` invocation. It creates a new
`StateGraph`, compiles it (LangGraph compilation is non-trivial), rebuilds all
closures, allocates a new `_bound_cache` (`OrderedDict`), a new
`compression_cache` (`dict`), and new mutable counter boxes. For a typical
interactive session with 10–20 turns, this allocates 10–20 compiled graphs
that are discarded immediately.

**Why the graph is rebuilt:** The closures capture `active_tools_list` and
`available_tools` by reference (the actual list/dict objects). Tool expansion
mutates these in-place. When `run_agent` returns, `active_tools_list` reflects
the expanded state. On the next call, `run_agent` receives the same list
(from the caller in `cogtrix.py`) with the accumulated tool state. Currently
a new graph is built that captures the updated list. If the graph were cached,
its closure would already reference the updated list — because Python closures
capture the name binding in the enclosing scope, not the object identity at
closure creation time. **This means the graph CAN be reused as long as the same
`active_tools_list` and `available_tools` objects are passed.**

**Conditions under which the graph must be rebuilt:**
1. The `llm` object changes (provider/model switch via `/model` or `/provider`).
2. The `system_prompt` changes (mode switch via `/mode`).
3. `max_context_tokens` changes.
4. `registry` or `approvals` changes.
5. `session_state` changes (new session).

In normal operation (same session, same model, same mode), all of these are
constant across turns. The only mutable closure state that changes is:
- `active_tools_list` (mutated in-place by `process_tools`)
- `available_tools` (popped in-place by `process_tools`)
- The counter boxes (`call_count`, `phantom_count`, `expansion_count`, etc.)
- `_bound_cache`, `compression_cache`

**The counter boxes are the primary correctness concern.** `phantom_count[0]`
must be reset to 0 at the start of each turn; otherwise phantom retry budget
is depleted across turns. Same for `request_tools_noop_count[0]`.

**Recommended approach (Option B from the brief):** Extract mutable counters
into a `RunState` dataclass. Pass it into `build_agent_graph`. The graph
closures reference fields of this object. Before each `run_agent` call, reset
the `RunState`. The graph itself is cached and reused.

**`RunState` dataclass** (new, in `src/orchestration/run_state.py`):
```python
from dataclasses import dataclass, field

@dataclass
class RunState:
    """Per-turn mutable state for the agent graph closures."""
    phantom_count: int = 0
    expansion_count: int = 0
    auto_expansion_count: int = 0
    call_count: int = 0
    request_tools_noop_count: int = 0

    def reset(self) -> None:
        self.phantom_count = 0
        self.expansion_count = 0
        self.auto_expansion_count = 0
        self.call_count = 0
        self.request_tools_noop_count = 0
```

**Graph closure changes:** Replace all single-element list boxes for these
counters with `run_state.field` access (direct attribute mutation is fine since
Python closures capture the object reference).

**Cache key for graph reuse** (in `runner.py`):
```python
_graph_cache: dict = {}   # module-level singleton

def _graph_cache_key(config: AgentRunConfig, registry, approvals_id: int) -> tuple:
    return (
        id(config.llm),
        config.system_prompt,
        config.max_context_tokens,
        config.context_compression,
        config.compression_min_age,
        config.compression_min_chars,
        id(config.session_state),
        id(registry),
        approvals_id,   # id(approvals) — approvals set identity
    )
```

**Risks and mitigations:**

| Risk | Description | Mitigation |
|------|-------------|------------|
| Counter state bleed | `call_count`, `phantom_count`, etc. from previous turn affect current turn | `RunState.reset()` called at start of each `run_agent()` |
| LLM switch not detected | User calls `/model`, but `id(llm)` is the same if the old LLM object is reused | Use `id(config.llm)` — LLM factory creates a new object on every switch, so identity changes |
| `_bound_cache` growth | Cached graph accumulates `_bound_cache` entries across many turns | The existing LRU eviction at `> 8` entries is sufficient |
| `compression_cache` growth | Compressed tool messages accumulate in the cache indefinitely | Already keyed by `tool_call_id`; since `tool_call_id` is unique per tool invocation, this is bounded by total tool calls. Acceptable. |
| Thread safety | Two concurrent `run_agent` calls reuse the same cached graph | In the interactive REPL, calls are sequential. In assistant mode, `run_agent` is called concurrently for different chats. The cache must be keyed by `id(session_state)` to isolate per-chat graphs, OR `_bound_cache` and `compression_cache` must be per-call (pass them as parameters rather than closure-local). |

**Thread safety resolution for assistant mode:** Assistant mode creates a new
`SessionState(no_confirm=True)` per call. Each call gets a distinct
`session_state` identity, so `id(config.session_state)` in the cache key
correctly isolates concurrent calls. However, if the cached graph for a given
session_state identity is concurrently accessed from two threads (which cannot
happen in assistant mode since `session.lock` serializes per-chat), there is no
race. This is safe.

**Rollout sequence for Phase 3:**
1. Add `RunState` dataclass and `run_state.py`.
2. Modify `build_agent_graph` to accept `run_state: RunState` parameter.
3. Replace closure-local list boxes with `run_state.field`.
4. Add `_bound_cache` and `compression_cache` as parameters to `build_agent_graph`
   (optional, but allows them to be preserved across rebuilds and passed in from cache).
5. Add `_graph_cache` and cache-key logic to `runner.py`.
6. In `run_agent`, look up or build the graph, then `run_state.reset()` before streaming.
7. Validate with full test suite; pay special attention to `test_phantom_detection_and_recovery`
   and `test_phantom_exhaustion` (these depend on per-run phantom counter semantics).

**Test impact for Phase 3:**
- Existing graph tests must pass unchanged (the `build_agent_graph` call
  signature gains an optional `run_state` parameter).
- Add `tests/orchestration/test_run_state.py`:
  - `test_reset_clears_all_counters`
  - `test_phantom_count_reset_between_turns` — build graph with RunState, run
    it to phantom exhaustion, reset RunState, run again and confirm phantom
    retry budget is fresh.
- Add `test_graph_reused_across_calls` in `tests/test_agent_graph.py` — mock
  `build_agent_graph` and assert it is called only once for two sequential
  `run_agent` calls with the same LLM and config.

---

## Consequences

### Positive
- Phase 1 eliminates redundant allocations on every `call_model` cycle with
  zero behavior change.
- Phase 2 reduces TTFT by parallelizing the two largest pre-agent operations.
- Phase 3 eliminates repeated LangGraph compilation — the dominant fixed cost
  per interactive turn.

### Negative / Watch Points
- Phase 3 introduces module-level mutable state (`_graph_cache`) in `runner.py`.
  This is a deliberate trade-off; the cache is keyed on object identity to
  maintain isolation between sessions.
- The `RunState` dataclass adds a new module (`run_state.py`) and a new
  parameter to `build_agent_graph`. Callers that construct graphs directly
  (tests) must be updated.
- Phase 2 concurrent execution requires `concurrent.futures` import in
  `cogtrix.py`. The module is stdlib — no dependency change.

### Non-Goals
- This plan does not address compression parallelization (the serial comment
  in `compression.py` line 163 is correct: LangChain LLM invoke is not
  thread-safe for concurrent calls on the same instance).
- This plan does not address the `log_tool_calls_from_result` O(n) pass in
  `runner.py` — it runs once per turn, not per cycle, and is not hot.

---

## Files Modified Per Phase

**Phase 1:**
- `Cogtrix/src/orchestration/graph.py` — PERF-402, PERF-403, PERF-404
- `Cogtrix/src/orchestration/runner.py` — PERF-416
- `Cogtrix/tests/orchestration/test_graph.py` — new tests for PERF-402, PERF-404

**Phase 2:**
- `Cogtrix/src/orchestration/compression.py` — PERF-405 (new parameter)
- `Cogtrix/src/orchestration/graph.py` — PERF-405 (caller update)
- `Cogtrix/cogtrix.py` — PERF-401 (concurrent execution at two call sites)
- `Cogtrix/tests/test_agent_graph.py` — PERF-405 test
- `Cogtrix/tests/test_concurrent_prepare.py` — PERF-401 test (new file)

**Phase 3:**
- `Cogtrix/src/orchestration/run_state.py` — new file
- `Cogtrix/src/orchestration/graph.py` — accept `run_state`
- `Cogtrix/src/orchestration/runner.py` — graph caching
- `Cogtrix/tests/orchestration/test_run_state.py` — new file
- `Cogtrix/tests/test_agent_graph.py` — graph reuse test
