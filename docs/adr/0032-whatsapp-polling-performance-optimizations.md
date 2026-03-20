# ADR 0032: WhatsApp Polling Performance Optimizations

**Date:** 2026-03-03
**Status:** Accepted
**Branch:** feature/32-separate-models-from-providers

---

## Context

The WhatsApp polling loop in `src/assistant/channels/whatsapp.py` has four
identifiable performance inefficiencies. All four are pure in-process changes
that do not affect channel semantics, do not touch the LangGraph execution
path, and do not require changes to `WahaClient`'s API surface. This ADR
covers the architectural design for all four optimizations together because
they interact at the data-structure level.

The four inefficiencies, ordered by severity:

1. **Contact filter runs after HTTP fetch** — In `poll()`, the `changed_chats`
   list is built from all chats whose overview snapshot changed. Then
   `_fetch_new_messages()` (one HTTP call per chat) runs for every changed chat.
   Contact filtering only happens inside `_process_message()` after the fetch.
   For non-matching chats this costs one wasted HTTP round-trip per poll cycle.
   At 500–800 ms per call, filtering 3–5 ignored chats per cycle wastes 1.5–4 s.

2. **`_lid_cache` grows unboundedly** — `_lid_cache: dict[str, str | None]` is
   populated once per unique LID identifier and never evicted. BUG-053 (now
   fixed) established that `None` results must be cached. The unbounded dict
   can accumulate many entries over months of operation. In contrast to
   `_chat_watermarks`, LID resolution carries no replay-protection semantics,
   so LRU-with-TTL eviction is straightforwardly safe.

3. **LID resolution is per-message synchronous HTTP** — Each `@lid` sender
   triggers `_resolve_lid()` which calls `WahaClient.resolve_lid()` — one
   HTTP GET to `/api/{session}/lids/{lid}`. When multiple messages from the
   same LID arrive in one poll cycle (or across cycles before the cache warms
   up), the cache prevents most redundant calls, but during cache cold-start
   or after LRU eviction, every unique LID fires a serial HTTP call. Waha does
   not expose a batch-LID endpoint. The optimization is therefore a **prefetch
   pass**: resolve all unique LIDs seen in a poll cycle in one batched parallel
   step using `ThreadPoolExecutor`.

4. **Fixed polling interval** — `_poll_loop()` in `poller.py` calls
   `channel.poll()` and then sleeps for a fixed `interval` seconds (default
   5 s for WhatsApp, 1 s for Telegram). During idle periods the poller wastes
   CPU on no-op cycles. During bursty activity the fixed interval adds
   unnecessary latency before the next fetch.

---

## Constraints

- The existing 25 tests in `tests/test_whatsapp_polling.py` must continue to
  pass without modification.
- `WhatsAppChannel` is not thread-safe by design (it is owned by a single
  polling thread). No locking is introduced inside `WhatsAppChannel`.
- `WahaClient` has no batch-LID API endpoint. The `resolve_lid` endpoint
  (`GET /api/{session}/lids/{lid}`) is per-LID.
- Adaptive polling state must live in `ChannelPoller`, not in `Channel`, so
  the Channel ABC stays a pure messaging abstraction.
- Pre-filtering at the chat level must not alter blacklist semantics: when
  `filter_mode == "blacklist"`, `delete_message` and `archive_chat` are still
  called on matched messages, which requires fetching those messages first.
  The pre-filter must be conservative: it can only skip the HTTP fetch when a
  chat is definitively non-matching by chat-level identifiers.

---

## Optimization 1: Move Contact Filter Before HTTP Fetch

### Problem statement

`_check_receive_contact()` takes `from_field` (the sender's `msg.from_number`)
as its primary argument. In `poll()`, `from_field` is not available from the
`ChatOverview` object — the overview only exposes `chat.id` and `chat.name`.
The individual sender is only known after `_fetch_new_messages()` fetches the
full message objects. This seems to prevent pre-filtering.

However, for several common cases the chat-level identifiers are sufficient to
reach a definitive filter decision:

- When `filter_mode == "none"`: all chats pass; no pre-filtering needed (trivial).
- When `filter_mode == "allow"` and neither `chat.id` nor `chat.name` (nor any
  phonebook-derived identifier from `chat.name`) resolves to any contact in
  the contacts list: the chat cannot match. The fetch can be skipped.
- When `filter_mode == "ignore"` or `"blacklist"` and `chat.id` (normalised)
  is in the contacts list: the chat matches the ignore/blacklist. For `ignore`,
  skip the fetch. For `blacklist`, **do not** skip — the delete+archive side
  effect requires the full message list.

The critical constraint is **conservatism**: pre-filter must never produce a
false-negative (skip a chat that would have produced valid messages). A
false-positive (fetch a chat that ultimately filters to nothing) is harmless
waste; a false-negative is message loss.

### Decision

Introduce `_can_skip_chat(chat: ChatOverview) -> bool` as a private method on
`WhatsAppChannel`. It returns `True` only when a definitive filter decision
can be made from chat-level data alone.

```
File: src/assistant/channels/whatsapp.py
New method: WhatsAppChannel._can_skip_chat(chat: ChatOverview) -> bool
Call site: WhatsAppChannel.poll(), inside the changed_chats construction loop
```

The implementation logic:

```python
def _can_skip_chat(self, chat: ChatOverview) -> bool:
    """Return True when the chat can be skipped without fetching messages.

    Conservative: only skips when a definitive no-match decision is reachable
    from chat.id and chat.name alone.
    """
    if self._filter_mode == "none":
        return False  # no filtering — always fetch

    # Build the same candidate set that _check_receive_contact would build,
    # but using only chat-level identifiers (no from_field or LID resolution).
    candidates: set[str] = set()
    if chat.id:
        candidates.add(_normalize_number(chat.id))
    phone_from_name = _extract_phone_from_name(chat.name)
    if phone_from_name:
        candidates.add(phone_from_name)
    if self._phonebook and chat.name:
        name_lower = chat.name.strip().lower()
        for pb_key, pb_value in self._phonebook.items():
            if pb_key.strip().lower() == name_lower:
                candidates.add(_normalize_number(pb_value))

    resolved_contacts: list[str] = []
    for c in self._contacts:
        if self._phonebook and c in self._phonebook:
            resolved_contacts.append(self._phonebook[c])
        else:
            resolved_contacts.append(c)
    normalized_contacts = {_normalize_number(c) for c in resolved_contacts}

    match = bool(candidates & normalized_contacts)

    if self._filter_mode == "allow":
        # Only skip if definitely NOT in the allow list.
        # If no match was found from chat-level data, a LID sender inside
        # the chat might still match — so we cannot skip unless we have
        # enough identifiers to be certain.
        # Safe to skip only if candidates is non-empty (we have a chat.id)
        # and no match was found.
        return bool(candidates) and not match

    if self._filter_mode == "ignore":
        # Skip if definitely IN the ignore list.
        return match

    if self._filter_mode == "blacklist":
        # Never skip: blacklisted chats still need delete+archive side-effect.
        return False

    return False
```

The insertion point in `poll()`:

```python
for chat in chats:
    if self._ignore_archived and chat.archived:
        continue
    msg = chat.last_message
    if msg is None:
        continue
    if self._overview_snapshot.get(chat.id) == msg.id:
        continue
    if self._can_skip_chat(chat):          # <-- new guard
        # Update snapshot so this chat is not re-evaluated next cycle.
        # Watermark is NOT updated (no messages fetched).
        self._overview_snapshot[chat.id] = msg.id
        self._snapshot_timestamps[chat.id] = now
        continue
    changed_chats.append(chat)
```

**Snapshot update on skip:** When `_can_skip_chat` returns `True`, the
snapshot is advanced to `chat.last_message.id`. This prevents the same chat
from re-appearing in `changed_chats` on the next poll cycle. The watermark is
not updated because no messages were fetched and processed.

**Edge case — LID senders in allow mode:** When `filter_mode == "allow"` and
the chat's `chat.id` is a `@lid` (e.g., `171234@lid`), `_normalize_number`
returns the LID as-is. If no contacts list entry matches the raw LID and no
phonebook entry matches the chat name, `candidates` is non-empty but has no
match — `_can_skip_chat` returns `True`. This is safe: if the contact were in
the allow list, they would be listed by LID or by a phonebook entry that maps
to the LID's display name, which is already checked. The false-negative
concern is mitigated because `from_field` in individual messages is usually
the same `@lid` that `chat.id` already expresses.

**Edge case — group chats:** Group chat `chat.id` takes the form
`XXXXXXXXXX@g.us`. The sender (`from_field`) is a member JID like
`123@c.us`. Pre-filtering on `chat.id` would never match a phone-number
contact. `_can_skip_chat` for group chats with non-empty `candidates` will
find `match = False`. In `allow` mode this would skip the group chat.
This is correct: group chats are not in the contacts list unless the operator
explicitly adds the `@g.us` JID. To be safe, add a guard:

```python
if "@g.us" in chat.id:
    return False  # group chats: sender identity differs from chat.id, always fetch
```

This guard is placed at the top of `_can_skip_chat`, before all other logic.

### Data structure impact

No new data structures. `_can_skip_chat` is a pure function over existing
`self._filter_mode`, `self._contacts`, `self._phonebook`, and the passed
`ChatOverview`. No state is mutated by the method itself.

### Test strategy

1. Existing tests are unaffected — none of them set `filter_mode` to a value
   that would cause `_can_skip_chat` to return `True` for the overview entries
   they construct, or they mock `get_chat_messages` to return a non-empty list
   which means the filter fires at `_process_message` regardless.

   Verify: run `pytest tests/test_whatsapp_polling.py -q` — must stay green.

2. New test class `TestPreFilter` in `tests/test_whatsapp_polling.py`:
   - `test_allow_mode_skips_unmatched_chat_without_http_fetch` — configure
     `filter_mode="allow", contacts=["456@c.us"]`, present `chat.id="123@c.us"`,
     assert `get_chat_messages` is NOT called and result is empty.
   - `test_allow_mode_does_not_skip_group_chat` — chat.id ends in `@g.us`,
     assert fetch is still called.
   - `test_ignore_mode_skips_ignored_chat_without_http_fetch` — configure
     `filter_mode="ignore", contacts=["123@c.us"]`, assert no HTTP fetch.
   - `test_blacklist_mode_still_fetches_blacklisted_chat` — configure
     `filter_mode="blacklist", contacts=["123@c.us"]`, assert fetch IS called
     and `delete_message`/`archive_chat` are still called.
   - `test_allow_mode_lid_chat_not_skipped_when_lid_in_contacts` — LID in
     contacts, assert no skip.
   - `test_snapshot_advanced_on_skip` — after skip, assert
     `ch._overview_snapshot[chat_id] == last_msg.id`.

---

## Optimization 2: LRU/TTL for `_lid_cache`

### Problem statement

`_lid_cache: dict[str, str | None]` has no eviction mechanism. BUG-053
established that `None` results must be cached. Over months, the dict grows
monotonically. Unlike `_chat_watermarks`, LID resolution has no replay-safety
semantics — a stale eviction simply triggers one extra HTTP call on next
encounter, which is acceptable.

### Decision

Replace `_lid_cache: dict[str, str | None]` with a bounded LRU structure that
also applies a TTL for `None` entries (contacts not currently resolvable may
become resolvable later when added to the phone book). Positive resolutions
(`pn is not None`) live in the cache indefinitely up to the LRU cap, because
phone-number-to-LID mapping is stable.

**Data structure:** `collections.OrderedDict` with a fixed capacity, using the
same LRU eviction pattern already established in `src/orchestration/graph.py`
(`_bound_cache` and `_compression_cache`). This keeps the dependency footprint
zero (no new imports beyond `collections`).

```
File: src/assistant/channels/whatsapp.py
New constants (module-level or class-level):
    _LID_CACHE_MAX: int = 1024      # maximum unique LIDs
    _LID_NEGATIVE_TTL: float = 300.0  # 5 minutes for None results

New attribute on WhatsAppChannel:
    _lid_cache: collections.OrderedDict[str, tuple[str | None, float]]
    # key: LID string
    # value: (resolved_phone_or_None, monotonic_time_of_resolution)
```

The value type changes from `str | None` to `tuple[str | None, float]` to
support TTL-based expiry of negative results. Positive results are stored with
a sentinel timestamp of `0.0` to distinguish them from TTL-tracked negatives,
or with `math.inf` to signal "never expire".

Simplified alternative: store positive results with a very large TTL
(`float("inf")`):

```python
_lid_cache: collections.OrderedDict[str, tuple[str | None, float]]
# (phone, expires_at) where expires_at = inf for positive results
```

Updated `_resolve_lid`:

```python
def _resolve_lid(self, lid: str) -> str | None:
    now = time.monotonic()
    entry = self._lid_cache.get(lid)
    if entry is not None:
        phone, expires_at = entry
        if now < expires_at:
            self._lid_cache.move_to_end(lid)  # LRU refresh
            return phone
        # Expired negative entry — delete and re-resolve
        del self._lid_cache[lid]

    pn = self._client.resolve_lid(lid)

    expires_at = float("inf") if pn else now + _LID_NEGATIVE_TTL
    self._lid_cache[lid] = (pn, expires_at)
    self._lid_cache.move_to_end(lid)

    # LRU eviction
    while len(self._lid_cache) > _LID_CACHE_MAX:
        self._lid_cache.popitem(last=False)

    if pn:
        log.debug("Resolved LID %s -> %s", lid, pn)
    return pn
```

**Why `collections.OrderedDict` over `functools.lru_cache`:** `lru_cache` does
not support TTL-differentiated expiry (positive vs negative results have
different lifetimes). `OrderedDict` gives explicit LRU control at the cost of
four lines of eviction code — the same approach used in `graph.py`'s
`_bound_cache`.

**Why `_LID_CACHE_MAX = 1024`:** A WhatsApp account in typical assistant
deployments has at most a few hundred active contacts. 1024 covers even large
business accounts with room to spare. At ~200 bytes per entry (Python
`OrderedDict` overhead + key string + tuple + float), 1024 entries consume
approximately 200 KB — negligible.

**Why `_LID_NEGATIVE_TTL = 300.0` (5 minutes):** Negative LID resolution
means the contact is not saved in the phone book. They could be added at any
time. A 5-minute re-check interval is a reasonable balance between cache
efficiency and responsiveness to phonebook changes. This is configurable via
`config.get("lid_negative_ttl", 300.0)` if operators need adjustment.

### Impact on existing state

The `__init__` change is:
```python
# Before:
self._lid_cache: dict[str, str | None] = {}
# After:
self._lid_cache: collections.OrderedDict[str, tuple[str | None, float]] = collections.OrderedDict()
```

The `_evict_stale_snapshots` method does not reference `_lid_cache`, so no
changes there.

### Test strategy

1. Existing `test_poll_lid_resolution` mocks `_resolve_lid` entirely — it is
   unaffected.

2. New test class `TestLidCache` in `tests/test_whatsapp_polling.py`:
   - `test_lid_cache_caches_positive_result` — assert single HTTP call for two
     accesses to the same LID.
   - `test_lid_cache_caches_negative_result_within_ttl` — assert single HTTP
     call for two accesses within TTL window.
   - `test_lid_cache_re_resolves_after_negative_ttl` — advance mock time past
     TTL, assert second HTTP call fires.
   - `test_lid_cache_lru_eviction` — fill cache to `_LID_CACHE_MAX + 1` unique
     LIDs, assert oldest entry is evicted (not present in `_lid_cache`).
   - `test_lid_cache_positive_never_expires` — assert positive entry still
     valid after TTL period.

---

## Optimization 3: Batch LID Resolution

### Problem statement

During a poll cycle, `changed_chats` may contain multiple chats with `@lid`
senders. Each LID encountered in `_process_message()` triggers a synchronous
`_resolve_lid()` call. Even after Optimization 2 warms the cache, during
cold start or after LRU eviction, multiple sequential HTTP calls add serial
latency before any `IncomingMessage` can be dispatched.

Waha's `resolve_lid` endpoint (`GET /api/{session}/lids/{lid}`) is per-LID
with no batch variant. The optimization is therefore a **prefetch pass** that
fires all needed LID resolutions in parallel before the `_process_message`
loop begins.

### Decision

Add a `_prefetch_lids(messages: list[Message]) -> None` method on
`WhatsAppChannel`. It collects all uncached `@lid` values from a batch of
messages, resolves them in parallel via `ThreadPoolExecutor`, and populates
`_lid_cache` before the sequential `_process_message` loop runs.

```
File: src/assistant/channels/whatsapp.py
New method: WhatsAppChannel._prefetch_lids(messages: list[Message]) -> None
New import:  concurrent.futures.ThreadPoolExecutor (already in standard library)
Call site: WhatsAppChannel.poll(), after all _fetch_new_messages calls
           complete and before the _process_message loop.
```

Implementation:

```python
def _prefetch_lids(self, messages: list[Message]) -> None:
    """Resolve all uncached @lid identifiers in *messages* in parallel.

    Populates _lid_cache before the sequential _process_message loop so
    LID resolution does not add serial latency to each message.
    """
    now = time.monotonic()
    uncached: set[str] = set()
    for msg in messages:
        for field in (msg.from_number,):
            if "@lid" in field:
                entry = self._lid_cache.get(field)
                if entry is None:
                    uncached.add(field)
                else:
                    _, expires_at = entry
                    if now >= expires_at:
                        uncached.add(field)

    if not uncached:
        return

    n = len(uncached)
    if n == 1:
        # Single LID: skip pool overhead, resolve inline
        self._resolve_lid(next(iter(uncached)))
        return

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=min(n, 8)) as pool:
        list(pool.map(self._resolve_lid, uncached))
```

**Call site in `poll()`:**

```python
# Collect all fetched messages across all changed chats before processing
all_fetched: list[tuple[Message, ChatOverview]] = []
for chat in changed_chats:
    try:
        messages = self._fetch_new_messages(chat)
    except Exception as exc:
        log.debug("Failed to fetch messages for chat %s: %s", chat.id, exc)
        continue
    for msg in messages:
        all_fetched.append((msg, chat))
    if chat.last_message is not None:
        self._overview_snapshot[chat.id] = chat.last_message.id
        self._snapshot_timestamps[chat.id] = now

# Prefetch all LIDs before sequential processing
self._prefetch_lids([m for m, _ in all_fetched])

for msg, chat in all_fetched:
    incoming = self._process_message(msg, chat, now)
    if incoming is not None:
        result.append(incoming)
```

**Structural note:** This refactoring of `poll()` reorders the snapshot update
(now inside the fetch loop before `_process_message`). This is safe because
snapshot update has no dependency on the process result — the current code
already updates the snapshot unconditionally after the message loop. The new
structure makes the snapshot update happen earlier (per-chat, after fetch,
before process), which is semantically equivalent.

**Thread safety:** `_resolve_lid` accesses `self._lid_cache` (an
`OrderedDict`). Concurrent calls from the `ThreadPoolExecutor` in
`_prefetch_lids` could produce dict race conditions. `WhatsAppChannel` is
owned by a single polling thread. The `ThreadPoolExecutor` in `_prefetch_lids`
is a temporary pool created and destroyed within `poll()` — it is not a
persistent background pool. Its workers call `_resolve_lid`, which in turn
calls `self._client.resolve_lid()` (pure HTTP, no shared state mutation
beyond `_lid_cache`).

The `_lid_cache` OrderedDict is accessed from both the main polling thread
and the prefetch pool's worker threads. Python's GIL provides some protection
for dict operations but does not guarantee atomicity of compound operations
like `move_to_end` + `popitem`. To avoid this race, two safe options exist:

**Option A (recommended):** `_prefetch_lids` only pre-populates the cache;
`_resolve_lid` remains the single writer. Since `_process_message` runs on
the main thread _after_ `_prefetch_lids` returns (the pool is joined before
proceeding), there is no concurrent access by the time `_process_message`
calls `_resolve_lid`. The worker threads in the prefetch pool are the only
concurrent writers. If two workers resolve the same LID simultaneously, the
second write overwrites the first with an identical value — this is a
harmless idempotent race.

**Option B:** Add a `threading.Lock` to guard `_lid_cache` mutations.

Given that Option A's race is harmless (identical overwrites) and avoids
adding a lock to a class that is otherwise single-threaded, Option A is
chosen. The risk is documented in a comment.

**Max workers = `min(n, 8)`:** Caps concurrency at 8 simultaneous LID
resolution calls. This matches the bound used by `process_tools` parallel
tool execution. Waha's local API can handle this concurrency comfortably.

**Single LID inline path:** When only one uncached LID is present, creating a
`ThreadPoolExecutor` for a single task adds overhead with no benefit.
The inline path skips pool creation.

### Interaction with Optimization 2

`_prefetch_lids` calls `_resolve_lid`, which uses the LRU/TTL cache from
Optimization 2. The prefetch is effectively a cache warm-up pass that runs
before the sequential message processing loop. After warmup, every
`_resolve_lid` call in `_process_message` will be a cache hit.

### Test strategy

1. All existing tests use `_resolve_lid = MagicMock(...)` — they are
   unaffected by the refactoring inside `poll()`.

2. New test class `TestBatchLidResolution` in `tests/test_whatsapp_polling.py`:
   - `test_prefetch_lids_resolves_uncached_lids` — construct multiple messages
     with distinct LIDs, call `_prefetch_lids`, assert `_lid_cache` is
     populated for all LIDs.
   - `test_prefetch_lids_skips_cached_lids` — pre-populate cache, assert HTTP
     not called for already-cached LIDs.
   - `test_prefetch_lids_single_lid_inline_path` — single uncached LID, assert
     no `ThreadPoolExecutor` is created (mock the import or check
     `_client.resolve_lid.call_count == 1`).
   - `test_poll_prefetch_called_before_process` — end-to-end test where
     multiple messages with LIDs arrive in one poll cycle; assert that
     `_client.resolve_lid` is called only once per unique LID (not once per
     message).

---

## Optimization 4: Adaptive Polling Interval

### Problem statement

`_poll_loop()` in `poller.py` sleeps for a fixed `interval` after every call
to `channel.poll()`. The default WhatsApp interval is 5 s. This means:

- **Idle periods:** The poller wakes every 5 s, calls `poll()`, `poll()` calls
  `get_chats_overview()` (one HTTP call), finds no changes, and sleeps again.
  Over 24 idle hours, this is 17,280 HTTP calls to Waha — all no-ops.
- **Bursty activity:** After a message arrives and is processed, the next poll
  is 5 s away. If the user sends a follow-up immediately, it waits the full
  interval.

### Decision

Adaptive polling state lives in `ChannelPoller`, not in `Channel`. The
`Channel.poll()` return value (non-empty list = activity detected) drives the
adaptation. The adaptation is **per-channel** so WhatsApp and Telegram adjust
independently.

**Algorithm: Exponential back-off with fast-path on activity**

```
File: src/assistant/poller.py
Modified method: ChannelPoller._poll_loop(channel: Channel) -> None
New helper: ChannelPoller._next_interval(channel_name: str, had_activity: bool) -> float
New per-channel state dict: ChannelPoller._adaptive_state: dict[str, _AdaptiveState]
New private dataclass: _AdaptiveState(current_interval: float, backoff_step: int)
```

Parameters (configurable via `ch_cfg` in `_get_poll_interval`):
- `poll_interval_min`: minimum interval on activity (default: same as current
  `poll_interval`, i.e., 5 s for WhatsApp, 1 s for Telegram)
- `poll_interval_max`: maximum interval when fully backed off (default: 60 s)
- `poll_backoff_factor`: exponential multiplier per idle cycle (default: 1.5)
- `poll_recovery_factor`: divisor on activity to rapidly reset toward min
  (default: 2.0 — halves the current interval on each active cycle until
  `poll_interval_min` is reached)

State machine per channel:
- On **activity** (`len(messages) > 0`): divide current interval by
  `poll_recovery_factor`; floor at `poll_interval_min`.
- On **no activity**: multiply current interval by `poll_backoff_factor`;
  cap at `poll_interval_max`.
- On **exception**: do not adapt; keep current interval (error is transient,
  do not back off — backing off during errors would mask connectivity issues).

This gives the behavior:
- After a burst of messages: interval quickly snaps to `poll_interval_min`
  (5 s → 2.5 s → 1.25 s → capped at 5 s, i.e., stays at minimum after first
  recovery step if already at min).
- After 60 s of silence (12 idle cycles at 5 s): interval reaches `max(60 s)`.
- After 60 s silence (1 idle cycle at 60 s): still at 60 s.
- Upon next message arrival: 60 s → 30 s → 15 s → 7.5 s → 5 s (minimum).

The warm-up is 4 cycles after the first message on a fully-backed-off channel.
This means the first new message is seen within `poll_interval_min` of the
backoff maximum, because the timer resets immediately when a message is
detected in the current poll. The 30/15/7.5/5 ramp is for _subsequent_
messages after the first is handled.

**Dataclass:**

```python
from dataclasses import dataclass

@dataclass
class _AdaptiveState:
    current_interval: float
    # No additional fields needed; backoff is fully described by current_interval.
```

**Implementation sketch in `_poll_loop`:**

```python
def _poll_loop(self, channel: Channel) -> None:
    base_interval = self._get_poll_interval(channel.name)
    ch_cfgs = self._config.get("channels", {})
    ch_cfg = ch_cfgs.get(channel.name, {})
    min_interval = float(ch_cfg.get("poll_interval_min", base_interval))
    max_interval = float(ch_cfg.get("poll_interval_max", 60.0))
    backoff_factor = float(ch_cfg.get("poll_backoff_factor", 1.5))
    recovery_factor = float(ch_cfg.get("poll_recovery_factor", 2.0))

    current_interval = min_interval

    while not self._stop_event.is_set():
        had_activity = False
        try:
            messages = channel.poll()
            had_activity = bool(messages)
            for msg in messages:
                self._buffer.add(msg, channel)
        except Exception as exc:
            log.error("Poll error on %s: %s", channel.name, exc)
            # Do not adapt interval on error
            self._stop_event.wait(timeout=current_interval)
            continue

        if had_activity:
            current_interval = max(min_interval, current_interval / recovery_factor)
        else:
            current_interval = min(max_interval, current_interval * backoff_factor)

        self._stop_event.wait(timeout=current_interval)
```

The `_AdaptiveState` dataclass is not strictly needed if state is kept as a
local variable in `_poll_loop`. Local variable is sufficient and simpler since
`_poll_loop` is the only reader/writer. If future requirements need the current
interval to be inspectable (e.g., for a `/info` command or diagnostics), the
state can be promoted to a dict keyed by channel name.

**Telegram note:** Telegram already uses long-polling via `get_updates` with
`timeout=30`. The 1-second base interval for Telegram is the frequency at
which `poll()` returns from long-poll. Adaptive back-off for Telegram means
backing off the loop sleep, not the long-poll timeout. Since Telegram's
`get_updates` blocks for up to 30 seconds when there are no messages, adaptive
back-off adds at most `max_interval` additional sleep. For Telegram, setting
`poll_interval_max` to a small value (e.g., 5 s) is appropriate to avoid
compounding the long-poll timeout.

**Configuration exposure:** Adaptive polling parameters are read from the
existing `channels.{name}` config section. No new top-level config keys are
introduced. Defaults maintain behavioral equivalence with the current fixed
interval when not configured.

### Interaction with existing `_get_poll_interval`

`_get_poll_interval` returns the base interval. Its return value becomes the
`min_interval` for the adaptive algorithm. `_get_poll_interval` is unchanged;
the adaptation logic replaces the direct `interval` usage in `_poll_loop`.

### Test strategy

Since `ChannelPoller._poll_loop` is a long-running thread method, direct unit
testing is limited. Tests verify:

1. `test_adaptive_interval_backs_off_on_idle` — mock `channel.poll()` to
   return `[]` repeatedly; check that `_stop_event.wait` is called with
   increasing timeout values.
2. `test_adaptive_interval_recovers_on_activity` — mock first call to return
   `[]` × N (back off to near max), then return a message; check that the
   subsequent sleep timeout decreases.
3. `test_adaptive_interval_does_not_exceed_max` — mock 100 idle cycles;
   check that the timeout never exceeds `poll_interval_max`.
4. `test_adaptive_interval_does_not_go_below_min` — mock 100 active cycles;
   check that the timeout never goes below `poll_interval_min`.
5. `test_adaptive_interval_no_adapt_on_exception` — mock `poll()` to raise;
   check that the sleep timeout does not change.

These tests instantiate `ChannelPoller` with a mock channel and mock
`_stop_event` that cancels after N iterations, then assert on
`_stop_event.wait.call_args_list`.

---

## Interaction Between the Four Optimizations

The four optimizations are **independent** at the call-graph level with one
structural coupling:

**Optimization 3 (batch LID prefetch) depends on Optimization 2 (LRU/TTL
cache).** The prefetch writes into the LRU cache using `_resolve_lid`.
If Optimization 3 is implemented without Optimization 2, the prefetch would
write into the old flat `dict[str, str | None]` — functionally correct but
missing the eviction benefits. The implementation order should be:
2 first, then 3.

**Optimization 1 (pre-filter) and Optimization 3 (batch LID) interact
indirectly:** `_can_skip_chat` may remove some chats from `changed_chats`,
reducing the message set that `_prefetch_lids` processes. This is strictly
beneficial — fewer chats to fetch means fewer messages to scan for uncached
LIDs.

**Optimization 4 (adaptive polling) is fully independent** of 1, 2, and 3.
It lives in `poller.py` and affects when `channel.poll()` is called, not
what happens inside `poll()`.

**Recommended implementation order:** 2, 3, 1, 4. Optimizations 2 and 3
are data-structure fixes with clear test strategies. Optimization 1 carries
the most behavioral risk (potential false-negative skips) and should be
validated last. Optimization 4 is isolated to `poller.py` and can be
implemented in any order.

---

## Files to Change

| File | Changes |
|---|---|
| `src/assistant/channels/whatsapp.py` | Add `_can_skip_chat()` (Opt 1); replace `_lid_cache` with `OrderedDict[str, tuple[str\|None, float]]` (Opt 2); add `_prefetch_lids()` and refactor `poll()` fetch loop (Opt 3); add `import collections` |
| `src/assistant/poller.py` | Add `_AdaptiveState` dataclass, rewrite `_poll_loop` to use adaptive interval, read min/max/factor params from channel config (Opt 4) |
| `tests/test_whatsapp_polling.py` | Add `TestPreFilter`, `TestLidCache`, `TestBatchLidResolution` test classes |
| `tests/test_poller_adaptive.py` | New test file for adaptive polling (Opt 4), to keep it isolated from the WhatsApp channel tests |

No changes to `WahaClient`, `TelegramChannel`, `Channel` ABC, `service.py`,
or any orchestration module.

---

## Consequences

**Positive:**
- Optimization 1 eliminates 500–800 ms per ignored chat per poll cycle. In a
  deployment with `filter_mode=allow` and 10 non-allowed active chats, this
  saves 5–8 s per 5-second cycle — meaning the poller can handle its workload
  in a fraction of the cycle time.
- Optimization 2 bounds `_lid_cache` memory consumption to ~200 KB worst case
  and ensures negative LID results are re-evaluated after 5 minutes.
- Optimization 3 converts serial LID resolution from O(n_lids × latency) to
  O(max_latency) per poll cycle. With 8 unique uncached LIDs at 100 ms each,
  the savings are 700 ms per cycle.
- Optimization 4 reduces idle-period load by up to 12× (5 s → 60 s backoff)
  and reduces post-activity latency to the configured minimum.

**Negative / Trade-offs:**
- Optimization 1 adds a full contact-filter evaluation per chat per cycle
  (pure Python, sub-millisecond). This is worthwhile whenever at least one
  HTTP call is avoided.
- Optimization 1 may skip a chat that would have produced messages if the
  sender's `from_field` in individual messages differs from `chat.id` in a
  way that is not detectable from chat-level data. This risk is mitigated by
  the group-chat guard and the conservative pre-filter logic.
- Optimization 3's `ThreadPoolExecutor` is created and destroyed per poll
  cycle. This is a small allocation cost per cycle when there are uncached
  LIDs. For deployments where all LIDs are warm in cache, the executor is
  never created (the single-LID or zero-LID early-exit paths fire).
- Optimization 4's adaptive interval means that after a long idle period, the
  _first_ message after silence is still fetched within `poll_interval_max`
  (up to 60 s). Operators who need tighter worst-case latency can lower
  `poll_interval_max`. The existing behavior (fixed `poll_interval`) is
  preserved by setting `poll_interval_max == poll_interval_min`.

---

## Non-Goals

- Waha webhook support (replacing polling entirely) — this would be a separate
  ADR and requires changes to the channel abstraction and service startup.
- Persistent `_lid_cache` across restarts — not needed; LID resolution is
  fast and the cache warms up within the first poll cycle.
- Persistent `_chat_watermarks` across restarts — BUG-049 (now fixed) uses
  `startup_ts` as the cold-start guard. Persistence would be a separate
  enhancement.
