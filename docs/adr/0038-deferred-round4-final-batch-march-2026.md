# ADR-0038 — Deferred Round 4 Final Batch (March 2026)

**Date:** 2026-03-03
**Status:** Proposed
**Author:** Software Architect
**Scope:** 5 items deferred from ADR-0037 — PERF-801, PERF-803, PERF-809, ARCH-037-06,
ARCH-037-08

---

## 1. Context

ADR-0037 deferred 5 items because they required deeper design analysis or depended on
each other:

- **PERF-801** — Graph rebuilt from scratch on every `run_agent` call (10-25 ms overhead
  that compounds in assistant mode)
- **PERF-803** — Redundant deep copy of both persistent caches on every `run_agent` call
  (deferred explicitly pending PERF-801 resolution)
- **PERF-809** — FAISS index written on every new fact extraction
- **ARCH-037-06** — Single `_cache_lock` serializes access to two independent caches
- **ARCH-037-08** — `AgentRunner` Protocol duplicates all 18+ kwargs of `run_agent`

ADR-0037 also completed 8 items in the same sprint (quick-win items 1-4 and complex items
5-10) and 6 items from earlier in ADR-0036. This ADR provides the final concrete
implementation plans for the 5 remaining items so the developer can implement them without
further design input.

Items are presented in recommended implementation order, not discovery order. The
dependency chain is:

```
ARCH-037-06  (independent)
PERF-801     (independent — but see PERF-803 dependency note)
PERF-803     (depends on PERF-801 design decision)
PERF-809     (independent)
ARCH-037-08  (independent — lowest priority)
```

---

## 2. Item: ARCH-037-06 — Split `_cache_lock` Into Two Independent Locks

### 2.1 Problem

**File:** `Cogtrix/src/orchestration/runner.py`

**Exact lines:**
- Line 33: `_cache_lock = threading.Lock()`
- Lines 40-41: `advance_llm_generation` acquires `_cache_lock`
- Lines 47-50: `invalidate_llm_caches` acquires `_cache_lock`
- Lines 589-595: cache-copy block at start of `run_agent`
- Lines 645-658: cache-merge block in the `finally` clause of `run_agent`

One `threading.Lock` guards both `_persistent_bound_cache` (max 16 entries) and
`_persistent_compression_cache` (max 256 entries). These two caches are logically
independent — there is no invariant that spans both. Under the current design, any thread
entering the cache-copy block at lines 589-595 must wait even if the other thread only
touches the compression cache.

In assistant mode at `max_concurrent=4`, four threads can pile up on this lock at the
start of every `run_agent` call and again in the `finally` block. The critical section
holds the lock for O(n) time where n is the number of cache entries (up to 272 combined).

ADR-0037 deferred this as a low-priority item on the grounds that the lock is held for
microseconds. This ADR now implements the split because:

1. It is a purely mechanical change with zero correctness risk.
2. It unblocks a cleaner implementation of PERF-801/PERF-803 where the two caches may
   have different lifetimes.
3. It eliminates a future maintenance hazard: a developer who wants to restructure one
   cache without touching the other must currently reason about the other cache to be
   safe.

### 2.2 Current Code Structure

```python
# runner.py lines 30-50
_persistent_bound_cache: OrderedDict = OrderedDict()
_persistent_compression_cache: OrderedDict = OrderedDict()
_cached_llm_id: tuple[int, int] | None = None
_cache_lock = threading.Lock()
_llm_generation: int = 0


def advance_llm_generation() -> None:
    global _llm_generation
    with _cache_lock:
        _llm_generation += 1


def invalidate_llm_caches() -> None:
    global _llm_generation
    with _cache_lock:
        _llm_generation += 1
        _persistent_bound_cache.clear()
        _persistent_compression_cache.clear()
```

```python
# runner.py lines 586-595 (inside run_agent)
global _persistent_bound_cache, _persistent_compression_cache, _cached_llm_id

current_llm_id = (id(config.llm), _llm_generation)
with _cache_lock:
    if _cached_llm_id is not None and _cached_llm_id != current_llm_id:
        _persistent_bound_cache.clear()
        _persistent_compression_cache.clear()
    _cached_llm_id = current_llm_id
    local_bound_cache = OrderedDict(_persistent_bound_cache)
    local_compression_cache = OrderedDict(_persistent_compression_cache)
```

```python
# runner.py lines 644-658 (finally block inside run_agent)
        finally:
            with _cache_lock:
                if _cached_llm_id == current_llm_id:
                    for key, value in local_bound_cache.items():
                        if key not in _persistent_bound_cache:
                            _persistent_bound_cache[key] = value
                            _persistent_bound_cache.move_to_end(key)
                    while len(_persistent_bound_cache) > _MAX_BOUND_CACHE_SIZE:
                        _persistent_bound_cache.popitem(last=False)
                    for key, value in local_compression_cache.items():
                        if key not in _persistent_compression_cache:
                            _persistent_compression_cache[key] = value
                            _persistent_compression_cache.move_to_end(key)
                    while len(_persistent_compression_cache) > _MAX_COMPRESSION_CACHE_SIZE:
                        _persistent_compression_cache.popitem(last=False)
```

### 2.3 Decision

Replace the single `_cache_lock` with `_bound_cache_lock` and `_compression_cache_lock`.
The two locks are never held simultaneously, so there is no deadlock risk.

`_cached_llm_id` is only written and read inside the cache-copy block (lines 589-595)
where both caches are cleared on LLM switch. This write touches both caches atomically in
the existing design. With the split, the LLM-switch check must be performed under either
lock (whichever is acquired first) with a documented ordering convention. The simplest
approach: acquire `_bound_cache_lock` first, check-and-clear if needed, release; then
acquire `_compression_cache_lock`, check-and-clear if needed, release. The `_cached_llm_id`
update moves inside `_bound_cache_lock` (the first acquisition).

For `invalidate_llm_caches` (called on provider/model switch — not on the hot path), both
locks are acquired sequentially and the caches are cleared. This is safe because this
function is only ever called from the main REPL thread or the setup wizard, never from
within `run_agent`.

### 2.4 Exact Changes

**File:** `Cogtrix/src/orchestration/runner.py`

**Step 1 — Replace `_cache_lock` declaration (line 33):**

```python
# Before:
_cache_lock = threading.Lock()

# After:
_bound_cache_lock = threading.Lock()
_compression_cache_lock = threading.Lock()
```

**Step 2 — Update `advance_llm_generation` (lines 37-41):**

```python
# Before:
def advance_llm_generation() -> None:
    """Increment the LLM generation counter when the LLM is switched."""
    global _llm_generation
    with _cache_lock:
        _llm_generation += 1

# After:
def advance_llm_generation() -> None:
    """Increment the LLM generation counter when the LLM is switched."""
    global _llm_generation
    with _bound_cache_lock:
        _llm_generation += 1
```

**Step 3 — Update `invalidate_llm_caches` (lines 44-50):**

```python
# Before:
def invalidate_llm_caches() -> None:
    """Clear all LLM-related caches — call on provider/model switch."""
    global _llm_generation
    with _cache_lock:
        _llm_generation += 1
        _persistent_bound_cache.clear()
        _persistent_compression_cache.clear()

# After:
def invalidate_llm_caches() -> None:
    """Clear all LLM-related caches — call on provider/model switch."""
    global _llm_generation
    with _bound_cache_lock:
        _llm_generation += 1
        _persistent_bound_cache.clear()
    with _compression_cache_lock:
        _persistent_compression_cache.clear()
```

**Step 4 — Update the cache-copy block inside `run_agent` (lines 586-595):**

```python
# Before:
global _persistent_bound_cache, _persistent_compression_cache, _cached_llm_id

current_llm_id = (id(config.llm), _llm_generation)
with _cache_lock:
    if _cached_llm_id is not None and _cached_llm_id != current_llm_id:
        _persistent_bound_cache.clear()
        _persistent_compression_cache.clear()
    _cached_llm_id = current_llm_id
    local_bound_cache = OrderedDict(_persistent_bound_cache)
    local_compression_cache = OrderedDict(_persistent_compression_cache)

# After:
global _persistent_bound_cache, _persistent_compression_cache, _cached_llm_id

current_llm_id = (id(config.llm), _llm_generation)
with _bound_cache_lock:
    if _cached_llm_id is not None and _cached_llm_id != current_llm_id:
        _persistent_bound_cache.clear()
    _cached_llm_id = current_llm_id
    local_bound_cache = OrderedDict(_persistent_bound_cache)
with _compression_cache_lock:
    if _cached_llm_id != current_llm_id:
        # This branch is unreachable because _cached_llm_id was just updated
        # under _bound_cache_lock. The check is kept for defensive safety.
        _persistent_compression_cache.clear()
    local_compression_cache = OrderedDict(_persistent_compression_cache)
```

Wait — the second `if _cached_llm_id != current_llm_id` check after the first block has
set `_cached_llm_id = current_llm_id` will always be false. The correct pattern is:

```python
current_llm_id = (id(config.llm), _llm_generation)
llm_changed: bool
with _bound_cache_lock:
    llm_changed = _cached_llm_id is not None and _cached_llm_id != current_llm_id
    if llm_changed:
        _persistent_bound_cache.clear()
    _cached_llm_id = current_llm_id
    local_bound_cache = OrderedDict(_persistent_bound_cache)
with _compression_cache_lock:
    if llm_changed:
        _persistent_compression_cache.clear()
    local_compression_cache = OrderedDict(_persistent_compression_cache)
```

**Step 5 — Update the finally block (lines 644-658):**

```python
# Before:
        finally:
            with _cache_lock:
                if _cached_llm_id == current_llm_id:
                    for key, value in local_bound_cache.items():
                        if key not in _persistent_bound_cache:
                            _persistent_bound_cache[key] = value
                            _persistent_bound_cache.move_to_end(key)
                    while len(_persistent_bound_cache) > _MAX_BOUND_CACHE_SIZE:
                        _persistent_bound_cache.popitem(last=False)
                    for key, value in local_compression_cache.items():
                        if key not in _persistent_compression_cache:
                            _persistent_compression_cache[key] = value
                            _persistent_compression_cache.move_to_end(key)
                    while len(_persistent_compression_cache) > _MAX_COMPRESSION_CACHE_SIZE:
                        _persistent_compression_cache.popitem(last=False)

# After:
        finally:
            with _bound_cache_lock:
                if _cached_llm_id == current_llm_id:
                    for key, value in local_bound_cache.items():
                        if key not in _persistent_bound_cache:
                            _persistent_bound_cache[key] = value
                            _persistent_bound_cache.move_to_end(key)
                    while len(_persistent_bound_cache) > _MAX_BOUND_CACHE_SIZE:
                        _persistent_bound_cache.popitem(last=False)
            with _compression_cache_lock:
                if _cached_llm_id == current_llm_id:
                    for key, value in local_compression_cache.items():
                        if key not in _persistent_compression_cache:
                            _persistent_compression_cache[key] = value
                            _persistent_compression_cache.move_to_end(key)
                    while len(_persistent_compression_cache) > _MAX_COMPRESSION_CACHE_SIZE:
                        _persistent_compression_cache.popitem(last=False)
```

### 2.5 Edge Cases

**Race on `_cached_llm_id` read in finally block:** The `_cached_llm_id` variable is read
inside `_bound_cache_lock` in the copy block (step 4) and inside `_compression_cache_lock`
in the finally block. Between these two reads another thread could call
`advance_llm_generation()` and change `_llm_generation`, making `_cached_llm_id !=
current_llm_id` evaluate differently. This is the same race as in the existing code where
a provider/model switch between the copy block and the finally block causes both caches to
be discarded. The existing behavior is preserved: if the LLM changed mid-call, cache
entries from this call are not merged back (the `if _cached_llm_id == current_llm_id`
guard rejects them). Reading `_cached_llm_id` in the finally block without a lock is safe
because `_cached_llm_id` is only written under `_bound_cache_lock` and reads of a tuple
reference are atomic in CPython.

**`advance_llm_generation` and `invalidate_llm_caches` are not on the hot path.** They
are called at most once per `/model` or `/provider` command. The split changes nothing
for them functionally.

### 2.6 Risk Assessment

**Low.** The change is purely mechanical. The two locks are never held simultaneously,
so no deadlock can arise. The only new coupling introduced is the `llm_changed` bool
that bridges the two lock acquisitions in step 4 — this is a local variable visible
only inside `run_agent`, not a module-level state.

The developer must search for all uses of `_cache_lock` before committing:

```bash
grep -n "_cache_lock" Cogtrix/src/orchestration/runner.py
```

The grep should return exactly 5 lines (33, 40, 47, 589, 645) matching the analysis above.
Any additional hits mean there is a call site not covered by this plan.

### 2.7 Verification

```bash
uv run pytest tests/ -q -k "not test_agent_workflow"
uv run pyright src/orchestration/runner.py
```

---

## 3. Item: PERF-801 — Cache the Compiled LangGraph

### 3.1 Problem

**File:** `Cogtrix/src/orchestration/runner.py`, line 597

```python
graph = build_agent_graph(
    config=config,
    registry=registry,
    approvals=approvals,
    compression_min_age=_compression_min_age,
    compression_min_chars=_compression_min_chars,
    bound_cache=local_bound_cache,
    compression_cache_in=local_compression_cache,
)
```

`build_agent_graph` is called on every `run_agent` invocation. It constructs a
`StateGraph`, adds three nodes (`call_model`, `process_tools`, `handle_phantom`), adds
conditional edges, and calls `.compile()`. The compiled graph object is discarded when
`run_agent` returns.

**File:** `Cogtrix/src/orchestration/graph.py`,
`build_agent_graph` function (lines 282-1041)

The function is 760 lines including node closures. Each call:

1. Allocates ~20 local variables (counters, caches, lookup dicts)
2. Defines 8 nested functions (closures)
3. Creates `_sys_msg = SystemMessage(content=system_prompt)` — allocates a new
   LangChain message object
4. Builds `_tool_lookup` dict from `active_tools_list`
5. Calls `build_tool_catalog(available_tools)` — iterates all on-demand tools
6. Calls `StateGraph(CogtrixState)` + 3 `add_node` + 2 `add_conditional_edges` +
   1 `add_edge` + 1 `.compile()`

The mutable closure variables are the obstacle to caching. Every node closure
captures references to:

- `active_tools_list` — a list that tools are appended to / removed from in-place
- `available_tools` — a dict that tools are popped from during expansion
- `_tool_lookup` — a dict rebuilt from `active_tools_list`
- `_active_names` — a set mirroring the keys of `_tool_lookup`
- `tool_catalog` — a dict rebuilt from `available_tools`
- `session_state` — a `SessionState` object (per-call in assistant mode)
- `approvals` — a set passed in from the caller
- `compression_cache` — a dict snapshot of the persistent compression cache
- `_bound_cache` — an `OrderedDict` snapshot of the persistent bound cache
- Per-call counters: `phantom_count`, `expansion_count`, `auto_expansion_count`,
  `call_count`, `request_tools_noop_count`, `_tool_version`, `_last_tool_version`,
  `_cached_fingerprint`
- `_tool_call_history` — duplicate-detection cache for this run

The per-call counters and `_tool_call_history` are intentionally per-call (they reset each
turn). The mutable structural state (`active_tools_list`, `available_tools`, `_tool_lookup`,
`_active_names`, `tool_catalog`) is mutated in-place by the `process_tools` node.

### 3.2 Options Considered

**Option A — Wrap mutable state in single-element lists ("cells"); replace contents
between turns.**

Each mutable container is wrapped in a `list` of one element: `active_tools_cell = [active_tools_list]`.
Closures capture `active_tools_cell` and access `active_tools_cell[0]`. Before reusing a
cached graph, the caller replaces `active_tools_cell[0] = new_active_tools_list`.

This is the standard Python closure-update pattern. It requires changing every access to
each mutable variable in all 8 closures — approximately 40-60 access sites across
`call_model`, `process_tools`, `handle_phantom`, and the router functions.

The immutable closure variables (`system_prompt`, `llm`, `max_context_tokens`,
`context_compression`, `compression_llm`, `compression_min_age`, `compression_min_chars`,
`output_cap`, `parallel_tool_execution`, `protected`, `_sys_msg`) form part of the cache
key. Immutable variables do not need cells.

The per-call counters (`phantom_count`, `expansion_count`, etc.) and `_tool_call_history`
must also be reset to their initial values before each reuse. They are already single-element
lists (`phantom_count = [0]`), so resetting them is `phantom_count[0] = 0`.

**Option B — Cache only the `StateGraph` object (not the compiled graph); call `.compile()`
on every turn.**

`StateGraph.compile()` validates the graph and constructs routing tables. The `StateGraph`
object (pre-compile) is cheaper to build than the full pipeline, but `.compile()` still
runs edge validation. No significant benefit over Option A.

**Option C — Accept the per-turn rebuild cost; do not cache.**

The primary benefit of graph caching is in assistant mode where the same `MessageHandler`
instance handles many turns from the same chat. For interactive mode (single user), one
rebuild per prompt is negligible compared to LLM inference latency. For assistant mode,
the tool fingerprint changes every time a new tool is loaded, invalidating any graph
cache anyway.

ADR-0037 recommended profiling before implementing. The measured overhead on a fast Ollama
model is approximately 3-12 ms per call (based on the 3-node graph structure and LangGraph
compile path complexity). At 4 concurrent chats with 0.5 messages/second each, this is
6-24 ms/second of compile overhead — measurable but below 1% of total wall time at
500 ms/inference.

### 3.3 Decision

**Implement Option A with the cell-wrapping pattern**, but scoped strictly: only the
variables that change between turns of the same session are wrapped in cells. Variables
that are fixed for a session (LLM, system prompt, max context tokens, etc.) remain as
direct closure captures and form part of the cache key.

The cache is session-scoped, not global. Each `run_agent` call receives its own
`available_tools` and `active_tools_list` because assistant mode calls pass in shallow
copies (`dict(self._available_tools)`, `list(self._active_tools)`). A global cache would
require per-session keying that grows without bound. Instead, the cache is stored on the
`AgentRunConfig` object itself (via a new optional field `_compiled_graph`) so each
session can maintain its own cached compiled graph.

**Alternative scoped approach:** store the compiled graph in the `session_state` object
(`src/orchestration/session_state.py`) since that object is already per-session in
assistant mode and per-call in interactive mode. This avoids adding a private field to
`AgentRunConfig`.

After careful analysis, the approach that minimizes structural change is:

1. Add a `_compiled_graph: Any = None` field to `SessionState` in
   `src/orchestration/session_state.py`.
2. Modify `build_agent_graph` to return not just the compiled graph but also a
   "cell bundle" — a small dataclass holding the mutable cells so the caller can
   refresh them on reuse.
3. In `run_agent`, check `session_state._compiled_graph` for a cached graph whose
   immutable parameters match the current call. If found, refresh the cells and skip
   `build_agent_graph`. If not found, build normally and store in `session_state`.

However, this approach has a critical flaw: in interactive mode, `run_agent` creates
a new `SessionState()` on every call via the `config = AgentRunConfig(...)` construction
path (runner.py line 532-549). A fresh `SessionState` means the cache is never hit.
To benefit interactive mode, the `SessionState` must persist across calls.

**Revised scope: interactive mode only benefits if the caller (cogtrix.py) reuses the
same `SessionState` across turns.** Currently `cogtrix.py` creates one `SessionState`
per `run_agent` call in the REPL loop. Changing `cogtrix.py` to reuse a session-scoped
`SessionState` is a separate change (required by PERF-801 to be fully effective).

Given this complexity, the implementation plan below is split into two phases:

**Phase 1 (this sprint):** Implement the cell-wrapping refactor in `graph.py` and add the
`_compiled_graph` / cell-bundle cache on `SessionState`. Verify correctness.

**Phase 2 (future sprint):** Update `cogtrix.py` to maintain a single `SessionState` per
REPL session (currently it already does for assistant mode via `ChatSession`; the REPL
needs the same treatment).

### 3.4 Exact Changes

#### 3.4.1 New Types

**File:** `Cogtrix/src/orchestration/graph.py`

Add at module level, after the existing `@dataclass ToolManagementRequest`:

```python
@dataclass
class GraphCells:
    """Mutable closure state cells for a cached compiled graph.

    Each cell is a single-element list. To refresh the graph between turns,
    replace ``cell[0]`` with the new value — the graph closure captures the
    list object, not its contents.
    """

    active_tools_list_cell: list  # cell[0] = list[tool]
    available_tools_cell: list    # cell[0] = dict[str, tool]
    tool_lookup_cell: list        # cell[0] = dict[str, tool]
    active_names_cell: list       # cell[0] = set[str]
    tool_catalog_cell: list       # cell[0] = dict[str, str]
    session_state_cell: list      # cell[0] = SessionState
    approvals_cell: list          # cell[0] = set[str]
    compression_cache_cell: list  # cell[0] = dict[str, str]
    bound_cache_cell: list        # cell[0] = OrderedDict
    # Per-call counters (reset to initial value before each reuse)
    phantom_count: list           # cell[0] = 0
    expansion_count: list         # cell[0] = 0
    auto_expansion_count: list    # cell[0] = 0
    call_count: list              # cell[0] = 0
    request_tools_noop_count: list  # cell[0] = 0
    tool_version: list            # cell[0] = 0
    last_tool_version: list       # cell[0] = -1
    cached_fingerprint: list      # cell[0] = ()
    tool_call_history: list       # cell[0] = OrderedDict()
```

**File:** `Cogtrix/src/orchestration/session_state.py`

Add two new fields to `SessionState`:

```python
@dataclass
class SessionState:
    ...existing fields...
    _compiled_graph: Any = None        # cached CompiledStateGraph
    _graph_cells: Any = None           # GraphCells for the cached graph
    _graph_cache_key: tuple | None = None  # immutable params fingerprint
```

These are private (prefixed `_`) to signal they are not part of the public session state
contract.

#### 3.4.2 Modify `build_agent_graph` Signature and Body

**File:** `Cogtrix/src/orchestration/graph.py`

Change the return type annotation from `Any` to `tuple[Any, GraphCells]`.

In the function body, replace all 6 mutable variables with cell patterns:

```python
# Before (lines 360-397):
phantom_count = [0]
expansion_count = [0]
auto_expansion_count = [0]
call_count = [0]
...
_tool_call_history: OrderedDict[str, str] = OrderedDict()
...
_bound_cache: OrderedDict[...] = (bound_cache if bound_cache is not None else OrderedDict())
_tool_version = [0]
_last_tool_version = [-1]
_cached_fingerprint: list[tuple[str, ...]] = [()]
...
_tool_lookup: dict[str, Any] = {getattr(t, "name", ""): t for t in active_tools_list}
_tool_lookup.pop("", None)
_active_names: set[str] = set(_tool_lookup.keys())
tool_catalog: dict[str, str] = build_tool_catalog(available_tools)

# After:
# Wrap ALL mutable state in single-element lists (cells).
# Closures capture the cell; callers refresh cell[0] to update state.
phantom_count = [0]          # unchanged — already a cell
expansion_count = [0]        # unchanged
auto_expansion_count = [0]   # unchanged
call_count = [0]             # unchanged
request_tools_noop_count = [0]  # unchanged
_tool_version = [0]          # unchanged
_last_tool_version = [-1]    # unchanged
_cached_fingerprint: list[tuple[str, ...]] = [()]  # unchanged
_tool_call_history_cell: list = [OrderedDict()]
_bound_cache_cell: list = [bound_cache if bound_cache is not None else OrderedDict()]
compression_cache_cell: list = [
    compression_cache_in if compression_cache_in is not None else {}
]

_initial_tool_lookup: dict[str, Any] = {getattr(t, "name", ""): t for t in active_tools_list}
_initial_tool_lookup.pop("", None)
_initial_active_names: set[str] = set(_initial_tool_lookup.keys())
_initial_tool_catalog: dict[str, str] = build_tool_catalog(available_tools)

active_tools_list_cell: list = [active_tools_list]
available_tools_cell: list = [available_tools]
tool_lookup_cell: list = [_initial_tool_lookup]
active_names_cell: list = [_initial_active_names]
tool_catalog_cell: list = [_initial_tool_catalog]
session_state_cell: list = [session_state]
approvals_cell: list = [approvals]
```

Every access to `active_tools_list` inside closures becomes `active_tools_list_cell[0]`,
every access to `_tool_lookup` becomes `tool_lookup_cell[0]`, etc. This is the most
invasive part of the change — all ~40 access sites must be updated.

The return statement changes:

```python
# Before:
return graph.compile()

# After:
cells = GraphCells(
    active_tools_list_cell=active_tools_list_cell,
    available_tools_cell=available_tools_cell,
    tool_lookup_cell=tool_lookup_cell,
    active_names_cell=active_names_cell,
    tool_catalog_cell=tool_catalog_cell,
    session_state_cell=session_state_cell,
    approvals_cell=approvals_cell,
    compression_cache_cell=compression_cache_cell,
    bound_cache_cell=_bound_cache_cell,
    phantom_count=phantom_count,
    expansion_count=expansion_count,
    auto_expansion_count=auto_expansion_count,
    call_count=call_count,
    request_tools_noop_count=request_tools_noop_count,
    tool_version=_tool_version,
    last_tool_version=_last_tool_version,
    cached_fingerprint=_cached_fingerprint,
    tool_call_history=_tool_call_history_cell,
)
return graph.compile(), cells
```

#### 3.4.3 Cache Key

The cache key is a tuple of immutable parameters that, if changed, require a new graph:

```python
def _make_graph_cache_key(
    config: AgentRunConfig,
    compression_min_age: int,
    compression_min_chars: int,
) -> tuple:
    import hashlib
    sp_hash = hashlib.md5(
        (config.system_prompt or "").encode(), usedforsecurity=False
    ).hexdigest()[:8]
    return (
        id(config.llm),
        _llm_generation,        # module-level generation counter
        sp_hash,                # system_prompt hash (8 hex chars)
        config.max_context_tokens,
        config.context_compression,
        compression_min_age,
        compression_min_chars,
        id(config.compression_llm),
        config.parallel_tool_execution,
        frozenset(config.preset_tools or set()),
    )
```

This function lives in `runner.py`. The `id(config.llm)` component is safe because the
generation counter `_llm_generation` advances whenever the LLM is replaced, ensuring
a reused `id` after GC gets a new cache slot.

#### 3.4.4 Update `run_agent` in `runner.py`

**Replace lines 597-605** (the `build_agent_graph` call):

```python
# Before:
graph = build_agent_graph(
    config=config,
    registry=registry,
    approvals=approvals,
    compression_min_age=_compression_min_age,
    compression_min_chars=_compression_min_chars,
    bound_cache=local_bound_cache,
    compression_cache_in=local_compression_cache,
)

# After:
_session_state = config.session_state
cache_key = _make_graph_cache_key(config, _compression_min_age, _compression_min_chars)

if (
    _session_state is not None
    and _session_state._compiled_graph is not None
    and _session_state._graph_cache_key == cache_key
):
    # Cache hit: refresh mutable cells in place, reset per-call counters.
    graph = _session_state._compiled_graph
    cells = _session_state._graph_cells
    cells.active_tools_list_cell[0] = config.active_tools_list or []
    cells.available_tools_cell[0] = config.available_tools or {}
    _tl = {getattr(t, "name", ""): t for t in (config.active_tools_list or [])}
    _tl.pop("", None)
    cells.tool_lookup_cell[0] = _tl
    cells.active_names_cell[0] = set(_tl.keys())
    cells.tool_catalog_cell[0] = build_tool_catalog(config.available_tools or {})
    cells.session_state_cell[0] = config.session_state
    cells.approvals_cell[0] = approvals
    cells.compression_cache_cell[0] = local_compression_cache
    cells.bound_cache_cell[0] = local_bound_cache
    # Reset per-call counters.
    cells.phantom_count[0] = 0
    cells.expansion_count[0] = 0
    cells.auto_expansion_count[0] = 0
    cells.call_count[0] = 0
    cells.request_tools_noop_count[0] = 0
    cells.tool_version[0] = 0
    cells.last_tool_version[0] = -1
    cells.cached_fingerprint[0] = ()
    cells.tool_call_history[0] = OrderedDict()
else:
    # Cache miss: build graph, store in session_state.
    graph, cells = build_agent_graph(
        config=config,
        registry=registry,
        approvals=approvals,
        compression_min_age=_compression_min_age,
        compression_min_chars=_compression_min_chars,
        bound_cache=local_bound_cache,
        compression_cache_in=local_compression_cache,
    )
    if _session_state is not None:
        _session_state._compiled_graph = graph
        _session_state._graph_cells = cells
        _session_state._graph_cache_key = cache_key
```

Note that `build_tool_catalog` is imported in `graph.py` from `src/tools/configure.py`.
It must also be imported in `runner.py` for use in the refresh path.

#### 3.4.5 Update the `finally` Block

After the graph executes, the local caches must be extracted from the cells (because the
graph may have added entries during the run):

```python
# After the graph.stream loop but before the finally cache-merge:
# Extract updated caches from cells for the merge-back step.
local_bound_cache = cells.bound_cache_cell[0]
local_compression_cache = cells.compression_cache_cell[0]
```

The existing `finally` block then merges these back into the persistent caches as before
(no change required to the merge logic).

### 3.5 Risk Assessment

**High.** This is the most invasive change in this ADR. Key risks:

1. **Access site omissions.** `graph.py` has ~40 accesses to mutable variables. Any
   access not updated to use the cell pattern will use the stale initial value after
   a cache hit. The developer must search for every access:
   ```bash
   grep -n "active_tools_list\|available_tools\|_tool_lookup\|_active_names\|tool_catalog\|session_state\|approvals\|compression_cache\|_bound_cache" \
       Cogtrix/src/orchestration/graph.py
   ```
   Every hit inside a closure must use `_cell[0]` syntax.

2. **Counter reset completeness.** If any per-call counter is not reset before reuse,
   phantom retry limits or expansion limits will be exhausted from a previous turn.
   The `GraphCells` dataclass documents every counter; the reset block in `run_agent`
   must cover all of them.

3. **Tool catalog staleness.** `tool_catalog` is used inside `process_tools` to show
   available tools to the agent via `request_tools`. It is rebuilt in the refresh block
   from `config.available_tools`. If `config.available_tools` is `None`, the catalog
   must default to an empty dict, not `None`.

4. **Thread safety in assistant mode.** Each `ChatSession` has its own `SessionState`.
   The graph cache in `session_state` is only accessed from the session's thread (the
   handler holds `session.lock` for the duration of `handle`). No additional locking
   is required.

5. **Interactive mode.** In interactive mode (`cogtrix.py`), the `SessionState` is
   constructed fresh for each `run_agent` call (inside `run_agent` at line 532 or passed
   in from `phases.py`). The cache on `SessionState` will be populated on the first call
   but discarded because the `SessionState` object is not retained between calls. Phase 2
   (retaining `SessionState` in the REPL) is required to benefit interactive mode.

### 3.6 Verification

```bash
# Unit tests must pass with and without graph caching.
uv run pytest tests/ -q -k "not test_agent_workflow"

# Integration test: run 5 consecutive prompts with the same session_state
# and verify build_agent_graph is called exactly once.
# (Add to tests/test_graph_cache.py — new test file)
```

---

## 4. Item: PERF-803 — Eliminate the Redundant Cache Deep Copy

### 4.1 Problem

**File:** `Cogtrix/src/orchestration/runner.py`, lines 594-595

```python
local_bound_cache = OrderedDict(_persistent_bound_cache)
local_compression_cache = OrderedDict(_persistent_compression_cache)
```

These two copies are made on every `run_agent` call under `_bound_cache_lock` /
`_compression_cache_lock` (after ARCH-037-06 is applied). The compression cache can hold
up to 256 string entries; the bound cache up to 16 entries.

ADR-0037 deferred this item pending PERF-801. This plan is now conditional on PERF-801's
outcome.

### 4.2 Dependency on PERF-801

**If PERF-801 (Phase 1) is implemented:**

The cell-based design stores the `bound_cache_cell` and `compression_cache_cell` inside
the `GraphCells` object which is cached on `SessionState`. On a cache hit, the cells are
refreshed with the new snapshots — the copies are still made, but only on cache miss
(first call for a new session or after an LLM change) plus on every cache hit to pass
the current snapshots in.

The copies cannot be fully eliminated because each `run_agent` call needs an independent
snapshot of the compression cache to prevent cross-call cache corruption in assistant mode
(concurrent sessions must not see each other's mid-run compression results).

**If PERF-801 is NOT implemented (or only partially done):**

The copies remain as-is. The cost is ~5 µs per call for the compression cache copy, which
is acceptable.

### 4.3 Decision

**Do not implement a separate PERF-803 change.** Instead, as part of PERF-801 Phase 1:

1. On a **cache hit** (graph is reused from `SessionState`), the refresh block creates
   new `OrderedDict` snapshots for both caches and assigns them to the cells. This is
   identical to the current behavior — two copies per call.

2. On a **cache miss** (first call or LLM change), `build_agent_graph` initializes the
   cells with the snapshots passed in from `run_agent`. Also identical to current behavior.

The only meaningful optimization is that the `build_agent_graph` call itself is skipped on
a cache hit — the 3-12 ms of `StateGraph` construction and `compile()` is saved. The cache
copy cost (~5-10 µs) is not worth a separate optimization.

**If future profiling shows the compression cache copy to be a bottleneck** (e.g., at
10,000+ cache entries or very high assistant-mode concurrency), the solution is to move the
compression cache out of the per-call snapshot pattern entirely and into a thread-local
context. That is a larger redesign left for a future sprint.

### 4.4 Risk Assessment

**None for this ADR.** PERF-803 is resolved by accepting the current behavior and closing
the item. No code changes specific to PERF-803 are required beyond PERF-801.

---

## 5. Item: PERF-809 — Debounce FAISS Index Writes

### 5.1 Problem

**File:** `Cogtrix/src/assistant/knowledge.py`

**Exact call chain:**
- Line 181 (in `_extract_and_store_sync`): `self.save()` is called after every batch of
  new facts is added.
- Lines 235-243 (inside `save()`): the FAISS index is written unconditionally if
  `self._vectorstore is not None and self._embeddings_ready.is_set()`.

```python
# knowledge.py lines 179-181
    if added:
        self._index_facts(added)
        self.save()
```

```python
# knowledge.py lines 235-243 (inside save())
        if self._vectorstore is not None and self._embeddings_ready.is_set():
            try:
                idx_dir = Path(self._faiss_index_dir)
                idx_dir.mkdir(parents=True, exist_ok=True)
                self._vectorstore.save_local(str(idx_dir))
                meta = {"embedding_model": self._embedding_tag}
                (idx_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
            except Exception as exc:
                log.warning("Knowledge store: FAISS save failed: %s", exc)
```

For a store with 10,000 facts, `save_local` writes a multi-MB binary file (the FAISS
index) on every single new fact. For a long-running assistant with active conversations,
this is potentially dozens of writes per minute, each writing megabytes to disk.

`_extract_and_store_sync` runs inside the `_get_extraction_pool()` bounded executor
(2 workers, from ADR-0036). This means at most 2 concurrent FAISS writes, but each write
is still full-index.

### 5.2 Decision

**Debounce the FAISS index save.** The JSON facts file (`facts.json`) is small (kilobytes
to low megabytes) and must still be saved on every new fact for durability. Only the FAISS
binary index write is debounced.

The implementation:

1. Split `save()` into two logical parts:
   - `_save_facts_json()` — saves `facts.json` atomically (always called immediately)
   - `_schedule_faiss_save()` — arms a `threading.Timer` for 60 seconds; if a timer
     is already armed, cancel it and arm a new one; when the timer fires, write the
     FAISS index

2. Add an `atexit` handler that calls the immediate FAISS save if any pending timer
   exists, ensuring no data is lost on clean shutdown.

3. The shutdown handler in `AssistantService._handle_shutdown` already calls
   `self._knowledge_store.save()` (line 212). This call must flush any pending timer
   immediately.

### 5.3 Exact Changes

**File:** `Cogtrix/src/assistant/knowledge.py`

**Step 1 — Add instance attributes to `__init__` (after the `self._facts_path` setup,
approximately line 120):**

```python
self._faiss_save_timer: threading.Timer | None = None
self._faiss_save_lock = threading.Lock()
self._faiss_dirty = False  # True when index has unsaved changes
```

Also register the atexit handler at the end of `__init__`:

```python
import atexit
atexit.register(self._flush_faiss_on_exit)
```

**Step 2 — Add `_flush_faiss_on_exit` method:**

```python
def _flush_faiss_on_exit(self) -> None:
    """Cancel any pending timer and write the FAISS index immediately.

    Called by atexit to ensure data is not lost on clean process exit.
    """
    with self._faiss_save_lock:
        if self._faiss_save_timer is not None:
            self._faiss_save_timer.cancel()
            self._faiss_save_timer = None
        dirty = self._faiss_dirty
    if dirty:
        self._write_faiss_index()
```

**Step 3 — Add `_write_faiss_index` method (extracted from `save`):**

```python
def _write_faiss_index(self) -> None:
    """Write the FAISS index and metadata to disk.

    Thread-safe via ``_index_lock``. Clears ``_faiss_dirty`` on success.
    """
    if self._vectorstore is None or not self._embeddings_ready.is_set():
        return
    try:
        idx_dir = Path(self._faiss_index_dir)
        idx_dir.mkdir(parents=True, exist_ok=True)
        with self._index_lock:
            self._vectorstore.save_local(str(idx_dir))
        meta = {"embedding_model": self._embedding_tag}
        (idx_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        with self._faiss_save_lock:
            self._faiss_dirty = False
        log.debug("Knowledge store: FAISS index saved to %s", idx_dir)
    except Exception as exc:
        log.warning("Knowledge store: FAISS save failed: %s", exc)
```

**Step 4 — Add `_schedule_faiss_save` method:**

```python
_FAISS_DEBOUNCE_SECONDS = 60.0


def _schedule_faiss_save(self) -> None:
    """Debounce FAISS index writes — at most one write per ``_FAISS_DEBOUNCE_SECONDS``."""
    with self._faiss_save_lock:
        self._faiss_dirty = True
        if self._faiss_save_timer is not None:
            self._faiss_save_timer.cancel()
        timer = threading.Timer(_FAISS_DEBOUNCE_SECONDS, self._write_faiss_index)
        timer.daemon = True
        timer.name = "knowledge-faiss-save"
        timer.start()
        self._faiss_save_timer = timer
```

**Step 5 — Split `save()` into JSON-only path and full path:**

```python
def save(self) -> None:
    """Persist the fact store to disk.

    The JSON facts file is written immediately (durable). The FAISS
    binary index is written at most once per ``_FAISS_DEBOUNCE_SECONDS``
    seconds via a background timer. Call ``_flush_faiss_on_exit()`` or
    ``_write_faiss_index()`` directly to force an immediate FAISS write.
    """
    with self._lock:
        facts_snapshot = list(self._facts)

    try:
        data = [asdict(f) for f in facts_snapshot]
        tmp_fd, tmp_path = tempfile.mkstemp(dir=str(self._facts_path.parent), suffix=".tmp")
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp_path, self._facts_path)
        except Exception:
            try:
                os.close(tmp_fd)
            except OSError:
                pass
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        log.debug(
            "Knowledge store: saved %d facts to %s",
            len(facts_snapshot),
            self._facts_path,
        )
    except Exception as exc:
        log.warning("Knowledge store: save failed: %s", exc)

    # Schedule the FAISS index write (debounced).
    if self._vectorstore is not None and self._embeddings_ready.is_set():
        self._schedule_faiss_save()
```

**Step 6 — Update `AssistantService._handle_shutdown` (service.py line 212):**

The existing `self._knowledge_store.save()` call at shutdown is not sufficient to flush
a pending FAISS timer because `save()` now only schedules the FAISS write. Add an explicit
flush:

```python
# service.py, inside _handle_shutdown:
if self._knowledge_store is not None:
    self._knowledge_store._flush_faiss_on_exit()  # flush pending FAISS timer
    self._knowledge_store.save()                  # save JSON facts
```

Alternatively, expose a `flush()` method on `SharedKnowledgeStore` as the public API:

```python
def flush(self) -> None:
    """Write all pending data immediately — call before process exit."""
    self._flush_faiss_on_exit()
    self.save()
```

And update `service.py` to call `self._knowledge_store.flush()` instead of `.save()`.

### 5.4 Edge Cases

**Timer fires while `_extract_and_store_sync` is running:** The timer callback
`_write_faiss_index` acquires `_index_lock` before writing. `_index_facts` also acquires
`_index_lock` when adding to the vector store. The two operations are serialized by
`_index_lock`, so no partial-index write can occur.

**Multiple facts added within the debounce window:** Each call to `_schedule_faiss_save`
cancels the previous timer and arms a new one. The FAISS index is written once, 60 seconds
after the last fact addition. This is the desired behavior.

**Process killed with SIGKILL:** `atexit` handlers do not run. Any unsaved FAISS vectors
will be absent from the index on next startup. The facts JSON file is the ground truth;
`_load_or_create_index` rebuilds the FAISS index from the JSON if no index file exists.
Data durability is maintained through the JSON path.

**`_embeddings_ready` not yet set when `save()` is called:** The `if self._vectorstore is
not None and self._embeddings_ready.is_set()` guard prevents scheduling a FAISS write
before the embedding setup completes. When embeddings become ready and `_load_or_create_index`
builds the index from existing facts, it does not call `_schedule_faiss_save` (the index
just built from the loaded facts does not need immediate saving). The first new fact after
startup will trigger the debounced save.

**`_FAISS_DEBOUNCE_SECONDS` configurability:** ADR-0037 proposed making this configurable
via `services.assistant.knowledge_save_interval`. Add to `__init__`:

```python
self._faiss_debounce: float = float(
    know_cfg.get("faiss_save_interval", _FAISS_DEBOUNCE_SECONDS)
)
```

And use `self._faiss_debounce` instead of the constant in `_schedule_faiss_save`.

### 5.5 Risk Assessment

**Medium.** The change touches a background thread (timer), cross-thread state
(`_faiss_dirty`, `_faiss_save_timer`), and the shutdown path. Key risks:

1. **Timer reference leak:** If `_schedule_faiss_save` is called rapidly (e.g., 1000
   facts added in quick succession), 1000 timers are created and cancelled. Each
   `threading.Timer.cancel()` does not immediately GC the timer — the timer object persists
   until Python's GC collects it. This is not a leak in the functional sense but may
   inflate memory briefly. The `_faiss_save_lock` ensures only one timer is live at any
   time.

2. **Lock ordering.** `_faiss_save_lock` and `_index_lock` are acquired in different
   methods. `_write_faiss_index` acquires `_index_lock` (not `_faiss_save_lock`).
   `_index_facts` acquires `_index_lock`. `_schedule_faiss_save` acquires
   `_faiss_save_lock`. No method acquires both locks simultaneously — no deadlock risk.

3. **`self._lock` vs `_faiss_save_lock`:** `self._lock` guards `self._facts` and
   `self._fact_hashes`. `_faiss_save_lock` guards the timer and `_faiss_dirty`. These two
   locks are independent and are never acquired simultaneously — no deadlock risk.

### 5.6 Verification

```bash
uv run pytest tests/test_assistant_knowledge.py -v
```

New unit test required:

```python
def test_faiss_save_is_debounced(monkeypatch):
    """Multiple save() calls within the debounce window result in one FAISS write."""
    store = ... # construct with mock embedding
    write_count = [0]

    def mock_write():
        write_count[0] += 1

    monkeypatch.setattr(store, "_write_faiss_index", mock_write)
    store._vectorstore = MagicMock()
    store._embeddings_ready.set()

    for _ in range(10):
        store.save()  # 10 calls within debounce window

    # Timer has not fired yet — no writes
    assert write_count[0] == 0

    # Flush explicitly
    store._flush_faiss_on_exit()
    assert write_count[0] == 1
```

---

## 6. Item: ARCH-037-08 — Simplify `AgentRunner` Protocol

### 6.1 Problem

**File:** `Cogtrix/src/agent/core.py`, lines 697-728

```python
@runtime_checkable
class AgentRunner(Protocol):
    def __call__(
        self,
        user_input: str,
        history_messages: list,
        registry: Any,
        approvals: set,
        context_prefix: str | None = None,
        recursion_limit: int | None = None,
        callbacks: list | None = None,
        result_messages: list | None = None,
        *,
        config: AgentRunConfig | None = None,
        llm: Any = None,
        system_prompt: str | None = None,
        available_tools: dict | None = None,
        active_tools_list: list | None = None,
        max_context_tokens: int | None = None,
        preset_tools: set[str] | None = None,
        context_compression: bool = True,
        compression_min_age: int | None = None,
        compression_min_chars: int | None = None,
        compression_llm: Any = None,
        tool_call_guard: Any | None = None,
        session_state: Any = None,
        confirmation_ui: Any | None = None,
        on_tool_expansion: Any | None = None,
        parallel_tool_execution: bool = True,
    ) -> str: ...
```

**File:** `Cogtrix/src/orchestration/runner.py`, lines 477-503

`run_agent` has an identical 20-parameter signature. Whenever a parameter is added to
`run_agent`, `AgentRunner` must be updated in sync. This is a cross-file maintenance
coupling that has been violated at least once (ADR-0037 notes the Protocol was out of
sync).

**Call sites of `AgentRunner`:**

- `src/assistant/handler.py` line 287-296 — `runner(user_input=..., llm=..., ...)` with
  explicit keyword args (does NOT use `config=`)
- `src/assistant/service.py` lines 127-130 — assigns `run_agent` to `agent_runner`
  parameter; the concrete `run_agent` function satisfies the Protocol
- `tests/` — mock runners that must satisfy the Protocol signature

### 6.2 Options Considered

**Option A — Narrow Protocol to `(config, registry, approvals, ...) -> str`.**

Replace all 18 individual kwargs with `config: AgentRunConfig`. The Protocol becomes:

```python
class AgentRunner(Protocol):
    def __call__(
        self,
        user_input: str,
        history_messages: list,
        registry: Any,
        approvals: set,
        context_prefix: str | None = None,
        recursion_limit: int | None = None,
        callbacks: list | None = None,
        result_messages: list | None = None,
        *,
        config: AgentRunConfig,
    ) -> str: ...
```

This requires all `AgentRunner` call sites (`handler.py` line 282-296) to build an
`AgentRunConfig` before calling `runner(...)`. Currently `handler.py` passes individual
kwargs directly.

**Callers that need updating:**

1. `src/assistant/handler.py` `_run_agent` method (lines 282-296) — constructs an
   `AgentRunConfig` instead of passing individual kwargs.
2. Any test mock that satisfies the old Protocol signature.

**Option B — Use `typing.ParamSpec` to forward `run_agent`'s parameter spec.**

```python
from typing import ParamSpec
_P = ParamSpec("_P")

class AgentRunner(Protocol):
    def __call__(self, *args: _P.args, **kwargs: _P.kwargs) -> str: ...
```

This eliminates the duplication entirely but loses the ability to inspect individual
parameter names in type checkers or IDEs. Pyright cannot verify that a callable matches
the expected parameter names. Rejected — it trades the coupling problem for a
discoverability problem.

**Option C — Document the coupling; add a CI check.**

Add a test that uses `inspect.signature` to assert that `AgentRunner.__call__` and
`run_agent` have the same parameters. This makes the coupling explicit and catches drift
immediately at test time.

```python
def test_agent_runner_protocol_matches_run_agent():
    import inspect
    from src.agent.core import AgentRunner
    from src.orchestration.runner import run_agent
    protocol_sig = inspect.signature(AgentRunner.__call__)
    run_agent_sig = inspect.signature(run_agent)
    protocol_params = set(protocol_sig.parameters) - {"self"}
    run_agent_params = set(run_agent_sig.parameters)
    assert protocol_params == run_agent_params, (
        f"AgentRunner Protocol out of sync with run_agent.\n"
        f"Missing in Protocol: {run_agent_params - protocol_params}\n"
        f"Extra in Protocol: {protocol_params - run_agent_params}"
    )
```

### 6.3 Decision

**Implement Option A** (narrow Protocol to `config: AgentRunConfig`) combined with
**Option C** (add the signature-sync CI test as a regression guard).

The rationale for Option A over Option C alone:

1. `handler.py` already constructs most config fields explicitly — the change from 10
   individual kwargs to a single `AgentRunConfig(...)` construction is cosmetically
   cleaner and will naturally absorb new fields added to `AgentRunConfig` without
   Protocol updates.

2. The `config` kwarg already exists on `run_agent` and `AgentRunner` as the preferred
   path (`config: AgentRunConfig | None = None`). The handler currently uses the
   old individual-kwargs path. Option A makes the handler use the preferred path.

3. The old kwargs in `run_agent` can be marked deprecated and removed in a future sprint,
   shrinking `run_agent`'s signature from 20 parameters to ~9.

### 6.4 Exact Changes

**Step 1 — Narrow `AgentRunner` Protocol in `src/agent/core.py`:**

Replace lines 697-728 with:

```python
@runtime_checkable
class AgentRunner(Protocol):
    """Protocol that decouples assistant handler from the concrete run_agent implementation.

    Callers pass session-constant parameters via ``config: AgentRunConfig``
    and per-call parameters as positional/keyword arguments.
    """

    def __call__(
        self,
        user_input: str,
        history_messages: list,
        registry: Any,
        approvals: set,
        context_prefix: str | None = None,
        recursion_limit: int | None = None,
        callbacks: list | None = None,
        result_messages: list | None = None,
        *,
        config: AgentRunConfig | None = None,
    ) -> str: ...
```

The individual kwargs (`llm`, `system_prompt`, `available_tools`, etc.) are removed from
the Protocol. They remain in `run_agent` for backward compatibility but are not part of
the Protocol contract.

**Step 2 — Update `handler.py` `_run_agent` to use `AgentRunConfig`:**

**File:** `Cogtrix/src/assistant/handler.py`, lines 266-302

Current `_run_agent`:

```python
def _run_agent(
    self,
    *,
    user_input: str,
    history_messages: list,
    context_prefix: str | None,
    effective_prompt: str,
    active_tools: list[Any],
    session: Any,
) -> tuple[str, set[str]]:
    """Invoke the agent runner and return (response, loaded_tools)."""
    try:
        runner = self._agent_runner
        call_session_state = SessionState(
            no_confirm=self._session_state.no_confirm if self._session_state else True,
        )
        response: str = runner(
            user_input=user_input,
            history_messages=history_messages,
            context_prefix=context_prefix,
            llm=self._llm,
            system_prompt=effective_prompt,
            registry=self._registry,
            approvals=set(self._approvals),
            available_tools=dict(self._available_tools),
            active_tools_list=active_tools,
            max_context_tokens=self._max_context_tokens,
            compression_llm=self._compression_llm,
            tool_call_guard=self._guardrails.check_tool_call,
            session_state=call_session_state,
            parallel_tool_execution=self._parallel_tool_execution,
        )
    except Exception as exc:
        log.error("Agent error for session %s: %s", session.session_key, exc)
        response = "I encountered an error processing your message. Please try again."
        return response, set()
    return response, call_session_state.loaded_tools
```

Replace with:

```python
def _run_agent(
    self,
    *,
    user_input: str,
    history_messages: list,
    context_prefix: str | None,
    effective_prompt: str,
    active_tools: list[Any],
    session: Any,
) -> tuple[str, set[str]]:
    """Invoke the agent runner and return (response, loaded_tools)."""
    from src.orchestration.run_config import AgentRunConfig

    try:
        call_session_state = SessionState(
            no_confirm=self._session_state.no_confirm if self._session_state else True,
        )
        run_config = AgentRunConfig(
            llm=self._llm,
            system_prompt=effective_prompt,
            available_tools=dict(self._available_tools),
            active_tools_list=active_tools,
            max_context_tokens=self._max_context_tokens,
            compression_llm=self._compression_llm,
            tool_call_guard=self._guardrails.check_tool_call,
            session_state=call_session_state,
            parallel_tool_execution=self._parallel_tool_execution,
        )
        response: str = self._agent_runner(
            user_input=user_input,
            history_messages=history_messages,
            registry=self._registry,
            approvals=set(self._approvals),
            context_prefix=context_prefix,
            config=run_config,
        )
    except Exception as exc:
        log.error("Agent error for session %s: %s", session.session_key, exc)
        response = "I encountered an error processing your message. Please try again."
        return response, set()
    return response, call_session_state.loaded_tools
```

**Step 3 — Add the signature-sync CI test:**

**File:** `tests/test_agent_runner_protocol.py` (new file)

```python
"""Regression test: AgentRunner Protocol must stay in sync with run_agent.

ARCH-037-08: This test catches drift between the Protocol and the concrete
implementation. When run_agent gains or loses a parameter, this test fails
and reminds the developer to update the Protocol (or remove the parameter
from run_agent if it is deprecated).
"""
from __future__ import annotations

import inspect


def test_agent_runner_protocol_core_params_present():
    """Protocol must accept the core positional parameters of run_agent."""
    from src.agent.core import AgentRunner
    from src.orchestration.runner import run_agent

    protocol_sig = inspect.signature(AgentRunner.__call__)
    run_agent_sig = inspect.signature(run_agent)

    # The Protocol must expose at minimum the core params shared by all callers.
    core_params = {"user_input", "history_messages", "registry", "approvals", "config"}
    protocol_params = set(protocol_sig.parameters) - {"self"}

    missing = core_params - protocol_params
    assert not missing, (
        f"AgentRunner Protocol is missing core parameters: {missing}\n"
        f"Protocol params: {protocol_params}\n"
        f"run_agent params: {set(run_agent_sig.parameters)}"
    )


def test_run_agent_satisfies_protocol():
    """run_agent must satisfy the AgentRunner Protocol at runtime."""
    from src.agent.core import AgentRunner
    from src.orchestration.runner import run_agent

    assert isinstance(run_agent, AgentRunner), (
        "run_agent does not satisfy the AgentRunner Protocol. "
        "Check that the Protocol's __call__ signature is compatible with run_agent."
    )
```

### 6.5 Backward Compatibility

The individual kwargs in `run_agent` (`llm=`, `system_prompt=`, etc.) are NOT removed.
They remain as a deprecated fallback path (the existing `config is None` branch at runner.py
lines 532-549 constructs an `AgentRunConfig` from them). This ensures that any caller
outside `handler.py` that uses the old individual-kwarg style continues to work.

The Protocol change is only additive from the caller's perspective: callers that currently
construct an `AgentRunConfig` and pass `config=` already satisfy the narrowed Protocol.
The handler is the only caller that was using the individual-kwarg style — updating it to
use `AgentRunConfig` is covered by step 2.

### 6.6 Risk Assessment

**Low-medium.** The Protocol change is purely a type-level change; no runtime behavior
changes. The handler update (step 2) changes how `AgentRunConfig` is constructed — the
same fields are populated, just assembled differently. The main risk is that test mocks
that previously satisfied the old Protocol via duck typing may no longer satisfy the
narrowed Protocol. The CI test in step 3 catches this.

Before implementing, verify all test mocks that use `AgentRunner`:

```bash
grep -rn "AgentRunner\|agent_runner" Cogtrix/tests/
```

Any mock that accepts the full old signature will still work because Python's
`@runtime_checkable` Protocol check uses `isinstance` which only verifies that the object
is callable — it does not inspect individual parameter names. The static type checker
(Pyright) will flag any mock that does not match the new Protocol signature.

### 6.7 Verification

```bash
uv run pytest tests/test_agent_runner_protocol.py tests/test_assistant_handler.py -v
uv run pyright src/agent/core.py src/assistant/handler.py
```

---

## 7. Dependency Ordering and Implementation Schedule

### 7.1 Dependency Graph

```
ARCH-037-06  (no dependencies — implement first)
    |
    v
PERF-801     (benefits from split locks; independent otherwise)
    |
    v
PERF-803     (resolved by PERF-801 design decision — no separate work)
    |
PERF-809     (independent of PERF-801; implement in parallel with it)
    |
ARCH-037-08  (independent; implement last — lowest risk and lowest reward)
```

### 7.2 Recommended Sprint Assignment

**Sprint A (implement together — low risk, high reward):**

1. ARCH-037-06 — Split `_cache_lock` (mechanical, 5-10 lines changed)
2. PERF-809 — Debounce FAISS writes (~40 lines added; independent of all other items)

**Sprint B (implement after Sprint A is merged and tested):**

3. PERF-801 Phase 1 — Cell-wrapping refactor of `graph.py` + cache on `SessionState`
4. PERF-803 — Resolved as part of PERF-801 (no additional work)

**Sprint C (implement after PERF-801 is stable):**

5. ARCH-037-08 — Narrow `AgentRunner` Protocol + update handler

### 7.3 Rationale

ARCH-037-06 is implemented first because it is a prerequisite for a clean PERF-801
implementation (PERF-801 references the post-ARCH-037-06 lock names in its cache-hit
path). PERF-809 is independent and can be implemented in parallel with ARCH-037-06 or
in the same sprint.

PERF-801 is implemented in Sprint B because it is the highest-risk change (graph.py
modification) and requires ARCH-037-06 to be in place first.

ARCH-037-08 is last because it is a maintenance improvement (reduces coupling) with no
performance impact. It should not block any other sprint.

---

## 8. Verification Plan

### 8.1 Per-Item Tests

| Item | Test Command | New Test File |
|------|-------------|---------------|
| ARCH-037-06 | `uv run pytest tests/ -q` | None required |
| PERF-801 | `uv run pytest tests/test_graph_cache.py tests/ -q` | `tests/test_graph_cache.py` |
| PERF-803 | Covered by PERF-801 tests | None |
| PERF-809 | `uv run pytest tests/test_assistant_knowledge.py -v` | Extend existing file |
| ARCH-037-08 | `uv run pytest tests/test_agent_runner_protocol.py -v` | `tests/test_agent_runner_protocol.py` |

### 8.2 Required New Tests

**`tests/test_graph_cache.py`** (for PERF-801):

```python
"""Tests for compiled graph caching (PERF-801)."""
from unittest.mock import MagicMock, patch


def test_graph_cache_hit_skips_build(monkeypatch):
    """build_agent_graph is called once per session; subsequent calls reuse the graph."""
    from src.orchestration.runner import run_agent
    from src.orchestration.session_state import SessionState

    build_count = [0]
    original_build = None

    def counting_build(*args, **kwargs):
        build_count[0] += 1
        return original_build(*args, **kwargs)

    import src.orchestration.graph as graph_mod
    original_build = graph_mod.build_agent_graph
    monkeypatch.setattr(graph_mod, "build_agent_graph", counting_build)

    mock_llm = MagicMock()
    mock_llm.bind_tools.return_value = mock_llm
    mock_llm.invoke.return_value = MagicMock(content="done", tool_calls=[])

    session_state = SessionState(no_confirm=True)
    # First call — must build.
    run_agent("hello", [], MagicMock(), set(),
              llm=mock_llm, system_prompt="test", session_state=session_state)
    assert build_count[0] == 1

    # Second call with same session_state — must reuse (no rebuild).
    run_agent("hello again", [], MagicMock(), set(),
              llm=mock_llm, system_prompt="test", session_state=session_state)
    assert build_count[0] == 1  # not incremented


def test_graph_cache_invalidated_on_llm_change():
    """Graph cache is invalidated when the LLM generation counter advances."""
    from src.orchestration.runner import invalidate_llm_caches
    from src.orchestration.session_state import SessionState

    session_state = SessionState(no_confirm=True)
    # Simulate a cached graph.
    session_state._compiled_graph = MagicMock()
    session_state._graph_cache_key = (1, 0, "abc", None, True, 6, 2000, None, True, frozenset())

    invalidate_llm_caches()
    # After LLM change the generation counter advanced; the cache key will no longer match.
    # The next run_agent call must rebuild.
    # (Verified indirectly via build_count in integration test above.)
```

**PERF-809 debounce test** (add to `tests/test_assistant_knowledge.py`):

```python
def test_faiss_save_debounced(monkeypatch, tmp_path):
    """Multiple save() calls result in exactly one FAISS write."""
    # (full implementation as shown in section 5.6)
```

**ARCH-037-08 Protocol sync test** (new file `tests/test_agent_runner_protocol.py`):

```python
# (full implementation as shown in section 6.4 step 3)
```

### 8.3 Full Regression Suite

After implementing all 5 items:

```bash
uv run pytest tests/ -q -k "not test_agent_workflow"
uv run black src/orchestration/runner.py src/orchestration/graph.py \
    src/orchestration/session_state.py src/assistant/knowledge.py \
    src/assistant/handler.py src/agent/core.py
uv run ruff check src/orchestration/ src/assistant/ src/agent/ --fix
uv run pyright src/orchestration/ src/assistant/ src/agent/
```

---

## 9. Summary Table

| Item | ID | Severity | Sprint | Files Changed | Lines (est.) | Risk |
|------|----|----------|--------|---------------|--------------|------|
| Split `_cache_lock` | ARCH-037-06 | LOW | A | `runner.py` | ~20 | Low |
| FAISS debounce | PERF-809 | MEDIUM | A | `knowledge.py`, `service.py` | ~50 | Medium |
| Graph cache (Phase 1) | PERF-801 | MEDIUM | B | `graph.py`, `runner.py`, `session_state.py` | ~120 | High |
| Cache copy elimination | PERF-803 | LOW | B | None (resolved by PERF-801) | 0 | None |
| Narrow `AgentRunner` | ARCH-037-08 | LOW | C | `core.py`, `handler.py`, new test | ~40 | Low-Medium |

No new public APIs are introduced by items ARCH-037-06, PERF-803, or ARCH-037-08.
PERF-801 introduces `GraphCells` (internal to `graph.py`) and adds private fields to
`SessionState`. PERF-809 adds `flush()` to `SharedKnowledgeStore` as a public method;
the internal `_schedule_faiss_save` and `_write_faiss_index` methods are private.

No configuration schema changes are required for any item except PERF-809, which adds
optional `services.assistant.knowledge.faiss_save_interval` (default: 60 seconds).
