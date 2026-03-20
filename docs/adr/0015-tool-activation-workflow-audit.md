# ADR-0015: Tool Activation Workflow Audit and Remediation Plan

**Date:** 2026-02-26
**Status:** Proposed
**Authors:** architect

---

## Context

The tool activation system in Cogtrix has two parallel activation paths: an
explicit `request_tools` path and an auto-expansion (implicit) path. This
system has accumulated bugs (BUG-076 and follow-ups). This ADR documents a
thorough audit of both paths, captures every bug and structural weakness
found, and prescribes actionable remediation for each.

---

## Architecture Diagram — Tool Activation Flow

```
LLM turn N (call_model node)
│
│  Produces AIMessage with tool_calls
│
▼
process_tools node  ←─────────────────────────────────────────────┐
│                                                                  │
│  for each call in last.tool_calls:                              │
│  ┌──────────────────────────────────────────────────────────┐   │
│  │ tool_name in tool_lookup? (active set)                   │   │
│  │   YES → execute normally                                 │   │
│  │          if tool_name == "request_tools":                │   │
│  │            → set saw_request_tools = True                │   │
│  │   NO  → auto-expansion path                              │   │
│  │          if expansion_count < _MAX_TOOL_EXPANSIONS (3):  │   │
│  │            _resolve_tool_name(requested,                 │   │
│  │                               available_tools,           │   │
│  │                               active_names)              │   │
│  │            if match in available:                        │   │
│  │              pop from available_tools                    │   │
│  │              append to active_tools_list  ← shared ref   │   │
│  │              execute immediately                         │   │
│  │            if match in active:                           │   │
│  │              return hint ToolMessage                     │   │
│  │            else: return error ToolMessage                │   │
│  └──────────────────────────────────────────────────────────┘   │
│                                                                  │
│  if saw_request_tools:                                          │
│  ┌──────────────────────────────────────────────────────────┐   │
│  │ _detect_tool_request([last], start_idx=0)                │   │
│  │   parse add/remove lists from AIMessage.tool_calls       │   │
│  │   for each name in add:                                  │   │
│  │     _resolve_tool_name (fuzzy, available-only)           │   │
│  │     pop from available_tools                             │   │
│  │     append to active_tools_list  ← shared ref            │   │
│  │   for each name in remove:                               │   │
│  │     _resolve_tool_name (fuzzy, active-only)              │   │
│  │     pop from active_tools_list                           │   │
│  │     push back to available_tools                         │   │
│  └──────────────────────────────────────────────────────────┘   │
│                                                                  │
│  if tools_activated or tools_released:                          │
│    expansion_count[0] += 1                                      │
│    recreate request_tools with fresh available_tools snapshot   │
│    → new _active closure = current active_names (snapshot)      │
│    inject SystemMessage "tools added/released, continue"        │
│                                                                  │
▼                                                                  │
call_model (LLM turn N+1) ────────────────────────────────────────┘
  LLM sees updated tool bindings (llm.bind_tools is called fresh
  because fingerprint changed → _bound_cache miss)
```

The `request_tools` tool itself (in `configure.py`) is **advisory only** —
it validates names against its closed-over `available_tools` reference and
returns a text message. The actual mutations to `active_tools_list` and
`available_tools` happen **exclusively** inside the `process_tools` closure
in `graph.py`.

---

## Bug Inventory

### BUG-A (Critical) — `_active` snapshot in `request_tools` closure is permanently stale

**File:** `Cogtrix/src/tools/configure.py`, lines 452, 551-561

**Description:**

`create_request_tools_tool()` captures `active_names` into the closure
variable `_active` at construction time:

```python
_active: set[str] = active_names or set()
```

This is a **copy** of the names set at creation time. It is never updated.
When the tool is recreated after an expansion (graph.py line 705), the new
instance gets the new `active_names` — but only for the next activation.
The critical failure scenario is:

1. LLM calls `request_tools(add=["exa_search"])`.
2. `request_tools()` function checks `available_tools` (correct — shared
   reference) and returns "Tools loaded: exa_search."
3. `process_tools` activates `exa_search`, recreates `request_tools` with
   updated `_active` including `exa_search`.
4. LLM (next turn) calls `request_tools(remove=["exa_search"])`.
5. Step 4 correctly uses the new instance — `_active` now contains
   `exa_search` — so this succeeds.

**However**, there is a subtler failure path:

When the LLM calls `request_tools(add=["A"], remove=["B"])` in a **single
call** (add and remove in the same invocation), `request_tools()` checks
`_active` for removals while the current `_active` still reflects the state
**before** `A` was added. Since both operations are reported in one response
message, `process_tools` then processes the `add` and `remove` from the
same AIMessage. The add list in the `mgmt_req.add` loop correctly checks
`available_tools`, but the `remove` validity message shown to the LLM (from
the `request_tools` return value, line 551: `n in _active`) may incorrectly
say "Cannot release (not in active set)" for a tool that is in `_active` but
has just been removed from `available_tools`. This produces confusing
guidance but does not corrupt state because `process_tools` does its own
independent check via `active_names` (the local variable rebuilt from
`tool_lookup` on line 447).

**The actual stale-closure bug** is the following: when `_active` is used
to decide what appears in the `remove_catalog` list displayed to the LLM
(lines 462-466), and when `valid_remove` (line 551) is computed, these use
the snapshot. If the LLM then tries to remove a tool that was added via
auto-expansion (not via `request_tools`), the auto-expansion path updates
`active_tools_list` in place but does NOT recreate `request_tools` unless
`expansion_count` increments and `tools_activated` is non-empty (which it
will be). So after auto-expansion, `request_tools` IS recreated with the
updated `active_names`. The bug window is narrow but real: within a single
`process_tools` invocation where both auto-expansion and `request_tools` are
processed, `_active` in the `request_tools` closure has not yet been
updated.

**Severity:** Medium (the misleading guidance message is real; state
corruption does not occur because `process_tools` checks `active_names`
independently).

**Remediation:** Document in the `request_tools` function that `_active` is
advisory for display purposes only. The `remove` validation in the
`request_tools` return message (line 551) incorrectly claims authority over
what is releasable. Consider removing the `valid_remove` / `unknown_remove`
split from the `request_tools` return value entirely — let `process_tools`
govern actual validation, and have `request_tools` return only a simple
acknowledgement ("Release of X will be processed."). This eliminates the
stale-state confusion without requiring the closure to hold a live reference.

---

### BUG-B (High) — `expansion_count` gate blocks explicit `request_tools` activations after 3 auto-expansions

**File:** `Cogtrix/src/orchestration/graph.py`, lines 512-514 vs 624-658

**Description:**

The `_MAX_TOOL_EXPANSIONS = 3` limit (line 373) increments `expansion_count`
whenever `tools_activated or tools_released` is non-empty (line 698).
This counter is checked **only** in the auto-expansion path (line 512):

```python
can_expand = expansion_count[0] < _MAX_TOOL_EXPANSIONS
```

The explicit `request_tools` path (lines 624-658) does **not** check
`can_expand`. However, `expansion_count[0] += 1` (line 698) fires for
**both** auto-expansion activations and explicit `request_tools` activations
since both contribute to `tools_activated`. This means:

- After 3 explicit `request_tools` activations, `expansion_count[0]` is 3.
- The LLM then calls an unknown tool (triggering auto-expansion): the check
  `expansion_count[0] < _MAX_TOOL_EXPANSIONS` fails — auto-expansion is
  silently blocked even though there are still tools available.

**Severity:** High. An LLM that correctly uses `request_tools` for explicit
management exhausts the auto-expansion budget, after which it can no longer
implicitly invoke unlisted tools. This is a silent degradation — the LLM
receives an "is not a valid tool" error with no indication that the budget
is exhausted.

**Remediation:** Split the counter into two: `explicit_expansion_count` for
`request_tools` activations and `auto_expansion_count` for auto-expansion
activations. Gate each path with its own limit. Alternatively, remove the
limit entirely from the explicit path — the LLM already self-regulates via
the catalog and should not be punished for correct usage. Keep the limit
only on the auto-expansion path where it functions as an infinite-loop
circuit-breaker.

---

### BUG-C (High) — `request_tools` return value does not distinguish "already active" from "unknown"

**File:** `Cogtrix/src/tools/configure.py`, line 547

**Description:**

```python
invalid_add = [n for n in add if n not in available_tools]
if invalid_add:
    parts.append(f"Cannot add (already active or unknown): {', '.join(invalid_add)}.")
```

After fuzzy resolution (lines 529-532), `add` contains the resolved names.
If a name was not in `available_tools` (either already active or truly
unknown), it is grouped together. The LLM cannot distinguish:

- "tool X is already active — just use it" (no action needed)
- "tool X does not exist — rethink your approach"

When a name resolves to an active tool, the error message causes the LLM to
retry the `request_tools` call (or enter a confusion loop) rather than
simply using the already-active tool.

**Severity:** High (contributes to the infinite-loop behavior seen in
prior bugs).

**Remediation:** Split `invalid_add` into two sublists:

```python
already_active = [n for n in add if n in active_names_at_creation]
truly_unknown   = [n for n in add if n not in available_tools and n not in active_names_at_creation]
```

Return distinct messages: "X is already active and ready to use" vs
"X is not a known tool."

---

### BUG-D (High) — `_fuzzy_resolve` in `configure.py` only searches `available_tools`, while `_resolve_tool_name` in `graph.py` searches both pools

**File:** `Cogtrix/src/tools/configure.py`, lines 486-520
vs `Cogtrix/src/orchestration/graph.py`, lines 177-237

**Description:**

`_fuzzy_resolve` in configure.py (the closure inside
`create_request_tools_tool`) only searches `available_tools`:

```python
for tool_name in available_tools:
    ...
```

`_resolve_tool_name` in graph.py searches both `available_tools` AND
`active_tool_names`:

```python
pools: list[tuple[dict[str, Any] | set[str], str]] = [
    (available_tools, "available"),
    (active_tool_names, "active"),
]
```

This asymmetry means: if the LLM requests `"search"` via `request_tools`,
`_fuzzy_resolve` could resolve it to `search_web` (in available) or fail
(if `search_web` is already active). If it fails, the LLM gets "Cannot
add (already active or unknown)." It cannot know whether the failure was
because the tool is unavailable or already active, because `_fuzzy_resolve`
does not search active tools.

**Severity:** High. Asymmetric resolution is a correctness gap — the
`configure.py` fuzzy resolver should produce the same output as the
`graph.py` resolver for the same input.

**Remediation:** Pass `active_names` into `_fuzzy_resolve` so it can check
the active pool and produce accurate "already active" vs "unavailable"
feedback. This requires `_fuzzy_resolve` to accept an `active_names`
parameter. Alternatively, consolidate both fuzzy matchers into a single
function in a shared module (e.g. `src/tools/resolver.py`) that both
`configure.py` and `graph.py` import. This is the architecturally cleaner
option and directly addresses the redundancy concern raised in the audit
prompt.

---

### BUG-E (Medium) — Auto-expansion executes the tool in the same turn, bypassing the "ready on next turn" contract

**File:** `Cogtrix/src/orchestration/graph.py`, lines 533-597

**Description:**

The docstring of `request_tools` explicitly states: "They will be ready on
your next turn." The explicit `request_tools` path honours this — after
activation, `process_tools` injects a SystemMessage and returns to
`call_model`, where the LLM can then call the newly active tool.

The auto-expansion path does the opposite: it **immediately executes** the
tool in the same `process_tools` invocation (lines 577-597). This is
intentional for fluency, but it creates a semantic inconsistency:

- The system prompt tells the LLM to call `request_tools` first.
- If the LLM bypasses `request_tools` (calls a non-active tool directly),
  the system rewards that behaviour by executing it anyway.
- This trains the LLM (via in-context reinforcement) to skip
  `request_tools`, leading to unpredictable tool-management behaviour over
  long sessions.

**Severity:** Medium (not a correctness bug today, but a design-level
inconsistency that undermines the explicit path's authority).

**Remediation (coordination required with ai_designer):** Decide
definitively on the intended contract. If auto-expansion is a fallback
(not the primary path), the SystemMessage injected after auto-expansion
should explain the behaviour: "I detected you attempted to use X, which
was not yet active. I have activated it automatically. In future, please
call `request_tools` first." If auto-expansion is meant to be transparent,
the system prompt and `request_tools` description should be updated to
remove the "next turn" promise. This is a prompt engineering decision that
belongs to the `ai_designer`.

---

### BUG-F (Medium) — `expansion_count` is shared between both paths, no circuit-breaker for the explicit path

**File:** `Cogtrix/src/orchestration/graph.py`, lines 697-698

**Description:**

As noted in BUG-B, `expansion_count[0] += 1` fires for both auto and
explicit activations. There is no independent limit on explicit
`request_tools` activations. An LLM in a confused state could repeatedly
call `request_tools(add=["tool"])` even after the tool is active (getting
the "already active or unknown" message) and re-request it indefinitely.

There is no retry counter or circuit-breaker for the explicit path.

**Severity:** Medium. The LangGraph recursion limit (150 steps) is the only
backstop, which means a confused LLM could consume ~75 full agent cycles
before the graph terminates.

**Remediation:** Add an `explicit_request_count` counter. If the same tool
name appears in more than 2 consecutive `request_tools` calls without
actually transitioning (i.e., it keeps appearing in `invalid_add`), inject
a stronger SystemMessage: "Tool X is already in your active set. Stop
requesting it and use it directly."

---

### BUG-G (Medium) — `request_tools` add path does not emit guidance when `_fuzzy_resolve` maps to a different name than requested

**File:** `Cogtrix/src/tools/configure.py`, lines 540-545

**Description:**

When `_fuzzy_resolve` resolves `"search"` to `"search_web"`, the return
message says:

```
"Tools loaded: search_web. They are now active and ready to use."
```

The LLM does not know that its requested name `"search"` was auto-corrected
to `"search_web"`. On the next turn, it may call `"search"` (thinking that
is the active name), which will either hit the active fuzzy-match
(returning a hint) or trigger another auto-expansion attempt.

The auto-expansion path in `graph.py` does emit a correction:
```python
if match != tool_name:
    guidance_lines.append(f"'{tool_name}' resolved to '{match}' (now activated).")
```

The `request_tools` function (configure.py) has no equivalent guidance.

**Severity:** Medium. Causes LLM confusion about tool names.

**Remediation:** When the resolved name differs from the requested name,
include both in the return message: "Tools loaded: search_web (requested
as 'search'). Use the exact name 'search_web' in future calls."

---

### BUG-H (Low) — Race condition risk when multiple tool_calls arrive in one AIMessage including both auto-expansion and `request_tools`

**File:** `Cogtrix/src/orchestration/graph.py`, lines 462-658

**Description:**

LangGraph processes tool calls sequentially within a single `process_tools`
invocation (the for-loop on line 462). However, an LLM can emit a
multi-tool AIMessage where one call is to a non-active tool (triggering
auto-expansion in the first loop) and another is `request_tools(add=[...])`.

Execution order:
1. The auto-expansion loop activates `tool_A` and pops it from
   `available_tools`. `tools_activated = ["tool_A"]`.
2. `request_tools` is invoked (the function in configure.py). Its
   `available_tools` reference is the same dict — `tool_A` is already
   gone. It sees the updated state correctly for add-validation, but its
   `_active` closure does not include `tool_A`.
3. The `saw_request_tools` block runs and processes `mgmt_req.add`. It
   uses the local `available_tools` dict which also no longer has `tool_A`.
4. The `tools_activated` deduplication on line 640
   (`rname not in tools_activated`) correctly prevents double-activation.

**Verdict:** Not a correctness bug in the current single-threaded LangGraph
execution model. The sequential for-loop and the shared mutable references
are consistent within a single `process_tools` call. However, if LangGraph
ever parallelises tool calls (it has this option via async), this becomes
a true race condition.

**Severity:** Low (present architecture is safe; future parallelism would
break this).

**Remediation:** Document the assumption that `process_tools` is
single-threaded within a turn. If async execution is ever enabled, the
`available_tools` dict and `active_tools_list` mutations will need to be
wrapped in a lock.

---

### BUG-I (Low) — `request_tools` recreation uses `build_tool_catalog(available_tools)` but the catalog passed to `create_request_tools_tool` at startup uses `_session.all_tool_descriptions`

**File:** `Cogtrix/src/orchestration/graph.py`, line 706-707
vs `cogtrix.py`, lines 3082-3083

**Description:**

Initial creation (cogtrix.py line 3081-3086):
```python
rt_tool = _create_request_tools_tool(
    available_tools,
    _session.all_tool_descriptions,   # pre-built at startup
    ...
)
```

Recreation after expansion (graph.py lines 705-710):
```python
rt = create_request_tools_tool(
    available_tools,
    build_tool_catalog(available_tools),  # rebuilt inline from current available_tools
    ...
)
```

The startup version uses `_session.all_tool_descriptions` which contains
descriptions for **all** tools, including those already activated. The
recreation version calls `build_tool_catalog(available_tools)` which only
includes currently-available (non-active) tools — which is actually
**correct** for the description content, since you would not want to
describe already-active tools in the "catalog of tools you can add."

The startup version is slightly wrong in the opposite direction: it passes
`_session.all_tool_descriptions` which contains descriptions for tools
already active, but those tools are filtered out by the `for name in
sorted(available_tools):` loop in `create_request_tools_tool` (line 456).
So the extra entries are harmlessly ignored.

**Verdict:** Not a functional bug, but an inconsistency that wastes memory
at startup.

**Severity:** Low (cosmetic inconsistency).

**Remediation:** Use `build_tool_catalog(available_tools)` consistently at
both call sites.

---

### BUG-J (Low) — `_strip_request_tools_messages` may leave orphan AIMessages with empty tool_calls and no content

**File:** `Cogtrix/src/orchestration/graph.py`, lines 128-134

**Description:**

In `_strip_request_tools_messages`, when the last tool call of an AIMessage
is a `request_tools` call and no other calls remain, the reconstructed
`new_msg` has `tool_calls=[]` and potentially empty content. The guard
at lines 130-133 discards the message in this case. However, this function
is currently unused in the active code path (it is defined but not called
from `process_tools` or any other live code path).

**Severity:** Low (dead code — not actively harmful).

**Remediation:** Either call this function from the appropriate place in
`process_tools` (after `request_tools` processing, before returning to
`call_model`) or delete it to remove dead code. Keeping dead utilities
creates maintenance debt.

---

### Confirmed Non-Bug: Fuzzy Resolution Divergence is Bounded

The audit prompt raised concern that `_fuzzy_resolve` in `configure.py` and
`_resolve_tool_name` in `graph.py` could resolve to **different** tools for
the same input, causing the tool message to say "X loaded" while graph.py
activates Y. Analysis shows this is not currently a bug because:

1. `request_tools()` (configure.py) does the resolution and returns a
   message naming the resolved tool.
2. `process_tools` then calls `_detect_tool_request([last])` which reads
   the **original unreduced** args from the AIMessage, not the resolved
   name from the return value. It gets the same abbreviated name.
3. `process_tools` then calls `_resolve_tool_name` independently with the
   same abbreviated name.

If both resolvers produce different canonical names, the message would say
"X loaded" (configure.py's resolution) but graph.py would activate Y
(graph.py's resolution). **This is a real divergence risk**, even if the
resolvers use identical algorithm logic, because `_fuzzy_resolve` only
searches `available_tools` while `_resolve_tool_name` searches both pools.
A name that fuzzy-matches an active tool in graph.py but matches an
available tool in configure.py could produce exactly this mismatch.

This is re-classified as BUG-D (High) above.

---

## Optimization Recommendations

### OPT-1 (Critical Priority) — Consolidate fuzzy resolution into a single shared function

**Motivation:** Addresses BUG-D root cause.

**Design:**
- Create `Cogtrix/src/tools/resolver.py`
  containing a single `fuzzy_resolve_tool_name(requested, available, active)
  -> tuple[str | None, str]` function that returns `(resolved_name, source)`
  where source is `"available"`, `"active"`, or `"none"`.
- Import this from both `configure.py` (`_fuzzy_resolve` closure) and
  `graph.py` (`_resolve_tool_name`).
- The algorithm in `graph.py` is more complete (searches both pools) and
  should be the canonical implementation.
- Threshold: use the same `_FUZZY_MATCH_THRESHOLD = 0.40` constant.
- Scoring: identical Jaccard + word-boundary + prefix bonus as in graph.py.

**Files changed:**
- New: `Cogtrix/src/tools/resolver.py`
- Modified: `Cogtrix/src/tools/configure.py`
  (replace `_fuzzy_resolve` closure with import of shared function)
- Modified: `Cogtrix/src/orchestration/graph.py`
  (replace `_resolve_tool_name` and `_is_word_contained` with import of
  shared function)

---

### OPT-2 (High Priority) — Split `expansion_count` into two independent counters

**Motivation:** Addresses BUG-B.

**Design:**
- Rename `expansion_count` to `auto_expansion_count` (lines 369, 512, 698,
  721 in graph.py).
- Add `explicit_expansion_count = [0]` (line ~370).
- Gate auto-expansion at line 512 with `auto_expansion_count[0] <
  _MAX_TOOL_EXPANSIONS` (unchanged check, just renamed variable).
- Increment `explicit_expansion_count[0]` (instead of the shared counter)
  in the explicit `request_tools` path (line ~698).
- Increment `auto_expansion_count[0]` only when the auto-expansion path
  contributed to `tools_activated`.
- The log message at line 719 should show both counters.

**Files changed:**
- `Cogtrix/src/orchestration/graph.py`

---

### OPT-3 (High Priority) — Fix `request_tools` return value to distinguish "already active" from "unknown"

**Motivation:** Addresses BUG-C.

**Design:**
Update `request_tools()` in `configure.py` (lines 540-547) to classify
resolved names:

```python
# After fuzzy resolution:
valid_add = [n for n in add if n in available_tools]
already_active_add = [n for n in add if n not in available_tools and n in _active]
truly_unknown_add = [n for n in add
                     if n not in available_tools and n not in _active]
```

Return distinct messages:
- `valid_add`: "Tools loaded: X. They are now active and ready to use."
- `already_active_add`: "X is already active. You can use it directly."
- `truly_unknown_add`: "X is not a recognised tool name."

**Note:** This requires `_fuzzy_resolve` to also search `_active` (or use
OPT-1's shared resolver that searches both pools).

**Files changed:**
- `Cogtrix/src/tools/configure.py`

---

### OPT-4 (High Priority) — Emit name-correction guidance when fuzzy resolution renames the tool

**Motivation:** Addresses BUG-G.

**Design:**
In `request_tools()` (configure.py), track original → resolved name pairs
and include them in the message. Example:

```python
name_corrections = [(orig, resolved) for orig, resolved in zip(add_originals, add)
                    if orig != resolved]
if name_corrections:
    correction_text = "; ".join(
        f"'{orig}' resolved to '{res}'" for orig, res in name_corrections
    )
    parts.append(f"Note: {correction_text}. Use the exact resolved names in future calls.")
```

**Files changed:**
- `Cogtrix/src/tools/configure.py`

---

### OPT-5 (Medium Priority) — Add per-tool retry guard in explicit `request_tools` path

**Motivation:** Addresses BUG-F.

**Design:**
Add a `repeated_requests: dict[str, int]` counter (or use a simple
`set[str]` tracking tools that have already been reported as invalid) to
`process_tools`. If a tool name appears in consecutive `mgmt_req.add` calls
and is consistently classified as invalid (already active or unknown), inject
a stronger corrective SystemMessage after 2 occurrences:

```
"WARNING: You have requested 'X' multiple times. It is already active —
use it directly. Stop calling request_tools for it."
```

**Files changed:**
- `Cogtrix/src/orchestration/graph.py`
  (add counter inside the `process_tools` closure; counter lives in the
  enclosing `build_agent_graph` scope like `expansion_count`)

---

### OPT-6 (Medium Priority) — Remove or activate `_strip_request_tools_messages`

**Motivation:** Addresses BUG-J.

**Design:**
Determine the intended use of `_strip_request_tools_messages`. If the
goal is to clean up conversation history after `request_tools` exchanges
(to prevent the LLM from being confused by prior tool-management
messages), call it from `process_tools` before returning `result_msgs`.
If it is not needed, delete it.

**Files changed:**
- `Cogtrix/src/orchestration/graph.py`

---

### OPT-7 (Low Priority) — Harmonise catalog construction at startup vs recreation

**Motivation:** Addresses BUG-I.

**Design:**
Replace `_session.all_tool_descriptions` with
`build_tool_catalog(available_tools)` at the cogtrix.py startup call site
(line 3082):

```python
rt_tool = _create_request_tools_tool(
    available_tools,
    build_tool_catalog(available_tools),  # was: _session.all_tool_descriptions
    ...
)
```

**Files changed:**
- `Cogtrix/cogtrix.py`

---

## Priority Ranking

| ID    | Severity | Description                                              | File(s)                              |
|-------|----------|----------------------------------------------------------|--------------------------------------|
| OPT-1 | Critical | Consolidate fuzzy resolution into shared function        | New `resolver.py`, `configure.py`, `graph.py` |
| BUG-B | High     | `expansion_count` gate blocks explicit activations       | `graph.py` L512, L698               |
| OPT-2 | High     | Split expansion counters                                 | `graph.py`                          |
| BUG-C | High     | "Already active or unknown" conflation in return msg     | `configure.py` L547                 |
| OPT-3 | High     | Distinguish already-active vs unknown in return message  | `configure.py`                      |
| BUG-D | High     | `_fuzzy_resolve` only searches `available_tools`         | `configure.py` L494                 |
| BUG-A | Medium   | `_active` snapshot in closure is stale                   | `configure.py` L452                 |
| BUG-E | Medium   | Auto-expansion executes immediately, violating contract  | `graph.py` L577-597                 |
| BUG-F | Medium   | No circuit-breaker for repeated explicit requests        | `graph.py`                          |
| BUG-G | Medium   | No guidance when fuzzy resolution renames tool           | `configure.py` L540-545             |
| OPT-4 | Medium   | Emit name-correction guidance from `request_tools`       | `configure.py`                      |
| OPT-5 | Medium   | Per-tool retry guard in explicit path                    | `graph.py`                          |
| OPT-6 | Medium   | Remove or activate dead `_strip_request_tools_messages`  | `graph.py` L92-139                  |
| BUG-H | Low      | Race condition risk under future async execution         | `graph.py` L462-658                 |
| BUG-I | Low      | Inconsistent catalog construction at startup vs runtime  | `cogtrix.py` L3082, `graph.py` L707 |
| BUG-J | Low      | Dead function `_strip_request_tools_messages`            | `graph.py` L92-139                  |
| OPT-7 | Low      | Harmonise catalog construction                           | `cogtrix.py` L3082                  |

---

## Implementation Sequencing

The correct implementation order, respecting dependencies:

1. **OPT-1 first** — Create `src/tools/resolver.py` as the shared
   resolver. This is a prerequisite for OPT-3 (which needs `_active`
   awareness in configure.py) and for eliminating the BUG-D divergence.

2. **OPT-2 + OPT-3 in parallel** — Both are independent graph.py and
   configure.py changes respectively.

3. **OPT-4 + OPT-5** — Both depend on OPT-3 being done first
   (configure.py changes) and OPT-2 (graph.py counter split).

4. **OPT-6 + OPT-7** — Independent cleanup, can be done at any point.

5. **BUG-E decision** — Requires coordination with `ai_designer` before
   implementation. Do not implement the auto-expansion contract change
   until the prompt strategy is aligned.

---

## Consequences

**If implemented:**
- Eliminates the primary source of LLM confusion loops around tool management.
- Single source of truth for fuzzy resolution removes maintenance divergence
  risk as the resolver logic evolves.
- Splitting expansion counters makes the agent more resilient over long
  multi-tool sessions.
- Clearer guidance messages reduce the number of wasted LLM turns on
  tool-management housekeeping.

**If not implemented:**
- BUG-B will silently degrade sessions with more than 3 tool activations
  (whether explicit or implicit).
- BUG-C and BUG-G will continue to produce misleading guidance that
  contributes to retry loops.
- BUG-D creates a correctness gap where the advisory message and the actual
  activation can diverge when a tool is in the active pool.
