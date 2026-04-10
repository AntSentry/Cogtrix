# ADR-0050: Task Complexity Awareness

**Status:** Proposed
**Date:** 2026-04-04
**Authors:** architect

---

## Context

Two failure modes have been observed with complex user prompts:

1. **COMPLEX_ACTION tasks** ("build binutils from source in a container") exhaust the
   `DEFAULT_RECURSION_LIMIT = 90` (graph.py line 48), which permits roughly 45 tool call
   cycles. Build, install, and configuration tasks can require 100–300 sequential tool
   calls. When the limit is hit, `recover_from_step_limit` fires an apology response —
   the work is lost mid-execution.

2. **COMPLEX_RESEARCH tasks** (holistic multi-angle analysis, deep comparisons without an
   explicit `/think` or `/delegate` invocation) run as a single-agent sequential turn.
   They are better served by the existing `force_delegation` pipeline
   (`phases.py`) which decomposes into parallel sub-agents and synthesises results —
   but nothing auto-triggers that path without an explicit user command or a
   post-hoc `user_wants_delegation()` check on the agent's inadequate response.

A third function `_classify_query_complexity()` already exists in `cogtrix.py`
(lines 994–1012) for the auto-model-routing feature. It returns only `"simple"` or
`"complex"` and lives in the entry-point module, making it unavailable to the API path.
This design supersedes that private function with a richer, module-local classification
that covers all call sites.

---

## Options Considered

### Option A: Widen the recursion limit globally

Set `DEFAULT_RECURSION_LIMIT` to 300 for all tasks.

Rejected. The limit exists to prevent runaway loops from an LLM that is stuck. Raising
it unconditionally means stuck agents run for three times as long before failing. Cost
and latency for all sessions would increase for no benefit on simple queries.

### Option B: User-driven per-prompt flag (`--max-steps N`)

Expose a CLI flag and an API parameter that the user sets manually.

Partially useful but not sufficient. The problem statement specifically calls for
automatic handling. This option may be added as a complement in a future sprint but
does not address the core failure mode.

### Option C: Post-hoc recovery (current state for COMPLEX_RESEARCH)

The existing `user_wants_delegation()` check fires only _after_ `run_agent()` completes
with a thin response (`len(output) <= 500`). For COMPLEX_ACTION tasks there is no
post-hoc path at all — the agent is killed before it finishes.

Insufficient for COMPLEX_ACTION. Adequate for the delegation path but reactive rather
than proactive.

### Option D: Pre-flight classification (selected)

Classify the prompt _before_ `run_agent()` is called. Route the call differently based
on complexity class. Keeps the classification pure regex/keyword so it adds zero latency.
Requires no new dependencies, no LLM call, and no new abstractions — the existing
`force_delegation` and `recursion_limit` parameter are sufficient extension points.

---

## Decision

### 1. New public function: `classify_task_complexity()`

**Location:** `src/orchestration/intent.py` (append after `prompt_requests_action`,
before the end of the module).

**Rationale:** All intent detection lives here. Both CLI (`cogtrix.py`) and API
(`turn_runner.py`) already import from this module. Placing it here gives both call
sites access without cross-layer imports. It also replaces the need for the private
`_classify_query_complexity()` in `cogtrix.py`, which can be removed or reduced to a
shim calling the new function.

**Signature:**

```python
from enum import Enum

class TaskComplexity(Enum):
    SIMPLE = "simple"
    MODERATE = "moderate"
    COMPLEX_ACTION = "complex_action"
    COMPLEX_RESEARCH = "complex_research"

def classify_task_complexity(prompt: str) -> TaskComplexity:
    """Classify prompt complexity for pre-flight routing decisions.

    Pure regex/keyword — zero LLM calls, zero latency overhead.
    Returns TaskComplexity.
    """
```

**Classification logic (ordered, first match wins):**

Step 1 — COMPLEX_ACTION detection (checked first because it takes priority over research
signals in ambiguous overlap cases such as "build a Kubernetes cluster and research best
node configurations"):

- Compile a module-level `_ACTION_COMPLEXITY_RE` that matches action verb phrases
  coupled with high-cost targets. High-cost targets are those whose completion
  demonstrably requires many sequential tool calls: `container`, `docker`,
  `kubernetes`, `k8s`, `binary`, `binaries`, `from source`, `compile`, `cmake`,
  `autoconf`, `makefile`, `pip install`, `apt`, `brew`, `npm install`, `migrate`,
  `database migration`, `schema migration`, `ci/cd`, `pipeline`, `deploy`.
- Action verbs (reusing the intent of existing `ACTION_VERBS` but not importing that
  regex directly — the new regex is purpose-built for complexity, not action detection):
  `build`, `compile`, `install`, `deploy`, `containerize`, `provision`, `migrate`,
  `set up`, `configure`, `scaffold`.
- Rule: if `_ACTION_COMPLEXITY_RE` matches, return `COMPLEX_ACTION`.

Step 2 — COMPLEX_RESEARCH detection:

- Compile a module-level `_RESEARCH_COMPLEXITY_RE`. The signal is a combination of:
  - Multi-angle language: `from multiple angles`, `holistic`, `comprehensive overview`,
    `all aspects`, `all dimensions`, `full analysis`, `in-depth analysis`.
  - Enumerated subject lists: `compare X, Y, and Z` or `analyze A, B, C, and D` with
    three or more list items (use a sub-pattern that counts separators: two or more
    commas _or_ a comma followed by `and`, inside a research/compare verb context).
  - Explicit parallel-workload language: `in parallel`, `simultaneously`, `at the same
    time`, `concurrently`, `all at once`.
  - "Top N" patterns where N >= 5: `top 5`, `top 10`, etc. (fewer than 5 items are
    handled adequately by the single-agent delegation trigger).
- Rule: if `_RESEARCH_COMPLEXITY_RE` matches AND `user_wants_delegation(prompt)` also
  returns True (reuse the existing guard to avoid duplicating its false-positive
  filters), return `COMPLEX_RESEARCH`.

Step 3 — SIMPLE detection:

- Word count <= 15 AND the first word is in the existing `_SIMPLE_QUERY_KEYWORDS` set
  (migrate this set into `intent.py` so it is available in the module).
- No complex-marker word from `_COMPLEX_QUERY_MARKERS` (also migrate into `intent.py`).
- Rule: if both conditions are satisfied, return `SIMPLE`.

Step 4 — Default: `MODERATE`.

**Exact module-level constants to define in `intent.py`:**

```
_ACTION_COMPLEXITY_RE   — compiled re.IGNORECASE | re.VERBOSE
_RESEARCH_COMPLEXITY_RE — compiled re.IGNORECASE | re.VERBOSE
_SIMPLE_FIRST_WORDS     — frozenset (same content as current cogtrix.py _SIMPLE_QUERY_KEYWORDS)
_COMPLEX_WORD_MARKERS   — frozenset (same content as current cogtrix.py _COMPLEX_QUERY_MARKERS)
```

These are module-level constants compiled once at import time, consistent with the
pattern used by `DEEP_THINK_TRIGGERS` and `DELEGATION_TRIGGERS` elsewhere in the file.

---

### 2. Hook point in `cogtrix.py` — interactive REPL path

**Location:** the block starting at line 6847 (`wants_deep = user_wants_deep_think(original_input)`),
before the `run_agent()` call at line 6911.

**Insert after line 6847:**

```python
_task_complexity = classify_task_complexity(original_input)
```

**Recursion limit for COMPLEX_ACTION:**

Pass a derived `_recursion_limit` into the `run_agent()` call at line 6911. The
parameter already exists in `run_agent()`'s signature (line 531). Currently the REPL
path omits it, so `run_agent` defaults to `DEFAULT_RECURSION_LIMIT = 90`.

```python
_recursion_limit: int | None = None
if _task_complexity == TaskComplexity.COMPLEX_ACTION:
    _recursion_limit = 300   # ~150 tool call cycles
```

Then add `recursion_limit=_recursion_limit` to the `run_agent()` keyword arguments.
`run_agent()` already handles `None` by falling back to `DEFAULT_RECURSION_LIMIT` (line 608).

**Auto-delegation for COMPLEX_RESEARCH:**

Insert a pre-flight delegation block _before_ `run_agent()`, modelled on the existing
`research_delegate_auto` pre-flight at lines 6866–6902. The condition is:

```python
if (
    _task_complexity == TaskComplexity.COMPLEX_RESEARCH
    and not wants_deep                  # /think has its own pipeline
    and getattr(config, "delegate_enabled", False)
    and not _quick_mode
):
    # call force_delegation with empty agent_response and tool_data
    # if it returns a non-empty result, assign to output and skip run_agent()
```

Calling `force_delegation(user_input, "", "", config, log)` pre-flight (before any
agent run) means the LLM decomposition call uses the full prompt without any prior
agent context. The function already handles empty `agent_response` and empty
`tool_data` gracefully (lines 292–305 of phases.py: both are only appended to task
context when non-empty).

If `force_delegation` returns a non-empty string, assign it to `output` and skip the
`run_agent()` call. If it returns empty or raises, fall through to `run_agent()`
normally — this is fail-safe behaviour. Wrap in `_spinner.start()`/`_spinner.stop()`.

Log the decision at INFO level using `%s`-style lazy formatting (consistent with the
existing `log.info("research_delegate_auto: ...")` pattern nearby).

---

### 3. Hook point in `cogtrix.py` — non-interactive (single-prompt) path

**Location:** line 4682 (`wants_deep = user_wants_deep_think(original_input)`),
before the `run_agent()` call at line 4736.

The same two changes apply: `_task_complexity = classify_task_complexity(original_input)`,
`_recursion_limit` derivation, `recursion_limit=_recursion_limit` in the call, and the
pre-flight delegation block. The non-interactive path has no `_quick_mode` guard; omit
that condition.

---

### 4. Hook point in `src/api/turn_runner.py`

**Location:** `_run_message_turn_inner()`, at the `run_agent` call (line 382).

The API path accepts an explicit `mode` parameter. When `mode == "normal"`, the path
currently passes no `recursion_limit` to `run_agent`. The fix is:

```python
from src.orchestration.intent import TaskComplexity, classify_task_complexity

_task_complexity = classify_task_complexity(text)

_recursion_limit: int | None = None
if _task_complexity == TaskComplexity.COMPLEX_ACTION:
    _recursion_limit = 300
```

Pass `recursion_limit=_recursion_limit` in the `asyncio.to_thread(run_agent, ...)` call.

For COMPLEX_RESEARCH: the API path already has a `delegate` mode that calls
`_run_delegate_pipeline`. Do not add a pre-flight delegation bypass to the normal
mode in the API path. Instead, auto-promote the mode to `"delegate"` when
`_task_complexity == TaskComplexity.COMPLEX_RESEARCH` and `mode == "normal"`. This
keeps the pipeline symmetry — both think and delegate post-processing live in the same
`try` block after the `run_agent` call (lines 428–436) and share the cancel/error
handling.

Concretely, before the `run_agent` call:

```python
effective_mode = mode
if (
    mode == "normal"
    and _task_complexity == TaskComplexity.COMPLEX_RESEARCH
):
    effective_mode = "delegate"
    log.info("Auto-promoted mode to 'delegate' for COMPLEX_RESEARCH prompt")
```

Then replace the two `mode ==` comparisons in the post-processing block with
`effective_mode ==`. This requires no new async machinery — the existing
`_run_delegate_pipeline` already does exactly the right thing.

Note: API-mode pre-flight (bypassing `run_agent` entirely) is deliberately not done
here because `_run_delegate_pipeline` runs after `run_agent` and can use the agent's
initial response as context for the decomposition, which produces better sub-task
framing. The latency cost of the initial `run_agent` call is acceptable in the API
path because the client has a WebSocket and sees streaming tokens from the first pass.

---

### 5. Config gate

Both the recursion-limit boost and the auto-delegation trigger should respect the
existing `delegate_enabled` config flag (already checked on lines 4843–4844 in
`cogtrix.py`). No new config key is introduced in this sprint.

The recursion-limit boost does not require a config gate — it is a correctness fix,
not a behaviour change. However, a future sprint may want to expose
`max_steps_complex_action: 300` in the config file if operators need to constrain it.
This is noted but not designed here.

---

## Consequences

**Positive:**
- COMPLEX_ACTION tasks no longer die at the step limit. The 300-step ceiling gives a
  task like "build binutils from source" approximately 150 tool cycles, which is
  sufficient for known cases.
- COMPLEX_RESEARCH tasks auto-route to parallel sub-agents without requiring the user
  to type `/delegate`. This matches the existing auto-delegation logic that already
  fires post-hoc but is now proactive.
- No LLM call is added to the hot path. Classification is pure regex, sub-millisecond.
- Both CLI paths and the API path are covered by the same `intent.py` function.
- The existing fail-safes in `force_delegation` and `recover_from_step_limit` still
  apply. The new code adds routing, not new error surfaces.

**Risks and mitigations:**

1. **False-positive COMPLEX_ACTION.** A prompt like "build a list of ideas" could
   match. Mitigate by requiring the action verb to appear within 60 characters of a
   high-cost target (same proximity guard used by `prompt_requests_action`). The
   developer must tune the regex patterns in the tester phase.

2. **False-positive COMPLEX_RESEARCH triggers delegation when the user wanted a quick
   answer.** The double-guard (`_RESEARCH_COMPLEXITY_RE` AND `user_wants_delegation()`)
   reduces this. If delegation is disabled (`delegate_enabled: false`) or no delegate
   models are configured, the pre-flight silently falls through to normal `run_agent`.
   This is the correct fail-safe.

3. **300-step limit for mistakenly classified prompts.** A SIMPLE prompt incorrectly
   classified as COMPLEX_ACTION would run up to 300 steps instead of 90 before the
   apology. This is the same direction as the current failure (the agent terminates),
   just slower. The proximity guard on the regex substantially reduces mis-classification
   probability.

4. **API mode: `effective_mode = "delegate"` affects the post-processing block.**
   The cancel handler and error handler already wrap both `_run_think_pipeline` and
   `_run_delegate_pipeline` uniformly — no new branches are needed.

5. **cogtrix.py private `_classify_query_complexity`** must be removed or replaced
   with a shim to avoid maintaining two parallel classification functions. The developer
   should update the auto-model-routing call at line 6852 to use
   `classify_task_complexity()` mapped to `"simple"` / `"complex"` for backward
   compatibility with `_fast_llm` routing.

---

## Files Changed (expected)

- `src/orchestration/intent.py` — add `TaskComplexity` enum, `classify_task_complexity()`,
  four module-level regex/frozenset constants; migrate `_SIMPLE_QUERY_KEYWORDS` and
  `_COMPLEX_QUERY_MARKERS` sets from `cogtrix.py`.
- `cogtrix.py` — add import of `TaskComplexity`, `classify_task_complexity`; insert
  classification calls and routing logic at two call sites (lines ~4682 and ~6847);
  remove or replace `_classify_query_complexity`, `_SIMPLE_QUERY_KEYWORDS`,
  `_COMPLEX_QUERY_MARKERS`.
- `src/api/turn_runner.py` — add import; insert classification and `effective_mode`
  derivation in `_run_message_turn_inner`.

No new files. No new config keys. No new dependencies.

---

## Coordination Notes

- The `ai_designer` should review the 300-step ceiling and whether the
  `COMPLEX_RESEARCH` auto-delegation prompt to `force_delegation` with empty context
  produces adequate sub-task decomposition (versus waiting for the agent's first-pass
  tool data). This is a prompt-quality question outside the scope of this ADR.
- The `developer` should add regression tests for: correct classification of at least
  three representative prompts per class, the recursion-limit override being passed
  through to `run_agent`, and the `effective_mode` promotion path in `turn_runner.py`.
- The `tester` should run the full suite after implementation; particular attention to
  the auto-routing tests at the `_classify_query_complexity` call site in `cogtrix.py`
  (those tests now need to be updated to use the new function's return type).
