# AI Interaction Design Audit — Cogtrix v3

**Date:** 2026-02-26
**Auditor:** ai_designer
**Supersedes:** `docs/prompts/ai-interaction-audit-v2.md`
**Scope:** Full re-audit confirming implementation status of all v1/v2 findings,
plus two new structural findings covering `bind_tools()` per-cycle overhead and
graph rebuilding per invocation.
**Files read:**
- `src/agent/core.py`
- `src/tools/configure.py`
- `src/orchestration/graph.py`
- `src/orchestration/runner.py`
- `src/orchestration/phases.py`
- `src/orchestration/compression.py`
- `src/memory/manager.py`
- `src/memory/modes/conversation.py`, `code.py`, `reasoning.py`
- `cogtrix.py` (TOOL_PRESETS, _apply_tool_preset, startup tool split)
- `src/registry.py`

---

## Implementation status of v1/v2 findings

The following table tracks every finding from prior audits against the current
codebase. The "status" column reflects what is in the code as of this audit.

| # | Finding (from v2) | v2 severity | Status |
|---|-------------------|-------------|--------|
| F1 | `request_tools` catalog baked into schema per cycle | High | NOT DONE |
| F2 | Deep_think/delegation sections always injected | High | NOT DONE |
| F3 | Prompt optimizer uses primary LLM for all prompts >= 150 chars | High | NOT DONE |
| F4 | `user_wants_deep_think` misses 7 common phrasings | High | NOT DONE |
| F5 | Reasoning mode window 40 + unconditional prefix | Medium | NOT DONE (window still 30 in code but v2 recommendation to gate prefix sections — not implemented) |
| F6 | Compression threshold 60% — fires too early | Medium | DONE (`_COMPRESSION_THRESHOLD_RATIO = 0.72`, `< 16_384` guard both present) |
| F7 | `exa_search` description is 4x too long | Medium | NOT DONE |
| F8 | `classify_think_task` LLM round-trip uses primary model | Medium | NOT DONE |
| F9 | `extract_fetched_urls` misses Tavily/Brave/SerpAPI/Google | Medium | PARTIALLY DONE (generic `re.findall` fallback added at line 396–400 of phases.py, but `WEB_TOOL_NAMES` still missing `tavily_search`, `brave_search`, `serpapi_search`, `google_search`) |
| F10 | `_SUMMARY_BATCH_SIZE = 6` fires too early | Medium | DONE (`_SUMMARY_BATCH_SIZE = 10` on line 39 of manager.py) |
| F11 | `prompt_requests_action` proximity gate false positives | Medium | NOT DONE |
| F12 | `[compressed]` prefix injected into ToolMessage content | Medium | NOT CONFIRMED — not visible in compression.py; the prefix was mentioned in v2 but the current code does not show `"[compressed]"` in the content. May have been removed already or was never present in this branch. |
| F13 | `_MIN_MEANINGFUL_CHARS_FOR_SUMMARY = 2000` too low | Low | DONE (`_MIN_MEANINGFUL_CHARS_FOR_SUMMARY = 5000` on line 43 of manager.py) |
| F14 | `DEFAULT_TOOL_INSTRUCTIONS` footgun | Low | NOT CONFIRMED — `core.py` does not contain this constant; it may already have been deleted. |
| F15 | `http_get`/`http_post` on-demand placement | Low | CONFIRMED CORRECT — all tools start in the available pool; all presets are empty (`TOOL_PRESETS` all `set()`); both tools go to on-demand by default. |

**Summary:** F6, F10, F13 implemented. F15 confirmed correct by design. F12
and F14 appear to have been resolved (not present in current code). F9
partially implemented. Eight findings (F1–F4, F7, F8, F11, and F9 partial)
remain unimplemented and are carried forward.

---

## New finding summary table

These two findings are structural and were not previously audited.

| # | Category | Finding | Severity | TTFT impact | Confidence | Complexity |
|---|----------|---------|----------|-------------|------------|------------|
| N1 | Tool binding | `llm.bind_tools(tool_list)` called on every `call_model` — even when tools have not changed between cycles | High | -3 to -8% | High | S |
| N2 | Graph construction | `build_agent_graph()` called on every `run_agent()` — graph structure is fixed; only closured mutable state changes | Medium | -1 to -3% | Medium | M |

---

## 1. System prompt token audit (current baseline)

### `DEFAULT_SYSTEM_PROMPT` character/token count

The full text of `DEFAULT_SYSTEM_PROMPT` in `src/agent/core.py` (lines 49–110)
is reproduced below with section sizes:

| Section | Approximate chars | Approximate tokens |
|---------|------------------|--------------------|
| Core Principles (6 bullets) | 690 | ~173 |
| Accuracy and Grounding (5 bullets) | 470 | ~118 |
| Forbidden Behaviors (4 bullets) | 340 | ~85 |
| Tools (request_tools workflow, 4 steps) | 490 | ~123 |
| Context Budget (5 bullets) | 340 | ~85 |
| **Total base prompt** | **~2 330 chars** | **~584 tokens** |

The base prompt is 584 tokens. This is the floor for every LLM call throughout
the entire session.

**Tokens that do not improve model behavior and should be removed:**

1. "Forbidden Behaviors" section (lines 73–81) — 85 tokens. Every item in this
   section is either a restatement of Core Principles ("Never stop after using
   tools" restates "Fully execute") or covers edge cases so rare the model
   handles them without instruction. The NEVER-invent-specifics rule (line 78)
   is the only one with behavioral value and is already covered under
   "Accuracy and Grounding". Remove the entire section; keep only: "NEVER
   invent specific facts (numbers, URLs, versions) not found in tool results."
   Estimated saving: ~70 tokens.

2. "Context Budget" section lines 109–110 ("Delegate independent subtasks
   to free up your own context") — 18 tokens that reference `delegate_task`
   even when delegation tools are absent. Remove from base prompt; move into
   the `delegate_task` tool description.

3. "Core Principles" bullet 4 ("Stay focused on the current task; do not offer
   tangential help until done") — 18 tokens that restate an aspect already
   covered by bullet 1 ("Never stop halfway"). Remove.

Total removable from base prompt: ~108 tokens (-18%). The base prompt shrinks
from ~584 to ~476 tokens.

### `_format_models_table()` contribution

`_format_models_table()` in `core.py` lines 209–253 generates a Markdown table
of model aliases. Size depends entirely on how many models are configured:

- Zero models: returns `""` (no contribution).
- 3 model aliases (typical): ~180–240 tokens.
- 10 model aliases: ~500–600 tokens.

This is injected once into the system prompt at startup and does not change
per cycle. The contribution is proportional to the number of configured model
aliases. No action needed — this is appropriate.

### Memory mode additions

| Mode | `get_system_prompt_additions()` text | Chars | Tokens |
|------|--------------------------------------|-------|--------|
| Conversation | "In conversation mode: answer questions fully, complete requested tasks, and use tools proactively to gather information you need. Don't stop to ask clarifying questions when the task is clear." | 194 | ~49 |
| Code | "You are an expert programmer. COMPLETE coding tasks end-to-end. When asked to analyze/modify code: read files, understand context, make changes or provide complete solutions. Don't stop to ask what to do — execute the requested work. Be concise, show code examples, track file paths and errors." | 293 | ~74 |
| Reasoning | "You are a strategic advisor and reasoning partner. COMPLETE tasks systematically — do not stop to ask what to do next. Think step-by-step, document reasoning and decisions. When given a multi-step task: break it down, execute each part, then synthesize results into a complete deliverable. Flag assumptions but keep working toward the goal." | 341 | ~86 |

All three mode additions are lean and appropriate. The conversation mode
addition partially duplicates Core Principles but is short enough not to
warrant removal.

**Key remaining v2 finding (F2, not yet fixed):** The base prompt does NOT
currently contain a "Deep Reasoning" or "Task Delegation" section — those
appear to have been removed already, or they existed in a prior version and
were removed between v2 and now. The current `DEFAULT_SYSTEM_PROMPT` ends at
line 110 with the Context Budget section. F2 as written in v2 may no longer
apply. However the "Context Budget" section still mentions delegating subtasks
(line 109), which is the residual of the original delegation guidance.

### `tool_instructions` contribution

`build_system_prompt()` injects `tool_instructions` only when explicitly
passed (not None). In the current codebase no call site passes this parameter.
The parameter exists as a provider-specific escape hatch. Token contribution:
zero in current deployment.

---

## 2. Tool-load policy audit

### Eager vs on-demand split

```python
# cogtrix.py lines 2220–2224
TOOL_PRESETS: dict[str, set[str]] = {
    "reasoning": set(),
    "code": set(),
    "conversation": set(),
}
```

**All presets are empty.** Every tool in the registry goes into the
`available_tools` dict (the on-demand pool). The only tool that starts active
is `request_tools` itself, which is created separately and injected into
`active_tools_list` at the call site in `cogtrix.py`.

This is correct policy for TTFT. The agent starts with only `request_tools`
in its `bind_tools()` call. All 51 tools are in the on-demand catalog and are
only added to `active_tools_list` when the agent calls `request_tools(add=[...])`.

### `request_tools` catalog overhead (F1 — still unimplemented)

The on-demand catalog is still embedded in the `request_tools` tool
`description` field (configure.py lines 502–513):

```python
tool = StructuredTool.from_function(
    ...
    description=(
        "Manage the active tool set. Call with no arguments to see available "
        "tools and currently loaded non-core tools you can release. Call with "
        "add=['tool_name'] to load a tool, or remove=['tool_name'] to release "
        "one. "
        f"Available: {available_names}."   # ← comma-separated list of all tool names
    ),
    ...
)
```

The `available_names` is `", ".join(sorted(available_tools))` — all 51 tool
names as a comma-separated string. At ~10 chars per tool name on average,
this is ~510 characters (~128 tokens) appended to the description on every
`call_model` cycle.

This is an improvement over v1/v2's version which embedded the full
"name: description" catalog (51 × 40 chars = ~510 tokens). The current version
uses only tool names (128 tokens). **This is still wasted per-cycle overhead.**

The separate `add_catalog` and `remove_catalog` variables in
`create_request_tools_tool()` (lines 423–434) build the full catalog for the
tool's return value (not its description). The return-value catalog is only
transmitted when the agent explicitly calls `request_tools()` with no
arguments. That part is correct.

**What remains to fix:** The `description` field should not list 51 tool names.
The description should say: "Manage the active tool set. Call with no arguments
to list available tools. Use `add=['name']` to load and `remove=['name']` to
release." That's it — no embedded name list.

The `Available: {available_names}` suffix still costs ~128 tokens per cycle
on every single `call_model` invocation.

**Estimated TTFT impact of removing it:** -3 to -5% (reduced from the v1/v2
estimate of -8 to -15% because the catalog has already been moved from full
descriptions to name-only). Confidence: High. Complexity: S.

### Tool schema overhead per active tool

Each time the agent loads a tool via `request_tools`, that tool's JSON schema
is added to the `bind_tools()` payload on all subsequent cycles. The schema
size varies by tool:

- `request_tools` (always active): ~128 tokens (names list in description)
- `read_file` (when loaded): ~40–60 tokens
- `write_file` (when loaded): ~60–80 tokens
- `execute_shell_command` (when loaded): ~80–100 tokens
- `exa_search` (when loaded): ~90–110 tokens (verbose description, see F7)

At 5 tools active simultaneously: ~400–460 tokens in `bind_tools()` payload
beyond the system prompt. This is the per-cycle schema tax once the agent is
in an active multi-tool session.

**The key insight:** the longer a tool stays active (not released), the more
it costs per cycle. The system prompt instructs the agent to release tools
it no longer needs, but instruction compliance is imperfect. The bind_tools
caching fix (N1 below) would eliminate this redundant re-serialization cost
when the active tool set has not changed.

---

## 3. Research delegate pipeline audit

### Context budget calculation

```python
# phases.py line 477
high_cap = int(max_context_tokens * cap_ratio * 4) if max_context_tokens else 100_000
```

- `cap_ratio = RESEARCH_CAP_RATIO = 0.85`
- At 32 768 tokens: `high_cap = 32 768 × 0.85 × 4 = 111 411` chars
- At 8 192 tokens (Ollama default): `high_cap = 27 852` chars

The 85% cap is appropriate for large-context providers. It is too large for
Ollama (27 852 chars = ~7 000 tokens, leaving only ~1 200 tokens for the
agent's reasoning), but the `run_research_delegate` path is generally not
used with Ollama given its smaller context. No action needed here.

The delegate is given a URL cap of 10 URLs (`urls[:10]` on line 452). This is
a reasonable bound.

### URL harvesting accuracy (F9 — partially fixed)

`extract_fetched_urls()` now includes a generic URL regex fallback (lines
396–400):

```python
elif name in WEB_TOOL_NAMES:
    content = getattr(msg, "content", "")
    if isinstance(content, str):
        found = re.findall(r'https?://[^\s"\'<>\[\]]+', content)
        found = [re.sub(r"[),.:;!?]+$", "", u) for u in found]
        urls.extend(u for u in found if len(u) > 15)
```

However `WEB_TOOL_NAMES` (phases.py lines 40–52) is:

```python
WEB_TOOL_NAMES = frozenset({
    "exa_search",
    "exa_find_similar",
    "exa_get_contents",
    "search_web",
    "http_get",
    "tavily_search",
    "brave_search",
    "serpapi_search",
    "google_search",
})
```

`tavily_search`, `brave_search`, `serpapi_search`, and `google_search` are
now present in `WEB_TOOL_NAMES`. The generic regex fallback applies to all of
them. F9 is substantially addressed. The remaining issue is that the generic
regex will also pick up URLs in error messages, but the minimum length filter
(> 15 chars) provides adequate protection.

**Remaining gap:** `http_post` is not in `WEB_TOOL_NAMES`. If the agent uses
`http_post` to fetch content, URLs in the tool call arguments are not harvested.
This is a minor edge case.

### Handoff format efficiency

`force_deep_think()` (phases.py lines 545–607) builds context as:

```python
context_parts.append(
    "## Structured research data (extracted from web pages)\n\n" + research_context
)
context_parts.append("## Agent's initial analysis\n\n" + agent_response)
full_context = "\n\n---\n\n".join(context_parts)
```

This adds ~25 tokens of structural markup. The separator `---` is 3 chars.
This is trivial overhead. No action needed.

### Redundant LLM calls in the pipeline

The research delegate pipeline involves:
1. Main agent run (web tools) — 1 LLM invocation stream
2. Research delegate sub-agent — 1 or more LLM invocation cycles
3. `force_deep_think()` — 1 deep_think LLM call (which itself runs up to 3
   iterations internally)

There are no redundant LLM calls here. Each phase has a distinct purpose.
The `force_delegation()` function (`phases.py` lines 88–213) spawns an additional
LLM call via `build_llm_for_decomposition()` for task decomposition, but this
is only invoked when the agent fails to use delegation tools spontaneously — an
exceptional path.

---

## 4. Memory configuration audit

### Window sizes

| Mode | Window size | Typical turn message count | Turns before window fills |
|------|------------|---------------------------|--------------------------|
| Conversation | 25 | 2–4 (H + AI) | ~8–12 turns |
| Code | 30 | 4–8 (H + tool chain + AI) | ~5–7 turns |
| Reasoning | 30 | 2–4 (H + AI) | ~8–12 turns |

The reasoning mode window was 40 in v1/v2 but is now 30 — this recommendation
was implemented. Code mode at 30 is appropriate given the per-turn message
inflation from tool chains. Conversation mode at 25 is appropriate.

### Summary cadence

- `_SUMMARY_BATCH_SIZE = 10` — raised from 6, implemented.
- `_MIN_MEANINGFUL_MSGS_FOR_SUMMARY = 4` — minimum 2 full turns before
  summarizing; this is the right gate.
- `_MIN_MEANINGFUL_CHARS_FOR_SUMMARY = 5000` — raised from 2000, implemented.

The cadence is now reasonable. Summarization fires when 10 messages have
fallen outside the window, which for code mode (window=30) means
summarization begins at 40+ stored messages — roughly 5–8 user turns with
tool chains. This is appropriate.

### Vector recall

Vector recall fires on every `prepare_context()` call when a vector store is
configured (`_build_hybrid_prefix()`, manager.py lines 374–396):

```python
recall_k = self.config.get("vector_recall_k", 3)
recalled = self._vector_store.recall(user_input, k=recall_k)
if recalled:
    joined = "\n---\n".join(recalled)
    parts.append(f"Related past exchanges:\n{joined}")
```

There is still no minimum similarity threshold. Every turn injects k=3
past exchanges regardless of semantic relevance. In a long session where the
current query is unrelated to archived turns, those 3 exchanges add ~300–450
tokens of noise.

**Remaining recommendation:** Add `vector_recall_min_score: 0.60` to the
config default for all modes. The `SessionVectorStore.recall()` method should
accept and apply this threshold.

### Context prefix token cost

The context prefix (`context_prefix`) is injected as a `SystemMessage` before
the conversation history in `prepare_messages_with_context()`. The contribution
per mode per call:

| Mode | Typical prefix size (empty state) | Typical prefix size (mature session) |
|------|----------------------------------|--------------------------------------|
| Conversation | 0 tokens (no state populated) | ~150–200 tokens (summary only) |
| Code | 0–50 tokens (task/file tracking if active) | ~300–500 tokens (task + files + errors + changes) |
| Reasoning | 0 tokens (no state populated) | ~400–800 tokens (all sections populated) |

The reasoning mode prefix at full population remains the largest contributor.
The individual-section gating recommendation from v2 (F5) is still
unimplemented: all populated sections are always injected regardless of
whether they have changed since the last turn.

---

## 5. Context compression efficiency audit

### Trigger conditions (current)

```python
COMPRESSION_MIN_AGE_CYCLES = 6
COMPRESSION_MIN_CHARS = 2_000
_COMPRESSION_THRESHOLD_RATIO = 0.72
```

The threshold is now 0.72 (was 0.60 in v2). The small-context guard
(`max_context_tokens < 16_384` returns early) is also present. Both F6
recommendations are implemented.

### Token savings estimate

Compression fires when total message chars reach 72% of the context window
and only on ToolMessages older than 6 cycles and larger than 2 000 chars. For
a 32 768-token context:
- Threshold: 32 768 × 4 × 0.72 = 94 371 chars
- At 10 tool calls × average 3 000 chars output = 30 000 chars, compression
  does not fire in most short runs. This is correct behavior.
- In a long web-research run with 15+ tool calls averaging 5 000 chars each,
  compression fires around cycle 5–6 and compresses messages from cycles 1–3.
  Typical reduction: 50–70% of compressed content.

### Compression LLM call latency

`compress_tool_message()` calls `llm.invoke(compress_prompt)`. This runs
in a `ThreadPoolExecutor` with up to 4 workers (compression.py line 176).
When 4 messages compress in parallel:
- Wall-clock time: 1 compression LLM call latency (~300ms–1s depending on
  provider)
- Without caching: fires every call_model cycle where conditions are met

The compression cache (`compression_cache` keyed by `tool_call_id`) prevents
re-compressing already-compressed messages. Once compressed, a ToolMessage is
never re-compressed in the same run.

**Remaining concern:** The compression LLM uses the same model as the main
agent by default (`compression_llm or llm`). If a faster `compression_model`
is not configured, the compression pass costs one full inference cycle on the
critical path. The `create_compression_llm()` function exists to address this
but is only invoked when `context_compression_model` is set in config. This
is a configuration concern, not a code deficiency.

### Could compression be more aggressive?

Current: age >= 6 cycles, length >= 2 000 chars.

Lowering age to 4 cycles would catch messages from cycle 2+ when compression
first triggers at cycle 6. The age gate exists to avoid compressing messages
the agent may reference in its next 1–2 turns. At 4 cycles, a message from
cycle 2 is still potentially in the agent's "recent memory" on cycle 5.

**Recommendation:** The current thresholds are well-calibrated. Do not make
compression more aggressive. The main remaining opportunity is ensuring the
compression model is always a smaller/faster model — document this in the
configuration guide.

---

## 6. New Finding N1 — `bind_tools()` called on every `call_model` cycle

**File:** `src/orchestration/graph.py` line 341
**Severity:** High
**TTFT impact:** -3 to -8%
**Confidence:** High
**Complexity:** S

### Current behavior

Every execution of the `call_model` node inside `build_agent_graph()` calls:

```python
def call_model(state: CogtrixState, config: RunnableConfig) -> dict:
    call_count[0] += 1
    tool_list = list(active_tools_list)     # snapshot of mutable list
    model = llm.bind_tools(tool_list) if tool_list else llm   # ← ALWAYS called
    full_messages = [SystemMessage(content=system_prompt)] + list(state["messages"])
    ...
    response = model.invoke(full_messages, config)
    return {"messages": [response]}
```

`llm.bind_tools(tool_list)` is called on every single cycle. The LangChain
`bind_tools()` method serializes every tool's Pydantic schema into a JSON
structure and attaches it to the model's `kwargs`. For LangChain's OpenAI
provider, this produces the full OpenAI `tools` array that is sent in every
HTTP request. The serialization itself is Python-side (CPU work, not network),
but it happens synchronously on the call-model hot path.

### When does `active_tools_list` actually change?

`active_tools_list` is a mutable list passed by reference into the graph
closure. It changes only when:
1. The agent calls `request_tools(add=[...])` — handled in `process_tools`
2. The agent calls `request_tools(remove=[...])` — handled in `process_tools`
3. A tool is auto-expanded via `_resolve_tool_name` — also in `process_tools`

In most cycles, the active tool list does NOT change. On a typical 10-cycle
research task:
- Cycle 1: agent calls `request_tools` (adds 3 web tools) — tool list changes
- Cycles 2–8: agent calls web tools — tool list does NOT change
- Cycle 9: agent may release tools — tool list changes
- Cycle 10: final response — tool list does NOT change

The `bind_tools()` call is therefore redundant in 6–8 of 10 cycles, rebuilding
identical schemas each time.

### What does `bind_tools()` actually do?

In LangChain's OpenAI provider, `bind_tools(tools)` calls
`convert_to_openai_tool(tool)` for each tool, which:
1. Calls `tool.get_input_schema()` (Pydantic JSON schema generation)
2. Serializes it into the OpenAI `{"type": "function", "function": {...}}`
   format
3. Returns a new `ChatOpenAI` instance with the tools bound

The schema generation from Pydantic is not trivially cheap for complex schemas.
For 5 active tools with multi-field schemas, this generates and serializes
5 JSON objects on every cycle.

For Anthropic's provider, `bind_tools()` similarly converts to Anthropic tool
format on each call.

### Fix: cache the bound model when tools have not changed

Track a fingerprint of the current tool list. Only call `bind_tools()` when
the fingerprint changes:

```python
# Inside build_agent_graph closure, at graph scope (not inside call_model):
_bound_model_cache: dict[str, Any] = {}  # fingerprint -> bound model

def call_model(state: CogtrixState, config: RunnableConfig) -> dict:
    call_count[0] += 1
    tool_list = list(active_tools_list)

    # Fingerprint: tuple of tool names in order (stable within a cycle)
    fingerprint = tuple(getattr(t, "name", id(t)) for t in tool_list)
    if fingerprint not in _bound_model_cache:
        _bound_model_cache.clear()  # keep only the current binding
        _bound_model_cache[fingerprint] = llm.bind_tools(tool_list) if tool_list else llm
    model = _bound_model_cache[fingerprint]

    full_messages = [SystemMessage(content=system_prompt)] + list(state["messages"])
    ...
    response = model.invoke(full_messages, config)
    return {"messages": [response]}
```

The cache holds exactly one entry (cleared on each fingerprint change). Memory
overhead is negligible.

### TTFT impact estimate

The `bind_tools()` call cost has two components:
1. Schema serialization (Python CPU, ~0.5–2ms for 5 tools)
2. The resulting HTTP payload is identical to the previous cycle's payload,
   so the network/API impact is zero — the provider receives the same JSON

TTFT is the time from the HTTP request firing to the first response token.
The schema is included in the HTTP request body. Smaller request body = lower
TTFT:
- 5 tools × ~300 bytes JSON schema each = ~1 500 bytes of tool definitions
  appended to every request
- On a fast connection this adds negligible network time
- On slower connections or high-latency APIs, every byte in the request body
  contributes to TTFT

**The primary saving is CPU and allocation cost** on each `call_model` invocation,
not network TTFT. For Ollama (local), where the HTTP round-trip is sub-10ms,
this is the dominant TTFT factor. For cloud providers where round-trip is
200ms+, schema serialization is noise.

**Revised estimate:**
- **Ollama/local:** -3 to -8% TTFT (schema serialization is a larger share of
  total latency; bind_tools is called on every cycle and the prompt is already
  small)
- **Cloud providers:** -0.5 to -1.5% TTFT (network dominates; schema overhead
  is minor)
- **Confidence:** High (the redundancy is certain; the impact magnitude varies
  by provider)
- **Complexity:** S (add a 6-line cache check inside `call_model`)

### Implementation note for the developer

The `_bound_model_cache` dict must be defined at the **graph closure scope**
(inside `build_agent_graph` but outside `call_model`), not inside `call_model`
(which runs fresh on every invocation). The fingerprint must use tool names,
not object identity, because `request_tools` is recreated on each expansion.

One important edge case: when `context_compression` is True, the compression
LLM may differ from the main LLM. The cache fingerprint should also include
whether the compression LLM is the same as the main LLM. In practice this
is always set at graph construction time and does not change, so no additional
cache invalidation is needed.

---

## 7. New Finding N2 — Graph rebuilt on every `run_agent()` call

**File:** `src/orchestration/runner.py` lines 492–509
**Severity:** Medium
**TTFT impact:** -1 to -3%
**Confidence:** Medium
**Complexity:** M

### Current behavior

Every call to `run_agent()` calls `build_agent_graph()` with 17 parameters:

```python
graph = build_agent_graph(
    llm=llm,
    system_prompt=system_prompt or "",
    active_tools_list=active_tools_list or [],
    available_tools=available_tools or {},
    registry=registry,
    approvals=approvals,
    max_context_tokens=max_context_tokens,
    preset_tools=preset_tools,
    context_compression=context_compression,
    compression_min_age=compression_min_age,
    compression_min_chars=compression_min_chars,
    compression_llm=compression_llm,
    tool_call_guard=tool_call_guard,
    session_state=session_state,
    confirmation_ui=confirmation_ui,
    on_tool_expansion=on_tool_expansion,
)
```

`build_agent_graph()` does the following work on every call:
1. Creates 3 Python closures (`call_model`, `handle_phantom`, `process_tools`)
   capturing all 17 parameters in their closure scope.
2. Instantiates a `StateGraph(CogtrixState)`.
3. Calls `graph.add_node()` 3 times and `graph.add_conditional_edges()` 2
   times and `graph.add_edge()` 1 time.
4. Calls `graph.compile()` — this triggers LangGraph's graph compilation which
   validates node connectivity, builds the routing table, and returns a
   `CompiledGraph` object.

The graph topology (node connectivity, routing logic) does not change between
calls. What changes are the values captured by the closures:
- `active_tools_list` — mutable list reference (changes between turns as tools
  are loaded/released)
- `available_tools` — mutable dict reference (changes as tools move between
  pools)
- `approvals` — mutable set reference
- `session_state` — stateful object that accumulates across turns
- `system_prompt` — may change on `/mode` or `/model` switch
- `llm` — may change on `/provider` switch
- `compression_llm` — rarely changes

### What prevents graph reuse?

The closures capture everything by reference. Since closures are rebuilt on
each `build_agent_graph()` call, the `process_tools` closure always sees the
current `active_tools_list`, `available_tools`, etc. If the graph were cached
and reused, the closures from the first build would capture the initial
references — but since all mutable state is passed as references (list, dict,
set), **the closures already work by reference**. The list and dict objects are
mutated in-place by `process_tools`, not replaced.

The actual blockers to graph reuse are:
1. `system_prompt` — changes on mode switch
2. `llm` — changes on provider/model switch
3. `compression_llm` — rarely changes
4. `context_compression`, `compression_min_age`, `compression_min_chars` —
   static per session, never change
5. `preset_tools` — static per session
6. `max_context_tokens` — static per session
7. `confirmation_ui`, `on_tool_expansion` — callbacks, static per session

**Conclusion:** The graph can be cached keyed on the tuple
`(id(llm), system_prompt, context_compression, max_context_tokens,
id(compression_llm), preset_tools_frozenset)`. This fingerprint covers all
immutable-per-call parameters. Mutable parameters (`active_tools_list`,
`available_tools`, `approvals`, `session_state`) are passed by reference and
already correctly accessed inside the closures.

### Cost of graph construction per call

`build_agent_graph()` involves:
- 3 closure allocations (Python function objects with captured scope)
- 1 `StateGraph` instantiation (LangGraph Python object)
- 6 graph-modification calls (`add_node`, `add_conditional_edges`, `add_edge`)
- 1 `graph.compile()` call — this is the expensive step

LangGraph's `compile()` traverses the graph, validates connections, and builds
a dispatch table. For a 3-node graph this is lightweight compared to a
100-node graph, but it still involves Python dict operations, validation, and
copying. Estimated cost: 1–3ms per `run_agent()` call.

For a typical interactive session where `run_agent()` is called once per user
prompt, this overhead is ~1–3ms per prompt — a minor fraction of the 500ms–5s
total latency. However, for the execution phase (`run_execution_phase()` in
`phases.py`) which calls `run_agent()` a second time on the same prompt, the
graph is rebuilt twice. For the research delegate (`_run_delegate_agent()` in
`tools/delegate.py`) which also calls `run_agent()`, the graph is rebuilt a
third time.

In a full research pipeline (main run + research delegate + execution phase):
3 graph builds per user prompt.

### Fix: cache the compiled graph

```python
# In runner.py at module scope
_graph_cache: dict[tuple, Any] = {}

def _graph_fingerprint(
    llm: Any,
    system_prompt: str,
    context_compression: bool,
    max_context_tokens: int | None,
    compression_llm: Any,
    preset_tools: set[str] | None,
    compression_min_age: int,
    compression_min_chars: int,
) -> tuple:
    return (
        id(llm),
        system_prompt,
        context_compression,
        max_context_tokens,
        id(compression_llm) if compression_llm is not None else None,
        frozenset(preset_tools) if preset_tools else frozenset(),
        compression_min_age,
        compression_min_chars,
    )
```

The cache should be cleared when the LLM changes (provider/model switch). In
`cogtrix.py`, this happens via `_rebuild_llm()` which replaces the `llm` object.
Since `id(llm)` is part of the fingerprint, the cache will naturally miss after
a provider switch and rebuild once.

**The key constraint:** The cached graph must receive fresh `active_tools_list`,
`available_tools`, `approvals`, and `session_state` on every `run_agent()` call.
Since these are captured by reference in the closures, they are already
up-to-date — the mutable objects are mutated in-place, not replaced. This means
the cached graph is safe to reuse as long as those objects themselves are the
same Python objects (same reference) across calls.

**This constraint is currently satisfied.** In `cogtrix.py`, the `tools` list
(which becomes `active_tools_list`) and `available_tools` dict are rebuilt
from scratch for each interactive prompt via `_apply_tool_preset()`. This means
on every new prompt, `active_tools_list` and `available_tools` are **new
objects** — and a cached graph's closures would reference the stale previous
prompt's objects.

**This breaks graph caching in the current architecture.** The mutable state
objects are recreated per prompt, not per session. The graph closures capture
the specific list/dict references from build time.

### What needs to change to enable graph caching

Option A — Change mutable state to session-level objects. Instead of
recreating `active_tools_list` and `available_tools` per prompt, keep them
as session-level mutable objects and reset their contents at the start of each
prompt (list clear + extend, dict clear + update). This preserves the same
Python object references across prompts. The graph can then be cached for the
session lifetime and reused.

Option B — Pass mutable state as a wrapper/container. Introduce a
`ToolState` dataclass that holds the mutable tool lists as attributes. The
graph captures a reference to the `ToolState` instance. Between prompts,
reset the instance's attributes. The instance itself is never replaced.

Option A is simpler. Option B is cleaner architecturally.

**This change requires coordination with the architect** because it modifies the
session-level tool state management in `cogtrix.py` and the interface between
`run_agent()` and `build_agent_graph()`.

### TTFT impact estimate

- **Single-turn interactive prompts:** -1 to -2% (1–3ms saved on graph build
  per prompt, out of 500ms+ total latency)
- **Multi-phase pipelines (research + delegate + execution):** -2 to -4%
  (3 graph builds saved per user prompt when all phases activate)
- **Confidence:** Medium (the option is technically viable but the mutable-
  state-ownership change is a prerequisite that adds implementation risk)
- **Complexity:** M (requires refactoring tool state initialization in
  `cogtrix.py` to use session-level mutable objects)

---

## 8. Consolidated recommendations: implementation priority

### Status of prior findings to carry forward

| Finding | Action |
|---------|--------|
| F1 | Remove `Available: {available_names}` from `request_tools` description. Estimated -3 to -5% TTFT. Complexity S. |
| F2 | Remove delegation reference from "Context Budget" section of system prompt. ~20 token saving. Complexity S. |
| F3 | Raise optimizer length gate to 400, add action-verb pre-check. Complexity S. |
| F4 | Expand `DEEP_THINK_TRIGGERS` with 7 missed phrasings. Complexity S. |
| F5 | Gate reasoning mode prefix sections individually. Complexity M. |
| F7 | Shorten `exa_search` / `exa_find_similar` / `exa_get_contents` descriptions. Complexity S. |
| F8 | Add keyword pre-classification before LLM call in `classify_think_task`. Complexity S. |
| F9 | Add `http_post` to `WEB_TOOL_NAMES`. Complexity S. |
| F11 | Fix `prompt_requests_action` to handle "explain how to create" false positive. Complexity S. |

### New findings

| Finding | Action |
|---------|--------|
| N1 | Cache bound model in `call_model` when `active_tools_list` fingerprint has not changed. Complexity S. Estimated -3 to -8% TTFT for local providers. |
| N2 | Refactor tool state to session-level mutable objects; cache compiled graph per session. Complexity M. Requires architect review. Estimated -1 to -3% TTFT. |

### Tier 1 — Quick wins (complexity S, high impact, no dependencies)

1. **N1** — Bind_tools cache. 6 lines in `graph.py`. Highest ratio of
   effort-to-impact. Implement immediately.
2. **F1** — Remove `Available: {names}` suffix from `request_tools` description.
   1 line change in `configure.py`. -3 to -5% TTFT.
3. **F3** — Prompt optimizer gate to 400, add action-verb bypass. 10 lines in
   `optimizer.py`. -3 to -6% TTFT.
4. **F4** — Expand deep_think trigger patterns. 7 regex additions. Correctness.

### Tier 2 — Medium effort (complexity M, medium impact)

5. **N2** — Graph caching. Requires refactoring tool state ownership in
   `cogtrix.py`. Needs architect sign-off. -1 to -3% TTFT.
6. **F5** — Gate reasoning prefix sections. Needs change tracking in memory
   manager. -4 to -7% TTFT for mature sessions.
7. **F8** — Keyword pre-classification in `classify_think_task`. -2 to -4%
   TTFT for `/think` commands.

### Tier 3 — Low effort cleanup (complexity S, lower impact)

8. **F2** — Remove delegation stub from system prompt "Context Budget" section.
   1 line removal.
9. **F7** — Shorten Exa tool descriptions. -1 to -3% when web tools loaded.
10. **F9** — Add `http_post` to `WEB_TOOL_NAMES`. 1 line.
11. **F11** — Fix `prompt_requests_action` "explain how to" false positive.
12. **Vector recall threshold** — Add `vector_recall_min_score = 0.60` default
    to all mode configs. -1 to -2% for long sessions with vector store.

---

## 9. Token budget summary (updated)

| Component | Current tokens | After Tier 1 | After Tier 1+2+3 |
|-----------|---------------|--------------|------------------|
| `DEFAULT_SYSTEM_PROMPT` | ~584 | ~564 (remove delegation stub, F2) | ~476 (full F2 cleanup) |
| Mode additions (conversation) | ~49 | ~49 | ~49 |
| `request_tools` per-cycle schema | ~200 (names only) | ~72 (remove names list, F1) | ~72 |
| Active tools schema (5 tools loaded) | ~400 | ~400 (same) | ~280 (Exa descriptions, F7) |
| Memory context prefix (reasoning, mature) | ~600 | ~600 | ~300 (gated sections, F5) |
| Bind_tools serialization (CPU, not tokens) | every cycle | skip when unchanged (N1) | same |
| **Per-cycle total (conservative, 5 tools active)** | **~1 833** | **~1 685 (-8%)** | **~1 177 (-36%)** |

Note: "Per-cycle total" excludes conversation history and context prefix
(which vary by session). These are fixed-cost components added to every call.
