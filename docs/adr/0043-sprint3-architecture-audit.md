# ADR-0043 — Sprint 3 Architecture Audit

**Date:** 2026-03-05
**Status:** Accepted
**Author:** Architect agent

---

## Context

Sprint 1 fixed BUG-113 through BUG-126 (session bridge, turn-runner concurrency,
confirmation deadlock, compression injection, WebSocket lock splitting).
Sprint 2 fixed PERF-02, PERF-04, CRIT-001, MED-004, BUG-130/131/134.

This ADR documents findings from a fresh audit of the areas that were not
covered in those sprints.

---

## Findings

### ARCH-301 — High — `_send_message` does not persist state after status mutation

**File:** `Cogtrix/src/assistant/scheduler.py:897–946`

`_send_message` transitions a message through `pending → sending → sent/failed/pending`
and updates `attempts` and `send_at`, but it does **not** call `self.save()` at the
end of the function. The enclosing `_dispatch_due` calls `self.save()` once after
iterating over all due messages — *after* having dispatched each one via
`_send_message`. The problem is that `_send_message` changes the status to `"sending"`
at the top (inside the lock), then the actual network call happens, and only then the
final status is written back. If the process crashes or is killed between the network
call and the `_dispatch_due`-level `save()`, the on-disk record shows `"sending"`,
which the load path correctly recovers as `"pending"` — so at-least-once semantics
are preserved. However, there is a subtler issue: when a message is **retried** (status
reset to `"pending"` with a new `send_at`), the retry state is never flushed to disk
before the top-level `save()` call, which means a process restart at exactly that
point can lose the incremented `attempts` counter and deliver more than `max_attempts`
retries.

**Suggested fix:** Call `self.save()` at the end of `_send_message` (or at least
after the final status write-back) so the retry counter and backoff time are
persisted atomically after each send attempt, independently of whether `_dispatch_due`
reaches its trailing `save()`.

---

### ARCH-302 — High — `system_prompt_file` in `_build_system_prompt` has no path containment guard

**File:** `Cogtrix/src/assistant/service.py:349–357`

```python
path = Path(prompt_file)
if path.exists():
    content = path.read_text(encoding="utf-8").strip()
```

The `system_prompt_file` config key is read from the YAML config and used to load
an arbitrary file without any path containment check. Unlike the `contact_prompt`
path (which passes through `_load_prompt_value` with an `allowed_roots` guard), this
path is not validated. An attacker who can influence the config file (e.g., via a
social-engineering vector that modifies `.cogtrix.yaml`) can cause the system prompt
to be replaced with the contents of any readable file on the host — including
`/etc/passwd`, private keys, or any file the process can read. In a containerized
deployment where the config is mounted from the host, this gap is particularly risky.

**Suggested fix:** Apply the same allowed-roots pattern used in `_load_prompt_value`
(restricting the resolved path to `cwd` and `home` at minimum), or at least call
`path.resolve()` and verify the result does not escape a configured root before
reading.

---

### ARCH-303 — High — `_resolve_message_id` races with `_send_message` status check

**File:** `Cogtrix/src/assistant/scheduler.py:307–315`

`_resolve_message_id` acquires `scheduler._lock`, finds a matching UUID, and returns
it. The caller (e.g., `_cancel_scheduled`) then releases the lock, does an
authorization check, and finally calls `cancel_message()` which re-acquires the lock.
Between the two lock windows, the message status can transition from `"pending"` to
`"sending"` (the dispatch thread transitions it). The cancel then fails silently
(`cancel_message` checks `status != "pending"` and returns `False`), but the tool
returns the misleading error `"No pending message found"` instead of `"Message is
already being sent"`. This is a user-facing correctness bug: the user sees a false
negative.

Additionally, the authorization check:
```python
with scheduler._lock:
    msg_obj = scheduler._queue.get(full_id)
if msg_obj and msg_obj.chat_id != caller_chat_id:
    return ...
```
reads `msg_obj` under the lock, but then the lock is released before the
`cancel_message` call. While this does not create a security hole (the ID is already
confirmed to belong to the chat), it is an inconsistency in the locking pattern.

**Suggested fix:** Combine the ID resolution, authorization check, and status
mutation into a single lock-held operation inside `MessageScheduler`, rather than
exposing `_lock` to module-level helper functions.

---

### ARCH-304 — Medium — `handle()` acquires `session.lock` for the entire LLM call duration

**File:** `Cogtrix/src/assistant/handler.py:491–610`

```python
session = self._session_mgr.get_or_create(msg)
with session.lock:
    ...
    response, turn_loaded_tools = self._run_agent(...)
    ...
```

`session.lock` is held for the full duration of `_run_agent()`, which in turn makes
a blocking LLM call (potentially 10–60 seconds). During this window:

1. `save_all()` during graceful shutdown tries to acquire `session.lock` with a 10-second
   timeout per session (see `session.py:222`). If an LLM call takes longer than 10 seconds,
   the session is skipped during shutdown, losing the final memory update.
2. `evict_idle()` also tries a non-blocking acquire and will skip the session.
3. The deferral re-processing callback submits `handle_batch` to the executor, which will
   also block on `session.lock`.

This is a known architectural tension documented in the CLAUDE.md (ARCH-040-01), but
it has not been fully resolved. The CLAUDE.md notes that `save_all` uses a 10-second
timeout, but typical LLM latency on large prompts can easily exceed 10 seconds,
especially under Ollama or when the compression phase runs.

**Suggested fix:** Separate "prepare context" (under the lock) from "run LLM" (outside
the lock) and "commit result" (back under the lock). This is a significant refactor of
`handle()`, but it is the correct structural fix. A short-term mitigation is to
increase the `save_all()` timeout to 60 seconds.

---

### ARCH-305 — Medium — `DeferralManager.save()` called outside the lock after `defer()` state mutation

**File:** `Cogtrix/src/assistant/deferral.py:354`

```python
with self._lock:
    # mutates self._records
    ...
self.save()  # serializes _records snapshot under the lock, then writes
```

`save()` re-acquires `self._lock` to snapshot the records. This is correct for
preventing torn writes. However, in the window between the outer `with self._lock`
block ending and `save()` starting, another thread can call `cancel()` or `add_message()`
and trigger their own `save()`. The result is two concurrent `save()` calls, both
serializing a snapshot and calling `_atomic_write`. While `atomic_write_json` uses
a temp-file rename (atomic at the OS level), the order of the two rename operations
is not deterministic. If the first `save()` snapshots a record that the second caller
has already cancelled, the surviving file will show the cancelled state — which is
correct. But if the second `save()` snapshots *before* the cancel, the file will show
the old state and the cancel will appear to have been lost after restart.

This is a TOCTOU between the logical record mutation and the disk representation.

**Suggested fix:** Hold `self._lock` for the snapshot *and* schedule the write within
a single lock window, or use a write-dedicated single-threaded executor so that
save operations are strictly sequenced. The simplest approach: make `_atomic_write`
callable without re-acquiring the lock (pass the snapshot directly rather than
re-snapshotting inside `save()`).

---

### ARCH-306 — Medium — `flush_all()` in `MessageBuffer` has a race on `_buffers`

**File:** `Cogtrix/src/assistant/poller.py:71–80`

```python
def flush_all(self) -> None:
    with self._lock:
        keys = list(self._buffers.keys())
        for key in keys:
            timer = self._timers.pop(key, None)
            if timer:
                timer.cancel()
    for key in keys:
        self._flush(key)
```

`_flush(key)` acquires `self._lock` again and calls `self._buffers.pop(key, [])`.
Between the first lock release and `_flush` acquiring the lock, the `_flush` timer
callback (which runs on a different thread) for any of those keys may have already
fired and called `_flush(key)`, popping the buffer. In that case, the `flush_all`
call to `_flush(key)` will pop an empty list and submit an empty batch to the
executor — which `handle_batch` handles gracefully (early return on empty list), so
there is no crash. However, the subtle bug is: `flush_all` cancels the timer first
*under the lock*, but the timer may have already fired (its body is in-flight) before
the cancel call. `threading.Timer.cancel()` only prevents the callback from *starting*;
it does not interrupt an already-running callback. So if the timer fires between the
timer dict lookup and `timer.cancel()`, both `_flush` (from the timer) and `flush_all`
will call `_flush(key)`. The timer-fired call wins the first lock, pops the buffer
to a non-empty batch, dispatches it, then flush_all pops an empty batch and submits
nothing. This is **correct behavior** but only by luck. If the timer fires *after*
`flush_all`'s `_flush(key)` call (because flush_all lost the lock race), the batch
is dispatched twice. This is a subtle double-dispatch bug.

**Suggested fix:** After cancelling the timer, check whether the timer is *still
alive* (i.e., the cancel succeeded before firing). If `timer.cancel()` returned
before the timer fired, the buffer is safe to flush by `flush_all`. If it had already
fired, skip the manual flush (the buffer is already empty). The reliable check is
`timer.finished.is_set()` (which `threading.Timer` sets whether it was cancelled or
completed).

---

### ARCH-307 — Medium — `_run_agent` swallows all exceptions including `UserCancelledRun`

**File:** `Cogtrix/src/assistant/handler.py:316–319`

```python
except Exception as exc:
    log.error("Agent error for session %s: %s", session.session_key, exc)
    response = "I encountered an error processing your message. Please try again."
    return response, set()
```

`UserCancelledRun` (imported from `src/agent/safety.py`) inherits from `Exception`.
In interactive mode, this exception is propagated to cancel the agent workflow. In
assistant mode, it is silently swallowed here, the fallback message is sent to the
user, and memory is updated as if the turn completed normally. The memory update will
record the fallback string as the AI response, polluting conversation history.

More broadly, swallowing `KeyboardInterrupt` (which inherits from `BaseException`)
would be impossible here since the bare `except Exception` does not catch it, but any
custom exception that signals an "operation intentionally aborted" condition is lost.

**Suggested fix:** Catch `UserCancelledRun` (and any other intentional-abort
exceptions) before the generic `except Exception` and return `(None, set())` or
re-raise, so that `handle()` can distinguish between agent errors and intentional
cancellations. In the cancellation path, memory should not be updated.

---

### ARCH-308 — Medium — `_build_system_prompt` reads from a file path with no size limit

**File:** `Cogtrix/src/assistant/service.py:353–358`

```python
content = path.read_text(encoding="utf-8").strip()
```

The system prompt file is read into memory with no size guard. A misconfigured path
pointing to a multi-GB file (e.g., a log file or a database file that happens to be
readable and ends in `.txt`) will exhaust process memory. This is a Low/Medium
availability risk.

**Suggested fix:** Read at most a sane maximum (e.g., 1 MB) using `path.read_bytes()`
with a size check on `path.stat().st_size`, or read incrementally and truncate.

---

### ARCH-309 — Medium — `MessageScheduler._dispatch_due` saves after quiet-hour deferrals without individual `_send_message` saves

**File:** `Cogtrix/src/assistant/scheduler.py:872–895`

The `_dispatch_due` method iterates the due list, defers quiet-hour messages (updating
`send_at` under the lock), calls `_send_message` for non-quiet messages, and then
calls `self.save()` once at the end. The `_send_message` call does not internally
call `save()` (see ARCH-301). This means that for a dispatch batch where some
messages are deferred by quiet hours and some are actually sent, the single trailing
`save()` captures all state changes. However, if the process is killed between the
last `_send_message` call and the `save()`, the quiet-hour deferral (the `send_at`
update) AND the sent-message status update (from `"sending"` to `"sent"`) are both
lost. On restart, the sent message will be retried. At-least-once delivery semantics
are preserved, but a duplicate delivery to the user occurs.

This is inherent in the current design. Documenting it here as a Medium finding
since duplicate delivery is a user-facing regression, not merely an internal state
issue.

**Suggested fix:** Call `self.save()` inside `_send_message` after the final status
write, so each delivery is persisted independently. The quiet-hour deferral is a
pure `send_at` update that can remain in the trailing `save()`.

---

### ARCH-310 — Medium — `DeferralManager._fire_record` reads `record.pending_messages` without re-acquiring the lock

**File:** `Cogtrix/src/assistant/deferral.py:563–615`

```python
def _fire_record(self, session_key: str, record: DeferredRecord, now: float) -> None:
    with self._lock:
        current = self._records.get(session_key)
        if current is None or current.status != "pending":
            return
        current.status = "firing"

    channel = self._channels.get(record.channel)
    ...
    messages = [self._dict_to_msg(d) for d in record.pending_messages]
```

After setting `current.status = "firing"` under the lock, the method reads
`record.pending_messages` **without** holding the lock. Concurrently, `add_message()`
checks `record.status != "pending"` and returns `False` (correctly refusing to add),
but `cancel()` can still run between the lock release and the `record.pending_messages`
read (cancel only sets `status = "cancelled"` and does not clear `pending_messages`).
The read of `pending_messages` from a record in `"firing"` status is therefore
racing against nothing harmful, but the record object is still mutable. If
`add_message` somehow bypassed the status check (impossible in current code), this
would be a data race on the list. As written, this is safe but fragile — a future
change to `add_message` that accepted `"firing"` records would silently introduce a
data race.

**Suggested fix:** Take a snapshot of `pending_messages` under the lock when
transitioning to `"firing"`:
```python
with self._lock:
    current.status = "firing"
    messages_snapshot = list(current.pending_messages)
```
Then use `messages_snapshot` rather than `record.pending_messages`.

---

### ARCH-311 — Low — `_get_append_lock` eviction loop can livelock under high contention

**File:** `Cogtrix/src/tools/file_ops.py:60–67`

```python
while len(_append_locks) > _APPEND_LOCK_MAX:
    oldest_key, candidate = next(iter(_append_locks.items()))
    with candidate._ref_lock:
        if candidate.ref_count == 0:
            _append_locks.popitem(last=False)
        else:
            _append_locks.move_to_end(oldest_key)
            break
```

When the registry is at capacity and every entry has `ref_count > 0` (all 256 paths
are actively being written to simultaneously), the loop breaks immediately because the
oldest candidate has `ref_count > 0`. This means a new path cannot be inserted into
the evicted slot: `_append_locks` remains at `_APPEND_LOCK_MAX` and the new path is
silently not evicted — but because the new `_RefLock` was already created and assigned
to `_append_locks[path]` *before* the while loop, the registry is at
`_APPEND_LOCK_MAX + 1` entries. Under sustained 256-concurrent-path contention, each
new path call adds one entry, growing the dict unboundedly. In practice, 256
simultaneous concurrent append-file operations on different paths is extremely
unlikely, making this a Low severity.

**Suggested fix:** The new entry is only added to `_append_locks` after eviction;
restructure so the `while` loop runs before insertion, and only inserts after
ensuring the registry has space.

---

### ARCH-312 — Low — `MCP close_all` races with `call_tool` on `self._loop`

**File:** `Cogtrix/src/mcp_client.py:538–558`

`close_all()` calls `self._loop.call_soon_threadsafe(self._loop.stop)`, then joins
the loop thread, then calls `self._loop.close()`. Concurrently, `call_tool()` may
call `_run()` which accesses `self._loop` under `self._loop_lock`. The access pattern
is:

```python
self._ensure_loop()
with self._loop_lock:
    loop = self._loop
# loop is used here without the lock
future = asyncio.run_coroutine_threadsafe(coro, loop)
```

If `close_all()` completes between the `with self._loop_lock` block and
`run_coroutine_threadsafe()`, the `loop` local variable refers to a closed loop,
and `run_coroutine_threadsafe` will raise `RuntimeError: Event loop is closed`. This
is caught by the `except Exception` in `call_tool()` and returned as an error string.
This was already tracked as BUG-090/063 and deferred. Documenting here for
completeness at Low severity since it only manifests on process exit.

---

### ARCH-313 — Low — `handle()` updates memory with `msg.text` after guardrail sanitization only sanitizes for knowledge extraction

**File:** `Cogtrix/src/assistant/handler.py:596,601–608`

```python
session.memory_manager.update(msg.text, response_for_memory)
...
sanitized_for_knowledge = (
    self._guardrails.sanitize_output(msg.text) if do_extract else None
)
```

The raw `msg.text` (which may contain PII or injection patterns that the input
guardrail allowed through because it was safe) is stored in memory. Only the
version passed to the knowledge store is sanitized. This is intentional per the
architecture (the memory stores the authentic conversation), but it means that if
a message contains a phone number or email that the `InputGuard` allowed (because it
is below the PII threshold), it will be persisted in the per-chat history JSON and
may be included in future context windows. This is a privacy-awareness item rather
than a security bug, but it represents an inconsistency between the knowledge store
(sanitized) and the conversation memory (raw).

---

### ARCH-314 — Low — `_reprocess_callback` timeout of 50ms can produce false positive retries on saturated executors

**File:** `Cogtrix/src/assistant/service.py:221–226`

```python
try:
    fut.result(timeout=0.05)
except TimeoutError:
    pass  # LLM call is running normally on the executor thread
except Exception:
    raise
```

The 50ms timeout distinguishes "executor rejected submission" from "LLM is running
slowly". Under a fully saturated executor (`max_concurrent` tasks all running), a
newly submitted task may queue for more than 50ms before a worker thread picks it up.
In that case, `fut.result(timeout=0.05)` raises `TimeoutError`, which is swallowed —
correct behavior. However, if the executor is saturated to the point that the future
completes (e.g., via an immediate exception inside `handle_batch`) in under 50ms but
the `except Exception` path re-raises it to `_fire_record`, the record is put into
backoff. This path is rare but structurally fragile: the 50ms window creates a narrow
race where a fast-failing `handle_batch` (e.g., a guardrail reject that returns
immediately) will succeed but appear as a timeout.

**Suggested fix:** Distinguish "task queued" (timeout) from "task raised quickly"
(exception) more reliably. After submitting, use `fut.done()` to check for immediate
completion before starting the timeout window.

---

### ARCH-315 — Low — `_sanitize_session_id` truncation can produce collisions

**File:** `Cogtrix/src/memory/manager.py:86–92`

```python
if len(sanitized) > _SESSION_ID_MAX_LEN:
    sanitized = sanitized[:_SESSION_ID_MAX_LEN]
    if sanitized.endswith("%"):
        sanitized = sanitized[:-1]
    elif len(sanitized) >= 2 and sanitized[-2] == "%":
        sanitized = sanitized[:-2]
```

After percent-encoding non-safe characters, the string is truncated to 200 characters
with protection against splitting a `%XX` triplet. However, two session IDs that
share the same first 200 encoded characters but differ only beyond that boundary will
collide onto the same filesystem path. In WhatsApp assistant mode, `session_key` is
`"whatsapp::<chat_id>"` where `chat_id` is typically `"<phone>@c.us"`. After
encoding, the prefix `whatsapp%3A%3A` is 14 characters, leaving 186 for the chat ID.
A WhatsApp `@lid` identifier is at most ~30 characters after encoding, so no real
collision exists for normal identifiers. The risk only materializes with pathological
session keys exceeding 200 encoded characters, which is currently impossible in
practice.

---

## Summary Table

| ID       | Severity | File                                           | Description                                                      |
|----------|----------|------------------------------------------------|------------------------------------------------------------------|
| ARCH-301 | High     | scheduler.py:937–939                           | Retry state not persisted after `_send_message`                  |
| ARCH-302 | High     | service.py:349–357                             | `system_prompt_file` read without path containment guard         |
| ARCH-303 | High     | scheduler.py:307–315                           | TOCTOU between ID resolution and cancel/edit authorization       |
| ARCH-304 | Medium   | handler.py:491–610                             | `session.lock` held across full LLM call duration                |
| ARCH-305 | Medium   | deferral.py:354                                | TOCTOU between record mutation and `save()`                      |
| ARCH-306 | Medium   | poller.py:71–80                                | `flush_all()` double-dispatch race with in-flight timer          |
| ARCH-307 | Medium   | handler.py:316–319                             | `_run_agent` swallows `UserCancelledRun`                         |
| ARCH-308 | Medium   | service.py:353–358                             | `system_prompt_file` read has no size limit                      |
| ARCH-309 | Medium   | scheduler.py:872–895                           | Duplicate delivery risk from missing per-send persist            |
| ARCH-310 | Medium   | deferral.py:586                                | `pending_messages` read without lock after status transition     |
| ARCH-311 | Low      | file_ops.py:60–67                              | Eviction loop livelocks under 256-path contention                |
| ARCH-312 | Low      | mcp_client.py:538–558                          | `close_all` vs `call_tool` race on closed loop                   |
| ARCH-313 | Low      | handler.py:596                                 | Raw user text stored in memory, only sanitized for knowledge     |
| ARCH-314 | Low      | service.py:221–226                             | 50ms timeout in `_reprocess_callback` can yield false positives  |
| ARCH-315 | Low      | manager.py:86–92                               | Session ID truncation collision for pathologically long IDs       |

---

## Decision

All High and Medium findings (ARCH-301 through ARCH-310) are routed to the `developer`
agent for implementation in Sprint 3. Low findings (ARCH-311 through ARCH-315) are
deferred to the backlog.

ARCH-304 (session lock held during LLM call) requires coordination between the
`architect` and `ai_designer` before implementation, as restructuring `handle()` into
prepare/run/commit phases has implications for the datamarking flow and the per-call
state objects.

ARCH-302 (system_prompt_file path guard) must be implemented before any deployment
where the config file is writable by a third party.
