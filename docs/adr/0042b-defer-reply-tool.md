# ADR 0042 — Deferred Message Processing (`defer_processing` Tool)

**Date:** 2026-03-03
**Status:** Proposed
**Deciders:** architect, ai_designer, developer

---

## Context

The assistant currently dispatches a reply for every message it processes. Two delivery
patterns already exist:

| Tool | What the agent composes | When delivery happens |
|------|-------------------------|-----------------------|
| `schedule_reply` | Text composed now | Channel send at wall-clock T |
| `queue_reply` | Text composed now | Channel send after tail of queue |

Both patterns share a key property: **reasoning happens immediately**. The agent reads
the message, thinks, composes a reply, and only the delivery is deferred.

A third pattern is requested: **defer the reasoning pass itself**. The agent reads a
message, decides the situation calls for waiting (more information may arrive, context
may resolve itself, the right time to respond has not yet come) and returns with no
reply. When a configurable timer fires, the agent re-enters with a fresh context window
that includes every message that arrived between the original deferral and the re-entry.

This is architecturally distinct from debounce (which waits for a rapid-fire burst to
end before the first agent call) and from quiet-hours deferral (which delays channel
delivery of an already-composed reply). Both of those operate below the reasoning layer.
Deferred processing operates above it: the agent makes a deliberate, tool-mediated
decision to postpone its own reasoning.

---

## Requirements (restated)

1. The agent expresses deferral via a tool call, not via a sentinel return value.
2. After tool invocation the handler sends no reply to the channel.
3. Any messages arriving for the same `(channel, chat_id)` before the timer fires
   are coalesced: when re-processing triggers, `handle_batch()` is called with the
   deferred original plus all subsequent arrivals.
4. Re-processing uses the full conversation memory at the moment of re-entry (fresh
   context), not a snapshot captured at deferral time.
5. After re-processing the agent may decide no reply is needed; that is a normal
   outcome.
6. If the agent defers again during a deferred re-entry, a new timer is set (bounded
   to prevent infinite deferral chains).
7. Deferred state survives a process restart (persisted to disk).
8. The feature is opt-out via `excluded_tools`.

---

## Options Considered

### Option A — New `defer_processing` tool + sentinel from `handle()` + timer in the scheduler

The tool sets a per-call flag. `handle()` inspects the flag after the agent returns and,
if set, skips delivery and calls `scheduler.defer_processing(channel, chat_id, fire_at)`.
The `MessageScheduler` background thread fires `handler.handle_batch()` at the right
time, passing a synthetic `IncomingMessage` assembled from accumulated real messages.

**Pros:**
- Reuses the scheduler's existing dispatch loop, persistence, and backoff infrastructure.
- Single new concept: a `DeferredProcessing` record alongside `ScheduledMessage`.
- `MessageBuffer` coalescing happens naturally: new messages continue to flow through
  `MessageBuffer.add()` normally; the deferred manager collects them separately.

**Cons:**
- The scheduler gains a dependency on `MessageHandler`, creating a circular reference
  (`handler` -> `scheduler` -> `handler`). Must be resolved with a callback.
- The scheduler's dispatch loop currently only calls `channel.send()`; adding a
  `handler.handle_batch()` call path broadens its responsibility.

### Option B — Extend the scheduler with a "re-process" message type

Add a second queue type inside `MessageScheduler`: `ReprocessRecord`. When due, the
dispatch loop calls a registered `reprocess_callback(channel, chat_id, messages)` rather
than `channel.send()`.

**Pros:**
- No new component; everything lives in the scheduler file.

**Cons:**
- The scheduler module grows significantly; its single responsibility (deliver composed
  text to a channel) is violated. The existing audit notes in ADR 0041 called out keeping
  scheduler scope narrow.
- The callback signature is very similar to Option A with more coupling hidden inside the
  scheduler class.

### Option C — New dedicated `DeferralManager` component

A standalone `DeferralManager` owns its own `dict[str, DeferredRecord]`, its own
background timer thread, its own persistence file, and calls back into `MessageHandler`.
It is injected into `MessageHandler` as an optional dependency, parallel to
`MessageScheduler`.

**Pros:**
- Single responsibility per component maintained.
- No changes to `MessageScheduler` internals.
- The new component is fully testable in isolation.
- The circular-reference concern is resolved cleanly: `DeferralManager` holds a
  callback, not a reference to `MessageHandler`.

**Cons:**
- New file + new class to navigate; more surface area than A.
- Needs its own persistence path and shutdown hook in `AssistantService`.

---

## Decision

**Option C — New `DeferralManager` component** is selected.

The `DeferralManager` has a single, crisp responsibility: track which chats have a
pending deferred re-processing pass, accumulate any messages that arrive in the
meantime, and fire the re-processing callback when the timer expires. Keeping this
out of `MessageScheduler` preserves the scheduler's delivery-only mandate and avoids
inflating a module that already handles quiet-hours policy, retry backoff, and queue
persistence.

The circular-reference concern is eliminated by injecting a `reprocess_callback`
at construction time rather than holding a `MessageHandler` reference.

---

## Design

### 1. Data Structures

```python
# src/assistant/deferral.py

@dataclass
class DeferredRecord:
    id: str                       # UUID
    channel: str
    chat_id: str
    fire_at: float                # wall-clock time.time()
    created_at: float
    # Accumulated messages waiting for re-processing.
    # Each item is a dict of IncomingMessage fields for JSON-serialisability.
    pending_messages: list[dict[str, Any]] = field(default_factory=list)
    # Guards against infinite deferral chains.
    deferral_depth: int = 0
    status: str = "pending"       # pending | firing | cancelled

    def to_dict(self) -> dict[str, Any]: ...
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DeferredRecord: ...
```

The `pending_messages` list carries every `IncomingMessage` that arrived between the
deferral decision and the re-processing trigger. The first message is always the one
that triggered the deferral; subsequent messages are accumulated by
`DeferralManager.add_message()`.

### 2. DeferralManager

```python
# src/assistant/deferral.py

class DeferralManager:
    """Tracks deferred re-processing passes for (channel, chat_id) pairs.

    Args:
        persist_path: Path for the JSON persistence file.
        reprocess_callback: Callable[list[IncomingMessage], Channel] -> None.
            Called on the background thread when a deferred timer fires.
        channels: Mapping of channel name to Channel instance (for callback).
        max_depth: Maximum number of consecutive deferrals allowed (default 3).
        check_interval: How often (seconds) the background thread wakes to
            check for due records (default 10.0).
    """

    def __init__(
        self,
        persist_path: Path,
        reprocess_callback: Callable[[list[IncomingMessage], Channel], None],
        channels: dict[str, Channel],
        max_depth: int = 3,
        check_interval: float = 10.0,
    ) -> None: ...

    def defer(
        self,
        msg: IncomingMessage,
        delay_seconds: float,
        depth: int = 0,
    ) -> str:
        """Register a deferred re-processing pass. Returns the record ID.

        If a pending record already exists for (channel, chat_id), the existing
        timer is replaced with a new one (the later fire_at wins) and *msg* is
        appended to its pending_messages list.
        """

    def add_message(self, msg: IncomingMessage) -> bool:
        """Append *msg* to any pending deferred record for its session key.

        Returns True if the message was appended (a deferred record is pending
        for this chat), False otherwise.  Callers use this return value to decide
        whether to skip normal MessageBuffer dispatch.
        """

    def cancel(self, session_key: str) -> bool:
        """Cancel any pending deferred record for *session_key*."""

    def start(self) -> None: ...
    def stop(self) -> None: ...
    def save(self) -> None: ...
```

**Key invariant:** at most one `DeferredRecord` per `(channel, chat_id)` pair is
ever in `pending` status. A second `defer()` call for the same chat merges into the
existing record rather than creating a second timer.

**Re-processing trigger:** the background thread calls
`reprocess_callback(messages, channel)` and marks the record as `firing`, then
removes it after the callback completes. If the callback raises, the record reverts
to `pending` with a 30-second retry backoff (matches `_BACKOFF_SECONDS[0]` in the
scheduler for consistency).

### 3. `defer_processing` Tool

```python
# src/assistant/deferral.py  (tool factory, same module as DeferralManager)

@dataclass
class DeferReplyState:
    """Mutable per-call state set by the defer_processing tool closure."""
    was_called: bool = False
    delay_seconds: float = 0.0

class DeferProcessingInput(BaseModel):
    delay_minutes: int = Field(
        description="Minutes to wait before re-processing this conversation.",
        ge=1,
        le=1440,
    )
    reason: str = Field(
        default="",
        description=(
            "Brief internal note explaining why processing is deferred. "
            "Not sent to the user. Used for logging only."
        ),
    )

def create_defer_processing_tool(state: DeferReplyState) -> StructuredTool:
    """Return a StructuredTool whose closure captures *state*.

    The tool does NOT contact the channel. It sets state.was_called so
    handle() can skip delivery and register the deferral with DeferralManager.
    """
```

The `reason` field is intentional: it gives the agent a place to express its
reasoning (e.g., "waiting for more context from the user before formulating a plan")
without the text reaching the channel, and it appears in the debug log.

**Tool description guidance (to be confirmed with ai_designer):**

```
"Defer processing of this conversation to a later time without sending any reply.
Use this when more context is expected (the user may continue typing), when the
right moment to respond has not yet arrived, or when you need time to gather
information. The conversation will be re-processed at the specified time with full
history including any messages that arrive in the meantime. Do not use this as an
alternative to schedule_reply — schedule_reply composes a reply now and delivers
it later; this tool postpones the reasoning pass itself."
```

### 4. Changes to `MessageHandler.handle()`

```python
# src/assistant/handler.py  (modified)

def handle(self, msg: IncomingMessage, channel: Channel) -> None:
    session = self._session_mgr.get_or_create(msg)
    with session.lock:
        # ... guardrails, context prep (unchanged) ...

        defer_state = DeferReplyState()
        active_tools: list[Any] = list(self._active_tools)

        if self._deferral_mgr and "defer_processing" not in self._excluded_tools:
            depth = self._deferral_mgr.current_depth(msg.session_key)
            if depth < self._deferral_mgr.max_depth:
                active_tools.append(create_defer_processing_tool(defer_state))

        # ... inject schedule/edit/queue tools (unchanged) ...

        response, turn_loaded_tools = self._run_agent(...)

        # --- NEW: handle deferral before routing ---
        if defer_state.was_called:
            log.info(
                "Agent deferred processing for %s by %.0fs",
                msg.chat_id, defer_state.delay_seconds,
            )
            depth = self._deferral_mgr.current_depth(msg.session_key)
            self._deferral_mgr.defer(msg, defer_state.delay_seconds, depth=depth)
            # No delivery; no memory update for this turn.
            return

        # ... _route_response and memory update (unchanged) ...
```

**Memory note:** when the agent defers, the incoming message is NOT yet added to
conversation memory. Memory is updated only after a reply is actually sent or
scheduled. This ensures that when re-processing fires, `prepare_context()` loads
a clean history and the full deferred conversation is presented as the current turn
via `handle_batch()`, following the existing pattern.

This is a deliberate design choice: if memory were updated at deferral time, the
re-processing agent would see a partial "I deferred this" non-reply embedded in
the conversation history, which would confuse it.

### 5. Coalescing with MessageBuffer

The `MessageBuffer` currently accumulates rapid-fire messages and dispatches them
as a batch. Deferral operates at a longer timescale (minutes, not seconds). The two
mechanisms must not conflict.

**Rule:** when `MessageBuffer._flush()` submits a batch to the executor, the first
thing the executor does is call `handler.handle_batch()`. Before `handle_batch()`
runs the agent, it checks whether a deferred record is pending for that session:

```python
# src/assistant/handler.py

def handle_batch(self, messages: list[IncomingMessage], channel: Channel) -> None:
    if not messages:
        return

    primary = messages[0]
    # If a deferred record is pending, append these messages to it instead
    # of processing them immediately.
    if self._deferral_mgr and self._deferral_mgr.add_message_batch(messages):
        log.info(
            "Buffered %d message(s) for deferred session %s",
            len(messages), primary.session_key,
        )
        return

    # Normal path: combine and process immediately.
    if len(messages) == 1:
        self.handle(messages[0], channel)
        return
    # ... existing coalescence logic ...
```

`DeferralManager.add_message_batch(messages)` appends all messages to the pending
record and returns `True` if a record exists, `False` otherwise. The batch is
delivered as `list[IncomingMessage]` so ordering is preserved.

**Ordering guarantee:** `MessageBuffer` appends messages in arrival order. The
deferred record's `pending_messages` list also preserves arrival order. When
re-processing fires, `handle_batch()` is called with `[original_deferred_msg] +
accumulated_messages` in arrival order.

### 6. Re-processing Trigger

The `DeferralManager` background thread fires `reprocess_callback(messages, channel)`.
The callback is a closure created in `AssistantService.__init__()`:

```python
def _make_reprocess_callback(
    self,
    handler: MessageHandler,
    channels_map: dict[str, Channel],
) -> Callable[[list[IncomingMessage], Channel], None]:
    def _callback(messages: list[IncomingMessage], channel: Channel) -> None:
        self._executor.submit(handler.handle_batch, messages, channel)
    return _callback
```

Submitting to the executor rather than calling `handle_batch` directly keeps
re-processing on the same `ThreadPoolExecutor` as normal messages, so per-chat
concurrency is governed by the same `session.lock` that serializes all other turns.

### 7. Repeated Deferral

Each `DeferredRecord` carries a `deferral_depth` counter. When re-processing fires
and the agent defers again, `handle()` passes `depth + 1` to `deferral_mgr.defer()`.
The tool is only injected when `depth < max_depth` (default 3). At depth 3, the tool
is omitted from `active_tools`; the agent cannot defer and must reply or use another
mechanism (`schedule_reply`, etc.).

The `max_depth` is configurable via `services.assistant.deferral.max_depth`.

### 8. "No Reply Needed" Case

When re-processing fires and the agent concludes no reply is warranted, it simply
does not call any delivery tool. `handle()` falls through to `_route_response()`,
which will call `channel.send()` with the LLM's text response.

For the agent to send nothing, it must call `defer_processing` (another deferral) or
return an explicit empty/no-op response that `_route_response` interprets as silent.

A simpler approach: add a `suppress_reply` tool that sets a flag, causing
`_route_response` to skip the send step and return without memory update. This is
cleaner than expecting the agent to produce an empty string. However, introducing a
second new tool in this ADR would scope-creep the feature. The recommended approach
for the "no reply needed" case is:

- The agent produces a brief internal note (e.g., "The situation has resolved
  itself — no reply needed.").
- `_route_response` sends it.
- The system prompt instructs the agent that in re-processing contexts, a very brief
  acknowledgement is acceptable. The AI designer should specify exact prompt language.

If "truly silent exit" is required in a future sprint, a `suppress_reply` tool can
be added alongside `defer_processing` without architectural changes.

### 9. Persistence

`DeferralManager` persists its records to `data/assistant/deferrals.json` using the
same atomic-write helper used by `MessageScheduler` (`src/utils/atomic_write.py`).

On restart, `DeferralManager._load()` reads the file. Records whose `fire_at` is in
the past are immediately eligible for re-processing (same "recovered in-flight"
pattern as `MessageScheduler._load()`). Records in `firing` state are reset to
`pending` (at-least-once re-processing semantics).

### 10. Configuration

New config keys under `services.assistant.deferral`:

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `enabled` | bool | `true` | Enable/disable the entire deferral feature |
| `max_depth` | int | `3` | Max consecutive deferrals per chat |
| `check_interval` | float | `10.0` | Seconds between timer checks |
| `stale_threshold` | float | `7200.0` | Seconds past `fire_at` after which a pending record expires |

The tool can also be excluded per-session via `excluded_tools: [defer_processing]`.

---

## Sequence Diagram (text)

```
User sends "Hi"
    --> Channel.poll()
    --> MessageBuffer.add(msg, channel)
    --> [debounce timer: 3s fires]
    --> executor.submit(handle_batch, [msg], channel)

handle_batch checks DeferralManager.add_message_batch([msg])
    --> no pending record -> False
    --> falls through to handle(msg, channel)

handle() acquires session.lock
    --> run_agent() [agent decides to defer]
    --> agent calls defer_processing(delay_minutes=5)
    --> DeferReplyState.was_called = True
    --> agent returns (response string ignored)

handle() inspects defer_state.was_called == True
    --> deferral_mgr.defer(msg, delay_seconds=300, depth=0)
    --> DeferredRecord stored in memory + persisted to deferrals.json
    --> handle() returns WITHOUT calling channel.send()

User sends "Actually are you there?" (2 minutes later)
    --> Channel.poll()
    --> MessageBuffer.add(msg2, channel)
    --> [debounce timer: 3s fires]
    --> executor.submit(handle_batch, [msg2], channel)

handle_batch checks DeferralManager.add_message_batch([msg2])
    --> pending record found for session_key -> msg2 appended -> True
    --> handle_batch returns WITHOUT calling handle()

[5 minutes after deferral]
DeferralManager background thread wakes
    --> DeferredRecord.fire_at <= now
    --> marks record as "firing"
    --> calls reprocess_callback([original_msg, msg2], channel)
    --> executor.submit(handle_batch, [original_msg, msg2], channel)

handle_batch checks DeferralManager.add_message_batch([original_msg, msg2])
    --> no pending record (was removed) -> False
    --> falls through to handle_batch coalescence

handle_batch combines texts -> handle(combined_msg, channel)
    --> run_agent() [agent processes both messages with fresh context]
    --> agent replies: "Hi! I'm here. What's up?"
    --> _route_response() -> channel.send()
    --> memory updated with combined turn
```

---

## Files to Create

| File | Purpose |
|------|---------|
| `src/assistant/deferral.py` | `DeferredRecord`, `DeferReplyState`, `DeferralManager`, `create_defer_processing_tool()`, `DeferProcessingInput` |

## Files to Modify

| File | Change |
|------|--------|
| `src/assistant/handler.py` | Import `DeferralManager`, `DeferReplyState`, `create_defer_processing_tool`; add `deferral_mgr` optional parameter to `__init__`; inject tool and inspect `defer_state` in `handle()`; add `add_message_batch` check to `handle_batch()` |
| `src/assistant/service.py` | Construct `DeferralManager` with persist path and reprocess callback; pass it to `MessageHandler`; call `deferral_mgr.start()` / `stop()` / `save()` alongside scheduler |
| `src/config.py` | Add `deferral` sub-section to the `services.assistant` config block (optional; may use `dict.get()` defaults only) |
| `src/assistant/scheduler.py` | No functional changes; `_DEFAULT_EXCLUDED` does not need updating (tool is guarded in handler) |
| `docs/CONFIGURATION.md` | Document new `services.assistant.deferral` keys |
| `CLAUDE.md` | Add `defer_processing` to the message management tools bullet in the Assistant Mode section |

---

## Edge Cases and Failure Modes

**E1 — Session eviction while a record is pending.**
The `ChatSession` for the deferred chat may be evicted from `ChatSessionManager` before
the timer fires. This is safe: `get_or_create()` recreates the session from persisted
memory when `handle_batch()` is called by the re-processing callback. Memory is
serialised to disk by the eviction path, so no history is lost.

**E2 — Channel goes offline between deferral and re-processing.**
The re-processing callback submits to the executor, which calls `channel.send()` via
`_route_response`. If the channel is not ready, `channel.send()` returns
`SendResult(ok=False)`. The handler logs a warning and proceeds with memory update
(at-least-once memory semantics, same as the normal path). The record is removed from
`DeferralManager` after the callback regardless of channel success.

**E3 — Process restart mid-deferral.**
`DeferralManager._load()` restores records from disk. Records with `fire_at` in the
past trigger immediate re-processing. This is correct: the message was deferred, the
process restarted, and now the user should get a reply as soon as possible.

**E4 — Agent calls `schedule_reply` and `defer_processing` in the same turn.**
Both states (`ScheduleReplyState` and `DeferReplyState`) can be set simultaneously.
The deferral check in `handle()` runs first. If `defer_state.was_called`, the handler
returns immediately without routing. The `ScheduleReplyState` is discarded. The agent
should not call both; the tool description should warn against it. An additional guard
in the tool closure may log a warning if both are set.

**E5 — Infinite deferral.**
Bounded by `max_depth` (default 3). At depth 3, `defer_processing` is not injected
into `active_tools`. The agent must produce a reply.

**E6 — `DeferralManager` background thread crash.**
The thread is a daemon. If it throws an unhandled exception, `_dispatch_loop` catches
it, logs it at ERROR, and sleeps before retrying (identical pattern to
`MessageScheduler._dispatch_loop`).

**E7 — `handle_batch` called on a session that has a pending deferral.**
`add_message_batch()` appends and returns `True`, suppressing the immediate processing.
This is the correct coalescing behaviour.

**E8 — Concurrent `defer()` and `add_message()` calls.**
Both are guarded by `DeferralManager._lock` (`threading.Lock`). The invariant of at
most one pending record per `session_key` is maintained under lock.

---

## Consequences

**Positive:**
- Reasoning deferral is agent-controlled and explicit, not a pipeline-level heuristic.
- Coalescing with `MessageBuffer`'s debounce is complementary, not duplicative.
- `MessageScheduler` scope is unchanged.
- Persistence follows the established pattern (atomic JSON, at-least-once semantics).
- The feature is fully opt-out.

**Negative / Risks:**
- A new background thread is introduced (`deferral-dispatch`). Total background thread
  count increases by one.
- Memory is not updated at deferral time. In the unusual case where the process crashes
  between deferral and re-processing, the deferred message is replayed from the
  persistence file but conversation memory does not reflect the original intent to
  defer. This is acceptable: the re-processing pass will see clean history and produce
  a natural reply.
- The ai_designer must provide prompt language that accurately describes when to use
  `defer_processing` versus `schedule_reply` versus nothing. Without this, the model
  may misuse the tool.

---

## Open Questions for AI Designer

1. Should the system prompt distinguish re-processing turns (the agent entering due
   to a deferred timer) from normal turns? If so, how? A possible approach: inject
   a prefix line such as `[Deferred re-processing — original message from T ago]`
   into the combined message text.

2. What is the recommended `delay_minutes` range? The tool schema currently allows
   1–1440. Should there be a recommended default in the description (e.g., "typically
   5–60 minutes")?

3. Should the agent be instructed never to call `schedule_reply` and
   `defer_processing` in the same turn, or should one silently take precedence?

4. Should the "no reply needed" case be handled by a `suppress_reply` tool, or is
   producing a brief internal acknowledgement acceptable as the default?
