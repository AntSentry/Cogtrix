# ADR 0009 — Eliminate Live List Reference Passed to Background Memory Thread

- **Status:** Proposed
- **Date:** 2026-02-26
- **Deciders:** Architect
- **Relates to:** ADR 0008 (background memory update), Memory threading correctness

---

## Context

ADR 0008 introduced a daemon background thread (`_run_slow_path`) to offload
summarization and vector embedding after each conversation turn.
`_schedule_slow_path()` in `src/memory/manager.py` (line 300) captures the
batch slice with:

```python
batch = list(messages[unsummarized_start:unsummarized_end])
```

The `messages` argument is `self._messages` — the live list instance owned by
the subclass (e.g., `ConversationMemoryManager._messages`).  At the point of
the slice (`list(messages[...])`) a shallow copy of the **elements** in the
slice is made, which is correct.

However, there is a latent TOCTOU hazard:

1. The thread launches with `batch` (a new list of the same message objects).
2. On the main thread, the next call to `update()` may append new messages to
   `self._messages` while the background thread is iterating over `batch`.
3. Because Python list elements are object references, mutating a message
   object (e.g., stamping a timestamp with `_set_msg_ts`) that is already
   inside `batch` would be visible to the running thread.

In the current code, `_set_msg_ts` is called before `_schedule_slow_path`, so
message objects are fully constructed before being handed off.  However this
ordering is an implicit convention, not a structural guarantee.  Future
maintainers editing `update()` in any of the three mode subclasses could
inadvertently break it.

A secondary issue: `_schedule_slow_path` reads `self._summary_msg_idx` on the
main thread (line 263) but reads `self._summary` inside the background thread
(line 319) under `_hybrid_lock`.  These two reads are not atomic relative to
each other.  If a concurrent `from_dict()` or `_load_hybrid_meta()` call
updates both fields simultaneously (e.g., during a `/session` switch), the
background thread could observe an inconsistent pair: the old index with the
new summary.

### Scope

- `src/memory/manager.py`: `_schedule_slow_path` (line 252), `_run_slow_path`
  (line 312)
- `src/memory/modes/conversation.py`: `update` (line 166), line 217
- `src/memory/modes/code.py`: `update`, line 329
- `src/memory/modes/reasoning.py`: `update`, line 421

---

## Options Considered

### Option A — Snapshot summary index atomically with batch capture

At the point of scheduling, hold `_hybrid_lock` while capturing both
`_summary_msg_idx` (already read on main thread) and `_summary` (currently
read inside the background thread):

```python
with self._hybrid_lock:
    summary_before = self._summary
    unsummarized_start = self._summary_msg_idx
# ... compute indices ...
batch = list(messages[unsummarized_start:unsummarized_end])
thread_args = (batch, unsummarized_end, summary_before)
```

The thread receives `summary_before` directly, eliminating the re-read under
lock inside `_run_slow_path`.

**Advantage:** removes the TOCTOU on summary state; minimal change.

**Disadvantage:** does not address the convention dependency on message-object
immutability after scheduling.

### Option B — Deep-copy batch elements (chosen)

Replace the shallow slice with a deep copy of each message object:

```python
import copy
batch = [copy.copy(m) for m in messages[unsummarized_start:unsummarized_end]]
```

LangChain `BaseMessage` objects are Pydantic models; `copy.copy()` produces a
new object with the same field values.  Combined with Option A (atomic summary
snapshot), this fully decouples the background thread from the live message
list and any concurrent mutations.

**Advantage:** structural guarantee, not a convention.  Satisfies the ADR 0008
implementation note 2: "The slow-path thread must capture all necessary
arguments by value."

**Disadvantage:** slight memory overhead (~N × message size), negligible for
typical batch sizes (6–30 messages).

---

## Decision

Implement **Option B + Option A** together:

1. In `_schedule_slow_path()`, acquire `_hybrid_lock` to atomically snapshot
   `_summary` and `_summary_msg_idx` before computing the slice indices.
2. Capture the batch with `[copy.copy(m) for m in messages[start:end]]`
   rather than `list(messages[start:end])`.
3. Pass `summary_before` as an explicit argument to `_run_slow_path()`
   instead of re-reading it inside the background thread.
4. Remove the `with self._hybrid_lock: summary_before = self._summary` block
   from `_run_slow_path()` (it becomes redundant).

### Concrete signature change

```python
# _schedule_slow_path — updated capture block
with self._hybrid_lock:
    summary_before = self._summary
    unsummarized_start = min(self._summary_msg_idx, total)

# ... compute unsummarized_end from window_start ...
batch = [copy.copy(m) for m in messages[unsummarized_start:unsummarized_end]]

t = threading.Thread(
    target=self._run_slow_path,
    args=(batch, unsummarized_end, summary_before),  # add summary_before
    ...
)

# _run_slow_path — updated signature
def _run_slow_path(self, batch, unsummarized_end, summary_before):
    new_summary = generate_summary(self._llm, batch, summary_before)
    # no lock needed to read summary — uses passed-in value
```

---

## Consequences

### Positive

- Background thread is fully decoupled from the live message list.
- `_summary` and `_summary_msg_idx` are read atomically.
- Explicit argument passing makes data flow visible to future maintainers.
- Eliminates the implicit ordering invariant in `update()` subclasses.

### Negative / Risks

- `copy.copy()` over Pydantic v2 models produces a shallow copy of fields.
  If any field is itself a mutable container (rare for `BaseMessage`), a
  deeper mutation race could still occur. For the current LangChain message
  types (string content, immutable dicts), shallow copy is sufficient.
- The `_run_slow_path` signature changes; any subclass overriding it must be
  updated (currently none exist).

---

## Files to Change

| File | Change |
|---|---|
| `src/memory/manager.py` | `_schedule_slow_path`: atomic snapshot + copy.copy batch |
| `src/memory/manager.py` | `_run_slow_path`: accept `summary_before` arg, remove inner lock read |

No changes required in mode subclasses.
