# ADR-0024: Parallel Tool Execution in `process_tools`

**Status:** Accepted
**Date:** 2026-02-28
**Author:** Architect

---

## Context

When the LLM emits an `AIMessage` with multiple `tool_calls`, the `process_tools`
node in `src/orchestration/graph.py` currently executes them sequentially inside a
`for call in last.tool_calls:` loop (lines 371–534). This wastes wall-clock time
whenever the LLM issues two or more independent operations — for example, three
parallel web searches or reading four source files concurrently. The bottleneck is
pure I/O latency; the Python thread is idle while each network or disk call blocks.

Two interrelated changes are needed:

1. **System prompt guidance** — Models are not told they can emit multiple tool calls
   in a single response, or when to batch vs. when to chain. Without this instruction,
   frontier models default to conservative sequential calling.

2. **Parallel execution in `process_tools`** — Even with batched tool calls, the
   runtime must execute them concurrently, otherwise the prompt instruction has no
   latency benefit.

### Existing concurrent patterns in the codebase

`deep_think.py` and `delegate.py` already use `ThreadPoolExecutor` for parallel LLM
calls. `src/assistant/service.py` uses a shared `ThreadPoolExecutor` for concurrent
chat sessions. The pattern is well-established and the team knows its edge cases.

ADR-0023 (PERF-401) added concurrent `prepare_context` + `optimize_prompt` at the
top of each turn. This ADR addresses the inner loop — concurrent tool invocations
within a single agent graph step.

---

## Constraints Discovered During Analysis

### Constraint 1: `request_tools` modifies shared closure state

`request_tools` is not a pure function. When executed, the `process_tools` node
interprets its return value to mutate three pieces of shared closure state:
`tool_lookup`, `active_names`, and `active_tools_list`. These are bare Python
`dict` / `set` / `list` objects with no locking. Racing two mutations is undefined
behaviour.

Additionally, `request_tools` may activate tools that other concurrent calls in the
same batch depend on. The execution order becomes semantically significant.

**Decision:** `request_tools` calls must always run first, sequentially, before any
parallel fan-out.

### Constraint 2: Auto-expansion (tool not yet in `tool_lookup`) modifies the same state

When the LLM calls a tool that is not in `tool_lookup`, the expansion path pops
from `available_tools`, wraps the tool object, and inserts it into `tool_lookup`,
`active_names`, and `active_tools_list`. This is structurally the same race as
Constraint 1.

**Decision:** Any call whose `tool_name` is absent from `tool_lookup` at the moment
the batch is classified must be serialized. Expansion runs first; subsequent calls to
that same tool in the same batch can then run in the parallel pool because the tool
will be present in `tool_lookup` by then.

### Constraint 3: `_confirmation_lock` serializes the confirmation UI

`create_safe_tool_wrapper` in `src/agent/safety.py` holds `_confirmation_lock` (a
module-level `threading.Lock`) for the entire duration of a confirmation prompt
(lines 163–200). This already prevents two confirmations from interleaving on the
terminal. Because `_confirmation_lock` is a simple `threading.Lock` (non-reentrant),
a second SafeTool invoked from a pool thread will block waiting for the lock. This
is correct behaviour — confirmations are serialized automatically.

The concern is UX: when two SafeTools are in the parallel pool, one blocks until
the user answers the first question. The user sees one prompt at a time; the second
is delayed. This is strictly safer than two simultaneous prompts, and identical in
behaviour to the current sequential code from the user's perspective (one question
at a time).

**Decision:** No special treatment of SafeTools is required. `_confirmation_lock`
already serializes the UI. SafeTools may be placed in the parallel pool.

### Constraint 4: `UserCancelledRun` must propagate correctly

When the user answers `c` (cancel) at a confirmation prompt, `safe_wrapper` raises
`UserCancelledRun`. In the sequential loop, this exception propagates immediately
out of `process_tools`. In a thread pool, the exception is captured inside the
`Future` and will only re-raise when `future.result()` is called. The collection
loop must call `future.result()` for every future (to satisfy LangGraph's 1:1
`tool_call_id` requirement) and must re-raise the first `UserCancelledRun`
encountered, after all other futures have been given a chance to complete or cancel.

### Constraint 5: `tool_call_guard` is stateless and thread-safe

`tool_call_guard` takes a tool name and arg dict; it has no shared mutable state
(confirmed by examining `src/assistant/guardrails.py` — `ToolCallGuard.check()`
only reads config and scans strings). It can run inside any thread.

### Constraint 6: The 1:1 `tool_call_id` mapping is non-negotiable

LangGraph requires exactly one `ToolMessage` for each entry in `last.tool_calls`.
The order within `result_msgs` need not match the original order, but each
`tool_call_id` must appear exactly once. Parallel execution must preserve this
invariant even when futures raise exceptions or time out.

---

## Options Considered

### Option A: Classify tools statically by name (allowlist)

Maintain a hardcoded set of "read-only" tool names (e.g., `search_web`, `http_get`,
`read_file`, etc.) and run only those in parallel; everything else runs sequentially.

**Rejected.** The tool catalog is dynamic — MCP tools, custom tools, and on-demand
tools loaded at runtime have no static classification. An allowlist drifts out of
date. It also incorrectly serializes e.g., two `write_file` calls to different paths,
which are safe to run in parallel.

### Option B: Classify by `requires_confirmation` flag

Run tools that do NOT require confirmation in parallel; run tools that do require
confirmation sequentially.

**Rejected as the primary classification axis.** `requires_confirmation` reflects
the user-visible safety policy, not I/O independence. Two read-only web searches
both have `requires_confirmation=False` and should be parallel. A `write_file`
call has `requires_confirmation=True` but is still safe to execute concurrently
with a `read_file` call on a different path. Using this flag as the parallelism
gate is both too conservative (serializes safe concurrent writers) and wrong in
principle (mixes safety semantics with scheduling semantics).

### Option C: Classify by special-case membership (chosen)

At the start of `process_tools`, partition the incoming `tool_calls` list into:

1. **Serial-first group** — calls that must execute before anything else because
   they mutate shared closure state:
   - Any call to `request_tools`
   - Any call whose `tool_name` is absent from `tool_lookup` (auto-expansion path)

2. **Parallel group** — all remaining calls, meaning calls to tools already present
   in `tool_lookup` after the serial-first group has run.

The serial-first group is executed sequentially in original order. The parallel
group is submitted to a `ThreadPoolExecutor` and collected in order.

**Accepted.** This classification is sound because:
- It precisely targets the actual source of thread-unsafety (shared mutable closure
  state), not a proxy like read-only semantics.
- It does not require any per-tool annotation or allowlist.
- It degrades gracefully: if the LLM calls only `request_tools`, the entire batch
  runs serially with zero overhead.
- SafeTools in the parallel group block on `_confirmation_lock` automatically;
  no special treatment needed.

---

## Decision

### Part 1: System Prompt Addition

Add the following text to `DEFAULT_SYSTEM_PROMPT` in
`Cogtrix/src/agent/core.py`, appended to the
existing `## Tools` section (after line 98, before `## Search and Research Persistence`):

```
### Batching Tool Calls

The runtime can execute multiple tool calls from a single response in parallel.
Use this to your advantage:

- **Batch independent operations** — if you need to search three topics, fetch
  two URLs, or read four files that do not depend on each other, emit all calls
  in a single response. The results will arrive faster than issuing them one
  at a time.
- **Keep dependent operations sequential** — if the output of one tool call is
  an input to the next (e.g., first search for a URL, then fetch that URL), emit
  them in separate responses.
- **`request_tools` is always alone** — never mix `request_tools` with other
  tool calls in the same response; tool activation must complete before the
  newly loaded tools can be used.
```

**Rationale for word choices:**

- "The runtime can execute ... in parallel" — factual, not aspirational. The
  model needs to know this is a real capability.
- The `request_tools` constraint is stated as an absolute rule because it
  reflects a hard implementation constraint (the serial-first group). Giving the
  model the wrong expectation here causes a race condition.
- Token budget: approximately 85 tokens. Against the current prompt of ~350
  tokens this is a 24% increase in the Tools section. Acceptable; the section
  governs the most tool-call-heavy part of agent behaviour, so high information
  density is warranted.

### Part 2: Parallel Execution Architecture in `process_tools`

#### 2.1 Classification Pass

At the start of `process_tools`, before executing anything, iterate `last.tool_calls`
once to classify each call. This is O(n) with no I/O and adds negligible overhead.

```python
# Snapshot tool_lookup at classification time.
# Calls absent from this snapshot go into serial_first.
_snapshot_names = set(tool_lookup.keys())

serial_first: list[dict] = []   # must execute before parallel fan-out
parallel: list[dict] = []       # safe to execute concurrently

for call in last.tool_calls:
    name = call["name"]
    if name == "request_tools" or name not in _snapshot_names:
        serial_first.append(call)
    else:
        parallel.append(call)
```

**Key property:** `_snapshot_names` is computed once at the top of `process_tools`.
If a later call in the batch expands a tool that an even-later call depends on,
both the expansion call and the dependent call will be in `serial_first`. This is
conservative and correct; the worst case is a batch that looks like:
`[request_tools, new_tool_A, new_tool_A, existing_tool_B]` — the first three are
serial and the last is in the parallel pool alone (runs with pool overhead but
correctly).

#### 2.2 Execution Flow

```
for call in serial_first:
    execute call sequentially (existing code path, no change)
    if call expanded a tool: add tool name to _snapshot_names
                             (so re-classification of parallel group is accurate)

# After serial_first completes, parallel group executes:
if len(parallel) == 1:
    # Single call: skip thread pool overhead, run inline
    execute call directly (existing code path)
elif len(parallel) > 1:
    # Fan-out
    with ThreadPoolExecutor(max_workers=min(len(parallel), _PARALLEL_TOOL_WORKERS)) as pool:
        futures = [(call, pool.submit(_invoke_one, call, config)) for call in parallel]
    results = collect_in_order(futures)   # re-raise UserCancelledRun if present
```

The constant `_PARALLEL_TOOL_WORKERS = 8` is a module-level constant in `graph.py`.
Eight threads covers the common case of batched web searches (typically 3–5) with
headroom, without spawning hundreds of threads for pathological inputs.

#### 2.3 The `_invoke_one` Helper

Extract the per-call execution logic (guard check → tool.invoke → ToolMessage
construction → exception wrapping) into a private function `_invoke_one` inside
the `build_agent_graph` closure. This helper returns a `ToolMessage` and never
raises (all exceptions are caught and turned into error ToolMessages), except for
`UserCancelledRun` which is re-raised so the pool can capture it in the Future.

Signature:

```python
def _invoke_one(call: dict, run_config: RunnableConfig) -> ToolMessage:
    """Execute a single tool call. Returns a ToolMessage. Raises UserCancelledRun."""
    tool_name = call["name"]
    tool_input = {**call, "type": "tool_call"}

    if tool_call_guard is not None:
        _guard_result = tool_call_guard(tool_name, call.get("args", {}))
        if hasattr(_guard_result, "is_safe") and not _guard_result.is_safe:
            log.warning(...)
            return ToolMessage(
                content=f"Tool call blocked by security policy: ...",
                tool_call_id=call["id"],
                name=tool_name,
            )
    try:
        tool = tool_lookup[tool_name]
        result = tool.invoke(tool_input, run_config)
        if isinstance(result, ToolMessage):
            return result
        return ToolMessage(
            content=str(result) if result is not None else "",
            tool_call_id=call["id"],
            name=tool_name,
        )
    except UserCancelledRun:
        raise   # propagate; do not swallow
    except Exception as exc:
        log.warning("Tool %s raised: %s", tool_name, exc, exc_info=True)
        return ToolMessage(
            content=f"Error executing {tool_name}: {exc}",
            tool_call_id=call["id"],
            name=tool_name,
        )
```

Note: `tool_lookup` is captured from the enclosing `build_agent_graph` closure.
At the point `_invoke_one` is called for the parallel group, `tool_lookup` has
already been fully updated by `serial_first`. There is no TOCTOU because the
parallel calls only ever read `tool_lookup[tool_name]` (the key was confirmed
present during classification), they do not modify it.

#### 2.4 Result Collection and Error Handling

```python
def _collect_parallel(
    futures_with_calls: list[tuple[dict, Future]],
) -> tuple[list[ToolMessage], bool]:
    """
    Collect parallel tool futures in original call order.

    Returns (result_msgs, cancel_requested).
    cancel_requested=True means a UserCancelledRun was raised by at least one future.
    All futures are always collected to satisfy the 1:1 tool_call_id contract.
    """
    result_msgs: list[ToolMessage] = []
    cancel_requested = False
    for call, future in futures_with_calls:
        try:
            result_msgs.append(future.result())
        except UserCancelledRun:
            cancel_requested = True
            # Produce a denial ToolMessage so LangGraph sees a response for this call
            result_msgs.append(
                ToolMessage(
                    content="User cancelled agent workflow",
                    tool_call_id=call["id"],
                    name=call["name"],
                )
            )
        except Exception as exc:
            # Should not happen (_invoke_one swallows non-cancel exceptions),
            # but guard defensively.
            log.error("Unexpected future exception: %s", exc, exc_info=True)
            result_msgs.append(
                ToolMessage(
                    content=f"Error executing {call['name']}: {exc}",
                    tool_call_id=call["id"],
                    name=call["name"],
                )
            )
    return result_msgs, cancel_requested
```

After `_collect_parallel` returns, if `cancel_requested` is True, `process_tools`
re-raises `UserCancelledRun`. This matches the existing sequential behaviour exactly.

#### 2.5 Thread Pool Lifetime

Use `with ThreadPoolExecutor(...) as pool:` to ensure the pool is shut down after
every use. Do NOT use a module-level or closure-level persistent pool because:

- `process_tools` is called infrequently (once per agent graph step, not in a hot
  loop). Pool creation overhead (~microseconds) is negligible.
- A persistent pool in the closure would prevent garbage collection of the graph
  after a session ends.
- A module-level pool would be shared across concurrent assistant-mode sessions
  (each session has its own closure, so this would require additional care).

Exception: if ADR-0023 Phase 3 (persistent graph) is implemented, the pool
lifetime can be revisited then. For now, per-step pool creation is correct.

#### 2.6 `RunnableConfig` Propagation

`process_tools` receives `config: RunnableConfig` from LangGraph. This config must
be passed to every `tool.invoke(tool_input, config)` call, including those in pool
threads. `RunnableConfig` is a `TypedDict` (an immutable dict-like object) — it is
safe to pass the same instance to multiple threads for reading. Do not copy it.

#### 2.7 Configuration

Add a `parallel_tool_execution: bool` field to `AgentRunConfig`
(`src/orchestration/run_config.py`) with a default of `True`. Pass it through
`build_agent_graph`. Inside `process_tools`, if `parallel_tool_execution` is False,
skip the classification pass and execute all calls sequentially (preserving the
existing loop intact). This provides an escape hatch for debugging and for
providers or tool sets where parallel invocation causes problems.

Expose this as a config-file key `parallel_tool_execution: true` (default) under
the top-level `cogtrix` config section.

---

## Implementation Plan

### Step 1: System prompt (low risk, immediate value)

Modify `DEFAULT_SYSTEM_PROMPT` in
`Cogtrix/src/agent/core.py` as specified above.

Files changed: `src/agent/core.py`.
Tests: existing `test_agent_graph.py` — verify the prompt text is present; no
behavioral test change needed.

### Step 2: `AgentRunConfig` extension

Add `parallel_tool_execution: bool = True` to
`Cogtrix/src/orchestration/run_config.py`.

Wire it through `build_agent_graph`'s `config` parameter handling block
(the `if config is not None:` block at lines 218–241 of `graph.py`).

Files changed: `src/orchestration/run_config.py`, `src/orchestration/graph.py`.

### Step 3: Extract `_invoke_one` and refactor `process_tools`

Inside `build_agent_graph`, define `_invoke_one` as a nested function immediately
above `process_tools`. It captures `tool_lookup`, `tool_call_guard`, and `log`
from the closure (all already available).

Refactor the "tool already in `tool_lookup`" branch of the existing `for call in
last.tool_calls:` loop to delegate to `_invoke_one`. The auto-expansion branch
(the `else` block from line 422 onward) remains inline in the serial execution
path — it must stay there because it mutates closure state.

This step has zero behavioral change. It is a pure extraction.

Files changed: `src/orchestration/graph.py`.

### Step 4: Add classification pass and parallel execution

Add the classification pass at the top of `process_tools`. Replace the single
`for call in last.tool_calls:` loop with the two-phase execution:

1. Serial loop over `serial_first` (uses inline auto-expansion code, same as today).
2. Conditional parallel fan-out for `parallel` (calls `_invoke_one` via pool).

Add `_PARALLEL_TOOL_WORKERS = 8` as a module-level constant.

Files changed: `src/orchestration/graph.py`.

### Step 5: Config file wiring

Add `parallel_tool_execution` to the config schema in
`Cogtrix/src/config.py` (wherever other boolean
agent-behaviour flags like `context_compression` are handled). Wire it into
`AgentRunConfig` construction in `cogtrix.py`.

Files changed: `src/config.py`, `cogtrix.py`.

---

## Testing Strategy

### Unit tests (`tests/test_agent_graph.py` or new `tests/orchestration/test_parallel_tools.py`)

1. `test_parallel_tools_executed_concurrently` — build a graph with two slow tools
   (mock `time.sleep(0.1)` each). Issue a batch of two calls. Assert total elapsed
   time is less than 0.15s (verifies concurrency) and that both ToolMessages are
   present in result.

2. `test_request_tools_runs_before_parallel` — issue a batch of `[request_tools,
   existing_tool_A]`. Assert `request_tools` completes before `existing_tool_A`
   executes (use a threading `Event` in the mock).

3. `test_unknown_tool_in_batch_runs_serial` — issue a batch of `[unknown_tool,
   existing_tool_A]`. Assert expansion runs before `existing_tool_A`.

4. `test_user_cancelled_run_propagates_from_pool` — mock a SafeTool that raises
   `UserCancelledRun`. Issue a batch of `[safe_tool, existing_tool]`. Assert the
   result includes two ToolMessages (cancel tool gets a denial message) and
   `UserCancelledRun` is re-raised from `process_tools`.

5. `test_single_tool_call_skips_pool` — issue a batch of exactly one call to an
   existing tool. Assert no `ThreadPoolExecutor` is created (mock `ThreadPoolExecutor`
   and assert it is not instantiated).

6. `test_parallel_tool_execution_false_stays_sequential` — configure
   `parallel_tool_execution=False`, issue a batch of three calls to existing tools,
   assert they execute in original order (no pool created).

7. `test_result_order_matches_call_order` — issue a batch of three calls; mock
   tools return values that encode their index. Assert `result_msgs` preserves
   original order.

### Integration-level regression

Run the full `pytest tests/ -q` suite. The change must not break any existing test.
Pay particular attention to tests in `tests/test_agent_graph.py` that verify
`process_tools` behavior (tool expansion, `request_tools` no-op circuit-breaker,
phantom detection).

---

## Consequences

### Positive

- Batched independent tool calls (web search, file reads, http_get) execute in
  wall-clock time proportional to the slowest single call, rather than their sum.
  For three 1-second web searches: 3s → ~1s.
- The system prompt instruction enables frontier models to exploit this speedup
  without further prompting.
- The classification strategy is maintenance-free: new tools, MCP tools, and
  dynamically loaded tools are automatically handled correctly without any
  per-tool annotation.
- `parallel_tool_execution: false` provides a zero-cost escape hatch.

### Negative / Watch Points

- Thread pool creation adds ~microseconds per `process_tools` invocation. This
  is negligible relative to tool I/O latency but should be measured.
- LangChain tool objects are called from non-main threads. Tool implementations
  that use `threading.local` state or non-thread-safe globals may behave
  unexpectedly. No current tool in `src/tools/` has this issue (examined:
  `delegate.py` already uses `threading.local` for `_delegate_tools_tls`;
  `shell.py`, `file_ops.py`, `http_request.py`, `web_search.py` are stateless).
  MCP tools route through `MCPManager` which must be verified thread-safe before
  MCP tools are placed in the parallel pool. Initial conservative option: add MCP
  tools (identified by `registry.is_mcp_tool(name)`) to `serial_first` until
  `MCPManager` thread safety is confirmed.
- The system prompt addition increases token count by ~85 tokens per call. At
  GPT-4.1-mini rates this is sub-cent per session; acceptable.
- The `request_tools` rule ("always alone") is a new constraint on model behavior
  that may occasionally be violated by less instruction-following models. The
  implementation handles this correctly regardless — classification puts
  `request_tools` in `serial_first` irrespective of what the model emits —
  but the user may see marginally longer latency if the model mistakenly batches
  `request_tools` with other calls.

### Non-Goals

- This ADR does not address parallelizing calls within a single tool (e.g.,
  parallel branch execution inside `deep_think.py` — that is already implemented).
- This ADR does not address streaming partial ToolMessage results to the LLM
  before all parallel calls complete. LangGraph requires the full `process_tools`
  return before the next `call_model` step; this constraint is unchanged.
- This ADR does not change the confirmation UX. Confirmations remain sequential
  by virtue of `_confirmation_lock`.

---

## Files Modified

| File | Change |
|------|--------|
| `Cogtrix/src/agent/core.py` | Add batching guidance to `DEFAULT_SYSTEM_PROMPT` |
| `Cogtrix/src/orchestration/run_config.py` | Add `parallel_tool_execution: bool = True` field |
| `Cogtrix/src/orchestration/graph.py` | Add `_PARALLEL_TOOL_WORKERS`, `_invoke_one`, classification pass, parallel fan-out |
| `Cogtrix/src/config.py` | Expose `parallel_tool_execution` config key |
| `Cogtrix/cogtrix.py` | Wire config key into `AgentRunConfig` construction |
| `Cogtrix/tests/orchestration/test_parallel_tools.py` | New test file (7 tests listed above) |
