# ADR-0027: Performance Engineering Deep Dive — Round 23 (PERF-600+)

**Status:** Accepted
**Date:** 2026-02-28
**Author:** Architect

---

## Context

Round 23 is a post-BUG-1200 performance audit.  The BUG-1200 fix introduced a
cache snapshot / merge-back pattern in `runner.py` that is the primary new
overhead of concern.  This round also re-verifies the implementation status of
the seven findings from ADR-0025 (PERF-501–507), examines the new focus areas
listed in the brief, and identifies new findings in the PERF-600 range.

---

## Implementation Status of Previous Plan (ADR-0025 / PERF-501–507)

### Verified as already implemented

**PERF-500** (`tool_list` copy inside cache-miss branch only)
`graph.py:298` — `tool_list = list(active_tools_list)` is inside the `else`
branch of `if fingerprint in _bound_cache`.  Confirmed implemented.

### Confirmed NOT yet implemented (remain open)

**PERF-501** — Persistent `ThreadPoolExecutor` for `prepare_context` /
`optimize_prompt`.
Both call sites (`cogtrix.py:2559` and `cogtrix.py:4106`) still use
`with _cf.ThreadPoolExecutor(...) as _pool:`, creating and destroying a pool
on every turn.  The `_prep_pool` pattern from ADR-0025 was not applied.

**PERF-502** — Async / incremental `save_history`.
`json_store.py:180–199` still serializes and rewrites the full message list on
every turn.  No background offload implemented.

**PERF-503** — Early-exit in `_inject_timestamps`.
`manager.py:652–714` — no early-exit guard added; still builds a new list for
every call regardless of whether any message has a timestamp.

**PERF-504** — `log_tool_calls_from_result` O(n) scan.
`runner.py:586` still calls `log_tool_calls_from_result(result)` with no
`start_idx`; function still scans the full message list.

**PERF-505** — Compression threshold scan on every cycle.
`compression.py:118` — `total_chars` sum still runs unconditionally on every
`call_model` cycle.  `total_chars_hint` parameter was not added.

**PERF-506** — Linear prefix scan in `_is_bad_ai_content`.
`manager.py:131–133` — still uses a Python-level `for prefix in _ERROR_PREFIXES`
loop instead of `str.startswith(_ERROR_PREFIXES_TUPLE)`.

**PERF-507** — `_evict_stale` on every `on_tool_start`.
`runner.py:56` — `self._evict_stale()` called unconditionally; no time-gate.

All seven findings from ADR-0025 remain unimplemented.

---

## Focus Area Findings

---

### Focus Area 1: System Prompt Token Budget

**File:** `src/agent/core.py:50–136`

The `DEFAULT_SYSTEM_PROMPT` contains 86 lines (approximately 570 tokens at 4
chars/token).  This constant is included in **every** LLM call via `_sys_msg`
constructed at `graph.py:280`.  The system prompt is never regenerated during a
run — `_sys_msg = SystemMessage(content=system_prompt)` is a closure-time
constant — so token count is a fixed per-call overhead.

Sections audited for trimming:
- **"Core Principles"** (lines 52–60): 5 bullet points, all necessary.
- **"Accuracy and Grounding"** (lines 63–73): 4 bullet points; the "cite URLs"
  point is necessary for grounding.
- **"Forbidden Behaviors"** (lines 75–83): 4 bullets; the "NEVER say I need more
  steps" clause (lines 81–83) is now handled by `is_step_limit_apology()` /
  `recover_from_step_limit()` in `phases.py` at the orchestration layer.  The
  LLM-side instruction adds ~20 tokens but is redundant with the programmatic
  recovery path.  Low-priority trimming candidate.
- **"Tools" section** (lines 84–98): 15 lines explaining `request_tools`.
  Necessary — without it the model will try to call tools directly.
- **"Batching Tool Calls"** (lines 100–114): 16 lines.  Necessary for parallel
  throughput.
- **"Search and Research Persistence"** (lines 116–123): 8 lines.  Necessary for
  research quality.
- **"Context Budget"** (lines 125–136): 13 lines.  Necessary for context management.

The `build_system_prompt` function in `core.py:282–330` then concatenates the
base prompt with mode additions, models table, and optional tool instructions.
The **models table** (`_format_models_table`) is dynamically generated and can
be substantial when many named models are configured — up to ~50–200 tokens per
model entry.  This table is regenerated on every `build_system_prompt` call
(provider switch, mode switch, model switch — see `cogtrix.py:3156, 3446, 3543,
3621, 3708`) but not on every agent turn, so it is not a per-call cost.

**Assessment:** No dramatic trimming opportunities in the base prompt.  The
~20-token savings from removing the step-limit instruction is not worth the
risk.  The models table is the only dynamic cost and it is already bounded to
switch events.

---

### Focus Area 2: Graph Rebuild Overhead (PERF-400 Phase 3)

**File:** `src/orchestration/runner.py:561–569`, `src/orchestration/graph.py`

Every `run_agent` call executes `build_agent_graph(...)` at `runner.py:561`.
This function:

1. Imports four LangChain/LangGraph modules at call time (deferred import block
   at `graph.py:216–219`): `AIMessage`, `SystemMessage`, `ToolMessage`,
   `RemoveMessage`, `RunnableConfig`, `END`, `StateGraph`.
2. Processes the `config` object (14 attribute reads, `if config is not None`
   branch, `graph.py:221–245`).
3. Initializes 12 closure-scoped mutable containers: `phantom_count`,
   `expansion_count`, `auto_expansion_count`, `call_count`, `compression_cache`,
   `_bound_cache`, `_tool_version`, `_last_tool_version`, `_cached_fingerprint`,
   `request_tools_noop_count`, `_tool_lookup`, `_active_names`.
4. Defines 7 nested functions (closures): `call_model`, `handle_phantom`,
   `_invoke_one`, `process_tools`, `route_after_model`, `route_after_phantom`,
   and the tool-invocation logic inside `process_tools`.
5. Constructs and compiles a `StateGraph`: `StateGraph(CogtrixState)`, 3
   `add_node`, 1 `set_entry_point`, 2 `add_conditional_edges`, 1 `add_edge`,
   `graph.compile()`.

Step 1 (deferred imports) pays only on the first call per Python process due to
`sys.modules` caching — negligible after warm-up.

Steps 2–4 allocate Python objects proportional to the number of active tools
(`_tool_lookup` dict comprehension at `graph.py:281`).  For 5 active tools,
this is ~5–15 dict entries.

Step 5 (`StateGraph.compile()`) is the dominant cost: LangGraph validates the
graph schema, builds edge routing tables, and wraps nodes in runnable
combinators.  This is estimated at 10–30 ms per call (measured in ADR-0023
Phase 3 analysis).

This remains the single largest unimplemented TTFT reduction.  The persistent-
graph plan (ADR-0023 Phase 3, `RunState`, `_graph_cache`) is fully specified.

**No new structural analysis is needed here — the existing Phase 3 spec in
ADR-0023 is complete and should be delegated to the developer.**

---

### Focus Area 3: Message Serialization Before Each LLM Call

**File:** `src/orchestration/graph.py:303–316` (`call_model`), `src/agent/core.py:504–555`

The `call_model` node executes this before each LLM invocation:

```python
# graph.py:304–313 — with compression enabled (default)
full_messages = [_sys_msg] + list(state["messages"])
full_messages = apply_message_compression(full_messages, ...)
```

This performs `list(state["messages"])` — a full shallow copy of the message
list — before passing to `apply_message_compression`.  For a 50-message
conversation this is 50-element list allocation + copy.  The copy is necessary
because `apply_message_compression` may return a new list with replaced
messages (it is non-mutating by design at `compression.py:99`: "Does NOT mutate
the input list").  So the copy is correct.

The `[_sys_msg] + list(state["messages"])` pattern creates two intermediate
Python objects: the copied list and the concatenated list.  An alternative is
`[_sys_msg, *state["messages"]]` which creates one list directly.  **This is
already the pattern used on the else branch (compression disabled) at
`graph.py:315`.**  On the compression-enabled branch the extra `list()` call
is required because `apply_message_compression` needs a mutable independent
copy.

**Assessment:** No actionable improvement here beyond what is already in place.
The `[_sys_msg] + list(...)` vs `[_sys_msg, *...]` distinction matters only in
the else-branch (non-compression path), where it is already optimized.

---

### Focus Area 4: Per-Tool-Invocation Overhead

**File:** `src/tools/configure.py:94–128` (`apply_output_cap`), `src/orchestration/graph.py:408–411`

`apply_output_cap` uses `import functools` as a **deferred import inside the
function body** (`configure.py:105`).  This runs every time `apply_output_cap`
is called.  `apply_output_cap` is called at tool expansion time in
`graph.py:484` and `graph.py:663`.

On CPython, `import functools` inside a function body hits `sys.modules` lookup
which is a dictionary lookup — not module loading after the first call, but
still a dict lookup + reference increment on every invocation.  Moving `import
functools` to the module level of `configure.py` eliminates this.

This is logged as **PERF-601** below.

The `_capped` wrapper itself (`configure.py:118–122`) adds one `isinstance(result, str)`
check and one conditional `truncate_tool_output` call per tool invocation.  This
is unavoidable overhead from the cap design and not reducible without changing
the contract.

---

### Focus Area 5: Memory Manager Prepare/Update Paths

**File:** `src/memory/modes/conversation.py:100–162` (`prepare_context`),
`src/memory/manager.py:652–714` (`_inject_timestamps`)

`prepare_context` in the conversation mode calls:
1. `self._now_ts()` — `datetime.now(UTC).strftime(...)`, one call per turn.
2. `self._messages[-window_size:]` — slice, O(window_size).
3. `self._inject_timestamps(context_messages)` — iterates window_size messages,
   builds new list, does type-name extraction per message.
4. `self._build_hybrid_prefix(user_input)` — acquires `_hybrid_lock`, reads
   `_summary`, optionally calls `_vector_store.recall()`.
5. `self._estimate_tokens(context_messages)` — iterates window_size messages
   again.

Steps 3 and 5 both iterate the same `context_messages` list independently.

**PERF-503** (early-exit in `_inject_timestamps`) covers step 3.

Step 5 (`_estimate_tokens`) is called after step 3 (which may have returned a
new list if timestamps were injected).  `_estimate_tokens` sums `len(content)`
for each message.  For 25 messages this is 25 attribute accesses and 25 `len()`
calls.

**Assessment:** The double-iteration of steps 3+5 is a minor inefficiency.
A combined pass that builds the timestamp-injected list and accumulates char
counts simultaneously would eliminate one traversal — but this is a very low
impact optimization.  Logging this as **PERF-602** for completeness.

---

### Focus Area 6: Cache Merge-Back Overhead (BUG-1200 Fix)

**File:** `src/orchestration/runner.py:550–610`

The BUG-1200 fix introduced this pattern in `run_agent`:

```python
# Entry: snapshot persistent caches into local copies
with _cache_lock:
    local_bound_cache = OrderedDict(_persistent_bound_cache)
    local_compression_cache = dict(_persistent_compression_cache)

# ... build graph with local_bound_cache, local_compression_cache ...

try:
    # ... run graph ...
finally:
    # Exit: merge local copies back into persistent caches
    with _cache_lock:
        _persistent_bound_cache.update(local_bound_cache)
        _persistent_compression_cache.update(local_compression_cache)
```

**Cost analysis:**

1. **Entry snapshot** — `OrderedDict(_persistent_bound_cache)` copies up to 8
   entries (the LRU eviction cap at `graph.py:299`).  `dict(_persistent_compression_cache)`
   copies all accumulated compressed tool message summaries — this can be
   hundreds of entries after a long session.  For 200 tool-call IDs in the
   compression cache, `dict(existing_dict)` allocates a new 200-entry dict,
   copying all key-value pairs.  This runs **once per `run_agent` call** before
   the LLM is even invoked.

2. **Exit merge-back** — `_persistent_bound_cache.update(local_bound_cache)` merges
   up to 8 entries.  `_persistent_compression_cache.update(local_compression_cache)`
   merges all entries including any new ones added by the graph run.  For 200
   existing + 10 new entries this is a 210-entry dict update.

3. **Lock acquisition** — two `threading.Lock` acquires/releases per `run_agent`
   call.  Lock overhead on CPython is ~100–300 ns each when uncontested.
   Negligible.

**The dominant cost is the full copy of `_persistent_compression_cache` at
entry time.**  For a long session with 500 cached tool-call compressions, this
copies a 500-entry dict on every `run_agent` call.  The dict values are
compressed strings (typically 100–500 chars each).  Python `dict()` copy is
a shallow copy — it copies references, not the string data — so the cost is
proportional to the number of entries, not total string size.

At 500 entries, `dict(d)` takes approximately 10–20 microseconds.  At 1000
entries (very long research sessions), 20–40 microseconds.  This is small but
grows linearly with session length.

**The correctness requirement** for this snapshot is: the graph closure's
`compression_cache` dict must not alias `_persistent_compression_cache` directly,
because if two concurrent `run_agent` calls (assistant mode) were to share the
same dict, one run could evict entries being read by another.  However, in the
interactive (non-assistant) REPL path, `run_agent` calls are strictly serial —
there is no concurrency.  In assistant mode, each call gets its own
`SessionState` and separate `run_agent` invocations, but the `_persistent_*`
caches are module-level globals shared across calls.

**Optimization:** For the interactive path, the full snapshot copy is
unnecessary — a flag or sentinel could bypass it.  For the general case, a
smarter approach is to pass the persistent cache directly to the graph and rely
on the graph's own LRU eviction, accepting that concurrent assistant calls might
see slightly different cache states.  This is acceptable because
`compression_cache` is best-effort: a cache miss falls back to re-compression.

This is logged as **PERF-600** below.

---

## New Findings (PERF-600+)

---

### PERF-600: Full compression-cache copy on every `run_agent` entry grows O(session-length)

**File:** `src/orchestration/runner.py:558–559`

```python
local_compression_cache = dict(_persistent_compression_cache)
```

**Problem:** This creates a full shallow copy of the compression cache on every
`run_agent` invocation.  The compression cache grows by one entry per large
ToolMessage that gets compressed.  In a research session with 50 tool calls,
this cache grows to 50 entries.  After 10 turns of heavy tool use (500 entries),
this copy costs ~20–40 microseconds per turn before the LLM is called.

In the interactive REPL path (strictly serial `run_agent` calls), the snapshot
is needed only to isolate the graph's local mutations from the persistent store
until the graph completes cleanly.  An alternative that avoids the full copy:
pass the persistent dict directly but snapshot only the keys present at entry,
and use the key-set delta to perform the merge-back.

**Impact:** ~10–40 µs per turn at 300–500 compressed messages.  Grows linearly.
Classification: **TTFT** (runs before graph construction).

**Fix:** Replace the full copy with a reference pass-through plus a pre-snapshot
of the key count.  On the merge-back, only update keys not present before the
run:

```python
# runner.py — inside run_agent()
with _cache_lock:
    ...
    _cached_llm_id = current_llm_id
    local_bound_cache = OrderedDict(_persistent_bound_cache)
    # Pass the persistent dict directly; track entry count for delta merge
    local_compression_cache = _persistent_compression_cache
    _compression_pre_keys = set(_persistent_compression_cache)

# ... build graph with local_compression_cache (now the same object) ...

try:
    ...
finally:
    with _cache_lock:
        _persistent_bound_cache.update(local_bound_cache)
        # Only the new entries added by this run need to be noted;
        # since we passed the live dict, updates are already visible.
        # No merge needed.
```

Note: this changes the isolation guarantee — a failing `run_agent` call that
partially populated `local_compression_cache` would leave those entries in the
persistent cache.  Since compression cache entries are idempotent (same
`tool_call_id` → same compressed text), this is safe.  The only downside is
that a failed run's partial work remains cached.  This is already the behavior
for the `local_bound_cache` because `OrderedDict(_persistent_bound_cache)` only
copies existing entries; new bind results in the local copy are merged back
unconditionally in `finally`.

For assistant-mode concurrency correctness: assistant mode creates independent
sessions but they all share the module-level `_persistent_compression_cache`.
If two assistant sessions run concurrently, they may both write the same key
with the same value (idempotent) or write different keys (no conflict).  Passing
the live dict is safe.

**Files:** `src/orchestration/runner.py:558–559`, `runner.py:608–610`

---

### PERF-601: `import functools` deferred inside `apply_output_cap` — executed on every expansion

**File:** `src/tools/configure.py:105`

```python
def apply_output_cap(tool: Any, max_chars: int) -> Any:
    import functools     # ← deferred import inside function body
    ...
    @functools.wraps(original_func)
    def _capped(...):
```

**Problem:** `apply_output_cap` is called at tool expansion time in
`graph.py:484` and `graph.py:663`.  Each call executes `import functools` which
on CPython requires a `sys.modules` dict lookup + reference-count increment even
when the module is already loaded.  This is ~100–200 ns per call.

**Impact:** ~0.2–0.5 µs per tool expansion.  With 10 expansions per turn and
~5 tools per expansion, this is ~1–2.5 µs per turn.  Trivial individually.
Classification: **total-time** (expansion path).

**Fix:** Move `import functools` to the module level of `configure.py`:

```python
# configure.py — module level (after existing imports)
import functools
```

Remove the deferred import from inside `apply_output_cap`.

**Files:** `src/tools/configure.py:105`

---

### PERF-602: Double-iteration of working-memory window in `prepare_context`

**File:** `src/memory/modes/conversation.py:125`, `src/memory/manager.py:779`

`prepare_context` iterates `context_messages` twice in sequence:
1. `self._inject_timestamps(context_messages)` — full list traversal (line 125)
2. `self._estimate_tokens(context_messages)` — full list traversal (line 140)

For a 25-message working window, this is 50 iterations of the same message list
per turn on the TTFT path.

**Impact:** ~0.05–0.1 ms per turn (pure Python list traversal, 25 messages).
Classification: **TTFT** (marginal; addressed only after higher-priority items).

**Fix:** Combine both passes into `_inject_timestamps`, returning both the
timestamped list and the token estimate:

```python
@staticmethod
def _inject_timestamps(messages: list[Any]) -> tuple[list[Any], int]:
    """Return (timestamp-injected list, token estimate)."""
    ...
    total_chars = 0
    for msg in messages:
        ...
        content_str = _str_content(msg)
        total_chars += len(content_str)
        ...
    return result, total_chars // 4
```

This is a moderate API change — all three call sites in `conversation.py`,
`code.py`, and `reasoning.py` must be updated.  Coordinate with `ai_designer`
before changing the `_inject_timestamps` signature since it touches memory
mode infrastructure.

**Files:** `src/memory/manager.py:652–714`, `src/memory/modes/conversation.py:125–140`,
`src/memory/modes/code.py`, `src/memory/modes/reasoning.py`

---

### PERF-603: `create_request_tools_tool` rebuilds full description string on every tool expansion

**File:** `src/orchestration/graph.py:746–754`, `src/tools/configure.py:424–595`

On every tool expansion (add or remove), `process_tools` calls:

```python
rt = create_request_tools_tool(
    available_tools,
    build_tool_catalog(available_tools),
    active_names=active_names_ref,
    protected_names=protected,
)
```

`build_tool_catalog(available_tools)` iterates the entire available-tools dict,
extracting first sentences from descriptions and truncating to 120 chars.  For
50 available tools, this is 50 `getattr` calls + 50 string operations.

`create_request_tools_tool` then:
1. Sorts `available_tools` keys and builds a multi-line catalog string.
2. Sorts the releasable set and builds a remove-catalog string.
3. Defines a new `RequestToolsInput` Pydantic model (class creation).
4. Defines a new `request_tools` function closure.
5. Creates a `StructuredTool` wrapper (involves schema extraction from the
   Pydantic model).

The Pydantic model class creation and `StructuredTool` construction are the
expensive steps.  Pydantic v2 model class creation involves schema compilation,
field validators, and model-class metaclass work — typically 0.5–2 ms for a
new model with simple fields.

This entire chain runs on every tool expansion, which happens on every
`request_tools` call from the agent.  In a typical research turn with 5 tool
loads, this runs 5 times.

**Impact:** ~1–3 ms per tool expansion from Pydantic model re-creation.
5 expansions per turn → 5–15 ms total overhead per turn from this source.
Classification: **total-time** (on tool expansion path, not TTFT).

**Fix:** Cache the `request_tools` tool across expansions.  The key insight is
that the only things that change between expansions are:
- `available_tools` dict (items added/removed)
- `active_names_ref` set (items added/removed)

The catalog string and Pydantic model schema do not need to change — the
schema is constant (`add: list[str]`, `remove: list[str]`).  Only the
**description text** embedded in the tool changes to reflect the current catalog.

Option A: Cache the `StructuredTool` object and update only its `description`
field in-place between expansions.  Mutating `tool.description` directly avoids
re-constructing the Pydantic model.

Option B: Move `RequestToolsInput` to module level as a fixed class (not
redefined inside `create_request_tools_tool`) so Pydantic only compiles its
schema once at import time.

Option B is lower risk and a pure performance gain with no behavioral change.
The function still recreates the `StructuredTool` wrapper per expansion, but
removes the Pydantic model re-compilation cost (~1–2 ms of the total).

**Files:** `src/tools/configure.py:424–595`, `src/orchestration/graph.py:746–754`

---

### PERF-604: `configure_delegate_tools` called on every expansion, building a merged tool list each time

**File:** `src/orchestration/graph.py:756`, `src/tools/delegate.py:68–105`

`configure_delegate_tools(active_tools_list, available_tools)` calls
`set_delegate_tools(tools, available_tools)` which:
1. Iterates `active_tools_list` (up to N tools) building a deduped merged list.
2. Iterates `available_tools` dict (up to M tools) appending non-excluded entries.
3. Assigns the merged list to `_delegate_tools_tls.tools`.

For 10 active tools + 40 available tools, this is 50 iterations building one
list per expansion.  This runs after **every** tool expansion at `graph.py:756`.

**Impact:** ~0.1–0.3 ms per expansion.  At 5 expansions per turn: 0.5–1.5 ms.
Classification: **total-time** (expansion path).

**Fix:** Defer `configure_delegate_tools` until it is actually needed (i.e.,
only when a delegate call is made, not on every expansion).  The delegate tools
list is only read when `delegate_task` or `delegate_parallel` is invoked.
Alternatively, batch it: skip the call if no delegation tools are in the active
set.

A minimal fix: check if delegation tools are present before calling:

```python
# graph.py:756 — replace unconditional call
_delegation_names = {"delegate_task", "delegate_parallel"}
if _delegation_names.intersection(active_names_ref):
    configure_delegate_tools(active_tools_list, available_tools)
```

This skips the entire merge pass on turns where delegation is not active, which
is the common case for non-research workflows.

**Files:** `src/orchestration/graph.py:756`, `src/tools/configure.py:186–202`

---

### PERF-605: `_trim_to_token_budget` calls `_estimate_msg_tokens` O(n) times, each with `hasattr` checks

**File:** `src/agent/core.py:379–501`

`_trim_to_token_budget` calls `_estimate_msg_tokens(m)` on every message in
history to build `token_costs`.  `_estimate_msg_tokens` does:
1. `hasattr(msg, "content")` — attribute existence check
2. `msg.content` — attribute read
3. `isinstance(content, list)` — type check
4. `len(str(content))` — string conversion + length

For 50 history messages, this is 50 × 4 Python operations.  The `hasattr`
check is particularly redundant when all messages are `BaseMessage` subclasses
(which always have `.content`) — `hasattr` is effectively always True.

`_trim_to_token_budget` is called once per turn via `prepare_messages_with_context`
at `runner.py:528–533`.  It is on the TTFT path.

**Impact:** ~0.2–0.5 ms per turn at 50 messages (100 messages → ~0.4–1 ms).
Grows linearly with conversation length.
Classification: **TTFT** (called before graph construction).

**Fix:** Use `getattr` with a default and avoid the double dispatch when content
is already a plain string (the common case):

```python
def _estimate_msg_tokens(msg: Any) -> int:
    content = getattr(msg, "content", None)
    if content is None:
        content = msg.get("content") if isinstance(msg, dict) else None
    if content is None:
        return 10
    if isinstance(content, str):
        return max(len(content) // 4, 1)
    if isinstance(content, list):
        return max(sum(len(str(p)) for p in content) // 4, 1)
    return max(len(str(content)) // 4, 1)
```

This eliminates the `hasattr` call and avoids `str()` conversion for the
`str` content case (the common case for all message types).

**Files:** `src/agent/core.py:339–351`

---

## Cumulative Impact Assessment

The seven ADR-0025 findings (PERF-501–507) remain unimplemented.  Their
combined estimated savings from ADR-0025 were 3–8 ms TTFT + 0.5–2 ms per-cycle.
This round's new findings add:

| ID | Impact | Classification | Estimate |
|----|--------|---------------|----------|
| PERF-600 | Compression cache full copy | TTFT | 10–40 µs/turn growing to 0.5–2 ms |
| PERF-601 | `import functools` in `apply_output_cap` | Total-time | <0.5 µs/expansion |
| PERF-602 | Double iteration in `prepare_context` | TTFT | 0.05–0.1 ms/turn |
| PERF-603 | Pydantic model re-creation per expansion | Total-time | 1–3 ms/expansion, 5–15 ms/turn |
| PERF-604 | `configure_delegate_tools` per expansion | Total-time | 0.1–0.3 ms/expansion |
| PERF-605 | `_estimate_msg_tokens` with `hasattr` | TTFT | 0.2–1 ms/turn growing |

**PERF-603 is the highest-value new finding** at 5–15 ms per turn from Pydantic
model re-compilation on every tool expansion.  It is addressable with low risk
by moving `RequestToolsInput` to module level.

**PERF-600** grows linearly with session length — in a 10-turn research session
with heavy tool use it remains sub-millisecond but in long assistant sessions
(hundreds of turns) it becomes the dominant overhead in the `run_agent` setup.

**PERF-604** is zero-cost to fix (one `intersection` check guard).

**All prior ADR-0025 items remain the higher priority** because PERF-501 (thread
pool teardown, 2–5 ms TTFT) and PERF-402 Phase 3 (graph rebuild, 10–30 ms TTFT)
are larger than any new finding except PERF-603.

---

## Options Considered

### Option A: Address new findings only, defer old findings

Implement PERF-603 (Pydantic module-level), PERF-604 (delegate guard), PERF-600
(compression cache alias), PERF-601 (import hoist), PERF-605 (hasattr removal).
Skip the seven ADR-0025 backlog items.

### Option B: Complete the ADR-0025 backlog first

Implement PERF-501–507 in priority order, then address the new findings.
Highest priority in the backlog: PERF-501 (thread pool), PERF-506 (prefix
scan), PERF-504 (log scan), PERF-507 (eviction rate-limit), PERF-503
(timestamp early-exit), PERF-505 (compression threshold), PERF-502 (async save).

### Option C: Batch all findings by risk tier

Batch C1 (trivial): PERF-601, PERF-604, PERF-606 (see below), PERF-507,
PERF-506, PERF-500 (done).
Batch C2 (low risk): PERF-603, PERF-605, PERF-503, PERF-504, PERF-501, PERF-600.
Batch C3 (medium risk): PERF-505, PERF-502, PERF-400 Phase 3.

---

## Decision

**Option C** — batch by risk.

**Batch C1 (trivial, implement immediately, no design review needed):**

| ID | File | Change |
|----|------|--------|
| PERF-601 | `src/tools/configure.py` | Hoist `import functools` to module level |
| PERF-604 | `src/orchestration/graph.py` | Guard `configure_delegate_tools` behind `intersection` check |
| PERF-507 | `src/orchestration/runner.py` | Time-gate `_evict_stale` (already fully specified in ADR-0025) |
| PERF-506 | `src/memory/manager.py` | `str.startswith(_ERROR_PREFIXES_TUPLE)` (already specified) |

**Batch C2 (low risk, implement after Batch C1 merges and tests pass):**

| ID | File | Change |
|----|------|--------|
| PERF-603 | `src/tools/configure.py` | Move `RequestToolsInput` to module level |
| PERF-605 | `src/agent/core.py` | Refactor `_estimate_msg_tokens` to avoid `hasattr` |
| PERF-503 | `src/memory/manager.py` | Early-exit in `_inject_timestamps` (specified in ADR-0025) |
| PERF-504 | `src/orchestration/runner.py` | `start_idx` for `log_tool_calls_from_result` |
| PERF-501 | `cogtrix.py` | Persistent `_prep_pool` (specified in ADR-0025) |
| PERF-600 | `src/orchestration/runner.py` | Pass compression cache by reference |

**Batch C3 (medium risk, requires design coordination):**

| ID | File | Change |
|----|------|--------|
| PERF-505 | `src/orchestration/compression.py` | `total_chars_hint` (coordinate with graph.py caller) |
| PERF-502 | `src/memory/json_store.py` | Async or incremental save (coordinate with `ai_designer`) |
| PERF-400 Ph.3 | `src/orchestration/runner.py` | Persistent graph (`RunState`, `_graph_cache`) — largest single gain |
| PERF-602 | `src/memory/manager.py` | Combined `_inject_timestamps` / token-estimate pass (API change) |

PERF-600 (compression cache alias) is low risk because compression cache entries
are idempotent, so sharing the live dict across calls is safe.  It can be moved
to Batch C1 if the reviewer is satisfied with the idempotency argument after
reading the analysis above.

---

## Consequences

### Positive

- PERF-603 (Pydantic module-level) is the highest new-finding gain: 1–2 ms
  removed from every tool expansion at no behavioral cost.
- PERF-604 (delegate guard) is a zero-risk guard that removes a 50-tool list
  traversal from every expansion in non-research workflows.
- The Batch C1 items collectively remove ~0.3–0.5 ms of miscellaneous overhead
  from the tool-execution and session-startup paths.
- Completing the ADR-0025 backlog (particularly PERF-501 at 2–5 ms) and
  PERF-400 Phase 3 (10–30 ms) remains the dominant opportunity — none of the
  new findings individually exceeds ADR-0025's top priorities.

### Negative / Watch Points

- PERF-600 (compression cache alias): if a future change makes compression
  idempotency an invalid assumption (e.g., stochastic compression), the alias
  optimization must be reverted.  Document this assumption in code.
- PERF-603 (module-level `RequestToolsInput`): module-level Pydantic models are
  initialized at import time.  Ensure the model has no import-time side effects
  (it does not: it only defines `add` and `remove` fields with `list[str]` types).
- PERF-602 (`_inject_timestamps` signature change) requires all three memory
  mode call sites to be updated simultaneously.  The `ai_designer` must review
  because `_inject_timestamps` is part of the memory mode infrastructure contract.

### Non-Goals

- This ADR does not address LLM API latency (network I/O) — that is outside the
  orchestration layer's control.
- This ADR does not address the compression serialization constraint
  (`compression.py:163`: serial LLM invocations for compression are required by
  LangChain provider thread safety).

---

## Files to be Modified

**Batch C1:**

| File | Finding |
|------|---------|
| `Cogtrix/src/tools/configure.py` | PERF-601 |
| `Cogtrix/src/orchestration/graph.py` | PERF-604 |
| `Cogtrix/src/orchestration/runner.py` | PERF-507 |
| `Cogtrix/src/memory/manager.py` | PERF-506 |

**Batch C2:**

| File | Finding |
|------|---------|
| `Cogtrix/src/tools/configure.py` | PERF-603 |
| `Cogtrix/src/agent/core.py` | PERF-605 |
| `Cogtrix/src/memory/manager.py` | PERF-503 |
| `Cogtrix/src/orchestration/runner.py` | PERF-504, PERF-600 |
| `Cogtrix/cogtrix.py` | PERF-501 |

**Batch C3:**

| File | Finding |
|------|---------|
| `Cogtrix/src/orchestration/compression.py` | PERF-505 |
| `Cogtrix/src/orchestration/graph.py` | PERF-505 caller |
| `Cogtrix/src/orchestration/runner.py` | PERF-400 Phase 3 |
| `Cogtrix/src/orchestration/run_state.py` | PERF-400 Phase 3 (new file) |
| `Cogtrix/src/memory/json_store.py` | PERF-502 |
| `Cogtrix/src/memory/manager.py` | PERF-502, PERF-602 |
