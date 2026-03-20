# ADR 0031: Extended Filter Parameters for `list_scheduled_messages`

**Date:** 2026-03-02
**Status:** Accepted
**Branch:** feature/32-separate-models-from-providers

---

## Context

The `list_scheduled_messages` tool currently accepts a single optional `recipient`
parameter that performs a loose substring match against `ScheduledMessage.recipient`
and `ScheduledMessage.chat_id`. Three gaps have been identified:

1. The LLM cannot filter by the raw chat/conversation ID (e.g., `971503308667@c.us`)
   when it knows one but not the human name.
2. There is no way to query by the phonebook key (e.g., "shraddha") when the
   scheduler has stored the phone number `+971504069790` as the `recipient`
   — the existing fuzzy match would miss it.
3. The description of the existing `recipient` field is ambiguous about what
   it accepts.

The feature request is to add `chat_id` (exact raw ID match) and `contact_name`
(phonebook-key lookup) as optional parameters alongside the refined `recipient`
parameter, so the LLM can use whichever identifier it knows without guessing.

---

## Decision Drivers

- The scheduler queue is cross-channel (WhatsApp + Telegram messages share one
  `_queue` dict). Phonebooks are per-channel and live in `MessageHandler._services_config`,
  not in `MessageScheduler`. Any resolution of a phonebook name to a chat/phone ID
  must happen before `get_pending()` is called, or be passed in as resolved data.
- `get_pending()` is a low-level data accessor on `MessageScheduler`. It should not
  take a phonebook reference; that would couple the scheduler to the assistant-mode
  config layer.
- Multiple parameters supplied together should narrow the result (AND semantics).
  OR semantics would cause unexpected results when the LLM passes both `recipient`
  and `contact_name` for the same person — the user expects one contact's messages,
  not a union of all matches.
- `create_list_scheduled_tool(scheduler)` is constructed inside `MessageHandler.handle()`
  at `handler.py:376`, which already has access to `self._services_config`. Passing a
  resolved phonebook at construction time is the minimal, zero-regression path.

---

## Options Considered

### Option A — Resolve phonebook inside `get_pending()`

Pass the phonebook dict into `get_pending()` and do contact_name→chat_id expansion
there.

**Rejected.** `MessageScheduler` is a self-contained persistence and dispatch
component. Importing assistant-mode config vocabulary into it violates the single
responsibility of the scheduler module and makes the class harder to test in
isolation.

### Option B — Store the phonebook key in `ScheduledMessage` at schedule time

When `MessageHandler._resolve_recipient()` populates the `recipient` field, also
store the resolved phonebook key in a new `contact_name` field on `ScheduledMessage`.

**Rejected.** It requires a data-model migration (existing persisted JSON lacks the
field), increases coupling between `handler.py` and the scheduler data model, and
only helps if the phonebook mapping was known at schedule time — it breaks for
messages scheduled by a run that pre-dates the phonebook entry.

### Option C — Resolve contact_name in the tool function before calling get_pending()

The tool closure receives a pre-built `phonebook` mapping
(`dict[str, dict[str, str]]`, keyed by contact name, values are per-channel phone/ID
strings). The `_list_scheduled` inner function converts a `contact_name` argument
into a set of candidate phone/ID strings, then drives `get_pending()` with a
resolved `recipient` or `chat_id`. No changes to `MessageScheduler`.

**Accepted.** The resolution happens entirely within the tool function — the same
layer that already adapts raw scheduler data into LLM-readable strings. `get_pending()`
and `MessageScheduler` are unchanged. The phonebook is an optional constructor
argument defaulting to an empty dict, so the tool remains useful when no phonebook
is configured.

---

## Decision

Implement Option C, with the following precise scope:

### 1. New `ListScheduledInput` schema (in `scheduler.py`)

```python
class ListScheduledInput(BaseModel):
    recipient: str = Field(
        default="",
        description=(
            "Filter by phone number (e.g. +971503308667), username, or display name. "
            "Matched by substring against the stored recipient field and chat ID. "
            "Leave empty to list ALL pending messages."
        ),
    )
    chat_id: str = Field(
        default="",
        description=(
            "Filter by the exact raw conversation ID "
            "(e.g. '971503308667@c.us' for WhatsApp, '123456789' for Telegram). "
            "Takes precedence over 'recipient' when both are supplied."
        ),
    )
    contact_name: str = Field(
        default="",
        description=(
            "Filter by a phonebook contact name (e.g. 'shraddha', 'alice'). "
            "Resolved against the configured phonebook; falls back to substring "
            "matching against recipient and chat_id if the name is not in the phonebook."
        ),
    )
```

All three fields default to `""` (absent). Pydantic treats them as optional.

### 2. Merged phonebook helper (in `scheduler.py`)

Add a pure function `_merge_phonebooks(services_config)` that flattens per-channel
phonebook dicts into a single `dict[str, list[str]]` — contact name to a list of
normalised phone/chat_id candidates (strip `+`, strip `@c.us`, lowercase):

```python
def _merge_phonebooks(
    services_config: dict[str, Any],
) -> dict[str, list[str]]:
    """Flatten per-channel phonebooks into {name: [normalised_id, ...]}."""
    merged: dict[str, list[str]] = {}
    for _channel, cfg in services_config.items():
        pb: dict[str, str] = cfg.get("phonebook", {})
        for name, value in pb.items():
            key = name.lower()
            normalised = value.strip().lstrip("+").lower()
            merged.setdefault(key, [])
            if normalised not in merged[key]:
                merged[key].append(normalised)
    return merged
```

This function is a pure dict transformation with no I/O. It is called once inside
`create_list_scheduled_tool()` at construction time (not per invocation) so there
is no repeated work.

### 3. Updated factory signature (in `scheduler.py`)

```python
def create_list_scheduled_tool(
    scheduler: MessageScheduler,
    services_config: dict[str, Any] | None = None,
) -> StructuredTool:
```

The `services_config` parameter defaults to `None` (treated as `{}`). This preserves
backward compatibility for all existing call sites and tests that pass only
`scheduler`.

Inside the factory, compute the merged phonebook once:

```python
_phonebook = _merge_phonebooks(services_config or {})
```

### 4. Updated `_list_scheduled` inner function logic

```python
def _list_scheduled(
    recipient: str = "",
    chat_id: str = "",
    contact_name: str = "",
) -> str:
    # Step 1: resolve contact_name to a set of candidate raw identifiers
    resolved_ids: set[str] = set()
    if contact_name:
        key = contact_name.lower()
        candidates = _phonebook.get(key, [])
        resolved_ids.update(candidates)

    # Step 2: determine effective get_pending() arguments
    # AND semantics: chat_id overrides recipient when both present.
    # contact_name is resolved to a recipient needle (or multiple needles).
    effective_chat_id = chat_id.strip() or None

    # For contact_name: if we resolved IDs, iterate per-candidate and union results.
    # If we got no phonebook hit, fall back to substring match via the recipient path.
    if contact_name and resolved_ids:
        msgs: list[ScheduledMessage] = []
        seen: set[str] = set()
        for candidate in resolved_ids:
            for m in scheduler.get_pending(recipient=candidate, chat_id=effective_chat_id):
                if m.id not in seen:
                    seen.add(m.id)
                    msgs.append(m)
        msgs.sort(key=lambda m: m.send_at)
    elif contact_name:
        # Phonebook miss: treat contact_name as a recipient substring
        msgs = scheduler.get_pending(
            recipient=contact_name.strip() or None,
            chat_id=effective_chat_id,
        )
    else:
        msgs = scheduler.get_pending(
            recipient=recipient.strip() or None,
            chat_id=effective_chat_id,
        )

    # Step 3: format output (unchanged)
    ...
```

AND semantics across parameters: `chat_id` is always applied as an exact filter
inside `get_pending()`. When `contact_name` resolves to phonebook candidates, each
candidate is passed as `recipient` to `get_pending()` which already applies any
`chat_id` filter in the same call. The union deduplication (`seen` set) is O(n)
where n is the number of pending messages — never a concern.

### 5. Call site update in `handler.py`

Line 376 changes from:

```python
active_tools.append(create_list_scheduled_tool(self._scheduler))
```

to:

```python
active_tools.append(
    create_list_scheduled_tool(self._scheduler, self._services_config)
)
```

No other call sites exist. The `MessageHandler.__init__` already stores
`self._services_config`. No new constructor parameters are needed.

---

## Filter Semantics Summary

| Parameters supplied | Behaviour |
|---|---|
| none | Return all pending messages |
| `recipient="alice"` | Substring match of "alice" against `msg.recipient` and `msg.chat_id` |
| `chat_id="123@c.us"` | Exact match of `msg.chat_id == "123@c.us"` |
| `contact_name="shraddha"` | Phonebook lookup; falls back to substring if not found |
| `chat_id=X, recipient=Y` | Exact chat_id AND substring recipient (AND) |
| `chat_id=X, contact_name=Y` | Phonebook candidates AND exact chat_id (AND) |
| `recipient=Y, contact_name=Z` | `contact_name` takes precedence; `recipient` is ignored |

The last row is a degenerate case. The tool description should guide the LLM to use
`contact_name` when it knows the phonebook key and `recipient` otherwise; both
together are redundant. No error is raised — `contact_name` wins silently.

---

## Consequences

**Positive:**
- `MessageScheduler.get_pending()` is unchanged — no risk of regressions in
  scheduler dispatch, cancellation, or expiry logic.
- The `ScheduledMessage` dataclass is unchanged — no migration required for
  existing persisted JSON queues.
- The factory is backward-compatible (optional `services_config` kwarg).
- When no phonebook is configured the tool still works via substring matching.
- The LLM has three unambiguous parameters covering its three common knowledge
  states: "I know their name", "I know their chat ID", "I know their display
  name or phone".

**Negative / Trade-offs:**
- `_merge_phonebooks()` is called once at tool construction time per `handle()`
  invocation. Since `handle()` already rebuilds the entire `active_tools` list
  on every message, this adds one dict traversal per incoming message — negligible.
- If the phonebook changes at runtime (hot-reload of config), the merged snapshot
  will be stale until the next `handle()` call. This is acceptable because
  phonebook changes are rare, and the next message will pick up the new config.

---

## Files to Change

| File | Change |
|---|---|
| `src/assistant/scheduler.py` | Add `_merge_phonebooks()`, update `ListScheduledInput`, update `create_list_scheduled_tool()` signature and `_list_scheduled` body |
| `src/assistant/handler.py` | Pass `self._services_config` to `create_list_scheduled_tool()` |
| `tests/test_message_buffer.py` | Extend `TestListScheduledTool` with new filter test cases; update `tool.invoke({"recipient": ""})` calls to also pass `chat_id=""` and `contact_name=""` if Pydantic requires them (all have defaults, so no change required) |

No other files are affected.
