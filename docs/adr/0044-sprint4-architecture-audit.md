# ADR-0044 Sprint 4 Architecture Audit

**Date:** 2026-03-05
**Status:** Active
**Author:** Architect agent

---

## Context

Sprint 4 audit covers areas not examined in Sprints 1-3. The following modules were audited:

- `cogtrix.py` — REPL loop, slash-command dispatch, session switching
- `src/orchestration/phases.py` — post-agent pipeline phases
- `src/orchestration/intent.py` — intent detection regexes
- `src/tools/file_ops.py` — file operations and path security
- `src/tools/shell.py` — shell command execution
- `src/tools/http_request.py` — HTTP client with SSRF protection
- `src/tools/delegate.py` — sub-agent delegation and circuit breaker
- `src/assistant/channels/whatsapp.py` — WhatsApp polling channel
- `src/assistant/channels/telegram.py` — Telegram polling channel

---

## Findings

### ARCH-401 — Critical: `_get_append_lock` LRU eviction busy-loop can run forever when all entries are in use

**File:** `Cogtrix/src/tools/file_ops.py`, lines 60-67

**Description:**

```python
while len(_append_locks) > _APPEND_LOCK_MAX:
    oldest_key, candidate = next(iter(_append_locks.items()))
    with candidate._ref_lock:
        if candidate.ref_count == 0:
            _append_locks.popitem(last=False)
        else:
            _append_locks.move_to_end(oldest_key)
            break   # <-- breaks out of while loop after ONE busy entry
```

The eviction loop `break`s on the first entry it cannot evict (ref_count > 0),
even when the dictionary is still over `_APPEND_LOCK_MAX`. The comment says
"break" is correct because we cannot evict, but there is no guard that prevents
adding a new entry _after_ the break. The sequence is:

1. `_append_locks` has 256 entries, all with ref_count >= 1.
2. A new path arrives. A new `_RefLock` is created and inserted (line 57),
   making len == 257.
3. The `while` runs once, hits the busy entry, moves it to end, then `break`s.
4. The dictionary now has 257 entries, one over cap.

Because this path is reached under `_append_lock_guard`, the dictionary is
temporarily over cap. Under sustained parallel load on 256+ distinct paths this
leads to unbounded growth. In practice the growth is bounded by the number of
concurrent `append_file` callers (typically small), but the invariant claimed by
the docstring is broken.

**Fix:** After the `break`, scan for any entry with ref_count == 0 and evict it.
Alternatively, always scan all entries (not just the LRU front) when the front is
busy. A simpler correction: do not insert the new entry _before_ eviction; compute
it first and insert only after space is confirmed.

---

### ARCH-402 — High: `_execute_single_task` acquires `_circuit_breaker_lock` via `check_availability()`, which internally re-acquires the same `RLock`

**File:** `Cogtrix/src/tools/delegate.py`, lines 763-764

**Description:**

```python
with _circuit_breaker_lock:
    is_available, unavailable_reason = circuit_breaker.check_availability(cooldown)
```

`check_availability()` (line 187-194) itself does:
```python
def check_availability(self, cooldown: float = 300.0) -> tuple[bool, str | None]:
    with _circuit_breaker_lock:
        return self._check_availability_locked(cooldown)
```

So `_execute_single_task` holds `_circuit_breaker_lock` and then calls a method that
tries to re-acquire it. Because `_circuit_breaker_lock` is a `threading.RLock`, this
is re-entrant and does not deadlock. However, the public `check_availability()` method
was explicitly designed to acquire its own lock, while `_check_availability_locked()`
is the locked variant — the code in `_execute_single_task` should call
`_check_availability_locked()` directly, matching the pattern used in `get_model_status()`
(line 261). Using `check_availability()` while already holding the lock also acquires
the RLock a second time, increasing its depth counter unnecessarily.

Additionally, in `get_model_status()` (lines 256-264), the lock is dropped between the
`snapshot = list(...)` call and the per-entry `with _circuit_breaker_lock:` calls, meaning
a breaker object can be evicted from `_circuit_breakers` between the snapshot and the
individual access, producing a stale-object read of freed state. This is harmless
(the object's fields are still readable) but confusing.

**Fix:** In `_execute_single_task`, replace `circuit_breaker.check_availability(cooldown)`
with `circuit_breaker._check_availability_locked(cooldown)` since the caller already holds
the lock.

---

### ARCH-403 — High: `force_delegation` injects raw `tool_outputs` and `agent_response` into sub-task `context` without nonce delimiters

**File:** `Cogtrix/src/orchestration/phases.py`, lines 203-212

**Description:**

```python
combined_context = ""
if tool_outputs.strip():
    combined_context += tool_outputs + "\n\n"
if agent_response.strip():
    combined_context += "Previous analysis:\n" + agent_response

if combined_context.strip():
    for t in tasks:
        existing = t.get("context", "")
        t["context"] = (combined_context + "\n\n" + existing).strip()
```

The `decompose_prompt` sent to the LLM decomposer _does_ protect `user_input`
with nonce delimiters (line 139): `f"[{_nonce}]{user_input}[/{_nonce}]"`.

However, `combined_context` (which contains raw web tool outputs and the initial
agent response — both untrusted content from external sources) is appended to
each delegate task's `context` field with no nonce protection. An attacker who
controls a web page that `http_get` fetched can embed instructions that will be
passed directly to the sub-agents. The `force_deep_think` function
(`src/orchestration/phases.py`, line 606) does NOT suffer this issue because it
passes context only as the `context` argument to `deep_think`, not as part of a
prompt that is executed as instructions.

**Fix:** Wrap `combined_context` with per-call nonce delimiters when appending to
task contexts, consistent with how `decompose_prompt` and `run_execution_phase`
handle untrusted content.

---

### ARCH-404 — High: Telegram `_last_update_id` not advanced for filtered-out messages, causing repeated delivery of blacklisted updates

**File:** `Cogtrix/src/assistant/channels/telegram.py`, lines 100-142

**Description:**

```python
batch_max_id = self._last_update_id
for msg in raw_messages:
    if msg.update_id > batch_max_id:
        batch_max_id = msg.update_id

    if self._ignore_older_than is not None:
        ...
        continue          # <-- skipped message, but update_id WAS counted

    if not _check_receive_contact(...):
        if self._filter_mode == "blacklist" ...:
            self._client.delete_message(...)
        continue          # <-- skipped message, update_id WAS counted
    ...

self._last_update_id = batch_max_id
```

`batch_max_id` is updated for every message in the batch — including messages that
are filtered out for being too old or blacklisted. This is correct: `_last_update_id`
is used to set the `offset` parameter in `getUpdates`, and Telegram's offset mechanism
means any update with id <= offset is acknowledged and will not be re-delivered.
Blacklisted messages that are deleted via `delete_message` will continue to appear in
`getUpdates` until they are acknowledged via offset — the current code handles this
correctly.

However, there is a logic gap: if `delete_message` call throws an exception (line
122), the exception is silently swallowed (`except Exception: pass`), the message is
acknowledged anyway (its `update_id` is included in `batch_max_id`), and the message
is not retried. Combined with no `archive_chat` capability for Telegram (unlike
WhatsApp), the blacklisted sender will keep sending new messages that get deleted one
by one on every poll cycle with no way to stop delivery. This is an operational
concern rather than a correctness bug, but it may lead to silent data loss when the
Telegram Bot API fails transiently.

**Actual bug in this area:** When `delete_message` fails and an exception is swallowed,
the update offset is still advanced, so the failed deletion is non-retryable. This is
a correctness gap: the message should either not advance the offset on deletion failure,
or the failure should be logged at WARNING level (it is currently silent).

**Fix:** Log at WARNING level when `delete_message` fails in the blacklist branch. To
make it retryable, track failed `message_id` values per `chat_id` and retry on the
next poll cycle before advancing the offset.

---

### ARCH-405 — High: `_validate_path` symlink-to-outside bypass

**File:** `Cogtrix/src/tools/file_ops.py`, lines 130-196

**Description:**

`_validate_path` calls `Path(path).resolve()` which follows all symlinks before
comparing against `cwd` and `_APP_DIR`. This means a symlink _inside_ `cwd` that
points to `/etc/passwd` will resolve to `/etc/passwd`, which is outside `cwd`, and
will be correctly blocked.

However, the _write_ path has a subtlety: `write_file` calls `resolved.parent.mkdir(parents=True, exist_ok=True)` (line 306) and then uses `atomic_write_json(resolved, ...)` (line 310). If `resolved` points to a file that was created between validation and writing (TOCTOU), or if a symlink is created after validation but before the `open()` inside `atomic_write_json`, the write can follow the symlink to an unintended location.

The more exploitable scenario on Linux: `cwd` itself can be `chdir`'d to a different path by another thread after `Path.cwd().resolve()` is called (line 132) but before the file is written. The `cwd` computed during validation becomes stale. In the interactive REPL this is low risk (single-threaded user input), but in assistant mode where multiple sessions run concurrently it is a real TOCTOU window.

**Fix:** Re-validate the resolved path at write time by checking `resolved.resolve()` again inside `write_file` and `append_file` after acquiring the file lock. For symlink attacks specifically, use `O_NOFOLLOW` via `os.open` or check `os.path.islink(resolved)` before writing.

---

### ARCH-406 — Medium: `_get_append_lock` increments `ref_count` before acquiring the file lock, but decrements it only after releasing the file lock via `__exit__`

**File:** `Cogtrix/src/tools/file_ops.py`, lines 35-68

**Description:**

The ref_count increment happens in `_get_append_lock` under `_append_lock_guard`. The
decrement happens in `_RefLock.__exit__` (line 41) under `_ref_lock`, AFTER
`self._lock.release()`. This means the window where `ref_count` transitions from 1 to 0
is correct — the file lock is released before the ref_count goes to zero, so no other
thread can evict the entry while the file lock is still held.

However, the file lock (`self._lock`) and the ref-counting lock (`self._ref_lock`) are
separate objects. Consider:

1. Thread A holds `_lock` (doing file I/O).
2. Thread B calls `_get_append_lock` for a _different_ path, triggering eviction.
3. Eviction iterates to Thread A's entry. It checks `ref_count` under `_ref_lock`.
4. `ref_count` is still 1 (Thread A hasn't decremented yet), so Thread B moves it to
   the end and stops eviction. This is correct.

The ref_count design is sound. The finding here is that `_RefLock.__exit__` always
decrements ref_count regardless of whether `__enter__` succeeded:

```python
def __exit__(self, *_: object) -> None:
    self._lock.release()
    with self._ref_lock:
        self.ref_count -= 1
```

If `self._lock.acquire()` in `__enter__` raises (which `threading.Lock.acquire()` can
do on `KeyboardInterrupt`), the caller still gets an exception, but `__exit__` is
never called, so `ref_count` stays at 1 forever (incremented by `_get_append_lock` but
never decremented). This creates a permanent pin that prevents eviction of the entry.

**Fix:** Decrement `ref_count` in `__exit__` only after confirming `__enter__` completed
successfully. One pattern: have `_get_append_lock` return the lock without incrementing
ref_count, and increment it inside `__enter__` / decrement in `__exit__`, keeping them
paired.

---

### ARCH-407 — Medium: `force_delegation` does not sanitize task descriptions from LLM-generated JSON before forwarding to `delegate_parallel`

**File:** `Cogtrix/src/orchestration/phases.py`, lines 162-215

**Description:**

The `force_delegation` function sends `decompose_prompt` (with nonce-protected
`user_input`) to the primary LLM, then parses the LLM's JSON-per-line response to
extract task definitions. These task definitions are passed directly to
`delegate_parallel()` as `tasks=tasks`.

The `task` field in each parsed dict comes from the LLM's free-form text:
```python
task_def = _json.loads(clean)
if "task" in task_def:
    ...
    tasks.append(task_def)
```

There is no validation that `task_def["task"]` is a string, no length cap, no
injection resistance. A compromised or adversarially prompted decomposer model
could return a task definition with a malicious `task` string containing prompt
injection content that would be executed by the delegate sub-agent.

Additionally, there is no cap on the number of tasks the decomposer may return.
The while loop `for line in content.splitlines()` can produce arbitrarily many
`tasks`, which are all passed to `delegate_parallel`. With default config this
spins up to 10 threads per call, but a long task list creates many LLM calls.

**Fix:** Cap the number of parsed tasks (the description says "2-5"), validate
`task_def["task"]` is a non-empty string with a length cap (e.g., 2000 chars),
and apply nonce delimiters when passing task descriptions to sub-agents.

---

### ARCH-408 — Medium: `_parse_headers` strips CRLF from header _values_ but not from header _names_

**File:** `Cogtrix/src/tools/http_request.py`, lines 210-211

**Description:**

```python
headers = {k: v.replace("\r", "").replace("\n", "") for k, v in headers.items()}
headers = {k: v for k, v in headers.items() if k.lower() not in _BLOCKED_HEADERS}
```

Header _values_ are sanitized (`v.replace("\r", "").replace("\n", "")`), and
blocked header _names_ are filtered by lowercased key comparison. However, header
_key names_ (`k`) are not sanitized for CRLF characters.

An attacker who can supply a header name containing `"\r\nX-Injected-Header: value"`
would inject an additional header at the HTTP layer, bypassing the `_BLOCKED_HEADERS`
filter (which operates on the parsed key). Python's `requests` library normalizes
header names and would likely reject or mangle a key with embedded CRLF, but the
defensive sanitization should be explicit regardless.

**Fix:** Apply CRLF stripping to both keys and values:
```python
headers = {
    k.replace("\r", "").replace("\n", ""): v.replace("\r", "").replace("\n", "")
    for k, v in headers.items()
}
```

---

### ARCH-409 — Medium: `_seen_ids` in `WhatsAppChannel` is not thread-safe and has an off-by-one eviction trigger

**File:** `Cogtrix/src/assistant/channels/whatsapp.py`, lines 412-417

**Description:**

```python
if len(self._seen_ids) > 500:
    cutoff = now - self._SEEN_TTL
    self._seen_ids = {k: v for k, v in self._seen_ids.items() if v > cutoff}
if msg.id in self._seen_ids:
    return None
self._seen_ids[msg.id] = now
```

`_process_message` is called from `poll()` which runs on a single polling thread,
so `_seen_ids` is not a concurrency issue in the current architecture. However
`_seen_ids` has a hard size threshold of 500 with a rebuild-by-comprehension
strategy. The threshold check fires when `len > 500`, meaning the dict can grow
to 501 before cleanup. After cleanup (filtering by TTL=600s), if all entries are
still fresh, the dict stays at 501 and the next message inserts at 502 (the
threshold check fires again but now all entries are fresh and survive). This
allows unbounded growth if messages arrive faster than the 600s TTL expires with
more than 500 distinct message IDs in the window.

Also, replacing the dict with a comprehension creates a race window: any read
that happens concurrently with the comprehension (in theory, from assistant
mode's executor) would see a partially populated dict. While `poll()` is single-
threaded by channel, the global nature of `_seen_ids` as an instance variable
means any future refactor that calls `_process_message` from a worker thread
would create a race.

**Fix:** Replace the size+TTL eviction with an `OrderedDict` LRU of fixed
capacity (e.g., 2048 entries) with FIFO eviction, similar to other LRU caches
in the codebase.

---

### ARCH-410 — Medium: `_validate_url` resolves DNS before redirect validation but does not re-resolve after each redirect hop in `_follow_redirects`

**File:** `Cogtrix/src/tools/http_request.py`, lines 292-339

**Description:**

`_follow_redirects` calls `_validate_url(redirect_url)` for each redirect, which
does DNS resolution and returns a new `pinned_ip`. This is correct for the
redirect target itself. However, the `pinned_ip` from the _previous_ hop is used
to pin the connection to the next URL:

```python
for _ in range(MAX_REDIRECTS + 1):
    parsed = urlparse(url)
    hostname = parsed.hostname or ""

    if pinned_ip and hostname:
        pin_ctx = _pin_dns(hostname, pinned_ip)   # <-- pinned_ip from previous iteration
    ...
    is_valid, error, pinned_ip = _validate_url(redirect_url)  # <-- new pinned_ip assigned here
    url = redirect_url
```

On iteration N, the pin is set for `hostname` of the _current_ URL using
`pinned_ip` from the _previous_ `_validate_url` call. On the first iteration this
is the `pinned_ip` passed into the function (from the original URL validation),
which is correct for the initial request. On redirect iteration 2+, `pinned_ip`
is the IP returned for the _previous_ redirect target, not the current one.

Consider: URL A redirects to URL B, which redirects to URL C.
- Iter 0: hostname=A, pinned_ip=IP_A (from caller) — correct.
- Iter 1: hostname=B, pinned_ip=IP_A — WRONG! Should be IP_B.
- After iter 1: pinned_ip = IP_B (from `_validate_url(C)`)
- Iter 2: hostname=C, pinned_ip=IP_B — WRONG! Should be IP_C.

The pin lags one iteration behind. This means the connection to redirect target N
uses the IP of redirect target N-1. The SSRF check (via `_validate_url`) still
validates the correct IP for the destination, so the safety property is not
broken. But the DNS pin, which is intended to prevent DNS rebinding between
validation and connection, is pinning the wrong address. The actual connection
will use the OS's DNS resolution for the current hostname, not the pre-validated
IP, reintroducing the TOCTOU window that the pinning was designed to close.

**Fix:** Move the `_pin_dns` context to use the `pinned_ip` returned from the
_same_ iteration's `_validate_url` call. This requires validating _before_
connecting, not after. Restructure the loop:

```python
for _ in range(MAX_REDIRECTS + 1):
    is_valid, error, pinned_ip = _validate_url(url)   # validate current URL
    if not is_valid:
        raise ValueError(...)
    # then connect with this iteration's pinned_ip
    with _pin_dns(hostname, pinned_ip):
        response = session.request(...)
    if not redirect:
        return response
    url = next_redirect_url
```

---

### ARCH-411 — Medium: `cogtrix.py` model-switch rollback does not restore `llm` variable when `create_llm_from_provider_config` fails

**File:** `Cogtrix/cogtrix.py`, lines 3628-3721

**Description:**

```python
_snap = session_orch.snapshot(system_prompt=system_prompt)
try:
    ...
    new_llm = create_llm_from_provider_config(provider_config)    # <-- may raise
    ...
    old_llm = llm
    llm = new_llm           # <-- only reached if create succeeded
    ...
    _close_llm(old_llm)
except Exception as exc:
    restored = session_orch.rollback(_snap)
    system_prompt = restored["system_prompt"]
    provider_config = config.resolve_provider_config()
```

If `create_llm_from_provider_config` raises, `llm` is never reassigned (the swap
happens only _after_ success), so the old `llm` remains valid. The rollback
correctly restores `system_prompt`. However, `config.model` and `config.provider`
were mutated earlier in the try block (lines 3635-3652) and the snapshot does
_not_ capture these config fields. After the rollback, `config.model` points to
the new (failed) model name, but `llm` still points to the old model object.
The config and the live LLM are now out of sync.

On the next iteration, `run_agent` will be called with the old `llm` but the new
`config.model` name reflected in `/info`, potentially confusing the user and any
code that reads `config.model` to know what model is active.

**Fix:** Either snapshot `config.model` and `config.provider` in `_snap` and
restore them on rollback, or move the `config.model = ...` assignment to after
the LLM creation succeeds (after the `new_llm = ...` call).

---

### ARCH-412 — Medium: `force_delegation` context injection is unbounded in size

**File:** `Cogtrix/src/orchestration/phases.py`, lines 200-215

**Description:**

`combined_context` is built from `tool_outputs + agent_response` with no size
cap before being appended to each subtask's context:

```python
combined_context = ""
if tool_outputs.strip():
    combined_context += tool_outputs + "\n\n"
if agent_response.strip():
    combined_context += "Previous analysis:\n" + agent_response

for t in tasks:
    existing = t.get("context", "")
    t["context"] = (combined_context + "\n\n" + existing).strip()
```

`tool_outputs` can be tens of thousands of characters (all non-error ToolMessage
contents). `agent_response` can also be large. This context is injected into
every task and sent to each delegate LLM. With 5 tasks and 50,000-char
tool_outputs, this is 250,000+ tokens sent to sub-agents, potentially exceeding
their context windows and producing silent truncation or errors.

The `run_execution_phase` function (line 726-728) correctly caps `analysis` at
12,000 chars. No equivalent cap exists in `force_delegation`.

**Fix:** Apply a per-task context cap (e.g., 12,000 chars) on `combined_context`
before injecting into each subtask, matching the pattern in `run_execution_phase`.

---

### ARCH-413 — Low: `user_wants_delegation` delegation trigger `\btop\s+\d+\b` fires on legitimate non-delegation queries

**File:** `Cogtrix/src/orchestration/intent.py`, lines 1188-1218

**Description:**

The delegation trigger pattern includes `\btop\s+\d+\b`, matching phrases like
"top 5", "top 10", etc. The `_TOP_N_NAVIGATION` suppressor only filters
navigation-verb forms ("go to the top 3 lines"). Common non-delegation queries
like "What are the top 3 Python sorting algorithms?" or "Give me the top 10 tips
for writing clean code" will trigger delegation, causing the agent to forcibly
delegate a simple question that could be answered directly. This is a false-
positive that creates unnecessary latency and LLM cost.

**Fix:** Require the `top N` pattern to be followed by a noun phrase indicating
multiple independent subjects (e.g., "top 3 databases to compare") rather than
triggering on bare "top N" phrases. Alternatively, raise the heuristic threshold
to require two independent delegation triggers to both match.

---

### ARCH-414 — Low: WhatsApp `_seen_ids` eviction uses `time.monotonic()` for `now` but stores monotonic timestamps compared against wall-clock `time.time()` — no, actually reversed

**File:** `Cogtrix/src/assistant/channels/whatsapp.py`, lines 293-295, 412-414

**Description:**

In `poll()`, `now = time.monotonic()` (line 295) is passed into `_process_message`.
In `_process_message`, `now` is used for `_seen_ids[msg.id] = now` (line 417).
The eviction cutoff is `cutoff = now - self._SEEN_TTL` (line 413), using the same
monotonic `now`. This is internally consistent.

However, the same `now` (monotonic) is used for watermark timestamps
(`self._watermark_timestamps[chat.id] = now`, line 395) and snapshot timestamps
(`self._snapshot_timestamps[chat.id] = now`, line 358). In `_evict_stale_snapshots`,
these are compared against a cutoff derived from `now - TTL` where `now` is the
monotonic time passed in from `poll()`. This is consistent.

The actual issue: `_ignore_older_than` age calculation uses `time.time()` (wall
clock) while message watermarks use monotonic time. Message timestamps from
WhatsApp are wall-clock Unix timestamps (integer seconds since epoch). When
`_process_message` computes `age = time.time() - msg.timestamp` (line 402), this
is correct (wall vs wall). But the `_chat_watermarks` comparison
`msg.timestamp > self._chat_watermarks.get(chat.id, 0)` (line 393) compares a
wall-clock message timestamp against a monotonic watermark — which starts near
zero at process startup and is always less than any real Unix timestamp. This
means every message passes the watermark check for a cold-start chat.

Actually re-reading: `_chat_watermarks` stores `msg.timestamp` (line 394):
`self._chat_watermarks[chat.id] = msg.timestamp`, which is the wall-clock Unix
timestamp from the message, not `now` (monotonic). Only `_watermark_timestamps`
(the TTL tracker) stores `now` (monotonic). These are separate dicts. The watermark
comparison is wall-to-wall (correct). The TTL tracker is monotonic-to-monotonic
(correct). No clock mixing occurs.

This was a false alarm on deeper inspection. The only remaining concern is that
`_watermark_timestamps` uses monotonic time for TTL tracking while documentation
might suggest wall-clock ages. This is acceptable and consistent.

**Actual residual finding (Low):** The `_evict_stale_snapshots` method iterates
`self._snapshot_timestamps` and `self._watermark_timestamps` in separate passes.
Both use monotonic `now` from the current `poll()` call. If `poll()` runs slowly,
entries may not be evicted promptly, but the TTL correctness is maintained. No
actionable bug.

---

### ARCH-415 — Low: `shell.py` `needs_shell` detection can be bypassed with Unicode lookalikes for metacharacters

**File:** `Cogtrix/src/tools/shell.py`, lines 61-88

**Description:**

```python
_shell_meta = {"|", ">", "<", "&", ";", "`", "$", "(", ")", "*", "?", "{", "}"}
needs_shell = any(ch in cmd for ch in _shell_meta)
```

If `needs_shell` is False, the command is split with `shlex.split()` and passed
as a list to `subprocess.run` (no shell=True), which is the safer path. If
`needs_shell` is True, `shell=True` is used, which is acknowledged as safe only
because of the upstream confirmation prompt.

The detection uses a literal character set. Commands that _look_ like they need
a shell but use character sequences not in `_shell_meta` (e.g., Unicode
bidirectional overrides, non-ASCII pipe equivalents) would be classified as
not needing a shell and would fail harmlessly when the OS rejects them. This is
not a security bypass since the confirmation dialog must be passed regardless.

More practically: the set is missing `#` (comment injection in some shells),
`\` (line continuation), `~` (home-dir expansion), and `!` (history expansion in
bash). A command like `rm -rf ~` would not set `needs_shell=True` and would
fail at `shlex.split` → `subprocess.run` without shell (`~` is not expanded by
the kernel). This is a correctness gap (user expects `~` to work) rather than a
security gap.

**Fix:** Add `~` to `_shell_meta` so home-directory references are handled via
the shell path (where expansion is expected behavior). Add `#` and `!` as well
for completeness.

---

### ARCH-416 — Low: `run_research_delegate` caps URLs at 10 silently, rest are discarded

**File:** `Cogtrix/src/orchestration/phases.py`, line 513

**Description:**

```python
url_list = "\n".join(f"  - {u}" for u in urls[:10])
```

`extract_fetched_urls` may return many more than 10 URLs but only the first 10
are passed to the research delegate. There is no log message indicating URLs
were dropped. If the most-relevant URLs are near the end of the list (e.g.,
because the agent ran multiple searches and the most recent results are last),
they are silently excluded.

**Fix:** Log a debug message when `len(urls) > 10` indicating how many URLs were
truncated. Consider taking the most recent N URLs (last 10) rather than the first
10, or allow configuration of the cap.

---

## Summary Table

| ID        | Severity | File                                      | Description                                                                |
|-----------|----------|-------------------------------------------|----------------------------------------------------------------------------|
| ARCH-401  | Critical | `src/tools/file_ops.py:60-67`             | LRU eviction `break` on busy entry leaves dict over cap under load         |
| ARCH-402  | High     | `src/tools/delegate.py:763-764`           | `check_availability()` re-acquires RLock while caller holds it             |
| ARCH-403  | High     | `src/orchestration/phases.py:203-212`     | Raw tool outputs injected into delegate task context without nonce guards   |
| ARCH-404  | High     | `src/assistant/channels/telegram.py:120-124` | Blacklist `delete_message` failures silently swallowed; offset still advanced |
| ARCH-405  | High     | `src/tools/file_ops.py:130-196`           | TOCTOU window between path validation and file write under concurrent load  |
| ARCH-406  | Medium   | `src/tools/file_ops.py:35-42`             | `ref_count` increment not paired with `__enter__`; KeyboardInterrupt pins entry |
| ARCH-407  | Medium   | `src/orchestration/phases.py:162-215`     | LLM-generated task strings not validated or length-capped before delegation |
| ARCH-408  | Medium   | `src/tools/http_request.py:210-211`       | Header key names not stripped of CRLF, only values are sanitized           |
| ARCH-409  | Medium   | `src/assistant/channels/whatsapp.py:412-417` | `_seen_ids` can grow unbounded if all 500+ entries are within TTL window  |
| ARCH-410  | Medium   | `src/tools/http_request.py:292-339`       | DNS pin lags one redirect hop behind; TOCTOU window re-opened on redirects |
| ARCH-411  | Medium   | `cogtrix.py:3628-3721`                   | `config.model` mutated before LLM creation; not restored on rollback       |
| ARCH-412  | Medium   | `src/orchestration/phases.py:200-215`     | Unbounded `combined_context` size in `force_delegation` sub-task injection  |
| ARCH-413  | Low      | `src/orchestration/intent.py:1188-1218`   | `top N` delegation trigger produces false positives on simple queries      |
| ARCH-415  | Low      | `src/tools/shell.py:61-88`               | `_shell_meta` missing `~`, `#`, `!` — correctness gap for home-dir paths   |
| ARCH-416  | Low      | `src/orchestration/phases.py:513`         | Research delegate silently discards URLs beyond first 10                   |

---

## Decision

All findings are real bugs. Delegate implementation to `developer` in priority order:

1. **ARCH-410** (High, security — DNS pin lag) — fix immediately; re-opens the TOCTOU window the pinning was designed to close.
2. **ARCH-403** (High, security — prompt injection) — wrap untrusted context in nonces before delegation.
3. **ARCH-405** (High, security — TOCTOU write) — re-validate at write time or use `O_NOFOLLOW`.
4. **ARCH-408** (Medium, security — header injection) — sanitize header key names.
5. **ARCH-401** (Critical, correctness — LRU eviction) — fix eviction loop to scan past busy front entry.
6. **ARCH-411** (Medium, correctness — config/LLM desync after failed model switch) — restore config in rollback.
7. **ARCH-412** (Medium, performance — unbounded context) — cap `combined_context` before delegation.
8. **ARCH-402**, **ARCH-404**, **ARCH-406**, **ARCH-407**, **ARCH-409** — Medium/Low; schedule for the same sprint as availability allows.
9. **ARCH-413**, **ARCH-415**, **ARCH-416** — Low; defer to backlog.

---

## Consequences

- ARCH-410 fix may require restructuring `_follow_redirects` loop flow.
- ARCH-405 fix requires adding a second `resolve()` call inside write functions; negligible overhead.
- ARCH-401 fix requires replacing the `break`-on-busy eviction strategy with a full scan; still O(n) in the worst case but n is capped at 256.
- ARCH-411 fix requires expanding `SessionSnapshot` to capture `config.model` and `config.provider`.
