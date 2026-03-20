# ADR 0042 — AI Designer Recommendations for `defer_processing`

**Date:** 2026-03-03
**Author:** ai_designer
**ADR reference:** `docs/adr/0042b-defer-reply-tool.md`
**Status:** Decision record — all four open questions resolved

---

## Context

ADR 0042 specifies the `DeferralManager` architecture and the `defer_processing` tool.
The architect left four prompt-design and tool-schema questions open for the AI designer.
This document resolves each question with a rationale, exact prompt language, and any
tool schema changes required.

---

## Q1 — Should re-processing turns be distinguished from normal turns in the system prompt?

### Recommendation: Yes — inject a structured prefix into the combined message text, not into the system prompt.

**Rationale.**

The system prompt is a static constant for the lifetime of the assistant session. It cannot
carry per-turn context about whether the current invocation is a re-entry. The right channel
for per-turn metadata is the message text that reaches the agent.

The architect's suggestion of `[Deferred re-processing — original message from T ago]` is
almost right but needs to be more specific to prevent two failure modes:

1. **Narration failure.** If the label reads like something the user said, the agent may
   quote it back or acknowledge it explicitly to the user ("I see you mentioned deferred
   re-processing..."). Wrapping it in a bracket-style stamp (which the existing timestamp
   format already establishes as system-level metadata) suppresses this.

2. **Missing context failure.** The agent needs to know: how long has elapsed, how many
   messages are in the batch, and that it must now commit to a reply (or use another
   deferral, subject to depth limits). Without elapsed time, the agent cannot apply the
   "is this still relevant?" judgment correctly.

**What the agent needs to know for re-processing:**
- This is a re-entry, not a spontaneous new message.
- How long has passed since the original deferral.
- That new messages may have arrived and are included in the batch below.
- That it should now reply unless there is a specific reason to defer again.

**What the agent must not do:**
- Mention the deferral mechanism to the user.
- Use the deferral metadata to narrate its own internal state.
- Treat the timestamp prefix as conversational content.

**Exact format for the injected prefix line** (to be prepended to the combined message text
assembled by `handle_batch()` before it reaches `handle()`):

```
[Re-processing — deferred {elapsed} ago | {n} message(s) in batch | depth {depth}/{max_depth}]
```

Examples at runtime:
```
[Re-processing — deferred 7 min ago | 1 message(s) in batch | depth 1/3]
```
```
[Re-processing — deferred 32 min ago | 3 message(s) in batch | depth 2/3]
```

`elapsed` should be expressed in human-readable form: "5 min ago", "1 h 20 min ago",
"3 h ago". Use `<1 min ago` if the timer fired before one minute had fully elapsed (e.g.,
after a process restart recovers a record that was already past its `fire_at`).

`{n}` is the count of messages in the `pending_messages` list at re-entry time.

`{depth}/{max_depth}` makes the remaining deferral budget visible to the model so it can
self-calibrate urgency.

**System prompt addition** (append to `_ASSISTANT_SYSTEM_PROMPT`):

```python
"A message may begin with a [Re-processing ...] prefix. This means you are re-entering "
"a conversation that you previously deferred. The prefix shows elapsed time and message "
"count — it is system metadata, not something the user wrote. Do not mention it or "
"explain it to the user. Treat the messages below the prefix as the current conversation "
"and respond normally. Defer again only if there is a concrete reason to wait further.\n"
```

This instruction is minimal (approximately 70 tokens) and solves the narration failure
without constraining the agent's response strategy.

**Implementation note for developer.**

The prefix injection belongs in `DeferralManager._fire_record()` (or equivalent) just
before calling the `reprocess_callback`. Construct the combined `IncomingMessage` with
its `text` field prepended with the prefix line followed by a newline, then the original
messages joined with newlines in arrival order. The prefix must be added at the
orchestration layer (DeferralManager / reprocess callback), not by `handle_batch()`,
because `handle_batch()` does not know whether the invocation is a re-processing pass or
a normal rapid-message batch.

**Before/after rationale.**
- Before: the agent has no way to distinguish a re-processing call from a user sending
  a new message after a gap. It may produce a reply that ignores why it waited.
- After: the agent knows elapsed time, batch size, and remaining deferral budget. It can
  make an informed "reply now vs. defer again" decision without any change to the core
  reasoning loop.

---

## Q2 — What `delay_minutes` range and guidance should the tool description carry?

### Recommendation: Keep 1–1440 as schema bounds; add scenario-anchored guidance in the description.

**Rationale.**

The schema bounds (ge=1, le=1440) are correct. Removing them would allow nonsensical
values (0 minutes, multi-day deferrals beyond a day) that the model should not be able
to emit. However, bounds alone do not tell the agent *which* value to choose.

The failure mode without guidance is over-deferral: the agent, uncertain of the right
delay, picks a round number (60, 120) that may be far longer than necessary. This leaves
users without responses for extended periods.

**Recommended default windows** (to embed in the tool description as concrete examples):

| Scenario | Recommended range | Reasoning |
|----------|------------------|-----------|
| User appears to be mid-thought (trailing "..." or short partial message) | 3–8 min | Longer than the 3s debounce but short enough to feel responsive |
| Waiting for user to provide information they said they would provide | 15–30 min | Covers a typical "let me look that up" interval |
| Scheduled or time-sensitive context needed (e.g., waiting for a meeting to end) | 30–90 min | Concrete situational delay |
| Next-day follow-up or "check back tomorrow" | 1440 min | Maximum allowed; use sparingly |

**Short delays (1–4 min) overlap semantically with the debounce mechanism** (which fires
at 3 seconds). However, they are architecturally distinct: debounce waits for rapid-fire
bursts; a 1–4 min deferral is appropriate when the agent has already seen a complete
message but expects the user to follow up shortly (e.g., "I'll send you the file in a
sec"). The overlap is acceptable — the agent should use its judgment.

**Updated `delay_minutes` field description** (replace the current field description):

```python
delay_minutes: int = Field(
    description=(
        "Minutes to wait before re-processing this conversation. "
        "Use 3–8 for partial messages where the user seems to be still typing. "
        "Use 15–30 when waiting for information the user said they would provide. "
        "Use 30–90 for situational delays (waiting for a specific event or time). "
        "Use 1440 only for explicit next-day scenarios. "
        "Prefer shorter delays — the conversation re-processes sooner and you can "
        "defer again if needed."
    ),
    ge=1,
    le=1440,
)
```

**Updated tool-level description** (replace the architect's draft with this revision):

```python
description=(
    "Defer re-processing of this conversation to a later time without sending any reply. "
    "Use when more context is expected (the user may continue writing), when the right "
    "moment to respond has not yet arrived, or when you need time to gather information. "
    "The conversation will be re-processed at the specified time with full history, "
    "including any messages that arrive in the meantime. "
    "Do not use this as a substitute for schedule_reply: schedule_reply composes a reply "
    "now and delivers it later; this tool postpones the reasoning pass itself. "
    "Do not call both defer_processing and schedule_reply in the same turn."
)
```

The last sentence addresses Q3 pre-emptively and is the most efficient place to put the
constraint because it is co-located with the tool definition itself.

**Before/after rationale.**
- Before: the description says "1–1440 minutes" with no guidance. The model has no basis
  for choosing a specific value and will default to round numbers (60, 120) regardless of
  context.
- After: four scenario anchors give the model a calibrated starting point. The "prefer
  shorter" heuristic reduces the average deferral duration and makes re-entry more
  responsive.

---

## Q3 — Should `schedule_reply` and `defer_processing` in the same turn be forbidden?

### Recommendation: Forbid at the prompt level; add a defensive runtime check at the tool level; do not enforce in `_route_response`.

**Rationale.**

The "quick acknowledgement + deferred full reply" edge case the architect raised is worth
examining:

> Edge case: agent wants to send "I'll get back to you" via schedule_reply AND defer the
> full reply.

This pattern is semantically broken. If the agent has thought about the conversation enough
to compose a scheduled acknowledgement, it has already reasoned about the message —
at which point `defer_processing` is the wrong tool. The correct behavior is:
1. Call `schedule_reply` with the acknowledgement text and a short delay (e.g., 2 minutes).
2. Do nothing else — no deferral needed because the agent has already committed to a reply.

Or alternatively:
1. Send an immediate reply ("I'll get back to you shortly").
2. Call `defer_processing` to trigger a full reasoning pass later.

Option 2 is valid and is an immediate-send followed by a deferral, not a
`schedule_reply + defer_processing` combination. The distinction matters:
`schedule_reply` enqueues text that has already been composed. Once the text is composed,
deferring the reasoning pass is contradictory.

**The ADR's fallback behavior** (Q3, edge case E4) is that deferral wins because
`defer_state.was_called` is checked first in `handle()`. This is the correct precedence
for safety (no reply is better than a wrong early reply), but it is not a license for
the agent to call both tools intentionally.

**Prompt-level instruction** (add to the `defer_processing` tool description, already
included in the Q2 revision above):
```
"Do not call both defer_processing and schedule_reply in the same turn."
```

This placement is preferable to a system prompt addition because:
- The constraint applies specifically to one tool's semantics, not to the agent's general
  behavior.
- Tool descriptions are injected only when the tool is active. The system prompt constant
  is always present. A same-turn-conflict rule in the system prompt wastes tokens on
  every cycle even when neither delivery tool is active.

**Runtime defensive check** (tool-closure level, not `_route_response`). In
`create_defer_processing_tool()`, the closure should accept a reference to
`ScheduleReplyState` and log a warning when both `was_called` flags are True:

```python
def create_defer_processing_tool(
    state: DeferReplyState,
    schedule_state: ScheduleReplyState | None = None,
) -> StructuredTool:
    def _defer_processing(delay_minutes: int, reason: str = "") -> str:
        if schedule_state is not None and schedule_state.was_called:
            log.warning(
                "defer_processing called in same turn as schedule_reply — "
                "deferral takes precedence; scheduled reply will be discarded."
            )
        ...
```

This warning is diagnostic, not a block. The agent proceeds with deferral (which is
correct precedence per the ADR). The log entry lets operators detect prompt-compliance
issues in production.

**Do not add enforcement logic to `_route_response`.** The precedence is already
handled by the early-return in `handle()` when `defer_state.was_called`. Adding a
check in `_route_response` would be redundant and would add branching to a hot path
that already handles three delivery modes correctly.

**Before/after rationale.**
- Before: no guidance exists. The model can emit both tools without any signal that this
  is wrong. `_route_response` silently discards the scheduled reply.
- After: the tool description explicitly prohibits co-invocation; the closure logs a
  warning when it happens anyway, enabling monitoring.

---

## Q4 — Should a `suppress_reply` tool exist for the "no reply needed" case?

### Recommendation: Yes — implement `suppress_reply` now, not deferred.

**Rationale.**

The architect's document defers `suppress_reply` to a future sprint on grounds of
scope creep. This is reasonable from an implementation complexity standpoint, but the
AI interaction design consequence of *not* having it is significant:

**Without `suppress_reply`**, the system prompt must instruct the agent to produce a
brief internal acknowledgement when no reply is warranted. This creates a guaranteed
false positive channel — every re-processing pass that concludes "no reply needed" will
still send text to the user. In the specific case of a deferred message where the user
has already been answered by another means (e.g., a follow-up arrived that resolved the
question), the agent is forced to send something, which is worse than silence.

**With `suppress_reply`**, the agent has three clean outcomes:
1. Reply now — produce text, `_route_response` sends it.
2. Reply later — call `schedule_reply`, `_route_response` enqueues it.
3. No reply — call `suppress_reply`, `handle()` skips delivery and memory update.

Outcome 3 without `suppress_reply` has no clean representation. The architect's
fallback is an acknowledgement text that `_route_response` sends. This is a
compromise that leaks internal state to the user.

**The implementation is genuinely small.** It parallels `DeferReplyState` exactly:

```python
@dataclass
class SuppressReplyState:
    was_called: bool = False

class SuppressReplyInput(BaseModel):
    reason: str = Field(
        default="",
        description=(
            "Brief internal note explaining why no reply is needed. "
            "Not sent to the user. Used for logging only."
        ),
    )

def create_suppress_reply_tool(state: SuppressReplyState) -> StructuredTool:
    def _suppress_reply(reason: str = "") -> str:
        state.was_called = True
        return "Reply suppressed. No message will be sent to the user."
    return StructuredTool.from_function(
        func=_suppress_reply,
        name="suppress_reply",
        description=(
            "Suppress the reply for this turn — send nothing to the user and skip "
            "memory update. Use only when you have determined that no reply is "
            "warranted (e.g., the question resolved itself, the user answered their "
            "own question in a follow-up). Do not use to avoid difficult questions "
            "or skip tasks — use it only when sending any reply would be worse than "
            "silence. Do not call in combination with schedule_reply or queue_reply."
        ),
        args_schema=SuppressReplyInput,
    )
```

`handle()` inspects `suppress_state.was_called` after the agent returns, before
`_route_response`, in the same early-return pattern as `defer_state.was_called`.

**Injection policy.** `suppress_reply` should be injected only during re-processing
passes, not on every turn. On normal turns, the agent has no business suppressing
replies — its job is to respond. On re-processing passes, suppression is a legitimate
outcome. The injection condition in `handle()`:

```python
if is_reprocessing and "suppress_reply" not in self._excluded_tools:
    active_tools.append(create_suppress_reply_tool(suppress_state))
```

`is_reprocessing` is a boolean flag passed by the `reprocess_callback` to `handle_batch()`
and forwarded to `handle()`. This limits `suppress_reply` to the one context where it is
semantically valid, preventing the agent from suppressing replies on normal turns.

**Memory behavior on suppression.** When `suppress_state.was_called` is True, `handle()`
returns without calling `session.memory_manager.update()`. This matches the deferral
behavior. The original messages are never persisted. When the next real message arrives,
the agent sees clean history. This is correct: a suppressed turn is as if the turn never
happened.

**Misuse mitigation.** The description explicitly states the tool is for "the question
resolved itself" cases only. The injection-only-on-reprocessing policy is the structural
guard: on normal turns the tool is not available, so the agent cannot misuse it.

**System prompt addition for suppress_reply** (conditional, included only when
`suppress_reply` is in `active_tools`; this is handled naturally because the tool
description carries the guidance). No addition to `_ASSISTANT_SYSTEM_PROMPT` is needed
beyond what the tool description provides — the guidance is tool-local.

**Before/after rationale.**
- Before: the "no reply needed" case forces the agent to produce text and send it to
  the user. A deferred re-processing pass that correctly concludes "this resolved itself"
  still generates a reply. This is a prompt-design dead end: no prompt instruction can
  cleanly express "produce text but make it empty" without risking the agent sending
  blank messages or narrating its own suppression.
- After: the agent has a named, documented tool for the silent-exit case. The outcome is
  clean, observable (logged via the `reason` field), and cannot fire on non-re-processing
  turns.

---

## Summary of changes required

### `_ASSISTANT_SYSTEM_PROMPT` additions

Append the following paragraph to the existing constant in `src/assistant/service.py`:

```python
"A message may begin with a [Re-processing ...] prefix. This means you are re-entering "
"a conversation that you previously deferred. The prefix shows elapsed time and message "
"count — it is system metadata, not something the user wrote. Do not mention it or "
"explain it to the user. Treat the messages below the prefix as the current conversation "
"and respond normally. Defer again only if there is a concrete reason to wait further.\n"
```

Token cost: approximately 70 tokens. This addition fires on every assistant-mode call
(not just re-processing turns). The trade-off is acceptable: without it, the agent will
occasionally narrate the `[Re-processing ...]` prefix to users on the first re-entry
before it learns the pattern from context.

If token budget is a concern, the operator may move this line into a per-contact prompt
or a system_prompt_file rather than the hardcoded constant. The base constant still
needs it as a default.

### `DeferProcessingInput` field changes

Replace the `delay_minutes` description with the scenario-anchored version from Q2.
Replace the tool-level description with the revised version from Q2 (which includes the
Q3 co-invocation prohibition).

### New tools to implement

| Tool | Module | When injected |
|------|--------|---------------|
| `suppress_reply` | `src/assistant/deferral.py` (same module as `defer_processing`) | Only during re-processing passes (`is_reprocessing=True`) |

### `handle()` changes (additions beyond what ADR 0042 Section 4 specifies)

1. Accept an `is_reprocessing: bool = False` parameter.
2. When `is_reprocessing` is True and `"suppress_reply" not in self._excluded_tools`,
   create and inject `create_suppress_reply_tool(suppress_state)`.
3. After agent returns, check `suppress_state.was_called` before `defer_state.was_called`
   (suppress is a stronger signal — it means no memory update either):

```python
if suppress_state.was_called:
    log.info("Agent suppressed reply for %s", msg.chat_id)
    return  # no delivery, no memory update

if defer_state.was_called:
    log.info("Agent deferred processing for %s", msg.chat_id)
    self._deferral_mgr.defer(msg, defer_state.delay_seconds, depth=depth)
    return  # no delivery, no memory update

# ... normal _route_response path ...
```

4. `create_defer_processing_tool()` should accept an optional `schedule_state:
   ScheduleReplyState | None = None` parameter to enable the co-invocation warning log.

### Reprocess callback change

The `_make_reprocess_callback()` closure in `AssistantService` should construct the
re-processing prefix string and prepend it to the combined message text before passing
to `handle_batch()`. The prefix format is:

```
[Re-processing — deferred {elapsed} ago | {n} message(s) in batch | depth {depth}/{max_depth}]\n
```

`is_reprocessing=True` must be passed through from the callback all the way to `handle()`.
The `handle_batch()` signature should accept an optional `is_reprocessing: bool = False`
and forward it to `handle()`.

---

## Token budget impact of all additions

| Addition | Tokens | Fires on |
|----------|--------|----------|
| System prompt paragraph (Q1) | ~70 | Every assistant-mode call |
| `defer_processing` description update (Q2 + Q3) | ~+25 net vs. architect's draft | When `defer_processing` is active |
| `suppress_reply` description (Q4) | ~50 | When `suppress_reply` is active (re-processing turns only) |

The system prompt addition (+70 tokens) is the only always-on cost. Given that
`_ASSISTANT_SYSTEM_PROMPT` is currently approximately 310 tokens, this is a 23%
increase to the base prompt. This is within budget — the assistant mode system prompt
is deliberately lean. The alternative (narration failure on every first re-entry) costs
more in user trust than 70 tokens costs in latency.
