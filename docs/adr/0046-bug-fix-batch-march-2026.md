# ADR-0046 — Bug-Fix Batch: 22 Issues, March 2026

**Status:** Accepted
**Date:** 2026-03-06
**Author:** Architect

---

## Context

A post-sprint audit identified 22 open issues spanning security, correctness, and
maintenance quality.  They were grouped into four implementation batches ordered by
risk; six were determined to require no code change.  This ADR records each fix
decision, the reasoning, and the consequences so the developer has an unambiguous
implementation brief.

---

## Batch 1 — Security / Critical (must land first)

### BUG-161 — RAG `vectordb_dir` absolute-path bypass

**File:** `src/tools/rag.py:53-64`

**Finding.** `configure_rag()` only validates path containment when the value is
*relative*.  An absolute path such as `/etc/passwd` bypasses the `is_relative_to`
check entirely.

**Decision.** Extend the existing branch so that absolute paths are also resolved
and checked:

```python
if "vectordb_dir" in config and config["vectordb_dir"] is not None:
    vdir = Path(str(config["vectordb_dir"]))
    if vdir.is_absolute():
        resolved = vdir.resolve()
    else:
        resolved = (Path.cwd() / vdir).resolve()
    cwd_resolved = Path.cwd().resolve()
    if not resolved.is_relative_to(cwd_resolved):
        raise ValueError(
            f"Path traversal detected in vectordb_dir: {config['vectordb_dir']!r}"
        )
```

**Consequences.** Any absolute path outside cwd will raise `ValueError` at
configuration time.  Operators who store their FAISS index outside the project
directory must set `vectordb_dir` to a relative path or use a symlink inside cwd.
This is the same policy already enforced by `file_ops.py`.

---

### BUG-API-013 — `validate_api_key` timing oracle

**File:** `src/api/auth.py:282-317`

**Finding.** Two separate code paths (`key_record is None or revoked` vs
`now > expires`) return different error detail codes (`UNAUTHORIZED` vs
`TOKEN_EXPIRED`).  A timing attacker can distinguish "key does not exist" from
"key exists but expired", leaking information about valid key prefixes.  Additionally,
`update_last_used` is called for expired keys (line 303), updating DB state for an
invalid credential.

**Decision.**
1. Move `await repo.update_last_used(...)` to *after* all validation checks pass —
   i.e., after the user lookup succeeds.
2. Replace the distinct `TOKEN_EXPIRED` detail in the expiry branch with the same
   `UNAUTHORIZED` / "Missing or invalid bearer token." response used for missing keys.

The expiry check branch becomes:

```python
if key_record.expires_at is not None:
    now = datetime.now(UTC)
    expires = key_record.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    if now > expires:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "UNAUTHORIZED", "message": "Missing or invalid bearer token."},
        )
```

`update_last_used` moves to after `user = await user_repo.get_by_id(...)` succeeds.

**Consequences.** All invalid API key requests return an identical response body,
closing the oracle.  Audit logs still record the attempt; the distinction is visible
in server-side logs, not in the API response.

---

### BUG-API-001 — Double-commit in `get_db`

**File:** `src/api/db/engine.py:79-85`

**Finding.** `get_db()` issues `await session.commit()` unconditionally on exit,
and every route handler that performs a write also calls `db.commit()` explicitly.
This causes a second commit on an already-clean transaction, which is harmless under
SQLite but wastes a round-trip under PostgreSQL and masks missing explicit commits in
new routes.

**Decision.** Remove the `await session.commit()` from `get_db()`.  The pattern
becomes:

```python
async def get_db() -> AsyncGenerator[AsyncSession]:
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
```

Route handlers that write already commit explicitly.  Read-only routes require no
change.

**Consequences.** Any route that writes without an explicit `db.commit()` will stop
persisting data silently.  The developer must audit all write routes and confirm each
has its own `await db.commit()`.  This is the correct separation: the DB session
factory has no knowledge of transaction scope.

---

## Batch 2 — High Correctness

### BUG-REGR-001 — `ApiConfirmationUI.read_choice()` 5-minute thread leak

**File:** `src/api/confirmation.py:125-141`

**Finding.** `read_choice()` captures the event reference *once* under the lock
before entering the poll loop.  If `render_prompt()` is called again concurrently
(displacing the old event by setting it and creating a new one), the polling thread
continues to hold the *old* event reference.  The old event has already been set, so
`event.wait()` returns immediately on the first call — this is actually safe for the
*old* caller (it breaks out).  However, there is a subtler case: if the displaced
caller blocked before the new `render_prompt()` ran and then loops while the new
event has not yet fired, it may return `_pending_action` which was updated for the
*new* confirmation, giving the wrong action to the first caller.

**Decision.** Re-read `self._pending_event` under the lock at each poll iteration and
break if it no longer matches the captured reference:

```python
def read_choice(self) -> str:
    with self._lock:
        event = self._pending_event
        my_event = event  # the event this caller owns

    if my_event is not None:
        deadline = time.monotonic() + _TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if my_event.wait(timeout=0.5):
                break
            with self._lock:
                if self._pending_event is not my_event:
                    # Displaced by a newer render_prompt(); stop polling.
                    break
                if self._cancel_requested:
                    break

    with self._lock:
        return self._pending_action
```

Note: when displaced, `_pending_action` has already been reset to `"n"` by
`render_prompt()` before the new event is installed.  The displaced caller correctly
returns `"n"` (deny) without waiting.

**Consequences.** Displaced confirmation callers now exit within one poll cycle
(0.5 s) instead of potentially running for 5 minutes.  The deny-on-displacement
behaviour is unchanged.

---

### BUG-REGR-003 — `_build_run_config` called outside `turn_lock`

**File:** `src/api/routes/sessions.py:436-447`

**Finding.** In `patch_session`, the LLM is built with `asyncio.to_thread` (correct —
network I/O outside the lock), but `_build_run_config` is then called *outside*
`async with live_session.turn_lock`.  A concurrent agent turn can observe a session
where `live_session.llm` has been updated but `live_session.run_config` has not yet
been swapped.

**Decision.** Move the `_build_run_config` call inside the lock block.
`_build_run_config` is a pure in-memory operation (no I/O) so holding `turn_lock`
across it is safe:

```python
new_llm = await asyncio.to_thread(_build_llm, new_config, request.app.state)
async with live_session.turn_lock:
    new_run_config = _build_run_config(
        new_llm, live_session.session_state, new_config, request.app.state
    )
    live_session.llm = new_llm
    live_session.config = new_config
    live_session.run_config = new_run_config
invalidate_llm_caches()
```

**Consequences.** `turn_lock` is held for a slightly longer (but still sub-millisecond)
duration.  The atomic swap eliminates the window where `llm` and `run_config` are
inconsistent.

---

### BUG-167 — Empty `agent_messages=[]` treated as `None` in three memory modes

**Files:**
- `src/memory/modes/conversation.py:204`
- `src/memory/modes/code.py:348`
- `src/memory/modes/reasoning.py:491`

**Finding.** All three files use `if agent_messages:` to detect whether caller
passed a message chain.  An explicitly empty list `[]` (a valid state — the agent
responded with no intermediate tool calls) falls into the legacy `AIMessage(content=ai_response)`
path, potentially duplicating the final AI message.

**Decision.** Change all three sites to `if agent_messages is not None:`.  The
semantics become: `None` means "caller did not supply a chain — synthesise one from
`ai_response`"; `[]` or a populated list means "use exactly what was provided".

Three identical one-line changes, one per file.

**Consequences.** When `agent_messages=[]` is passed, no AI message is appended to
history.  This is correct: an empty chain means the agent returned nothing.  Callers
that currently rely on truthiness testing will be unaffected because they only pass
`None` or a non-empty list.

---

### BUG-138 — Edit fallback memory/channel divergence

**File:** `src/assistant/handler.py:404-420`

**Finding.** When `edit_last_reply` is requested and the channel edit fails, the
handler falls back to an immediate send.  If that fallback send *also* fails (line
418-419), the function still returns `fallback_text`, causing memory to record text
the user never received.

**Decision.** When the fallback send fails, return `None` to signal "nothing was
delivered":

```python
result = channel.send(msg.chat_id, fallback_text)
if result.ok and result.message_id:
    session.last_sent_message_id = result.message_id
if not result.ok:
    log.warning("Failed to send fallback reply to %s via %s", msg.chat_id, channel.name)
    return None   # nothing delivered — do not record in memory
return fallback_text
```

Callers of `_route_response` already handle a `None` return to suppress memory
updates (the same path taken by `suppress_reply`).  Verify the caller chain handles
`None` from `_route_response` without crashing.

**Consequences.** If both edit and fallback send fail, the turn is silently dropped
from memory, which is preferable to recording a message the user never received.
A WARNING-level log is emitted in both failure cases for observability.

---

## Batch 3 — Medium Severity

### BUG-API-009 — `decode_cursor` `UnicodeDecodeError`

**File:** `src/api/pagination.py:23`

**Decision:** NOT A BUG.  The existing `except Exception as exc: raise ValueError`
wrapping already catches `UnicodeDecodeError` and re-raises it as `ValueError`,
which FastAPI converts to a 422.  No code change needed.

---

### BUG-API-012 — `_WSLogHandler` stale event loop

**File:** `src/api/routes/system.py:129-145`

**Finding.** The handler stores `self._loop` at construction time and uses it in
`emit()`.  If the handler is somehow reused across event-loop restarts (rare in
production but possible in tests), `call_soon_threadsafe` will call into a closed
loop.

**Decision.** Replace the stored loop reference in `emit()` with `asyncio.get_running_loop()`
wrapped in `try/except RuntimeError`.  However, `emit()` is called from background
logging threads, not from a coroutine, so `get_running_loop()` will raise
`RuntimeError` (no running loop in a background thread).  The correct fix is to keep
the stored loop but guard `call_soon_threadsafe` against `RuntimeError`:

```python
def emit(self, record: logging.LogRecord) -> None:
    try:
        msg = { ... }

        def _safe_put() -> None:
            try:
                self._queue.put_nowait(msg)
            except asyncio.QueueFull:
                pass

        try:
            self._loop.call_soon_threadsafe(_safe_put)
        except RuntimeError:
            pass  # loop is closed or not running
    except Exception:
        pass
```

**Consequences.** Stale handler instances that outlive the event loop emit silently
rather than raising.  This is the standard pattern for cross-thread queue bridges.

---

### BUG-166 — `_sanitize_session_id` truncation leaves incomplete percent-triplet

**File:** `src/memory/manager.py:87-93`

**Finding.** After truncating to 200 chars the code checks for a trailing `%` or a
`%` at `[-2]`, but misses the case where truncation cuts after the first hex digit of
a three-byte sequence (e.g. `...%2` — the `E` was cut).  In that case `sanitized[-1]`
is a hex digit, not `%`, so neither existing guard fires.

**Decision.** After truncation, apply a single regex strip:

```python
import re as _re
_INCOMPLETE_PCT = _re.compile(r"%[0-9A-Fa-f]?$")

if len(sanitized) > _SESSION_ID_MAX_LEN:
    sanitized = sanitized[:_SESSION_ID_MAX_LEN]
    sanitized = _INCOMPLETE_PCT.sub("", sanitized)
```

This replaces the two `endswith`/`[-2]` checks with one pattern that covers all
three cases (`%`, `%X`, `%XY` already complete — the last case leaves nothing to strip).

**Consequences.** The resulting session ID is at most 199 chars instead of 200 in
edge cases where truncation splits a triplet.  Bijectivity is preserved — the
stripped prefix is never used as a valid identifier.

---

### BUG-168 — `ReasoningMemoryMode.clear()` missing field resets

**File:** `src/memory/modes/reasoning.py:520-539`

**Finding.** `clear()` resets all domain-specific fields but omits `_turn_count`
and `_section_ts`.  After a `clear()`, the section-freshness gate continues to count
turns from the previous value, causing stale sections to be incorrectly included or
excluded.

**Decision.** Add to `clear()`:

```python
self._turn_count = 0
self._section_ts = {}
```

Place immediately before or after the existing `self._messages = []` reset.

**Consequences.** `clear()` now produces a fully initialised state consistent with
`__init__`.  Section-freshness gating resets to zero turns elapsed.

---

### BUG-143 — `safety.py` private `_run` fallback

**File:** `src/agent/safety.py:156`

**Finding.** `tool.func if hasattr(tool, "func") else tool._run` directly accesses
the LangChain private attribute `_run` as a fallback, which may break on future
LangChain versions.

**Decision.** Use the public `invoke` method as an intermediate fallback:

```python
original_func = (
    getattr(tool, "func", None)
    or getattr(tool, "invoke", None)
    or tool._run
)
```

Keep `_run` as the last resort so existing behaviour is preserved if neither public
attribute is present.

**Consequences.** Slightly more resilient to LangChain API changes.  The call
signature of `invoke` differs from `func` (accepts a `dict` rather than `**kwargs`);
this is the same wrapping already done by LangChain's own `StructuredTool.invoke`.
No behaviour change for the common case (`tool.func` is always present on
`StructuredTool`).

---

### BUG-142 — `last_sent_message_id` not set after guardrail-block send

**File:** `src/assistant/handler.py:231`

**Finding.** When the guardrail pipeline blocks a message and sends `_BLOCKED_RESPONSE`,
`channel.send()` is called but the returned `SendResult` is discarded.  If the send
succeeds, `session.last_sent_message_id` is not updated, so a subsequent
`edit_last_reply` call will attempt to edit the *previous* message instead.

**Decision.** Capture the result and update the session:

```python
result = channel.send(msg.chat_id, _BLOCKED_RESPONSE)
if result.ok and result.message_id:
    session.last_sent_message_id = result.message_id
return False
```

**Consequences.** Guardrail-block responses become editable, consistent with all
other send paths.

---

### BUG-140 — `ChatRateLimiter` cleanup threshold too high

**File:** `src/assistant/guardrails.py`

**Finding.** `_cleanup_stale()` is triggered only when `len(self._windows) > 1000`.
For a deployment serving many short-lived chats, the window dict can grow to 1000
entries before any cleanup occurs.  This is a memory management concern, not a
correctness bug.

**Decision.** Lower the cleanup threshold from `> 1000` to `> 100` to reduce steady-
state memory usage.  The same change applies to both the `ChatRateLimiter._windows`
check and the `ViolationTracker._violations` check (also threshold 1000 at line 498).

**Consequences.** `_cleanup_stale()` is called more frequently.  The cleanup scan is
O(n) over the dict; at 100 entries the overhead is negligible.  In practice, cleanup
frequency is bounded by incoming message rate, not a tight loop.

---

### BUG-145 — `MessageBuffer.flush_all()` lock ordering race

**File:** `src/assistant/poller.py:71-80`

**Finding.** `flush_all()` acquires the lock, cancels all timers, releases the lock,
then calls `self._flush(key)` for each key.  `_flush()` re-acquires the lock to pop
the buffer.  Between the lock release and `_flush()` re-acquiring it, a debounce
timer that was cancelled but already-firing (race between `cancel()` and the timer
callback being dispatched by the OS) can also call `_flush()`, which pops the buffer
first — leaving `flush_all()`'s call to `_flush()` a no-op (correct: empty batch is
dropped).  However, more dangerously: a new message arriving between the two lock
acquisitions can add itself to a key that `flush_all()` believes it already owns,
causing that message to be dispatched *twice* — once by `flush_all()` and once by
the new debounce timer.

**Decision.** Extract the buffer contents under the lock in `flush_all()` and
dispatch without calling `_flush()`:

```python
def flush_all(self) -> None:
    """Force-flush all pending buffers (called on shutdown)."""
    with self._lock:
        batches = {}
        for key in list(self._buffers.keys()):
            timer = self._timers.pop(key, None)
            if timer:
                timer.cancel()
            batches[key] = self._buffers.pop(key, [])

    for batch in batches.values():
        if not batch:
            continue
        messages = [m for m, _ in batch]
        channel = batch[0][1]
        self._executor.submit(self._handler.handle_batch, messages, channel)
```

By popping the buffers inside the lock, any racing timer or new `add()` call
operates on a fresh (empty) buffer and dispatches independently.  `flush_all()` owns
exactly the messages that were in the buffer at the moment of the lock.

**Consequences.** Messages added after `flush_all()` runs are dispatched by their
own new timers.  This is the correct shutdown semantic.  `_flush()` is unchanged
and continues to serve timer-fired dispatches.

---

## Batch 4 — Low Severity / Maintenance

### BUG-141 — `_clear_provider_cache` dead code

**File:** `src/providers/__init__.py:80-83`

**Finding.** `_clear_provider_cache()` is defined but has zero call sites and is not
exported from `__init__.py`.  It has been superseded by `invalidate_llm_caches()` in
`runner.py`.

**Decision.** Delete the function.  No callers exist; grep confirms a single
definition and no imports.

**Consequences.** Eliminates dead code.  If a future need arises to clear the
provider module cache, it can be re-added with an explicit call site.

---

### BUG-131 — `_locally_archived` / `_seen_ids` unprotected

**File:** `src/assistant/channels/whatsapp.py`

**Decision:** SAFE BY DESIGN.  Both sets are mutated exclusively from the poll
thread (one thread per channel, enforced by `ChannelPoller`).  No lock is required
and adding one would introduce false contention.  Document with an inline comment:
`# Mutated only from the poll thread — no lock needed.`

---

### BUG-132 — `_MONO_OFFSET` DST skew

**File:** `src/assistant/guardrails.py`

**Decision:** NOT A BUG.  The offset is used only to convert `time.monotonic()`
readings to approximate wall-clock timestamps *at persistence boundaries*.  Stored
timestamps are in UTC (unaffected by DST).  The approximation error is bounded by
the offset drift since process start, which is typically < 1 s.  Document with an
inline comment: `# Approximation — monotonic→UTC conversion for persistence only.`

---

### BUG-134 — `do_extract` accessed outside `session.lock`

**File:** `src/assistant/handler.py`

**Decision:** SAFE BY DESIGN.  `_run_agent()` is only ever called while `session.lock`
is held by the per-chat processing path.  Document with an inline comment.

---

### BUG-137 — FAISS not flushed on fast shutdown

**File:** `src/assistant/knowledge.py:274-282`

**Finding.** `flush()` skips the FAISS write if `_embeddings_ready` is not set.
If the process shuts down before the background embedding-setup thread finishes
signalling `_embeddings_ready`, in-memory FAISS data is lost even though
`self._vectorstore` may already have been populated by `_setup_embeddings`.

**Decision.** In `flush()`, write the FAISS index if `self._vectorstore is not None`
regardless of `_embeddings_ready`:

```python
def flush(self) -> None:
    """Cancel any pending FAISS timer and write the index immediately."""
    with self._faiss_timer_lock:
        if self._faiss_save_timer is not None:
            self._faiss_save_timer.cancel()
            self._faiss_save_timer = None

    if self._vectorstore is not None:   # removed _embeddings_ready guard
        self._write_faiss_index()
```

The `_embeddings_ready` guard was only present to prevent writing a partial/unready
index during normal operation.  At flush (shutdown) time, writing whatever is
available is preferable to losing data.

**Consequences.** On very fast shutdown where `_setup_embeddings` is mid-run, the
written index may be partially populated.  On next startup, the index will be
reloaded and updated with any new facts, so partial data is harmless.

---

### BUG-144 — cwd-dependent path in `_build_system_prompt`

**File:** `src/agent/core.py`

**Decision:** BY DESIGN.  The system prompt includes the runtime working directory
as context for the LLM.  If `cwd` changes between sessions, the prompt correctly
reflects the new value.  No change needed.

---

### BUG-164 — `_validate_path` redundant pre-check

**File:** `src/tools/file_ops.py`

**Decision:** DEFENCE IN DEPTH, NOT A BUG.  The `".." in path` pre-check provides a
fast early exit for the most common traversal pattern before the more expensive
`resolve()` + `is_relative_to()` call.  Both checks together are the correct
security boundary.  No change needed.

---

## Implementation Order for Developer

| Priority | Bug IDs | Rationale |
|---|---|---|
| 1 — ship first | BUG-161, BUG-API-013, BUG-API-001 | Security and DB integrity |
| 2 | BUG-REGR-001, BUG-REGR-003, BUG-167, BUG-138 | High correctness, low risk of breakage |
| 3 | BUG-API-012, BUG-166, BUG-168, BUG-143, BUG-142, BUG-140, BUG-145 | Medium, grouped by file |
| 4 | BUG-141, BUG-137 | Deletion and minor guard change |
| Doc-only | BUG-131, BUG-132, BUG-134, BUG-144, BUG-164 | Inline comment only, no logic change |
| No action | BUG-API-009 | Already handled correctly |

**Route-handler audit required for BUG-API-001:** before merging, the developer must
grep for all write-capable route handlers and confirm each calls `await db.commit()`
explicitly.  A helper function `_ensure_commit` should not be introduced — the
explicit commit per handler makes transaction scope clear.

---

## Affected Files Summary

| File | Bugs Fixed |
|---|---|
| `src/tools/rag.py` | BUG-161 |
| `src/api/auth.py` | BUG-API-013 |
| `src/api/db/engine.py` | BUG-API-001 |
| `src/api/confirmation.py` | BUG-REGR-001 |
| `src/api/routes/sessions.py` | BUG-REGR-003 |
| `src/api/routes/system.py` | BUG-API-012 |
| `src/memory/modes/conversation.py` | BUG-167 |
| `src/memory/modes/code.py` | BUG-167 |
| `src/memory/modes/reasoning.py` | BUG-167, BUG-168 |
| `src/memory/manager.py` | BUG-166 |
| `src/assistant/handler.py` | BUG-138, BUG-142 |
| `src/assistant/guardrails.py` | BUG-140 |
| `src/assistant/poller.py` | BUG-145 |
| `src/assistant/knowledge.py` | BUG-137 |
| `src/agent/safety.py` | BUG-143 |
| `src/providers/__init__.py` | BUG-141 (deletion) |
