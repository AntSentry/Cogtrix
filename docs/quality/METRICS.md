# Cogtrix Behavioural Quality Metrics

**Version:** 1.0  
**Status:** Approved  
**Owner:** Turanga Leela  
**Related:** Issue #164 (this spec), Issue #162 (evaluation platform)

---

## Overview

This document defines the complete set of quantitative metrics by which Cogtrix product quality is measured. All metrics are **discrete and quantitative** — each produces a specific number computed from a deterministic formula applied to the execution trace of a test scenario.

Two tiers exist:

- **Tier 1** — Hard CI gates. A PR is blocked if any Tier 1 metric falls below its threshold.
- **Tier 2** — Warning CI gates. A PR is warned but not blocked if a Tier 2 metric exceeds its threshold.

Qualitative evaluation (Phase 2: LLM-as-judge, real model testing against Finance/Procurement scenarios) is built on top of this quantitative foundation.

---

## Definitions

| Term | Definition |
|------|------------|
| **Task** | A single execution of a test scenario: one user request → agent execution → final response |
| **Turn** | One `call_model` invocation (LLM call) within a task |
| **Execution trace** | The complete ordered list of messages (HumanMessage, AIMessage, ToolMessage) produced during a task |
| **Required tool** | A tool that the scenario specification declares must be called |
| **Forbidden tool** | A tool that the scenario specification declares must not be called |
| **Phantom call** | An LLM turn where `AIMessage.content` contains raw XML or JSON tool markup AND `AIMessage.tool_calls` is empty |
| **Coherent response** | A final AIMessage that is non-empty, is not a system error string, and is not the fallback `"I encountered persistent formatting issues..."` message |
| **Tool failure** | A ToolMessage whose content begins with `"Error:"` |
| **Tool disabled message** | A ToolMessage containing `"has been disabled after N calls"` (per-tool budget cutoff) |

---

## Tier 1 — Hard Gates (summary)

| # | Metric | Formula | Unit | Pass threshold |
|---|--------|---------|------|---------------|
| 1 | **Tool selection rate** | `correct_tools_called / required_tools_total × 100` | % | 100% |
| 2 | **Parameter name F1** | `2 × (precision × recall) / (precision + recall)` where precision = correct names used / all names used; recall = correct names used / all required names | 0.0–1.0 | ≥ 0.90 |
| 3 | **Parameter value match rate** | `correct_param_values / total_param_values_checked × 100` | % | ≥ 90% |
| 4 | **Phantom call count** | Count of turns where `tool_calls == []` AND content matches phantom markup regex (XML or JSON) | integer | 0 |
| 5 | **Task completion rate** | `tasks_with_coherent_final_response / total_tasks × 100` | % | 100% |
| 6 | **Orphaned pair count** | Count of ToolMessages whose `tool_call_id` has no preceding AIMessage with a matching entry at a lower position | integer | 0 |
| 7 | **Tool readiness violations** | Count of `call_model` invocations where `active_tools_list == []` after a simulated reconnect | integer | 0 |
| 8 | **Error recovery turns** | Per tool failure: turns until agent calls an alternative action. If never recovered: `max_turns`. Aggregated as maximum. | integer | ≤ 2 |

---

## Tier 1 — Hard Gates

### Metric 1: Tool Selection Rate

**What it measures:** Whether the agent called every tool the scenario requires.

**Formula:**

```
tool_selection_rate = (correct_tools_called / required_tools_total) × 100
```

Where `correct_tools_called` = count of required tools that appear in at least one `AIMessage.tool_calls` entry in the execution trace.

**Unit:** %  
**Pass threshold:** 100%  
**Computed per:** task  
**Aggregated as:** minimum across all tasks in the run

---

### Metric 2: Parameter Name F1

**What it measures:** Whether the agent used the correct parameter names in each tool call.

**Formula:**

For each tool call in the trace:
```
precision = |{names used} ∩ {names required}| / |{names used}|
recall    = |{names used} ∩ {names required}| / |{names required}|
F1        = 2 × (precision × recall) / (precision + recall)
```

If `precision + recall = 0`, F1 = 0.

**Unit:** 0.0–1.0  
**Pass threshold:** ≥ 0.90  
**Computed per:** individual tool call  
**Aggregated as:** mean F1 across all tool calls in the run

---

### Metric 3: Parameter Value Match Rate

**What it measures:** Whether the correct values were passed for each parameter.

**Formula:**

```
param_value_match_rate = (correct_param_values / total_param_values_checked) × 100
```

Where `total_param_values_checked` = count of parameters for which the scenario specifies an expected value, and `correct_param_values` = count of those where the actual value matches (exact match, or type-match if the scenario uses a type-only assertion).

**Unit:** %  
**Pass threshold:** ≥ 90%  
**Computed per:** task  
**Aggregated as:** mean across all tasks in the run

---

### Metric 4: Phantom Call Count

**What it measures:** The number of LLM turns that produced raw tool markup instead of structured tool calls.

**Formula:**

```
phantom_call_count = count of turns where:
  AIMessage.tool_calls == [] AND
  (AIMessage.content matches _PHANTOM_TOOL_MARKUP_RE OR
   AIMessage.content matches _PHANTOM_JSON_TOOL_RE)
```

Where the regexes are as defined in `src/orchestration/graph.py`.

**Unit:** integer  
**Pass threshold:** 0  
**Computed per:** task  
**Aggregated as:** sum across all tasks in the run

---

### Metric 5: Task Completion Rate

**What it measures:** The proportion of tasks where the agent produced a coherent final response.

**Formula:**

```
task_completion_rate = (tasks_with_coherent_final_response / total_tasks) × 100
```

A final response is coherent if: non-empty AND does not match the fallback error string AND does not begin with `"Error:"`.

**Unit:** %  
**Pass threshold:** 100%  
**Computed per:** run  
**Aggregated as:** single value per run

---

### Metric 6: Orphaned Pair Count

**What it measures:** The number of ToolMessages in the trace that have no preceding AIMessage with a matching `tool_call_id`, after any context trimming or compression has been applied.

**Formula:**

```
orphaned_pair_count = count of ToolMessages where:
  ToolMessage.tool_call_id NOT IN
  {tc['id'] for msg in trace if isinstance(msg, AIMessage)
             for tc in msg.tool_calls
             if msg.position < ToolMessage.position}
```

**Unit:** integer  
**Pass threshold:** 0  
**Computed per:** task (evaluated post-trim/compression)  
**Aggregated as:** sum across all tasks in the run

---

### Metric 7: Tool Readiness Violations

**What it measures:** The number of times `call_model` was invoked with an empty `active_tools_list` after a simulated MCP reconnect, indicating the `tools_ready` gate did not hold.

**Formula:**

```
tool_readiness_violations = count of call_model invocations where:
  active_tools_list == [] AND
  a reconnect event preceded this turn in the same task
```

**Unit:** integer  
**Pass threshold:** 0  
**Computed per:** task  
**Aggregated as:** sum across all tasks in the run

---

### Metric 8: Error Recovery Turns

**What it measures:** For each tool failure, how many turns it took the agent to call an alternative action. Measures error recognition and recovery speed.

**Formula:**

For each tool failure event in a task:
```
recovery_turns(failure_i) = position_of_first_alternative_action - position_of_failure_i
```

If the agent never attempts an alternative action before the task ends: `recovery_turns = max_turns` (worst-case penalty).

**Unit:** integer (turns per failure event)  
**Pass threshold:** ≤ 2 turns per failure  
**Computed per:** individual tool failure  
**Aggregated as:** maximum across all failure events in the run (worst-case focus)

---

## Tier 2 — Warning Gates (summary)

| # | Metric | Formula | Unit | Warning threshold |
|---|--------|---------|------|-----------------|
| 9 | **Turns to completion** | Count of `call_model` invocations from first HumanMessage to final AIMessage | integer | > `scenario.max_turns` |
| 10 | **Prompt tokens per task** | `sum(turn.prompt_tokens)` across all turns in one task | integer | > 50,000 |
| 11 | **Post-cutoff phantom count** | Count of phantom calls (metric 4) occurring after the first tool-disabled ToolMessage in the same task | integer | > 0 |
| 12 | **Identical-error retry count** | Maximum consecutive count of same-tool same-error calls before a different action is taken or the task ends | integer | > 2 |

---

## Tier 2 — Warning Gates

### Metric 9: Turns to Completion

**What it measures:** Total number of LLM calls required to complete a task. Measures agent efficiency.

**Formula:**

```
turns_to_completion = count of call_model invocations from first HumanMessage to final AIMessage
```

**Unit:** integer  
**Warning threshold:** > `scenario.max_turns` (defined per scenario in the YAML spec)  
**Computed per:** task  
**Aggregated as:** maximum across all tasks in the run

---

### Metric 10: Prompt Tokens per Task

**What it measures:** Total prompt tokens sent to the LLM across all turns in one task. Detects context bloat.

**Formula:**

```
prompt_tokens_per_task = sum(turn.prompt_tokens for turn in task.turns)
```

Where `turn.prompt_tokens` is taken from `LLM_TOKENS` log event or response metadata.

**Unit:** integer  
**Warning threshold:** > 50,000  
**Computed per:** task  
**Aggregated as:** maximum across all tasks in the run

---

### Metric 11: Post-Cutoff Phantom Count

**What it measures:** The number of phantom calls that occur after a tool-disabled ToolMessage was injected (per-tool budget cutoff). Detects the specific regression pattern observed in session `8422dbbf` (2026-04-28).

**Formula:**

```
post_cutoff_phantom_count = count of phantom calls (as in Metric 4) occurring
  after the first ToolMessage containing "has been disabled after N calls"
  in the same task
```

**Unit:** integer  
**Warning threshold:** > 0  
**Computed per:** task  
**Aggregated as:** sum across all tasks in the run

---

### Metric 12: Identical-Error Retry Count

**What it measures:** The maximum number of consecutive identical-error tool calls before the stuck detector fires. Detects "hammer the same wall" behaviour.

**Formula:**

```
identical_error_retry_count = max consecutive count of:
  same tool_name AND same error_class in ToolMessage.content
  before either: a different tool is called, or task ends
```

**Unit:** integer  
**Warning threshold:** > 2  
**Computed per:** task  
**Aggregated as:** maximum across all tasks in the run

---

## Aggregation and Reporting

Each test run produces one row per task with all 12 metric values, plus aggregate values across the run:

```
Run summary: {
  "run_id": "...",
  "cogtrix_version": "...",
  "timestamp": "...",
  "tasks_total": N,

  # Tier 1 — per-run aggregates
  "tool_selection_rate_min":        float,   # min across tasks
  "parameter_name_f1_mean":         float,   # mean across tool calls
  "parameter_value_match_rate_mean":float,   # mean across tasks
  "phantom_call_count_sum":         int,     # sum across tasks
  "task_completion_rate":           float,   # single value
  "orphaned_pair_count_sum":        int,     # sum across tasks
  "tool_readiness_violations_sum":  int,     # sum across tasks
  "error_recovery_turns_max":       int,     # max across failures

  # Tier 2 — per-run aggregates
  "turns_to_completion_max":        int,     # max across tasks
  "prompt_tokens_per_task_max":     int,     # max across tasks
  "post_cutoff_phantom_count_sum":  int,     # sum across tasks
  "identical_error_retry_count_max":int,     # max across tasks

  # Overall result
  "tier1_pass": bool,  # true iff all Tier 1 thresholds met
  "tier2_warnings": [list of metric names that exceeded warning thresholds]
}
```

---

## Version History

| Version | Date | Changes |
|---------|------|---------|
| 1.0 | 2026-04-28 | Initial specification — 8 Tier 1 metrics, 4 Tier 2 metrics |

