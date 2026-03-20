# ADR-0018: Agent Persistence for Search-Heavy Tasks

## Status

Proposed

## Context

Some LLMs (notably gpt-4o-mini, gpt-4o, and similar instruction-tuned models)
tend to perform a single search, receive partial results, and then synthesise
an answer from that one call rather than iterating. More persistent models
(Claude, o-series) routinely perform 9+ sequential searches to triangulate an
answer. This is a model behaviour difference, not a graph limit: the recursion
limit is 150 (`DEFAULT_RECURSION_LIMIT` in `src/orchestration/graph.py`, line 32),
which equates to roughly 75 tool calls — far beyond what any lazy model will use.

The problem manifests as a quality gap: the user gets a shallow answer when
they intended a thorough one.

### What the codebase already provides

`DEFAULT_SYSTEM_PROMPT` in `src/agent/core.py` (line 50) includes strong
general-purpose guidance:
- "Fully execute every task step-by-step until complete. Never stop halfway."
- "Use tools proactively to gather information — never ask the user for data
  you can obtain yourself."

However, it contains no search-specific iteration guidance: no instruction to
try multiple query reformulations, no suggestion to follow up on weak results,
no expectation of a minimum search depth before synthesising.

The `search_web` description (`src/tools/web_search.py`, line 220) says nothing
about iteration. `tavily_search` (`src/tools/tavily_search.py`, line 290) says
nothing either. `http_get` (`src/tools/http_request.py`, line 551) is a bare
one-liner.

There is no config field for persistence level; `recursion_limit` is hardcoded
in `src/orchestration/graph.py` and `src/orchestration/runner.py`.

## Options Evaluated

### Option 1 — System Prompt Guidance

Add a "Search Persistence" section to `DEFAULT_SYSTEM_PROMPT` in
`src/agent/core.py` instructing the agent to retry with reformulated queries
when initial results are insufficient, and to aim for at least three distinct
searches before synthesising on any research task.

**Token cost:** ~80–120 tokens per invocation added to the fixed system prompt.
Since the system prompt is injected on every `call_model` node cycle, this is
a constant per-turn overhead regardless of whether the task is search-related.

**Model compatibility:** All providers process the system prompt. Instructions
here are universal.

**Invasiveness:** Low — one addition to `DEFAULT_SYSTEM_PROMPT`, no config
changes, no new code paths.

**Effectiveness:** Moderate. Frontier models follow system prompt instructions
well. However, lazy smaller models often ignore abstract instruction ("try again
if results are insufficient") because they rationalise that their single result
_was_ sufficient. The guidance helps with borderline cases, not with models that
are genuinely weak at self-evaluation.

### Option 2 — Tool Description Enhancement

Add an "iteration hint" to the `description` field of each search tool:
`search_web`, `search_news`, `tavily_search`, `tavily_extract`, `brave_search`,
`exa_search`, `google_search`.

Example addition to `search_web`:
```
"If initial results are ambiguous or too sparse, call this tool again with a "
"rephrased query before concluding your research."
```

**Token cost:** ~15–25 tokens per tool added to the tool schema. Because tools
are bound to the LLM via `bind_tools()` in `call_model`, the tool descriptions
are sent on every LLM invocation. With 7 search tools this adds ~120–175 tokens
per call — comparable to Option 1 but amortised over each tool rather than the
system prompt.

**Model compatibility:** Tool descriptions are read when the model decides which
tool to call and how. The hint is visible at the decision point, making it more
contextually salient than a general system-prompt paragraph.

**Invasiveness:** Moderate — 7 files must change. However, the change per file
is trivial (one sentence appended to an existing string literal).

**Effectiveness:** Slightly better than Option 1 for models that attend to tool
descriptions more than abstract system-level instructions. The hint is read
_when the model is already thinking about searching_, which is the optimal
insertion point for a behavioural nudge.

### Option 3 — Post-Search Nudge (Injected SystemMessage)

After `process_tools` executes a search tool and the agent has not yet produced
a text-only response, inject a `SystemMessage` into the graph state nudging the
agent to evaluate the quality of results and continue if needed.

This would require detecting whether the last tool call was a search tool inside
`process_tools` in `src/orchestration/graph.py` (around line 602), and
conditionally appending a short `SystemMessage` to `result_msgs`.

**Token cost:** ~30–50 tokens per search tool call (only when a search tool
fires). For an agent that makes 3 searches this is ~90–150 tokens — lower than
Options 1 and 2 for shallow agents, but exactly matching them for persistent
ones.

**Model compatibility:** Injected system messages mid-conversation work well
with all providers. However, for small models the message may be ignored or
cause confusion ("why is the system telling me to search again if I'm done?").

**Invasiveness:** High. `process_tools` in `graph.py` currently has no knowledge
of which tools are search tools; it would need either a `WEB_TOOL_NAMES`
import from `src/orchestration/phases.py` or a new predicate. This introduces
a new coupling between the graph node and the domain concept of "search tools",
which conflicts with the graph's deliberate lack of domain knowledge. The
`on_tool_expansion` callback pattern exists to avoid exactly this kind of
import dependency.

**Effectiveness:** Highest potential for strong models; lowest for weak ones
that ignore injected guidance.

### Option 4 — Configurable `agent_persistence` Level

Add a `agent_persistence: str` config field (`"normal"` | `"high"`) to `Config`
in `src/config.py`. When set to `"high"`, inject an expanded persistence section
into the system prompt at `build_system_prompt` time in `src/agent/core.py`.

**Token cost:** Same as Option 1 when `high`, zero when `normal` (default).

**Model compatibility:** Same as Option 1.

**Invasiveness:** Moderate — `Config` gains one field, `load_config` must parse
it, `build_system_prompt` (or its caller in `cogtrix.py`) must forward it, and
the `--setup` wizard could expose it.

**Effectiveness:** Slightly better than Option 1 because the expanded section
can be more explicit than the default. But the added complexity yields only
marginal gain over a well-written static section in the system prompt.

## Decision

**Implement Options 1 and 2 together, skip Options 3 and 4.**

### Rationale

Option 3 is ruled out because it introduces domain coupling into `graph.py`
that conflicts with established architecture (see ADR-0011: spinner decoupling
used the `on_tool_expansion` callback to avoid exactly this pattern). The
correction would require the graph to import from `phases.py` or to carry a
new parameter, neither of which is acceptable.

Option 4 adds config complexity for a marginal effectiveness gain over a
well-crafted static prompt section. The cost-benefit ratio is poor because
the `"high"` mode text can be written into `DEFAULT_SYSTEM_PROMPT` once and
benefit all users by default.

Options 1 and 2 are complementary: the system prompt provides the general
policy, and tool descriptions reinforce it at the decision point. Together
they cover the two places where model behaviour is influenced — the overall
instruction set and the per-tool schema. The combined token overhead is
~120–200 tokens per call, negligible against a 32,768-token window.

## Implementation Spec

### Change 1 — System Prompt (`src/agent/core.py`, line 84)

Append a new section after "## Tools" (approximately after line 98). Insert
between the "## Tools" section and "## Context Budget":

```python
## Search and Research Persistence

When a task requires gathering information from the web:
- Issue at least **three searches** with varied queries before synthesising
  a final answer. A single search rarely captures the full picture.
- If initial results are sparse, ambiguous, or contradict each other, search
  again with a rephrased or more specific query.
- Prefer to confirm facts from two independent sources when accuracy matters.
- Only stop searching when you have enough evidence to answer with confidence,
  or when repeated searches return no new information.
```

This section is unconditional — it applies to every agent invocation. The
incremental token cost is approximately 90 tokens.

### Change 2 — `search_web` description (`src/tools/web_search.py`, line 220)

Append to the existing description string:

```
"\n"
"If the first search returns sparse or ambiguous results, call this tool "
"again with a rephrased query — do not give up after a single attempt."
```

### Change 3 — `http_get` description (`src/tools/http_request.py`, line 551)

Expand the bare one-liner to include iteration guidance:

```python
"description": (
    "Make an HTTP GET request to a URL. Returns status, headers, and "
    "response body.\n"
    "\n"
    "Use this to read full page content when a search snippet is too "
    "short. If the page does not contain the information you need, "
    "return to the search results and try another URL."
),
```

### Change 4 — `tavily_search` description (`src/tools/tavily_search.py`, line 290)

Append after the final paragraph:

```
"\n"
"If results for one query are insufficient, issue a follow-up search "
"with a different angle or more specific terms before drawing conclusions."
```

### What is NOT changed

- `DEFAULT_RECURSION_LIMIT` in `src/orchestration/graph.py` — the limit is
  already 150 steps (~75 tool calls). Raising it further would only mask
  infinite loops, not improve persistence for the agents we are targeting.
- `src/config.py` — no new config field. If a `agent_persistence` setting is
  desired in the future it is a separate ADR.
- `src/orchestration/graph.py` — `process_tools` is not modified.
- `brave_search`, `exa_search`, `google_search` — these tools' descriptions
  are already longer and more opinionated. A lightweight iteration hint can be
  added opportunistically but is not required for the minimum viable change.

## File and Line Summary

| File | Change | Approx. lines |
|------|--------|--------------|
| `src/agent/core.py` | Append "Search and Research Persistence" section to `DEFAULT_SYSTEM_PROMPT` after line 98 | +8 lines |
| `src/tools/web_search.py` | Append iteration sentence to `search_web` description (line 234) | +3 lines |
| `src/tools/http_request.py` | Expand `http_get` description (line 551) | +5 lines |
| `src/tools/tavily_search.py` | Append iteration sentence to `tavily_search` description (line 312) | +3 lines |

Total delta: ~19 lines of description text, zero new functions, zero new config
fields, zero new module dependencies.

## Consequences

**Positive:**
- All models benefit from more explicit iteration guidance at the two
  decision points (system prompt and tool schema).
- No runtime overhead beyond ~120–200 additional prompt tokens per call.
- No new configuration surface to document or validate.
- Fully reversible — the text changes can be tuned or reverted without touching
  any logic.

**Negative / Risks:**
- Instruction-following models (Claude, o3) already search persistently; for
  these, the added instructions are redundant tokens. The cost is acceptable.
- Weak open-source models running locally may ignore all textual guidance
  regardless. For those cases Option 3 (injected mid-loop nudge) remains
  available as a follow-up if empirical testing shows the text changes are
  insufficient.
- The minimum-three-searches instruction could cause over-searching on simple
  factual queries. The qualifying clause "only stop when you have enough
  evidence" is intentional: it gives the model discretion to stop early when
  a single result is clearly definitive.
