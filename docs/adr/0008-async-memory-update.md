# ADR 0008 — Background Memory Update After Agent Response

- **Status:** Accepted
- **Date:** 2026-02-26
- **Deciders:** Architect
- **Relates to:** Issue #32 (separate models from providers), post-response UX freeze

---

## Context

After the agent's answer is rendered to the terminal in interactive mode, the
code at `cogtrix.py:4207-4209` calls:

```python
if _is_valid_response(output):
    memory_manager.update(original_input, output, agent_messages=turn_msgs or None)
    memory_manager.save()
```

`update()` appends messages and then, inside `_maybe_summarize()`, may make two
slow I/O calls on the **main thread**:

1. `generate_summary()` — an LLM call via `llm.invoke()` (~2.4 s typical).
2. `self._vector_store.add_messages()` — calls the embedding API and inserts into
   a FAISS index (~20 s with an Ollama embedding model, zero success-path logging).

`save()` persists the FAISS index and the JSON history to disk (~0.1 s, negligible).

The result is a silent 20–25 second pause between the rendered answer and the next
prompt character:

```
─── Agent ────────────────────────────────────────
  [answer]
                            76.1s  76,954↑  2,854↓
──────────────────────────────────────────────────
  [25 SECOND PAUSE — no spinner, no feedback]
❯
```

### Affected call sites

| Location | Blocking? | Notes |
|---|---|---|
| `cogtrix.py:4207-4209` | Yes — main thread | Interactive REPL, primary target |
| `cogtrix.py:2743-2744` | Yes — main thread | `run_single_prompt` (non-interactive); less critical since process exits after |
| `cogtrix.py:3826-3827` | Yes — main thread | `/think` slash command |
| `cogtrix.py:3886-3889` | Yes — main thread | `/delegate` slash command |
| `src/assistant/handler.py:167-169` | Yes — session lock | Assistant mode; BUG-038 already moved send before update but the session lock still blocks during summarization |

### What `prepare_context()` reads on the next turn

`prepare_context()` in every memory mode reads:

- `self._messages` — the sliding-window list. This **must** be populated before
  `prepare_context()` runs.
- `self._summary` and `self._summary_msg_idx` — the rolling summary. These are
  _supplementary_: if stale by one turn they degrade quality slightly but do not
  break correctness.
- `self._vector_store.recall()` — semantic recall. Also supplementary; stale by
  one turn is acceptable.

This distinction is the architectural hinge for the proposed solution.

### Thread-safety inventory

- `SessionVectorStore` already wraps all mutations and reads in `self._lock`
  (an `threading.RLock()`), added in the BUG-045 fix.
- `BaseMemoryManager._summary` and `_summary_msg_idx` are plain Python attributes
  with no lock. They are only accessed from `_maybe_summarize()` (write) and
  `_build_hybrid_prefix()` via `prepare_context()` (read).
- `self._messages` is a plain Python list. It is written in `update()` and read
  in `prepare_context()` and `save()`.

---

## Options Considered

### Option A — Full async (asyncio)

Convert the REPL loop to asyncio and `await` the memory operations.

**Rejected.** The main interactive loop and all LLM calls use synchronous
LangChain APIs. Converting to asyncio would require touching every call site in
`cogtrix.py` (~4 400 lines), the orchestration pipeline, and all tool wrappers.
The blast radius is disproportionate to the problem.

### Option B — Deferred summarization (skip on every Nth turn)

Instead of backgrounding, delay `_maybe_summarize()` until summarization would
not visibly block the user (e.g., only trigger it inside `prepare_context()`
before the next LLM call, when the spinner is already running).

**Partially attractive** but changes the semantics of `_maybe_summarize()` in a
way that interacts with vector recall ordering — the batch that feeds
`add_messages()` is determined by the gap between `_summary_msg_idx` and
`window_start`. Deferring means the main-thread spinner would still include the
embedding call during the _next_ turn's preparation, just displaced in time.
The user would still encounter a slow turn, just not the current one. This option
also does not address the zero-feedback problem.

### Option C — Split update into fast-path and slow-path, run slow-path in a daemon thread

Decompose `update()` at the `MemoryManager` base-class level into:

1. **Fast path** (synchronous, main thread): append `self._messages` with the
   new human + AI messages. No LLM calls, no embedding calls. Completes in
   microseconds.
2. **Slow path** (daemon thread): run `_maybe_summarize()` and the disk `save()`.
   The thread holds a reference to the manager instance and its own snapshot of
   the batch variables it needs.

A coordination primitive (`threading.Event` set on thread completion) allows
`prepare_context()` to join the background thread if it happens to still be
running when the next turn starts — ensuring a consistent view before context is
assembled.

**Chosen.** See Decision section.

### Option D — `ThreadPoolExecutor` with a per-session queue

Maintain a single-worker `ThreadPoolExecutor` per `MemoryManager` instance.
Submit the slow path as a `Future`; `prepare_context()` calls `future.result()`
with a timeout if a future is pending.

This is effectively Option C with a heavier wrapper. The per-session executor
adds bookkeeping overhead and complicates lifetime management (shutdown on
`/session` switch, `/mode` switch, and process exit). The `threading.Thread` +
`threading.Event` pattern from Option C is simpler and sufficient for the
single-background-task-per-manager cardinality.

### Option E — In-process work queue (single global background thread)

All memory managers enqueue their slow-path work into a shared `queue.Queue`
consumed by one background thread.

Rejected because it introduces a global singleton with session-ordering semantics
that are hard to reason about (e.g., does an enqueued job for session A block
session B?). Also complicates shutdown ordering.

---

## Decision

Implement **Option C**: split `BaseMemoryManager.update()` into a synchronous
fast path and an asynchronous slow path executed in a daemon thread.

### Invariants

1. `self._messages` is always updated synchronously before the next prompt cycle
   can begin.
2. `self._summary`, `self._summary_msg_idx`, and `self._vector_store` state may
   lag by at most one turn (the duration of a single background job).
3. If the user types faster than one turn, `prepare_context()` will join the
   background thread before reading summary/vector state.
4. The background thread is daemon so it does not prevent process exit.

### Concurrency model

The following state is protected:

| State | Protection mechanism |
|---|---|
| `_messages` | Written only on the main thread (or session lock in assistant mode); no cross-thread sharing |
| `_summary`, `_summary_msg_idx` | Protected by a new `threading.Lock` (`_hybrid_lock`) on `BaseMemoryManager` |
| `SessionVectorStore` internals | Already protected by `SessionVectorStore._lock` (RLock) |
| Disk files (JSON history, FAISS index, hybrid meta JSON) | Written only from the slow-path thread; multiple concurrent writes to the same session are prevented by the join-before-next-turn guarantee |

---

## Consequences

### Positive

- The user sees the prompt immediately after the agent answer in interactive mode.
- The 25-second freeze disappears without any change to UX, prompts, or tool logic.
- All three memory modes benefit automatically because the change is in the base
  class.
- Assistant mode: the session lock is released sooner (summarization no longer
  blocks inside the lock — see assistant-mode details below).

### Negative / Risks

- Introduces background threading into `MemoryManager`, which was previously
  single-threaded. The invariant that `prepare_context()` joins the background
  thread mitigates this, but adds cognitive complexity.
- A crash (SIGKILL, OOM) during the background thread's disk write could leave
  the FAISS index partially written. This is already possible today (the process
  can be killed mid-write); the risk profile does not worsen.
- The `/model` and `/mode` slash commands in `cogtrix.py` call `memory_manager.save()`
  synchronously before recreating the manager. They must join any pending
  background thread first, otherwise the new `save()` call races with the
  still-running thread.

---

## Exact Changes Required

### 1. `src/memory/manager.py` — `BaseMemoryManager`

Add to `__init__`:
```python
import threading

self._hybrid_lock = threading.Lock()
self._bg_thread: threading.Thread | None = None
```

Add a new method `_run_slow_path(batch, messages_snapshot, window_size)`:
```python
def _run_slow_path(
    self,
    batch: list[Any],
    messages_snapshot: list[Any],
    window_size: int,
) -> None:
    """Execute summarization and disk persistence on a background thread.

    Called from _schedule_slow_path(). Acquires _hybrid_lock for all
    writes to _summary and _summary_msg_idx.
    """
    t0 = time.monotonic()
    try:
        from src.memory.summarizer import generate_summary

        with self._hybrid_lock:
            summary_before = self._summary
            idx_before = self._summary_msg_idx

        new_summary = generate_summary(self._llm, batch, summary_before)
        if new_summary is not None:
            with self._hybrid_lock:
                self._summary = new_summary
                self._summary_msg_idx = idx_before + len(batch)
            log.debug(
                "Background summary updated in %.2fs, covers %d messages",
                time.monotonic() - t0,
                self._summary_msg_idx,
            )

            if self._vector_store is not None:
                t1 = time.monotonic()
                self._vector_store.add_messages(batch)
                log.debug(
                    "Background vector embedding completed in %.2fs",
                    time.monotonic() - t1,
                )

        self._save_bg()
    except Exception as exc:
        log.warning("Background memory update failed: %s", exc)
```

Add `_save_bg()` as an internal hook for the background thread to call `save()`
without re-entering any locks held by the calling thread. For `BaseMemoryManager`
this is just `self.save()`, but subclasses that override `save()` with fast-path
file writes already dispatch to `super().save()` for hybrid meta and vector store.
The background thread only needs to write the parts modified by the slow path
(`_save_hybrid_meta()` and `self._vector_store.save()`), not the message JSON
(which should be written synchronously as part of the fast path). See item 2
below.

Modify `_maybe_summarize()` to become `_schedule_slow_path()`:
- Check whether `unsummarized_count >= _SUMMARY_BATCH_SIZE` (same gate as
  today).
- If a previous background thread is still running, let it run; only one
  background job per manager can be outstanding at a time.
- Capture the batch slice and schedule `_run_slow_path()` on a new daemon thread.
- Store the thread handle in `self._bg_thread`.

Add `join_background()` method:
```python
def join_background(self, timeout: float = 60.0) -> None:
    """Block until any running background memory job completes."""
    t = self._bg_thread
    if t is not None and t.is_alive():
        t.join(timeout=timeout)
```

Modify `prepare_context()` — it is abstract, so add a concrete preamble helper:
```python
def _wait_for_background(self) -> None:
    """Join the background slow-path thread before reading hybrid state."""
    self.join_background()
```

Each subclass's `prepare_context()` must call `self._wait_for_background()` at
its start (before building the context prefix that reads `self._summary`).

### 2. `src/memory/modes/conversation.py`, `code.py`, `reasoning.py`

In `update()` of each mode:
- Append messages to `self._messages` synchronously (fast path, unchanged).
- Replace the call `self._maybe_summarize(self._messages, window_size)` with
  `self._schedule_slow_path(self._messages, window_size)`.

In `save()` of each mode:
- `self.store.save_history(...)` (message JSON) must remain synchronous.
- The call `super().save()` (which writes hybrid meta + FAISS) can move to the
  background thread's `_save_bg()`.
- Add `self.join_background()` at the top of `save()` so that an explicit `save()`
  call (e.g., from `/mode` switch) waits for any running background job before
  writing the authoritative state.

### 3. `cogtrix.py` — Interactive REPL loop (`~line 4207`)

No change needed at this call site. The split between fast path and slow path is
entirely within `MemoryManager`. The message append happens synchronously, so the
next `prepare_context()` always sees a fully updated message list.

The `/mode` switch at `~line 3373` and `/session` switch at `~line 3608` both
call `memory_manager.save()` before replacing the manager. Because `save()` now
calls `join_background()` first, the switch is safe without any additional change.

### 4. `src/assistant/handler.py`

The `session.lock` in `handle()` currently spans the full
`update() + save()` block. With the change, `update()` returns almost
immediately after appending messages (fast path) and the slow path runs as a
daemon thread _outside_ the session lock. No structural change is needed in
`handler.py`. The existing `try/except` around the memory update block
(`lines 166-170`) remains sufficient.

Note: the background thread accesses `session.memory_manager` state after the
session lock is released. This is safe because:
- `self._messages` is only written inside `update()`, which runs under the
  session lock; the background thread only reads a snapshot of `self._messages`
  in the batch slice, which was captured under the lock.
- `self._summary` and `self._summary_msg_idx` are protected by `_hybrid_lock`.
- `SessionVectorStore` has its own `_lock`.

### 5. Observability — add timing logs

The currently invisible embedding operation (`add_messages`) should gain
`log.debug()` calls for:
- Time to complete `generate_summary()` (LLM call duration).
- Time to complete `add_messages()` (embedding + FAISS insert duration).
- A warning if either exceeds a threshold (e.g., 30 s) to surface pathological
  slowness in `--debug` mode.

These are added inside `_run_slow_path()` as shown in item 1 above.

In `SessionVectorStore.add_messages()` itself, add entry/exit `log.debug()`
calls so that the duration is visible with `--debug` even without the background
thread context:
```python
log.debug("Vector recall: embedding %d texts", len(texts))
# ... existing FAISS call ...
log.debug("Vector recall: add_messages completed in %.2fs", elapsed)
```

---

## Implementation Notes for the Developer

1. Import `threading` and `time` at the top of `src/memory/manager.py`.
2. The slow-path thread must capture all necessary arguments by value (batch
   slice, current `_summary` value, current `_summary_msg_idx`). It must not
   hold a reference to the live `self._messages` list since the main thread
   continues to append to it.
3. The `join_background()` call in `save()` must come before any file write,
   not after — otherwise a race between the thread's `_save_bg()` and the
   foreground `save()` could corrupt the FAISS index.
4. The gate condition (`unsummarized_count >= _SUMMARY_BATCH_SIZE`) must be
   evaluated on the main thread inside `_schedule_slow_path()` before launching
   the thread. This preserves the existing no-op behaviour when the batch
   threshold has not been reached.
5. If a background thread is still running when `_schedule_slow_path()` is
   called again (i.e., the user typed faster than one summary cycle), do not
   launch a second thread. Instead, allow the existing thread to continue and
   return immediately. The next call to `prepare_context()` will join it.
6. `_run_slow_path()` must capture `self._summary` and `self._summary_msg_idx`
   under `_hybrid_lock` at the start of the background function (not at the
   point of scheduling), to avoid a TOCTOU issue if another summary fires
   between scheduling and execution.
7. For non-interactive mode (`run_single_prompt` at `cogtrix.py:2743-2744`),
   the process may exit immediately after `save()`. The `save()` method now
   calls `join_background()` first, so the background thread will complete
   before the process exits. No change is needed at the call site.

---

## Deferred / Out of Scope

- **Spinner for background memory activity**: a dim "saving memory..." status
  would be nice UX but is out of scope for this fix. The `_spinner` in
  `cogtrix.py` is driven by the agent run and stops before the memory update.
  Adding a second, optional post-response spinner is an interface-designer
  decision.
- **Summarization model override**: the ADR for context compression already
  specifies a `model` field for a cheaper/faster compression model. The same
  config field can serve as the summarization model override, but wiring it is
  a separate task.
- **Summarization config disable**: the existing `summarization: false` config
  gate is preserved unchanged. When summarization is disabled, no background
  thread is launched.
