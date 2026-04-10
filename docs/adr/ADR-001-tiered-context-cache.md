# ADR-001: Tiered Context Cache

**Status:** Proposed
**Date:** 2026-03-31
**Author:** Architect agent

---

## 1. Context and Problem Statement

### Observed failures

Four inter-related problems degrade the interactive experience for long sessions:

**Problem 1 — Context bar inaccuracy.**
`/session` computes `_ctx_tokens` by reading `self.last_input_tokens`, which
is either the token count from the last LLM call or a rough chars-divided-by-2
estimate computed after `/compact`. After a session restart both fields are 0,
so the bar always shows 0%. Between restarts the figure drifts: it reflects
what was sent to the model on the *previous* turn, not the size of what *would*
be sent on the *next* turn (new messages have been appended since then, and
compression may have changed others). The displayed percentage is therefore
always stale by at least one turn.

**Problem 2 — Expensive on-demand bulk compression.**
`apply_message_compression()` in `src/orchestration/compression.py` scans every
message in `state["messages"]` and spawns one LLM call per eligible
`ToolMessage` or `AIMessage`. With a two-minute hard cap
(`_COMPRESSION_TOTAL_TIMEOUT_SECS = 120`) and 55 eligible messages it can
finish only ~12 of them — leaving 43 uncompressed while blocking the turn.

**Problem 3 — Compression triggers too late.**
The char-to-token estimate (`_CHARS_PER_TOKEN = 2`) underestimates the density
of web-fetched and JSON content (~1 to 1.5 chars per token). The 72% threshold
fires when context is already at 80–90% of the real token budget, leaving too
little headroom for a response and forcing an emergency pass or an overflow
retry. Emergency passes must compress with `min_age=0`, touching even recent
messages.

**Problem 4 — No pre-computed context.**
Every model call re-evaluates the full message list from scratch:
`_maybe_compress` re-hashes every message, checks every `ToolMessage` for
cache hits, and re-runs age calculations. On session restart the compression
cache (`_persistent_compression_cache`) is cold, so all previously compressed
content must be recomputed.

### Current architecture summary (relevant parts)

| Component | File | Role |
|-----------|------|------|
| `HybridMemoryManager` / mode subclasses | `src/memory/manager.py`, `src/memory/modes/` | Stores full message history; `prepare_context()` returns a sliding window (last N messages) and a rolling LLM summary |
| `apply_message_compression()` | `src/orchestration/compression.py` | On-demand ToolMessage/AIMessage compressor; keyed by `tool_call_id` in `_persistent_compression_cache` |
| `_maybe_compress()` | `src/orchestration/graph.py` (closure) | Mid-turn pre-invoke guard; fires at 60% char ratio or 60% token ratio |
| `run_agent()` | `src/orchestration/runner.py` | Pre-turn and post-turn compression passes; owns `_persistent_compression_cache` |
| `_TokenAccumulator.last_input_tokens` | `cogtrix.py` | Tracks actual input token count from the last LLM call |
| `MemoryContext` | `src/memory/context.py` | Dataclass returned by `prepare_context()`; carries `messages`, `context_prefix`, `token_estimate` |

---

## 2. Decision

Introduce a **Tiered Context Cache (TCC)** as a new subsystem that replaces
bulk on-demand compression with a continuously maintained, pre-compressed
representation of session history. Context assembly becomes a concatenation of
pre-built tier snapshots. Accurate token counts are always available because
each snapshot carries its measured token size.

This decision does **not** replace the existing `BaseMemoryManager` / mode
architecture. Tiers operate below the mode layer as a compression pre-pass on
the messages that `prepare_context()` would otherwise return verbatim. The
rolling LLM summary (`_summary` / `_summary_msg_idx`) in `BaseMemoryManager`
becomes Tier 3 of TCC.

---

## 3. Options Considered

### Option A — Incremental improvement to existing compression

Reduce `_CHARS_PER_TOKEN` further (to 1.5), lower the trigger threshold to
55%, and extend per-call timeout. This addresses Problem 3 marginally and
does not fix Problems 1, 2, or 4.

**Rejected.** The fundamental issue is O(N) compression cost per turn, not
threshold calibration. Tuning constants cannot solve the scalability problem.

### Option B — Pre-emptive background compression (task-queue approach)

Run a background thread after each turn that compresses the oldest eligible
messages. On the next turn, compression reads cached results. This is similar
to TCC but without tiering; tier boundaries are implicit and there is no
pre-computed token count per tier.

**Partially adopted.** Background compression per-tier is adopted in TCC but
the tiered structure is essential to (a) derive accurate context sizes by
summing fixed-size tier budgets and (b) implement the O(1) roll-forward
algorithm. Option B alone would reproduce the accuracy problem.

### Option C — Tiered Context Cache (chosen)

Replace the flat `_persistent_compression_cache` with a four-tier structure
where each tier has a defined token budget, a pre-compressed content store,
and a background roll-forward process that shifts messages upward one tier at
a time. Context assembly is always O(1) (concatenate tiers). Token size is
always accurate (sum of tier token counts). Option C subsumes Option B's
background work model.

---

## 4. Tier Definitions

The budget fractions below are applied to `max_context_tokens` minus the
system prompt overhead. Let `available_tokens = max_context_tokens - system_prompt_tokens`.

| Tier | Name | Token budget | Turn coverage | Compression method |
|------|------|-------------|---------------|-------------------|
| 0 | Verbatim | 60% of available | Last 2–3 turns | None — raw messages |
| 1 | Light | 30% of available | Turns 3–10 | ToolMessage key-facts compress; AIMessage response preserved |
| 2 | Heavy | 8% of available | Turns 10–30 | ToolMessage one-liner; AIMessage one-sentence |
| 3 | Summary | 2% of available (min 1,024 tokens) | All turns older than Tier 2 | Rolling LLM narrative summary (existing `_summary` field) |

**Token budget formulas:**

```
tier0_budget = floor(available_tokens * 0.60)
tier1_budget = floor(available_tokens * 0.30)
tier2_budget = floor(available_tokens * 0.08)
tier3_budget = max(1024, floor(available_tokens * 0.02))
```

The 0.60 + 0.30 + 0.08 + 0.02 = 1.00 sum is a soft target. In practice Tier 0
can overflow its budget on turns with large tool outputs; the overflow spills
into a roll-forward rather than blocking the model call. When total
`tier0 + tier1 + tier2 + tier3` still exceeds `available_tokens`, the oldest
Tier 2 messages are dropped (not compressed again) and Tier 3 is regenerated.

**Tier 3 reuse:** The existing `_summary` string in `BaseMemoryManager` is
exactly Tier 3's pre-compressed content. `_summary_msg_idx` marks the
exclusive upper bound of messages covered. The background summarizer
(`_run_slow_path`) already produces and updates this value. TCC maps Tier 3
directly onto these existing fields; no new LLM summarization logic is
required for Tier 3.

---

## 5. Roll-Forward Algorithm

Roll-forward runs on a background daemon thread (reusing the existing
`_SUMMARIZATION_POOL`) after each turn completes. It is triggered by
`update()` after messages are appended to `self._messages`.

```
procedure roll_forward(tier_cache: TierCache, messages: list, budgets: TierBudgets):

    # Step 1 — Determine what fits in Tier 0 (verbatim)
    tier0_msgs = messages that fit within tier0_budget (scan from newest)
    tier0_boundary = index of oldest Tier 0 message

    # Step 2 — Determine what overflows from Tier 1 into Tier 2
    tier1_candidate = messages[tier1_start .. tier0_boundary]
    if token_count(tier1_candidate) > tier1_budget:
        overflow = tier1_candidate messages that no longer fit
        compress_into_tier2(overflow)  # background LLM call(s)
    tier1_msgs = tier1_candidate messages that fit

    # Step 3 — Tier 2 overflow merges into Tier 3 summary
    if token_count(tier2_store) > tier2_budget:
        oldest_tier2_batch = tier2_store messages past budget
        regenerate_tier3_summary(oldest_tier2_batch)  # reuses existing generate_summary()
        drop oldest_tier2_batch from tier2_store

    # Step 4 — Write updated snapshot to disk (atomic_write_json)
    tier_cache.save(tier0_boundary, tier1_store, tier2_store, tier3_summary)
```

**Cost per turn:** O(1) read (concatenate tiers). Background work: at most
1–2 LLM calls for messages that crossed the Tier 0 → Tier 1 boundary since
the previous turn. A typical turn adds 1–6 messages to Tier 0; only the
subset that overflows Tier 1 requires compression. With the 8-worker
`ThreadPoolExecutor` already in use for compression, the 2-minute timeout
problem disappears because the per-turn batch is bounded by the new-messages
count, not the total session length.

**Token counting:** After each LLM call, `_last_input_tokens` in `graph.py`
holds the exact input token count. TCC stores this value as a calibration
checkpoint per tier. When no calibration is available (cold start, pre-TCC
session), TCC falls back to `len(content) / _CHARS_PER_TOKEN` for initial
tier sizing, then re-calibrates on the first LLM call.

---

## 6. Disk Cache Format and Persistence Strategy

Each session's tier cache is stored in a single JSON file alongside the
existing `_hybrid.json` file:

```
data/history/{session_id}_tier_cache.json
```

The path is computed using the same `_hybrid_meta_path()` pattern in
`BaseMemoryManager`:

```python
def _tier_cache_path(self) -> Path:
    safe_id = _sanitize_session_id(self.session_id)
    base = getattr(self.store, "base_path", Path("data/history"))
    result = (base / f"{safe_id}_tier_cache.json").resolve()
    result.relative_to(base.resolve())  # path traversal guard
    return result
```

**File schema (version 1):**

```json
{
  "version": 1,
  "calibration_token_count": 12450,
  "calibration_char_count": 31200,
  "tier0_boundary_idx": 312,
  "tier1": {
    "token_count": 3800,
    "messages": [
      {"tool_call_id": "abc123", "name": "web_search", "content": "<compressed>"},
      ...
    ]
  },
  "tier2": {
    "token_count": 1050,
    "messages": [
      {"tool_call_id": "def456", "name": "read_file", "content": "<one-liner>"},
      ...
    ]
  },
  "tier3_summary": "<narrative text>",
  "tier3_token_count": 280,
  "tier3_msg_idx": 200
}
```

**Key design choices:**

- `tier0_boundary_idx` is the index into the full `self._messages` list at
  which Tier 0 begins. Everything from this index onward is verbatim.
  Messages at indices `< tier0_boundary_idx` are never stored in the cache
  file in raw form; only compressed representations are kept.

- `tier1` and `tier2` store compressed `ToolMessage` and `AIMessage` content
  only. `HumanMessage` and intermediate `AIMessage` (those with `tool_calls`)
  are never compressed — they are always included verbatim from `self._messages`
  when assembling context. This keeps structural integrity: the LangGraph
  message chain always has valid `tool_call_id` references.

- `tier3_summary` mirrors `_summary` and `tier3_msg_idx` mirrors
  `_summary_msg_idx`. Both fields are kept in sync; writing them in both
  `_hybrid.json` and `_tier_cache.json` would be redundant. The resolution is
  that TCC reads Tier 3 from `_hybrid.json` at load time and does not store a
  duplicate. The cache file records only `tier3_msg_idx` as a boundary marker
  for boundary validation.

- All writes use `atomic_write_json` from `src/utils/atomic_write.py` to
  prevent corrupt files on crash.

- The cache file is invalidated (deleted) whenever `clear()` is called on the
  memory manager or when `_summary_msg_idx` is reset.

---

## 7. Integration Points

### What changes

| Location | Change |
|----------|--------|
| `src/memory/manager.py` | Add `_tier_cache_path()`, `_load_tier_cache()`, `_save_tier_cache()`, `schedule_tier_roll_forward()` methods to `BaseMemoryManager`. Roll-forward submits to `_get_summarization_pool()`. |
| `src/memory/context.py` | Add `tier_token_counts: dict[int, int]` field to `MemoryContext` so callers can report accurate context %. |
| `src/memory/modes/conversation.py` (and `code.py`, `reasoning.py`) | `prepare_context()` reads the tier cache; assembles Tier 3 prefix + Tier 2 messages + Tier 1 messages + Tier 0 (verbatim window). Returns `token_estimate` from summed `tier_token_counts`. |
| `src/orchestration/compression.py` | `apply_message_compression()` becomes a fallback path for sessions without a tier cache. New helper `compress_to_tier()` implements the Tier 1/2 compression prompt. |
| `src/orchestration/runner.py` | Remove the post-turn `apply_message_compression()` pass for sessions that have a tier cache. The pre-turn `_maybe_compress()` remains as a safety guard for edge cases. |
| `src/orchestration/run_config.py` | Add `tier_cache_enabled: bool = True`. |
| `cogtrix.py` — `_cmd_session_switch` | Read `token_estimate` from `MemoryContext` (returned by `prepare_context()`) for the `/session` bar. This gives accurate counts without `last_input_tokens`. |

### What stays unchanged

| Component | Reason |
|-----------|--------|
| `BaseMemoryManager` ABC interface (`prepare_context`, `update`, `save`, `load`, `clear`) | Public contract unchanged; TCC is an internal optimization |
| `MemoryContext` dataclass (existing fields) | Additive change only |
| `_hybrid.json` / `_summary` / `_summary_msg_idx` | Tier 3 reuses these directly |
| `_persistent_compression_cache` in `runner.py` | Retained as a safety net for compression outside tier-cached paths (delegate agents, execution phase) |
| Memory mode subclasses (code, reasoning) | Mode-specific prefix logic is untouched; TCC operates on the message list before mode logic runs |
| Assistant mode (`src/assistant/`) | TCC operates inside `BaseMemoryManager.update()`, which is called by `ConversationMemoryManager.update()` in all modes including assistant mode |
| LangGraph graph structure | No changes to `build_agent_graph()`, `process_tools`, `call_model` |

---

## 8. Migration Path for Existing Sessions

Existing sessions have no `_tier_cache.json` file. Migration is transparent:

1. **Cold start detection.** `_load_tier_cache()` checks for the file. If
   absent, `_tier_cache_ready` flag is `False`.

2. **Fallback behavior.** When `_tier_cache_ready` is `False`:
   - `prepare_context()` returns the sliding window exactly as before
     (no regression).
   - `_maybe_compress()` and the existing `apply_message_compression()` run
     normally.
   - `token_estimate` in `MemoryContext` uses the old `_estimate_tokens()` heuristic.

3. **Incremental warm-up.** After the first turn completes and `update()` is
   called, `schedule_tier_roll_forward()` submits a background job. This job:
   a. Reads the full `self._messages` list.
   b. Classifies messages into tiers using existing `_persistent_compression_cache`
      entries as pre-computed compressed content (cache reuse, no new LLM calls
      for already-compressed messages).
   c. Writes `_tier_cache.json`.
   d. Sets `_tier_cache_ready = True`.

4. **Subsequent turns** use the tier cache normally.

The warm-up job for a 200-turn session with 80 already-cached compressed
messages requires 0 new LLM calls (all pulled from the compression cache).
For sessions where no prior compression occurred, the warm-up requires
background LLM calls proportional to the number of Tier 1/2 eligible messages;
these run on the existing `_get_summarization_pool()` without blocking the
user.

---

## 9. Configuration Options

New configuration keys under the `context_compression` section:

```yaml
context_compression:
  enabled: true              # existing
  min_age: 6                 # existing
  min_chars: 2000            # existing
  model: null                # existing (optional compression LLM alias)

  # New TCC keys
  tiered_cache: true         # enable/disable TCC entirely (default: true)
  tier0_fraction: 0.60       # fraction of available tokens for verbatim window
  tier1_fraction: 0.30       # fraction for light-compressed history
  tier2_fraction: 0.08       # fraction for heavy-compressed history
  # tier3 receives the remainder (min 1024 tokens)
```

These keys are read by `Config` in `src/config.py` using the existing
`context_compression` dict parsing path and forwarded to `AgentRunConfig`.

When `tiered_cache: false`, the system falls back entirely to the existing
`apply_message_compression()` path. This allows operators to opt out if the
background LLM calls are undesirable (e.g., minimal-cost deployments).

---

## 10. Accurate Context Bar

Once `MemoryContext.token_estimate` is populated from tier token counts, the
`/session` display path in `cogtrix.py` reads it directly:

```python
# In _cmd_session_switch (cogtrix.py)
context = mm.prepare_context("")          # lightweight call; no LLM
_ctx_tokens = context.token_estimate or 0
```

`prepare_context("")` with an empty string is already how the agent builds
context; calling it here adds negligible overhead (tier cache read + list
concatenation). The token estimate is exact (from calibrated tier counts) for
sessions that have completed at least one turn with TCC active, and a
chars-based estimate for cold-start sessions — the same quality as today.

For the API session route, `MemoryContext.token_estimate` is already forwarded
through `_build_history()` in `src/api/turn_runner.py`; no API-layer changes
are needed to surface accurate counts to the web frontend.

---

## 11. Thread Safety

TCC adds two new mutable shared fields to `BaseMemoryManager`:

- `_tier_cache: TierCacheSnapshot | None` — the in-memory tier state
- `_tier_cache_ready: bool` — warm-up complete flag

Both are protected by the existing `self._hybrid_lock` (`threading.Lock`).
Roll-forward jobs read a snapshot of `self._messages` under the lock, then
perform LLM calls outside the lock, then write back under the lock — the same
pattern used by `_run_slow_path()` for summarization.

In assistant mode, each `(channel, chat_id)` session owns its own
`ConversationMemoryManager` instance with its own `_hybrid_lock`. Concurrent
sessions cannot share or corrupt each other's tier caches. No new cross-session
locking is required.

---

## 12. Risks and Mitigations

| Risk | Likelihood | Impact | Mitigation |
|------|-----------|--------|-----------|
| Roll-forward LLM call fails (network error, model timeout) | Medium | Low — Tier 0 verbatim window still works; Tier 1/2 fall back to truncation | `_slow_path_failures` counter in `BaseMemoryManager` backs off after 3 consecutive failures; existing pattern reused |
| Calibration is wrong on first cold-start turn | Low | Low — char estimate is used; same quality as today | Re-calibrates on the next LLM call response |
| Tier cache file corrupt on disk | Low | Low — file absent = cold start fallback | `_load_tier_cache()` wraps in `try/except`; missing or invalid file silently activates fallback |
| Tier boundary index drifts after `sanitize_history()` removes messages | Medium | Medium — context assembly might skip or duplicate messages | `_tier_cache_boundary_idx` is clamped in the same `_clamp_summary_idx()` call after sanitization |
| Memory mode switch discards tier cache | N/A | Low — mode switch already clears memory; tier cache file is deleted in `clear()` | No additional handling needed |
| Token budget fractions mis-sum due to float rounding | Low | Low — budget overflow spills to roll-forward, not a crash | Fractions are validated at `Config` load time; sum checked <= 1.0 |
| Performance regression from `prepare_context()` reading tier cache on `/session` | Low | Low — file already mmapped; I/O is sub-millisecond for small JSON | Tier cache loaded at `load()` time and kept in memory; `/session` reads from `_tier_cache` field, not disk |
| Background roll-forward saturates summarization pool during high assistant load | Medium | Medium — roll-forward is lower priority than LLM summarization | Roll-forward tasks are submitted to a separate `_TIER_ROLL_POOL` (2 workers, lower priority than `_SUMMARIZATION_POOL`'s 4); assistant mode processes at most `max_concurrent` chats simultaneously |

---

## 13. Implementation Phases

### Phase 1 — Data structures and persistence (no behavior change)

1. Add `TierCacheSnapshot` dataclass to a new file
   `src/memory/tier_cache.py`:
   - `tier0_boundary_idx: int`
   - `tier1_messages: list[CompressedMessage]`
   - `tier2_messages: list[CompressedMessage]`
   - `tier1_token_count: int`
   - `tier2_token_count: int`
   - `calibration_tokens: int`
   - `calibration_chars: int`
   - `version: int = 1`

2. Add `_tier_cache_path()`, `_load_tier_cache()`, `_save_tier_cache()` to
   `BaseMemoryManager`. Both read/write under `_hybrid_lock`.

3. Wire `_load_tier_cache()` into `load()` and `_save_tier_cache()` into
   `save()` with the `_save_hybrid_meta()` style guard.

4. Add `tier_token_counts: dict[int, int]` to `MemoryContext`.

**Acceptance test:** Session restart loads the tier cache file correctly;
`token_estimate` in `MemoryContext` reflects the stored calibration value.

### Phase 2 — Context assembly from tiers

5. In `ConversationMemoryManager.prepare_context()`, when `_tier_cache_ready`
   is `True`, assemble context from Tier 3 prefix + Tier 2 + Tier 1 + Tier 0
   instead of the plain sliding window. Return calibrated `token_estimate`.

6. Update `/session` context bar to read `token_estimate` from
   `prepare_context("")`.

**Acceptance test:** `/session` shows accurate context % immediately after
session restart (was always 0% before). Sliding window fallback is unchanged
when cache absent.

### Phase 3 — Background roll-forward

7. Add `_compress_to_tier(messages, target_tier, llm)` in
   `src/memory/tier_cache.py`. Reuses `compress_tool_message()` from
   `compression.py` with a Tier 2 one-liner variant.

8. Add `schedule_tier_roll_forward()` to `BaseMemoryManager`. Submits to
   `_get_summarization_pool()`. Roll-forward reads `_persistent_compression_cache`
   for already-compressed content before calling the LLM.

9. Call `schedule_tier_roll_forward()` at the end of `update()` for
   `ConversationMemoryManager`, `CodeMemoryManager`, and `ReasoningMemoryManager`.

**Acceptance test:** After a turn that adds large ToolMessages, the tier cache
file is updated within 5 seconds. No LLM call is made for messages already in
`_persistent_compression_cache`. The next `prepare_context()` call returns an
updated token estimate.

### Phase 4 — Remove redundant compression passes

10. In `src/orchestration/runner.py`, skip the post-turn
    `apply_message_compression()` pass when `tier_cache_enabled` is `True`
    and `_tier_cache_ready` is `True`.

11. Lower `_maybe_compress()` threshold from 60% to 80% (it is now a safety
    net only, not the primary mechanism).

**Acceptance test:** With 200-turn session and TCC active, no 2-minute
compression timeout occurs. Response latency does not regress vs. baseline.

### Phase 5 — Configuration and observability

12. Add `tiered_cache`, `tier0_fraction`, `tier1_fraction`, `tier2_fraction`
    to `src/config.py` under the `context_compression` section.

13. Add `tier_cache_enabled` to `AgentRunConfig`.

14. Expose tier stats in `get_stats()` return dict on all mode subclasses:
    `tier_cache_ready`, `tier0_boundary_idx`, `tier1_token_count`,
    `tier2_token_count`.

15. Update `MemoryContext.metadata` to include tier breakdown for the `/info`
    command.

---

## 14. Consequences

**Positive:**
- Context bar accuracy improves from "stale last-turn value" to "exact sum of
  tier token counts calibrated against the last real API response".
- Compression cost per turn drops from O(N eligible messages) to O(new messages
  since last roll-forward), typically 1–6 LLM calls for a normal turn.
- Session restart shows correct context % immediately.
- Compression is no longer on the critical path of model calls (it completes
  on background threads between turns).
- The 2-minute `_COMPRESSION_TOTAL_TIMEOUT_SECS` hard cap is no longer the
  primary risk; roll-forward timeout only affects background accuracy, not
  foreground response latency.

**Negative / costs:**
- New file `src/memory/tier_cache.py` adds ~300 lines of new code and one new
  dataclass.
- Disk storage increases slightly: `_tier_cache.json` adds ~1–5 KB per session
  above the existing `_hybrid.json`.
- The warm-up roll-forward for a pre-TCC session with many messages runs in the
  background after the first turn; the user sees no degradation but the
  background pool is briefly busier.
- Session `clear()` must delete `_tier_cache.json` as well as `_hybrid.json`.
  Any `clear()` call site that does not call `super().clear()` will leave a
  stale tier cache file. All three mode subclasses currently call `super().clear()`
  correctly; this must be enforced as a code review requirement.

---

## 15. Related ADRs

- ADR-0008: Async memory update (background slow-path pattern that TCC extends)
- ADR-0023: Performance optimization plan (context compression introduced)
- ADR-0047b: Latency audit — TTFT and total latency (context compression as
  latency contributor; TCC addresses the bulk-compression bottleneck identified there)
