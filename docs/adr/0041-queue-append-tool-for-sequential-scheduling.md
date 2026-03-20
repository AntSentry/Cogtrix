# ADR-0041: Queue-Append Tool for Sequential Scheduled Message Delivery

**Status:** Accepted
**Date:** 2026-03-03
**Branch:** feature/32-separate-models-from-providers

---

## Context

Users report that assistant mode sometimes enqueues scheduled messages in
non-sequential order. The root cause is that `schedule_reply` accepts a
`delay_minutes` value that the LLM computes relative to `time.now()`. When an
agent is asked to schedule multiple messages for different contacts, or when a
single contact receives a burst of messages with individually specified delays,
the LLM has no awareness of the queue's current tail position. It cannot easily
compute "N minutes after the last item in the queue" without first calling
`list_scheduled_messages`, parsing the output, extracting the latest `send_at`
timestamp, and deriving an offset — a multi-step process that is error-prone
and adds unnecessary tool-call overhead.

Two remediation options were evaluated.

---

## Options Considered

### Option A — New dedicated tool: `queue_reply`

A new `StructuredTool` named `queue_reply` (or `append_to_queue`) is added
alongside `schedule_reply`. Its single responsibility is "place this message
after the last pending message in the queue for this chat, with an optional
extra gap." The implementation computes `send_at` by reading the queue tail
inside the scheduler under the existing lock, so the LLM never needs to reason
about absolute timestamps.

**Parameters:**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `text` | `str` | yes | Message text to deliver |
| `gap_minutes` | `int` | no, default 0 | Extra delay after the queue tail (0 = immediately after) |

`gap_minutes` is bounded `[0, 1440]`. A gap of 0 means "as soon as the last
queued message is sent" — effectively a sequential append with no added slack.
A positive value gives the LLM a simple knob for expressing "wait another hour
after the previous one."

**Scheduler change:** A new `schedule_after_last` method is added to
`MessageScheduler`:

```
def schedule_after_last(
    self,
    channel: str,
    chat_id: str,
    text: str,
    gap_seconds: float = 0.0,
    recipient: str | None = None,
) -> tuple[str, float]:
    """Enqueue after the latest pending message for (channel, chat_id).

    Returns (message_id, resolved_send_at).
    """
```

Inside `schedule_after_last`, under `self._lock`, the method scans
`self._queue` for the maximum `send_at` among `pending` messages matching the
same `(channel, chat_id)` pair. If the queue is empty for that chat, it falls
back to `time.time()` (immediate). It then adds `gap_seconds` and delegates to
the existing `ScheduledMessage` construction path. The entire read-then-write
is atomic under the lock, preventing races from parallel tool execution.

**Handler change:** `_route_response` gains a parallel `append_state`
similar to `schedule_state`. The tool closure captures `append_state` and calls
`scheduler.schedule_after_last` in the post-agent routing step.

### Option B — Extend existing `schedule_reply` with optional parameters

`schedule_reply` gains two new optional fields:

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `delay_minutes` | `int` | required | Minutes from now (existing) |
| `after_last` | `bool` | `False` | Ignore `delay_minutes`, place after queue tail |
| `gap_after_last` | `int` | `0` | Extra gap after tail (only when `after_last=True`) |

When `after_last=True`, `delay_minutes` is ignored (or becomes the gap).

---

## Decision

**Option A is adopted.** The new tool is named `queue_reply`.

### Rationale

**1. LLM tool-use reliability**

LLMs reliably use single-purpose tools with a small, flat schema. `schedule_reply`
currently has two required fields (`text`, `delay_minutes`) and a clear single
contract. Adding mutually exclusive boolean mode-switches (`after_last`,
`gap_after_last`) creates a schema with implicit conditional validity — a known
source of LLM mis-invocation. Models that have already learned `schedule_reply`
semantics from tool descriptions or in-context examples will be confused by the
new parameters appearing alongside the old ones.

A new tool named `queue_reply` carries its intent in its name. The LLM selects
`schedule_reply` when it has a specific absolute delivery time in mind, and
`queue_reply` when it wants sequential ordering. This is a clear, learnable
distinction.

**2. Queue ordering guarantees**

The core bug is that the LLM computes `delay_minutes` without knowing the
queue tail. Option A fixes this structurally: the tail lookup and the enqueue
are a single atomic scheduler operation. Even when parallel tool execution fires
multiple `queue_reply` calls in the same turn, the `schedule_after_last` method
holds `self._lock` across the read-then-write, so each call sees the tail
updated by the previous one. This guarantees FIFO ordering regardless of call
ordering. Option B delegates the same burden back to the LLM unless `after_last`
is always set — but then `delay_minutes` becomes a dead field, which is worse
than a separate tool.

**3. Quiet-hours interaction**

The `_dispatch_loop` already handles quiet-hours deferral at dispatch time by
rewriting `send_at` for messages that arrive during the quiet window. Because
`queue_reply` anchors to the existing queue tail (which may itself have been
deferred), the appended message will naturally sit after the deferred message.
No special quiet-hours handling is needed in `schedule_after_last` beyond what
the dispatcher already does. The same would be true for Option B.

**4. Impact on existing tool descriptions and system prompt**

Under Option A, the existing `schedule_reply` description and the system-prompt
paragraph that references it are unchanged. A single new sentence is added to
`_ASSISTANT_SYSTEM_PROMPT`:

```
"If a queue_reply tool is available, use it to add a message after all "
"currently pending messages for the same contact, with an optional extra gap."
```

This additive change leaves all existing LLM priors intact. Under Option B, the
`schedule_reply` description must be rewritten to explain the new branching
semantics, which invalidates any prior fine-tuning or in-context learning.

**5. Does the LLM need queue state to use the tool?**

With `queue_reply`, the LLM does not need to inspect the queue at all — it just
supplies text and an optional gap. The scheduler resolves the tail position
internally. This is the correct information locality: queue metadata lives in
the scheduler, not in the LLM's context.

**6. Idempotency and per-turn one-shot guard**

Like `schedule_reply`, `queue_reply` should use the same closure-local
`threading.Lock` + `was_called` idempotency guard (`QueueReplyState` dataclass)
to prevent double-scheduling under parallel tool execution.

---

## Design Specification

### New dataclass: `QueueReplyState`

Location: `Cogtrix/src/assistant/scheduler.py`

```python
@dataclass
class QueueReplyState:
    was_called: bool = False
    queued_text: str = ""
    gap_minutes: int = 0
```

### New Pydantic schema: `QueueReplyInput`

Location: `src/assistant/scheduler.py`

```python
class QueueReplyInput(BaseModel):
    text: str = Field(description="The reply message to add to the delivery queue")
    gap_minutes: int = Field(
        default=0,
        ge=0,
        le=1440,
        description=(
            "Extra delay in minutes after the last currently pending message "
            "for this contact. 0 means deliver immediately after the previous "
            "queued message. Use a positive value for additional slack "
            "(e.g., 60 for an extra hour between messages)."
        ),
    )
```

### New scheduler method: `schedule_after_last`

Location: `MessageScheduler` in `src/assistant/scheduler.py`

Signature:
```
def schedule_after_last(
    self,
    channel: str,
    chat_id: str,
    text: str,
    gap_seconds: float = 0.0,
    recipient: str | None = None,
) -> str:
    """Enqueue message after the latest pending message for this chat.

    Computes send_at as max(pending send_at for chat) + gap_seconds,
    or time.time() + gap_seconds if no pending messages exist.
    The read-then-write is atomic under self._lock.
    Returns the new message ID.
    """
```

The body must hold `self._lock` for the entire tail-lookup and message
construction, then release it before calling `self.save()` (which acquires
the lock internally). Correct structure:

```
with self._lock:
    tail = max(
        (m.send_at for m in self._queue.values()
         if m.status == "pending"
         and m.channel == channel
         and m.chat_id == chat_id),
        default=time.time(),
    )
    send_at = tail + gap_seconds
    msg = ScheduledMessage(
        id=str(uuid.uuid4()),
        channel=channel,
        chat_id=chat_id,
        text=text,
        send_at=send_at,
        created_at=time.time(),
        recipient=recipient,
    )
    self._queue[msg.id] = msg
self.save()
return msg.id
```

This is intentionally different from `schedule()`, which does not inspect the
existing queue and is therefore not a suitable base for this operation.

### New tool factory: `create_queue_reply_tool`

Location: `src/assistant/scheduler.py`

```python
def create_queue_reply_tool(state: QueueReplyState) -> StructuredTool:
    ...
    def _queue_reply(text: str, gap_minutes: int = 0) -> str:
        with _lock:
            if state.was_called:
                return "A message is already queued for this turn. Only one queue_reply per turn."
            state.was_called = True
            state.queued_text = text
            state.gap_minutes = gap_minutes
        return (
            f"Message added to the delivery queue "
            f"({'immediately after previous' if gap_minutes == 0 else f'{gap_minutes} min after previous'}). "
            "Do not repeat the message — it will be sent automatically."
        )
    return StructuredTool.from_function(
        func=_queue_reply,
        name="queue_reply",
        description=(
            "Add a reply to the end of the delivery queue for this contact. "
            "The message will be sent after all currently pending messages for this chat. "
            "Use gap_minutes to add extra delay after the previous queued message. "
            "Use this instead of schedule_reply when you want messages sent in order "
            "without computing absolute times."
        ),
        args_schema=QueueReplyInput,
    )
```

### Handler changes: `src/assistant/handler.py`

1. Import `QueueReplyState`, `create_queue_reply_tool` from `scheduler`.
2. In `handle()`, create `queue_state = QueueReplyState()` and append
   `create_queue_reply_tool(queue_state)` to `active_tools` when
   `self._scheduler is not None` and `"queue_reply" not in self._excluded_tools`.
3. In `_route_response()`, after the `schedule_state` branch, add a
   `queue_state` branch that calls `self._scheduler.schedule_after_last(...)`.
   The two branches are independent and can both fire in the same turn.

### System prompt addition: `src/assistant/service.py`

Append to `_ASSISTANT_SYSTEM_PROMPT`:

```
"If a queue_reply tool is available, use it to add messages in sequence "
"without computing absolute delivery times. It automatically places each "
"message after the last one already queued for the same contact. "
"Use schedule_reply when you need delivery at a specific time; use queue_reply "
"when order matters but the exact time does not.\n"
```

### Export list

`QueueReplyState` and `create_queue_reply_tool` must be added to
`src/assistant/handler.py`'s import block (they are already defined in the same
`scheduler.py` module alongside `ScheduleReplyState` and `create_schedule_reply_tool`).

---

## Consequences

**Positive:**
- The LLM no longer needs to call `list_scheduled_messages` to sequence
  messages correctly; queue ordering is enforced structurally.
- `schedule_reply` semantics remain unchanged; no regression risk for existing
  behaviour.
- The FIFO guarantee is lock-atomic and does not depend on LLM reasoning about
  timestamps.
- The tool description is short and unambiguous — low risk of LLM
  misinterpretation.

**Negative / trade-offs:**
- One additional tool is added to the active set when a scheduler is present,
  increasing the tool description token cost by approximately 60-80 tokens per
  call. This is acceptable given the alternative (multi-step `list_scheduled`
  lookups the LLM was already incurring).
- The scheduler grows a second enqueue path (`schedule_after_last`). This path
  must be kept in sync with any future changes to `ScheduledMessage` field
  layout.
- The one-tool-per-turn idempotency guard (matching `schedule_reply`) limits
  `queue_reply` to one invocation per agent turn. Multi-message batching in a
  single turn is not supported. This is a deliberate constraint: if the LLM
  needs to queue three messages, it should make three separate user turns or use
  `edit_scheduled_message` to adjust previously queued messages.

---

## Files Affected

- `Cogtrix/src/assistant/scheduler.py` — add `QueueReplyState`, `QueueReplyInput`, `schedule_after_last`, `create_queue_reply_tool`
- `Cogtrix/src/assistant/handler.py` — import new symbols, wire tool and state into `handle()` and `_route_response()`
- `Cogtrix/src/assistant/service.py` — extend `_ASSISTANT_SYSTEM_PROMPT`
