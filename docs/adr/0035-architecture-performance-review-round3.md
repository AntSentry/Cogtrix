# ADR-0035 — Architecture and Performance Review Round 3

**Date:** 2026-03-03
**Status:** Proposed
**Author:** Software Architect

---

## Context

This is the third round of exhaustive architectural and performance review of the Cogtrix codebase.
Rounds 1 and 2 addressed: `functools.cache` on `_load_provider`, sorted glob in registry,
hoisted `str.maketrans` in guardrails, parallel channel init in `service.py`, released registry
lock before disk I/O in `session.py`, `_content_len` helper in `compression.py`, locked
`_summary` reads in `to_dict`, LRU eviction for `_append_locks`, WhatsApp pre-filter, LRU/TTL
lid cache, batch LID resolution, adaptive polling, and error backoff.

This round covers the entire `src/` tree and `cogtrix.py` entry point, looking for new
issues across architecture, performance, concurrency, and resilience.

---

## Findings

### ARCH-035-01 — `ViolationTracker.record_violation` calls `_save_snapshot` outside the lock

**Severity:** High
**File:** `Cogtrix/src/assistant/guardrails.py`, lines 542-551
**Category:** Concurrency

**Root cause:**
`record_violation` builds the serialization snapshot inside `self._lock` but then calls
`_save_snapshot(snapshot)` after the lock is released (line 551). A second concurrent call to
`record_violation` can enter the lock, append its timestamp, and produce its own snapshot.
Both threads now call `_save_snapshot` concurrently. The two `os.replace` calls race, and
whichever finishes last silently discards the other thread's mutations — creating a corrupt
or stale violation file. The docstring in the CLAUDE.md explicitly claims `_save_snapshot()`
is called inside the lock, which is incorrect for `record_violation`.

```python
# Current (racy):
def record_violation(self, chat_id: str) -> None:
    with self._lock:
        ...
        snapshot = {cid: [...] for cid, timestamps in self._violations.items()}
    self._save_snapshot(snapshot)   # <-- lock is already released here
```

**Fix:**
Call `_save_snapshot` while still holding the lock, or accept that in-process state is
consistent and only race-condition the file write (which is already atomic via `os.replace`,
so losing one write in an extreme race is acceptable). The simpler fix is to build `snapshot`
inside the lock and call `_save_snapshot` inside the lock too, matching the pattern in
`_save()` (lines 583-591):

```python
def record_violation(self, chat_id: str) -> None:
    with self._lock:
        ...
        snapshot = {cid: [...] for cid, timestamps in self._violations.items()}
        self._save_snapshot(snapshot)   # inside lock — consistent with _save()
```

**Effort:** S

---

### ARCH-035-02 — `ModelCircuitBreaker.check_availability` acquires `_circuit_breaker_lock` but `get_model_status` acquires the lock twice

**Severity:** Medium
**File:** `Cogtrix/src/tools/delegate.py`, lines 246-258
**Category:** Concurrency / Correctness

**Root cause:**
`get_model_status` first acquires `_circuit_breaker_lock` to snapshot the items list (line 247),
then releases the lock, then for each item re-acquires the same lock to call
`breaker.check_availability(cooldown)` (line 252). Meanwhile, `check_availability` internally
acquires `_circuit_breaker_lock` too (line 170). Since `_circuit_breaker_lock` is a reentrant
`RLock`, re-acquisition by the same thread is legal, but the outer lock grab-and-release pattern
(lines 246-248 vs 250-252) means another thread can evict the very breaker object between the
snapshot and the inner `check_availability` call. The iteration is over a snapshot list so the
object reference is still valid, but `self._circuit_breakers` may no longer hold it — the
`record_failure` / `record_success` calls from other threads operate on the same object via the
registry, so the data-race risk is low. The real issue is unnecessary double-locking: the outer
lock is dropped before the per-item lock is re-acquired, providing weaker consistency than a single
traversal under one lock.

**Fix:**
Either inline `check_availability` logic inside a single lock acquisition, or remove the outer
lock grab entirely (iterate over a copy built inside `check_availability`). Given it's a monitoring
function tolerant of slight staleness, the simplest fix is:

```python
def get_model_status() -> dict[str, Any]:
    cooldown = _delegate_config.get("circuit_breaker_cooldown", 300)
    with _circuit_breaker_lock:
        return {
            key: {
                "available": not b.is_unavailable or (time.time() - b.last_failure_time) >= cooldown,
                "consecutive_failures": b.consecutive_failures,
                "last_error": b.last_error if b.is_unavailable else None,
                ...
            }
            for key, b in _circuit_breakers.items()
        }
```

**Effort:** S

---

### ARCH-035-03 — `http_request._extract_text_from_html` uses repeated chained `re.sub` calls on the same large string

**Severity:** Medium
**File:** `Cogtrix/src/tools/http_request.py`, lines 332-370
**Category:** Performance

**Root cause:**
`_extract_text_from_html` runs 9 separate `re.sub` calls sequentially on what can be a
512 KB HTML document (up to `_MAX_RESPONSE_BYTES`). Each call re-scans the entire string.
The `re.DOTALL` patterns for `<script>`, `<style>`, `<svg>`, and comment blocks are
particularly expensive on large input because the `.*?` non-greedy quantifier must backtrack
extensively in pathological HTML. Additionally, the entity replacement loop (8 iterations)
uses `str.replace` in-place sequentially, which is fine, but the entities could be compiled
into a single-pass translation table.

**Fix:**
1. Pre-compile all patterns at module level (currently they are compiled fresh on each call
   via `re.sub` with the flag argument — Python's internal LRU cache usually helps but the
   flag prevents reuse when the flag changes):

```python
_SCRIPT_RE = re.compile(r"<script[^>]*>.*?</script>", re.DOTALL | re.IGNORECASE)
_STYLE_RE  = re.compile(r"<style[^>]*>.*?</style>",  re.DOTALL | re.IGNORECASE)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_SVG_RE    = re.compile(r"<svg[^>]*>.*?</svg>",     re.DOTALL | re.IGNORECASE)
_BLOCK_RE  = re.compile(r"<(?:p|div|br|h[1-6]|li|tr|section|article)[^>]*>", re.IGNORECASE)
_TAG_RE    = re.compile(r"<[^>]+>")
_WS_RE     = re.compile(r"[^\S\n]+")
_BLANK_RE  = re.compile(r"\n\s*\n+")
```

2. Replace the entity loop with `html.unescape()` from the standard library, which handles
   all entities including numeric forms:

```python
import html as _html
...
text = _html.unescape(text)
```

This also correctly handles `&#x27;`, `&ndash;`, `&mdash;`, and any others without a
hardcoded lookup.

**Effort:** S

---

### ARCH-035-04 — `ChatRateLimiter.check_and_record` scans `window.timestamps` with an O(n) comprehension per call

**Severity:** Medium
**File:** `Cogtrix/src/assistant/guardrails.py`, lines 457-489
**Category:** Performance

**Root cause:**
`minute_count = sum(1 for ts in window.timestamps if (now - ts) <= 60.0)` iterates over
all timestamps in the deque (up to `per_hour` entries, default 60) on every incoming message.
At high throughput (60 messages/hour per chat), the deque can contain 60 entries, each
requiring a float subtraction. The check happens inside `self._lock`, so it serialises all
concurrent senders.

The deque is already pruned to the 1-hour window at the top of the method (lines 470-471),
so all remaining timestamps are within the last hour. A minute-counter can be maintained
incrementally: when a timestamp is appended, also maintain a `_minute_count` per window and
decrement it via a `threading.Timer` one minute later. However, this approach has its own
complexity.

A simpler, more impactful fix: use `bisect` on a sorted list (timestamps are already
appended in chronological order) to find the boundary:

```python
import bisect
cutoff_minute = now - 60.0
minute_count = len(window.timestamps) - bisect.bisect_left(window.timestamps, cutoff_minute)
```

This runs in O(log n) instead of O(n), and the deque can be replaced with a `list` (sorted
naturally by insertion order) without losing correctness.

**Effort:** S

---

### ARCH-035-05 — `_extract_text_from_html` compile-time pattern `<[^>]+>` can hang on malicious HTML with unclosed tags

**Severity:** Low
**File:** `Cogtrix/src/tools/http_request.py`, line 352
**Category:** Resilience

**Root cause:**
The fallback `re.sub(r"<[^>]+>", " ", text)` to remove remaining tags has a pathological
edge case: if the HTML contains a sequence like `<script type="text/javascript>...` (closing
`>` omitted inside the attribute value), `[^>]+` greedily consumes to the next `>` which may
be thousands of characters away. On 512 KB adversarial input this can cause quadratic
backtracking. Python's `re` module does not have a backtrack limit.

**Fix:**
Cap the pattern to a reasonable tag length using `{1,5000}` quantifier, or use a character
class with an explicit length limit: `<[^>]{0,2000}>`. Since HTML tags that exceed a few
hundred characters are malformed regardless, this protects against ReDoS:

```python
_TAG_RE = re.compile(r"<[^>]{0,2000}>")
```

**Effort:** S

---

### ARCH-035-06 — `knowledge.py._extract_facts` performs a blocking LLM call during fact extraction, which runs synchronously under the `session.lock` in `handler.handle`

**Severity:** High
**File:** `Cogtrix/src/assistant/handler.py`, lines 412-419
**File:** `Cogtrix/src/assistant/knowledge.py`, lines 117-123
**Category:** Architecture / Performance

**Root cause:**
In `handler.handle()` (line 414-419), after the agent response is produced and memory is
saved, the code sets `do_extract = True` and then calls `knowledge_store.extract_and_store()`
**after** the `session.lock` is released (line 414 is outside `with session.lock:`). This is
intentional — CLAUDE.md implies this is outside the lock. However,
`extract_and_store → _extract_facts` performs a synchronous blocking `self._extraction_llm.invoke()`
call (line 237 in `knowledge.py`) with no timeout, no cancellation, and no backpressure limit.

The concern is that an overloaded or slow LLM backend stacks these extraction calls
indefinitely. If 100 simultaneous chats each complete their agent turn, 100 concurrent
extraction LLM calls are submitted. These share the same `ThreadPoolExecutor` managed by
`AssistantService` and can starve real message processing. Additionally, if the extraction LLM
is the same instance as the main LLM (the default when `extraction_llm` is not configured),
the extraction calls contend with incoming user messages on the LLM's connection pool.

**Fix:**
Run `extract_and_store` in a dedicated low-priority background thread (a pattern already
established for memory summarization in `manager.py`). Apply a semaphore to bound concurrent
extractions:

```python
_extraction_semaphore = threading.Semaphore(4)  # max 4 concurrent extractions

def extract_and_store(self, ...):
    def _do():
        with _extraction_semaphore:
            self._extract_and_store_inner(...)
    t = threading.Thread(target=_do, daemon=True, name="knowledge-extract")
    t.start()
```

**Effort:** M

---

### ARCH-035-07 — `python_exec.py` uses `threading.RLock` for `_session_states` but `add_to_history` acquires the lock then calls `_get_session_state` which also acquires it

**Severity:** Low
**File:** `Cogtrix/src/tools/python_exec.py`, lines 129-135
**Category:** Concurrency

**Root cause:**
`add_to_history` (line 131) acquires `_session_states_lock` (an `RLock`), then calls
`_get_session_state()` (line 132), which also tries to acquire the same lock (line 109). This
works because `RLock` allows reentrant acquisition by the same thread. However, the double
acquisition is unnecessary overhead. More critically, `_get_session_state` mutates the
`OrderedDict` (marks LRU position, potentially evicts) while `add_to_history` is also under
the lock — this double-lock pattern is fragile and was likely introduced to prevent reentrancy
errors. The `RLock` semantics paper over the design smell.

**Fix:**
Extract a private `_get_or_create_session(sid)` that assumes the lock is already held, and
call it from both `_get_session_state` (after acquiring) and `add_to_history` (already holding):

```python
def _get_or_create_session(self, sid: str) -> SessionState:  # caller holds lock
    if sid in _session_states:
        _session_states.move_to_end(sid)
        return _session_states[sid]
    if len(_session_states) >= _MAX_SESSIONS:
        _session_states.popitem(last=False)
    _session_states[sid] = SessionState()
    return _session_states[sid]
```

Then `_session_states_lock` can be downgraded to a regular `threading.Lock` (simpler, faster,
and safer — reentrant bugs become loud errors instead of silent passes).

**Effort:** S

---

### ARCH-035-08 — `poller.py.MessageBuffer._flush` holds `self._lock` while building the batch list, but `_flush` is called from a timer thread that could pile up

**Severity:** Low
**File:** `Cogtrix/src/assistant/poller.py`, lines 60-69
**Category:** Concurrency

**Root cause:**
`_flush` is invoked from a `threading.Timer` (daemon thread). The implementation is correct —
it pops the buffer under the lock, releases it, then submits to the executor. However,
`flush_all()` (lines 71-80) cancels timers inside `self._lock` and then calls `self._flush(key)`
for each key. `self._flush` also acquires `self._lock` at its start (line 62). Since `flush_all`
holds the lock while calling `_flush`, and `_flush` tries to acquire the same lock, this
deadlocks if `self._lock` is a non-reentrant `threading.Lock`.

Looking at line 62: `with self._lock:` in `_flush`. And `flush_all` calls `self._flush(key)`
at line 80 **without** holding the lock (the `with self._lock:` block at line 72-78 ends at
line 78). So the keys are collected under the lock, then `_flush` is called outside the lock.
The `_flush` call then acquires the lock again cleanly. **No actual deadlock.** However,
between `flush_all` releasing the lock and calling `_flush`, a timer thread may race and also
call `_flush(key)` for the same key, causing `_buffers.pop(key, [])` to return an empty list
in one of the two threads. The behavior is correct (empty batch skips dispatch at line 65) but
both threads iterate — one gets the batch, the other gets nothing. This is harmless.

**Actual issue:** The timer thread reference stored in `self._timers[key]` is always replaced
on each `add()` call (line 54-58). Old timers are cancelled but may still fire if cancellation
races. `timer.cancel()` is not guaranteed to stop a timer that has already called its function
— the `threading.Timer` documentation states cancellation prevents the function from running
if it hasn't started yet, but does not interrupt a running invocation. So `_flush` could be
called twice for the same key: once by the old timer (if it fires before `cancel()` takes
effect) and once by the new timer. The second call returns an empty batch and is a no-op, but
this generates a spurious `executor.submit` that never becomes a real agent call. Low severity
but slightly wasteful.

**Fix:** No change required for correctness. Optionally add an early-return guard in `_flush`
after the pop if batch is empty (line 65 already does this). Document the timer-cancel race
clearly.

**Effort:** S (documentation only)

---

### ARCH-035-09 — `compression.py.apply_message_compression` uses an in-function `OrderedDict` for the local snapshot but updates `compression_cache` (a plain dict) without LRU eviction from the parallel worker callbacks

**Severity:** Medium
**File:** `Cogtrix/src/orchestration/compression.py`, lines 191-213
**Category:** Performance / Memory

**Root cause:**
The `compression_cache` passed in is the persistent `_persistent_compression_cache` (an
`OrderedDict` in `runner.py` with LRU eviction at 256 entries). However, the workers in
`_compress_one` update `compression_cache[tcid] = compressed` (line 213) directly from
multiple parallel threads with no lock. Two parallel compress workers could both write to
`compression_cache` simultaneously. Since `dict.__setitem__` is protected by the GIL in
CPython for simple string keys, this is technically safe in CPython today but is undefined
behavior in PyPy or free-threaded Python. More importantly, the LRU eviction in `runner.py`
(`_cache_lock` and `OrderedDict.move_to_end`) is bypassed entirely — the parallel workers
write directly without checking the cache size, meaning the persistent cache can exceed its
256-entry limit if many messages are compressed in one pass.

**Fix:**
Write back to `compression_cache` inside a `threading.Lock` and respect the LRU limit:

```python
_compress_cache_lock = threading.Lock()
...
for future in concurrent.futures.as_completed(futures):
    idx, compressed = future.result()
    compressed_results[idx] = compressed
    tcid = eligible[idx][2]
    if tcid:
        with _compress_cache_lock:
            compression_cache[tcid] = compressed
            # evict if over limit (for persistent caches that are OrderedDicts)
            if hasattr(compression_cache, '__len__') and len(compression_cache) > 256:
                compression_cache.popitem(last=False)
```

Alternatively, collect all results first and then update the cache under the lock after the
`with pool:` block exits (guaranteeing all futures are done).

**Effort:** S

---

### ARCH-035-10 — `handler.py._run_agent` creates a new `SessionState` with `no_confirm=True` per call but does not propagate `loaded_tools` or `all_tool_originals` from the session

**Severity:** Medium
**File:** `Cogtrix/src/assistant/handler.py`, lines 264-266
**Category:** Architecture

**Root cause:**
Each call to `_run_agent` creates a fresh `SessionState(no_confirm=True)`. The `loaded_tools`
set in `SessionState` tracks which tools were dynamically loaded during the current agent run.
Since this state is not passed back to the `ChatSession` object (the caller has no reference
to the ephemeral `call_session_state`), any tools loaded during one agent turn are not tracked
persistently in the session. On the next message to the same chat, `session.memory_manager`
reflects the loaded tools in the context but the tool set passed to `build_agent_graph` is
freshly computed from `self._active_tools` and `self._available_tools`. Any tools auto-expanded
during the previous turn start in the "available" pool again. This is correct behavior by
design (tool cleanup between turns) but is inconsistent with the interactive mode where tool
state persists across turns.

This is not a bug per se but an architectural divergence. If a chat establishes a pattern of
loading the same on-demand tool every turn, it pays the expansion overhead every turn.

**Fix / Recommendation:**
Document this divergence explicitly in `handler.py`. If tool persistence across turns is
desired for assistant mode, `call_session_state.loaded_tools` could be merged back into a
per-session set after the agent run completes. For now, flag as design debt.

**Effort:** M (design decision required)

---

### ARCH-035-11 — `deep_think.py` spawns a `ThreadPoolExecutor` per call inside the branch phase with no maximum concurrency guard against the assistant mode executor

**Severity:** Medium
**File:** `Cogtrix/src/tools/deep_think.py`, approximately line 46
**Category:** Resilience / Performance

**Root cause:**
`deep_think.py` uses `concurrent.futures.ThreadPoolExecutor` to execute N thought branches
in parallel (where N = number of branches, typically 2-5). Each branch runs its own LLM
invocation. In assistant mode, multiple concurrent chats can invoke `deep_think` simultaneously.
With 3 concurrent chats each requesting 3-branch deep thinking, 9 simultaneous LLM calls are
made, plus the compression workers (up to 4), plus any parallel tool calls (up to 8). Total
thread count per concurrent chat group can be 9 + 4 + 8 = 21 threads, which compounds across
chats. At `max_concurrent` of 8 chats (the `AssistantService` executor default), this is 168
potential threads.

Python's default thread creation limit is OS-dependent (typically 1000-8000). At 168 threads
purely for LLM tasks, the risk is primarily OS scheduler overhead rather than exhaustion, but
it does degrade throughput due to GIL contention during JSON serialization and string
processing between HTTP responses.

**Fix:**
Introduce a module-level semaphore in `deep_think.py` to cap total concurrent branch workers:

```python
_BRANCH_SEMAPHORE = threading.Semaphore(8)  # global cap across all sessions
```

Or, since `deep_think` already has `_progress_lock` for concurrency awareness, pass the
existing `ThreadPoolExecutor` from the session executor (if available) rather than creating
a fresh pool. This requires a minor interface change to pass an executor reference through
`set_progress_callback`.

**Effort:** M

---

### PERF-701 — `knowledge.py._recall_keyword` calls `tok in text` on an unsplit string, causing O(n*m) substring scans per query

**Severity:** Low
**File:** `Cogtrix/src/assistant/knowledge.py`, lines 282-296
**Category:** Performance

**Root cause:**
```python
text = f"{fact.entity} {fact.fact}".lower()
overlap = sum(1 for tok in query_tokens if tok in text)
```
`tok in text` is a substring search (`str.__contains__`), not a token membership check.
For a query token `"the"`, this matches `"other"` as well as `"the"`. More importantly,
each `tok in text` runs in O(len(text)) using the Boyer-Moore algorithm in CPython.
With up to 10,000 facts and typical 5-token queries, this is 50,000 substring scans at
recall time. For 512-char average fact texts, this is approximately 25 MB of string
comparisons per recall call.

**Fix:**
Split each fact into tokens at storage time and store them as a `frozenset`:

```python
@dataclass
class Fact:
    ...
    _tokens: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self):
        self._tokens = frozenset(f"{self.entity} {self.fact}".lower().split())
```

Then `_recall_keyword` becomes:
```python
overlap = len(query_tokens & fact._tokens)
```

Set intersection is O(min(|query|, |fact_tokens|)), roughly 5-15 operations versus 50,000.

**Effort:** S

---

### PERF-702 — `compress_tool_message` constructs a multi-line prompt string via concatenation on every call rather than using a pre-formatted template

**Severity:** Low
**File:** `Cogtrix/src/orchestration/compression.py`, lines 63-81
**Category:** Performance

**Root cause:**
The compression prompt is a ~500-character string built via concatenation of 15 literals on
every `compress_tool_message` call. Since compression runs in parallel across up to 4 workers
with many eligible messages, the string construction runs many times per session. This is minor
overhead but accumulates in high-throughput sessions.

**Fix:**
Extract the static prefix to a module-level constant:

```python
_COMPRESS_PROMPT_PREFIX = (
    "You are a context compressor for an AI agent's working memory. "
    "Condense the tool output below, preserving ALL of:\n"
    "- File paths, URLs, directory names\n"
    ...
    "Output ONLY the compressed content. No preamble.\n\n"
)

def compress_tool_message(content, tool_name, llm):
    prompt = f"{_COMPRESS_PROMPT_PREFIX}Tool: {tool_name}\nOutput to compress:\n{content}"
    ...
```

**Effort:** S

---

### PERF-703 — `_validate_path` in `file_ops.py` calls `Path.cwd().resolve()` up to three times per validation

**Severity:** Low
**File:** `Cogtrix/src/tools/file_ops.py`, lines 90-160
**Category:** Performance

**Root cause:**
In `_validate_path`, `cwd = Path.cwd().resolve()` is called on line 102 and again on line 128
inside the same function invocation. `Path.cwd()` is a syscall (`getcwd(2)`), and `.resolve()`
is an additional `stat`/`realpath` call. For tools like `read_file` and `write_file` called
frequently in parallel tool execution batches, this means 2-3 system calls per tool invocation
just for the working-directory check.

**Fix:**
Cache `cwd` at the top of the function and reuse it:

```python
def _validate_path(path: str, is_write: bool = False) -> tuple[bool, str, Path | None]:
    try:
        p = Path(path).resolve()
        cwd = Path.cwd().resolve()   # call once, reuse below
        ...
```

The current code already does this partially (line 128 assigns to `cwd` again). Remove the
second assignment and use the single value.

**Effort:** S

---

### PERF-704 — `_run_slow_path` in `memory/manager.py` passes `[_shallow_copy(m) for m in batch]` but `_shallow_copy` on LangChain messages is not guaranteed to be thread-safe

**Severity:** Low
**File:** `Cogtrix/src/memory/manager.py`, lines 411-421
**Category:** Concurrency

**Root cause:**
The batch list passed to the background thread is built using `_shallow_copy` (Python's
`copy.copy`). LangChain message objects (`HumanMessage`, `AIMessage`, etc.) are Pydantic
models. `copy.copy` of a Pydantic v2 model produces a new Python object that shares the
same underlying `__pydantic_fields_set__` and any nested mutable objects (like `additional_kwargs`
dict and `tool_calls` list). If the main thread modifies `message.additional_kwargs` or appends
to `message.tool_calls` (unlikely but possible during tool expansion post-response), the
background thread could see inconsistent state.

This has been partially addressed (CLAUDE.md notes the shallow copy), but the ADR 0009
("eliminate-live-list-reference") only ensured the *list* reference is stable — the *objects*
within the list are still shared.

**Fix:**
Use `copy.deepcopy` for the batch, or use Pydantic's `model_copy()` which performs a proper
field-level copy. In practice this is low-risk since messages are treated as immutable after
construction, but the contract should be made explicit.

**Effort:** S

---

### ARCH-035-12 — `_save_mode_meta` in `manager.py` calls `self.to_dict()` which acquires `_hybrid_lock`, but `_save_mode_meta` can be called from `save()` which itself may be called from the background slow-path thread

**Severity:** Low
**File:** `Cogtrix/src/memory/manager.py`, lines 294-320
**Category:** Concurrency

**Root cause:**
The background slow-path thread calls `self._save_hybrid_meta()` (line 452). In some memory
mode subclasses, `save()` calls `super().save()` which calls `_save_mode_meta()`. If the
main thread is also calling `save()` (line 408 in `handler.py`), both the main thread and
the background thread may call `_save_mode_meta()` → `to_dict()` → `with self._hybrid_lock`
simultaneously. Since `_hybrid_lock` is a non-reentrant `threading.Lock`, there is no
deadlock risk (the second caller simply waits). However, `to_dict()` is called from both
paths, and in subclasses that override `to_dict()` to include mutable collections (e.g.,
`_entities`, `_topics` in `conversation.py`), those collections are read without protection.

**Fix:**
`to_dict()` overrides in `ConversationMemoryManager` and other modes should read mutable
mode-specific state under a mode-level lock, or the base `save()` should be guarded. As a
minimal fix, document that `to_dict()` overrides must either be pure-read of immutable state
or must acquire an appropriate lock.

**Effort:** S (documentation) / M (implementation)

---

### ARCH-035-13 — `http_request._recent_failures` dict grows without LRU bound during high-failure scenarios

**Severity:** Low
**File:** `Cogtrix/src/tools/http_request.py`, lines 219-246
**Category:** Performance / Resilience

**Root cause:**
`_recent_failures` is a plain `dict[str, float]`. `_record_failure` (line 239) adds to it and
then scans all entries to delete stale ones (lines 244-246). Under a scenario where 10,000
distinct URLs all fail within a 60-second window, the dict grows to 10,000 entries and the
stale-scan on every subsequent failure iterates all 10,000 entries. The scan is O(n) per
failure event. In an adversarial or pathological session (agent floods a rotating set of
failed URLs), memory and CPU grow unbounded until the 60-second cooldown expires.

**Fix:**
Use an `OrderedDict` with a maximum size cap (e.g., 1000 entries), evicting the oldest entry
when the cap is reached:

```python
_recent_failures: OrderedDict[str, float] = OrderedDict()
_FAILURE_CACHE_MAX = 1000

def _record_failure(url: str) -> None:
    now = time.time()
    with _recent_failures_lock:
        _recent_failures[url] = now
        _recent_failures.move_to_end(url)
        stale = [k for k, v in _recent_failures.items() if (now - v) >= _FAILURE_COOLDOWN]
        for k in stale:
            del _recent_failures[k]
        while len(_recent_failures) > _FAILURE_CACHE_MAX:
            _recent_failures.popitem(last=False)
```

**Effort:** S

---

## Summary Table

| ID | Severity | Category | File | Effort |
|----|----------|----------|------|--------|
| ARCH-035-01 | High | Concurrency | `guardrails.py:542` | S |
| ARCH-035-02 | Medium | Concurrency | `delegate.py:246` | S |
| ARCH-035-03 | Medium | Performance | `http_request.py:332` | S |
| ARCH-035-04 | Medium | Performance | `guardrails.py:473` | S |
| ARCH-035-05 | Low | Resilience | `http_request.py:352` | S |
| ARCH-035-06 | High | Architecture | `handler.py:414`, `knowledge.py:117` | M |
| ARCH-035-07 | Low | Concurrency | `python_exec.py:129` | S |
| ARCH-035-08 | Low | Concurrency | `poller.py:60` | S (docs) |
| ARCH-035-09 | Medium | Performance | `compression.py:213` | S |
| ARCH-035-10 | Medium | Architecture | `handler.py:264` | M |
| ARCH-035-11 | Medium | Resilience | `deep_think.py` | M |
| PERF-701 | Low | Performance | `knowledge.py:282` | S |
| PERF-702 | Low | Performance | `compression.py:63` | S |
| PERF-703 | Low | Performance | `file_ops.py:102` | S |
| PERF-704 | Low | Concurrency | `manager.py:411` | S |
| ARCH-035-12 | Low | Concurrency | `manager.py:294` | S (docs) |
| ARCH-035-13 | Low | Performance | `http_request.py:219` | S |

**Priority order for implementation:**
1. ARCH-035-01 (High, trivial fix, data integrity)
2. ARCH-035-06 (High, blocking LLM in extraction chain)
3. ARCH-035-04 (Medium, hot-path O(n) in rate limiter)
4. ARCH-035-09 (Medium, thread safety in compression cache)
5. ARCH-035-03 (Medium, hot-path HTML processing)
6. Remaining Medium findings
7. Low findings as sprint capacity permits

## Decision

Delegate all findings to the `developer` agent for implementation. ARCH-035-10 requires a
design decision from the `ai_designer` before implementation (tool state persistence policy
in assistant mode). ARCH-035-08 requires documentation only; no code change.
