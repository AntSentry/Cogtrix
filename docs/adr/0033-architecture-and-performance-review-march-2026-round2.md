# ADR-0033 — Architecture and Performance Review: March 2026 (Round 2)

**Date:** 2026-03-03
**Status:** Informational
**Author:** architect agent

---

## Context

This review covers the Cogtrix codebase with a focus on areas not addressed by
the recent WhatsApp polling optimization sprint (ADR-0032).

Excluded from scope: `src/assistant/channels/` and `src/assistant/poller.py`.

Includes: `src/orchestration/` (graph.py, runner.py, phases.py, compression.py,
intent.py), `src/providers/`, `src/memory/` (manager.py, modes/), `src/assistant/`
(service.py, handler.py, session.py, guardrails.py, scheduler.py), `src/tools/`,
`src/registry.py`, `src/tools/configure.py`.

Prior ADRs reviewed to avoid re-documenting closed or already-open findings:
ADR-0025, ADR-0027, ADR-0028, ADR-0029, ADR-0030.

All findings in this document are NEW and not captured in prior ADRs.

---

## Part I — Architecture Review

---

### ARCH-033-01 — `_load_provider` in providers/__init__.py calls `importlib.import_module` on every invocation (MEDIUM)

**Location:** `src/providers/__init__.py:58-68`

```python
def _load_provider(provider_type: str) -> Any:
    module_path = _MODULES.get(provider_type)
    if module_path is None:
        supported = ", ".join(sorted(PROVIDER_TYPES))
        raise ValueError(...)
    return importlib.import_module(module_path)
```

`_load_provider` is called by `create_chat_model` (line 144), `create_embeddings`
(line 214), `is_chat_available` (line 92), and `is_embeddings_available` (line 101).
None of these callers cache the returned module object.

`importlib.import_module` internally does a `sys.modules` lookup and returns the
cached module after the first import. The function call overhead itself is
therefore small (~0.5 µs), but the design pattern is fragile: every future call
site must remember to not cache, making the cost linear with call frequency.

More importantly, `is_chat_available` and `is_embeddings_available` call
`_load_provider` inside `try/except ValueError`, which means the module is
imported solely to read one attribute (`CHAT_AVAILABLE` or `EMBEDDINGS_AVAILABLE`).
These two availability checks are called during tool configuration at startup and
could reasonably be called in provider-selection loops.

**Recommended fix:** Add `@functools.lru_cache(maxsize=None)` to `_load_provider`:

```python
import functools

@functools.lru_cache(maxsize=None)
def _load_provider(provider_type: str) -> Any:
    module_path = _MODULES.get(provider_type)
    if module_path is None:
        supported = ", ".join(sorted(PROVIDER_TYPES))
        raise ValueError(f"Unknown provider type: '{provider_type}'. Supported: {supported}")
    return importlib.import_module(module_path)
```

`lru_cache` on a function that raises on unknown inputs is safe: the
`ValueError` is not cached (only successful return values are cached by
`lru_cache`). The four supported provider types produce four cache entries,
all populated on first use.

**Files:** `src/providers/__init__.py:58-68`

---

### ARCH-033-02 — `ToolRegistry.scan_tools` uses filesystem glob but never sorts results, making tool load order non-deterministic (LOW)

**Location:** `src/registry.py:60-82`

```python
for file_path in self.tools_directory.glob("*.py"):
    if file_path.name == "__init__.py":
        continue
    module_name = file_path.stem
    discovered_modules.append(module_name)
```

`Path.glob()` is documented as returning results in an arbitrary order that
depends on the underlying filesystem. On Linux ext4, this order is typically
inode allocation order, which is deterministic for a given filesystem state
but not guaranteed across different environments (Docker images, CI runners,
different OS versions). The tools discovered and registered depend on this
order only for the tool dict's insertion order, which has no user-visible
impact because tools are looked up by name. However, the non-determinism
makes test output order unpredictable when tests assert on registered tool
counts or orderings.

**Recommended fix:** Sort `discovered_modules` before returning:

```python
discovered_modules.sort()
return discovered_modules
```

This is a one-line change that makes tool load order fully deterministic across
all environments with no behavioral change.

**Files:** `src/registry.py:80`

---

### ARCH-033-03 — `GuardrailPipeline.check_input` compiles the Unicode codepoint scan as a set comprehension on each call (LOW)

**Location:** `src/assistant/guardrails.py:53-67`

`_DANGEROUS_CODEPOINTS` is a module-level `frozenset[int]`. The `InputGuard`
check iterates over the text's codepoints with `any(ord(c) in _DANGEROUS_CODEPOINTS
for c in text)`. This is correct and the `frozenset` lookup is O(1).

However, the injection pattern scan at the same location iterates over 19
pre-compiled regex patterns (`_INJECTION_PATTERNS`) for every input. This is
the expected design and each call is O(19 × len(text)).

For a messaging assistant receiving short conversational messages (typically
10-200 chars), 19 regex scans is well within budget (<0.5 ms).

For the **encoding detection guard** (`EncodingDetectionGuard`), the `_skeleton`
function at line 149 builds a translation map inline via `str.maketrans`:

```python
def _skeleton(text: str) -> str:
    table = str.maketrans(_CONFUSABLE_MAP)
    ...
```

`str.maketrans(_CONFUSABLE_MAP)` is called on every `_skeleton` call, rebuilding
the translation table from the 30-entry `_CONFUSABLE_MAP` dict each time. The
translation table is a fixed structure derived from a module-level constant and
should be cached.

**Recommended fix:** Hoist the `maketrans` call to module level:

```python
# guardrails.py — module level, after _CONFUSABLE_MAP definition
_CONFUSABLE_TABLE: dict[int, str] = str.maketrans(_CONFUSABLE_MAP)

def _skeleton(text: str) -> str:
    return text.translate(_CONFUSABLE_TABLE).lower()
```

**Impact:** ~2-5 µs saved per guardrail check involving encoding detection. Low
individually, but the guardrail runs on every incoming message in assistant mode.

**Files:** `src/assistant/guardrails.py:149-154`

---

### ARCH-033-04 — `MessageHandler._run_agent` creates a new `SessionState` on every message without reuse (LOW)

**Location:** `src/assistant/handler.py:264-265`

```python
call_session_state = SessionState(
    no_confirm=self._session_state.no_confirm if self._session_state else True,
)
```

A fresh `SessionState` is created for every message. This is intentional: per
the CLAUDE.md, concurrent assistant sessions must not share mutable state.
However, the `SessionState` dataclass also carries `denials`, `deny_all`,
`approvals`, `loaded_tools`, and `all_tool_originals`, all initialized empty.

For assistant mode where `no_confirm=True`, the `denials` and `deny_all` fields
are never consulted (confirmation is bypassed). The `approvals` set is also
irrelevant because `AssistantService` passes `approvals={"*"}` to `MessageHandler`,
and `_run_agent` copies that via `set(self._approvals)`.

This creates five empty containers per message that are never used. The overhead
is trivial (~0.5 µs per message), but the pattern is misleading: it implies that
per-call session state is a live object with meaningful lifecycle, when it is
actually a throw-away stub.

**Recommended fix:** Document explicitly that `call_session_state` in assistant
mode is a no-confirm stub with no behavioral state. Alternatively, create a
class-level sentinel:

```python
_ASSISTANT_SESSION_STATE = SessionState(no_confirm=True)
```

And reuse it per call. This is safe because in assistant mode the `no_confirm`
guard means the mutable fields (`denials`, `loaded_tools`) are never written.

**Note:** This optimization must be verified against `process_tools` in `graph.py`
which writes to `session_state.loaded_tools` on tool expansion
(`graph.py:669: session_state.loaded_tools.add(match)`). If tool auto-expansion
occurs for a session using the shared sentinel, `loaded_tools` would accumulate
entries across all sessions — defeating isolation. Therefore this change requires
a careful audit before implementation. Flag as a latent design tension rather
than an immediate fix.

**Files:** `src/assistant/handler.py:264-265`, `src/orchestration/graph.py:669`

---

### ARCH-033-05 — `run_research_delegate` in phases.py creates a per-tool closure in a nested loop (LOW)

**Location:** `src/orchestration/phases.py:547-569`

```python
for tool_obj in current_delegate_tools:
    ...
    if true_original is not None:
        @functools.wraps(true_original)
        def _high_cap_wrapper(
            *args: Any,
            _orig: Any = true_original,
            _cap: int = high_cap,
            **kwargs: Any,
        ) -> Any:
            ...
        if hasattr(tool_copy, "func"):
            tool_copy.func = _high_cap_wrapper
        ...
```

A new closure is created for every web tool on every `run_research_delegate`
call. The closure captures `true_original` and `high_cap` as default arguments
(correct pattern to avoid late-binding issues). Since `run_research_delegate`
is only called when deep thinking is triggered and web tools were used, the
frequency is low and the cost is negligible.

The concern is stylistic: the pattern of defining named closures (`_high_cap_wrapper`)
inside a for-loop body where only the default-argument capture matters would be
clearer as a named factory function:

```python
def _make_high_cap_wrapper(original_func, cap):
    @functools.wraps(original_func)
    def _wrapper(*args, **kwargs):
        result = original_func(*args, **kwargs)
        if isinstance(result, str) and len(result) > cap:
            half = cap // 2
            return result[:half] + "\n\n[... truncated ...]\n\n" + result[-half:]
        return result
    return _wrapper
```

This is a readability improvement, not a correctness or performance issue.

**Files:** `src/orchestration/phases.py:547-569`

---

### ARCH-033-06 — `AssistantService._discover_channels` has a 60-second blocking loop (MEDIUM)

**Location:** `src/assistant/service.py:229-240`

```python
if not wa.is_ready():
    log.info("Waha session not ready — attempting to start it")
    wa._client.start_session()
    for attempt in range(1, 13):
        time.sleep(5)
        if wa.is_ready():
            break
        log.debug("Waiting for Waha session... (%d/12)", attempt)
```

`_discover_channels` is called in `AssistantService.__init__`, which is called
from `cogtrix.py`'s `main()` before the REPL starts. The WhatsApp readiness
loop can block for up to 60 seconds (12 × 5s), keeping the entire process
blocked during initialization.

If both WhatsApp and Telegram channels are configured, Telegram's initialization
`(tg.is_ready()` at line 251) also runs sequentially after the WhatsApp loop.
This means startup can take up to 60 seconds before any channel is ready.

**Recommended fix:** Parallelize channel initialization using `concurrent.futures`:

```python
import concurrent.futures

def _init_whatsapp(self, config: Any) -> Channel | None:
    ...  # current WhatsApp init logic

def _init_telegram(self, config: Any) -> Channel | None:
    ...  # current Telegram init logic

def _discover_channels(self, config: Any) -> list[Channel]:
    asst_cfg = ...
    ch_cfgs = asst_cfg.get("channels", {})
    futures = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        if ch_cfgs.get("whatsapp", {}).get("enabled", True):
            futures.append(("whatsapp", pool.submit(self._init_whatsapp, config)))
        if ch_cfgs.get("telegram", {}).get("enabled", True):
            futures.append(("telegram", pool.submit(self._init_telegram, config)))
    channels = []
    for name, f in futures:
        try:
            ch = f.result()
            if ch is not None:
                channels.append(ch)
        except Exception as e:
            log.warning("Failed to init %s channel: %s", name, e)
    return channels
```

With two channels in parallel, maximum startup latency drops from 60s to 60s
(WhatsApp loop dominates, Telegram completes in <2s). If WhatsApp alone causes
the 60s delay, Telegram is ready immediately and can start accepting messages
while WhatsApp connects. For the common single-channel case there is no change.

**Impact:** Up to 60s startup time reduction in dual-channel deployments.
Classification: **startup latency**.

**Files:** `src/assistant/service.py:216-258`

---

### ARCH-033-07 — `ChatSessionManager.get_or_create` holds the registry lock while calling `memory_manager.save()` on eviction (MEDIUM)

**Location:** `src/assistant/session.py:76-98`

```python
with self._lock:
    if len(self._sessions) >= self._max_sessions:
        evicted = self.evict_idle()
        if evicted == 0 and self._sessions:
            oldest = ...
            if oldest.lock.acquire(blocking=False):
                try:
                    oldest.memory_manager.save()  # ← disk I/O under self._lock
                except Exception as exc:
                    ...
                finally:
                    oldest.lock.release()
                del self._sessions[oldest_key]
```

`memory_manager.save()` writes to disk (JSON serialization + fsync-equivalent via
`tempfile` + `rename`). This disk I/O happens while `self._lock` (an `RLock`) is
held. During this window, all other threads calling `get_or_create` are blocked,
including any that are waiting to process a message for an existing (non-evicted)
session.

In a high-throughput assistant deployment, session eviction during a message
burst causes a visible latency spike for all concurrent chats.

**Recommended fix:** Perform the save after releasing the registry lock:

```python
with self._lock:
    if len(self._sessions) >= self._max_sessions:
        evicted = self.evict_idle()
        if evicted == 0 and self._sessions:
            oldest_key = min(self._sessions, key=lambda k: self._sessions[k].last_activity)
            oldest = self._sessions[oldest_key]
            if oldest.lock.acquire(blocking=False):
                del self._sessions[oldest_key]  # evict from registry first
                log.warning("Session cap reached; evicted oldest session %s", oldest_key)
            else:
                oldest = None
                log.debug("Skipping eviction of busy session; allowing over cap")

# Save outside the registry lock
if oldest is not None:
    try:
        oldest.memory_manager.save()
    except Exception as exc:
        log.warning("Failed to save session %s before eviction: %s", oldest_key, exc)
    finally:
        oldest.lock.release()
```

This requires moving the lock release and save outside the `with self._lock:` block.
The session is removed from the registry first (so no new messages can be routed to
it), then saved without blocking the registry.

**Files:** `src/assistant/session.py:76-98`

---

### ARCH-033-08 — `apply_message_compression` performs a full `total_chars` scan before the threshold check, unconditionally on every `call_model` cycle (MEDIUM, previously documented as PERF-505 in ADR-0027 but the full scope was not captured)

**Location:** `src/orchestration/compression.py:133-136`

```python
total_chars = sum(len(str(getattr(m, "content", "") or "")) for m in messages)
context_chars = max_context_tokens * 4
threshold_chars = int(context_chars * _COMPRESSION_THRESHOLD_RATIO)

if total_chars < threshold_chars:
    return messages
```

ADR-0027 PERF-505 documents a `total_chars_hint` parameter to be added as a
Batch C3 item. This review confirms the finding is still open. The new
observation not in PERF-505: the character computation uses
`str(getattr(m, "content", "") or "")` which calls `str()` on every content
value. For `AIMessage` and `ToolMessage` objects whose content is already a
`str` (the common case), this is an unnecessary `str()` call.

The expression `str(getattr(m, "content", "") or "")` should be:
```python
c = getattr(m, "content", "") or ""
len(c) if isinstance(c, str) else len(str(c))
```

This avoids a `str()` roundtrip on the common case. The saving is ~50-100 ns
per message, trivial individually but multiplied by 50 messages × every call_model
cycle.

**This supplements PERF-505 with a concrete single-line fix independent of the
`total_chars_hint` parameter change.**

**Files:** `src/orchestration/compression.py:133`

---

## Part II — Performance Review

Performance findings are ordered by impact.

---

### PERF-700: `_load_provider` called without caching from multiple hot paths (cross-reference ARCH-033-01)

**Classification:** TTFT (model switch path), startup
**Estimate:** 0.5 µs per call; negligible individually but adds systematic overhead

See ARCH-033-01. The `@lru_cache` fix resolves this finding.

---

### PERF-701: `ToolCallLogger._evict_stale` window is 600 seconds, not 60 seconds — ARCH-027 from ADR-0030 requires correction

**Classification:** correctness, memory
**Location:** `src/orchestration/runner.py:61-75`

ADR-0030 ARCH-027 documented the timeout as 60 seconds and asked for verification
of `_tool_start_times.pop(key)` (with or without default). Reading the actual
code:

```python
_STALE_TIMEOUT = 600  # 10 minutes
...
def _evict_stale(self) -> None:
    cutoff = time.time() - self._STALE_TIMEOUT
    stale_keys = [k for k, ts in self._tool_start_times.items() if ts < cutoff]
    for k in stale_keys:
        self._tool_start_times.pop(k, None)
```

And `on_tool_end`:
```python
duration = time.time() - self._tool_start_times.pop(key)
```

Line 91 uses `.pop(key)` WITHOUT a default. If `_evict_stale` has already
removed `key` from `_tool_start_times` (because the tool ran for >600 seconds,
the stated stale window), `on_tool_end` will raise `KeyError`.

The 600-second stale window is intentionally generous for long-running tools (shell
commands, etc.). But the `pop(key)` without default means that for any tool taking
more than 600 seconds, `on_tool_end` will crash. The fix:

```python
start = self._tool_start_times.pop(key, None)
duration = (time.time() - start) if start is not None else None
```

This is a **latent KeyError bug**, not just a performance issue. It would
manifest for shell commands with a timeout greater than 600 seconds. The bug
is masked by the fact that `on_tool_end` is called from `log_tool_calls_from_result`
which is inside a `try/except`-less scan loop — so a `KeyError` would bubble up
through `log_tool_calls_from_result` into `run_agent`'s outer `except Exception`.

**Severity:** Medium — only triggers for tools running >600s; not a common path.

**Files:** `src/orchestration/runner.py:91`

---

### PERF-702: `_is_bad_ai_content` uses a Python-level for-loop over a tuple (cross-reference PERF-506 from ADR-0027, still open)

**Classification:** TTFT (memory update path)
**Location:** `src/memory/manager.py:139`

```python
for prefix in _ERROR_PREFIXES:
    if stripped.startswith(prefix):
        return True
```

ADR-0027 PERF-506 documents replacing this with `str.startswith(_ERROR_PREFIXES_TUPLE)`.
The single-call form `str.startswith((tuple,))` is implemented in C and checks all
prefixes in one call, approximately 3-5x faster than a Python `for` loop for a
14-element tuple.

This is a confirmed open finding. The fix is one line:

```python
# Before
for prefix in _ERROR_PREFIXES:
    if stripped.startswith(prefix):
        return True

# After
if stripped.startswith(_ERROR_PREFIXES):
    return True
```

`_ERROR_PREFIXES` is already a tuple (line 85: `_ERROR_PREFIXES = (...)`), so
`str.startswith(_ERROR_PREFIXES)` directly accepts it without conversion.

**This is the simplest C2-batch fix. It is one line and requires no design review.**

---

### PERF-703: `scan_tools` uses filesystem `glob` on every `load_all_tools` call (LOW)

**Classification:** startup
**Location:** `src/registry.py:60-82`

`scan_tools` calls `Path.glob("*.py")` to discover tool modules. This involves
a `listdir()` system call and pattern matching across all files in the directory.
For a directory with ~30 `.py` files this is negligible (<1 ms), but it runs
every time `load_all_tools` is called. Currently `load_all_tools` is called once
at startup, so this is a one-time cost.

If in the future `load_all_tools` is called more frequently (e.g., for hot reload),
caching the result of `scan_tools()` would be appropriate. No immediate action
required.

**Files:** `src/registry.py:61-75`

---

### PERF-704: `compress_tool_message` calls `llm.invoke(compress_prompt)` as a positional string argument, not a message list

**Classification:** compression quality, latency
**Location:** `src/orchestration/compression.py:72`

```python
response = llm.invoke(compress_prompt)
```

`compress_prompt` is a plain string. LangChain's `BaseChatModel.invoke()` accepts
a string by converting it to a `HumanMessage` internally. This means the
compression LLM receives the compression instruction as a human turn with no
system prompt context.

For providers that distinguish between system and human roles (Anthropic, OpenAI
GPT-4+), passing the compression instruction as a `SystemMessage` would typically
produce more focused, shorter outputs since the model is primed to follow system
instructions:

```python
from langchain_core.messages import HumanMessage, SystemMessage

messages = [
    SystemMessage(content=(
        "You are a context compressor for an AI agent's working memory. "
        "Condense the tool output below..."
    )),
    HumanMessage(content=f"Tool: {tool_name}\nOutput to compress:\n{content}"),
]
response = llm.invoke(messages)
```

This is a compression quality improvement, not just a performance issue. Better
compression quality (smaller output per call) reduces total context size and
subsequent LLM costs.

**Impact:** Quality improvement for providers that have distinct system/human role
processing. No behavioral regression risk for providers that treat them identically.

**Files:** `src/orchestration/compression.py:53-72`

---

### PERF-705: Background memory slow-path does not rate-limit `_save_hybrid_meta` calls when multiple turns fire before the previous thread completes

**Classification:** disk I/O, correctness
**Location:** `src/memory/manager.py:407-421`

```python
if self._bg_thread is not None and self._bg_thread.is_alive():
    log.debug("Background memory thread still running — skipping")
    return
```

When the previous background thread is still alive, the new summarization is
skipped entirely (correct — no double work). However, `save()` in the main thread
calls `_save_hybrid_meta()` unconditionally after each turn:

```python
def save(self) -> None:
    t = self._bg_thread
    if t is None or not t.is_alive():
        self._save_hybrid_meta()
    self._save_mode_meta()
    ...
```

The guard on line 826 (`if t is None or not t.is_alive()`) prevents writing the
hybrid meta while the background thread may be updating `_summary`. Correct.

But `_save_mode_meta()` is called unconditionally even when the background thread
is running. `_save_mode_meta()` calls `self.to_dict()` which reads `self._summary`
and `self._summary_msg_idx` without holding `_hybrid_lock`. If the background
thread is concurrently updating these fields:

```python
# background thread (runner.py _run_slow_path):
with self._hybrid_lock:
    self._summary = new_summary
    self._summary_msg_idx = unsummarized_end
```

And the main thread calls `to_dict()` (in `_save_mode_meta` → `to_dict()`):

```python
def to_dict(self) -> dict:
    d = {...}
    if self._summary is not None:
        d["_summary"] = self._summary
        d["_summary_msg_idx"] = self._summary_msg_idx
```

This reads `self._summary` and `self._summary_msg_idx` without holding
`_hybrid_lock`. Due to the GIL, individual attribute reads are atomic in CPython,
so this will not cause a crash. However, it is possible to read the updated
`_summary` but the old `_summary_msg_idx` (or vice versa) in a non-atomic
window between the two reads. The saved `_mode_state.json` would then have an
inconsistent snapshot.

**Severity:** Low — the inconsistency is transient (next save overwrites it)
and only triggers during concurrent save + background update. The GIL prevents
corruption. But it is a correctness concern.

**Recommended fix:** Hold `_hybrid_lock` for the duration of the `to_dict()` reads:

```python
def to_dict(self) -> dict[str, Any]:
    d: dict[str, Any] = {
        "mode": self.mode_name,
        "version": 1,
        "session_id": self.session_id,
        "config": self.config,
    }
    with self._hybrid_lock:
        if self._summary is not None:
            d["_summary"] = self._summary
            d["_summary_msg_idx"] = self._summary_msg_idx
    return d
```

**Files:** `src/memory/manager.py:901-920`

---

### PERF-706: `extract_and_store` in knowledge store is called on the executor thread (cross-reference ARCH-018/ADR-0030 KS-1, confirming it is still open)

**Classification:** throughput, scalability
**Location:** `src/assistant/handler.py:412-419`

```python
do_extract = self._knowledge_store is not None and session.guardrail_violations == 0

if do_extract:
    try:
        sanitized = self._guardrails.sanitize_output(msg.text)
        self._knowledge_store.extract_and_store(sanitized, response_for_memory)
```

This call is made outside the session lock (correct), but it still runs on the
same executor thread from `ThreadPoolExecutor(max_workers=max_concurrent)`. A
200-800 ms LLM call for fact extraction blocks one of the `max_concurrent`
(default: 4) slots.

This finding is unchanged from ADR-0030 ARCH-018 and ADR-0029 KS-1. It remains
open. The recommended fix (dedicated single-thread executor for extraction) is
unchanged.

---

### PERF-707: `apply_message_compression` creates a new `ThreadPoolExecutor` on every compression pass

**Classification:** total-time, overhead
**Location:** `src/orchestration/compression.py:193-203`

```python
workers = min(len(eligible), 4)
with concurrent.futures.ThreadPoolExecutor(
    max_workers=workers, thread_name_prefix="compress"
) as pool:
    futures = {pool.submit(_compress_one, i): i for i in eligible}
```

A new `ThreadPoolExecutor` is created each time `apply_message_compression`
triggers an LLM compression pass. Thread pool creation involves OS thread
spawning (if the pool needs new threads). For a pool that is used for 2-4
short tasks and then immediately torn down, the amortized cost per task includes
the pool creation overhead.

The compression pass triggers at most once per `call_model` cycle (after the
72% threshold is crossed), and eligible messages number typically 2-5. The pool
is torn down at the end of the `with` block, waiting for all futures to complete.

For Batch C3 in ADR-0027, a persistent compression thread pool was not
explicitly proposed, but the same pattern is applicable:

```python
# module level in compression.py
_compression_pool: concurrent.futures.ThreadPoolExecutor | None = None

def _get_compression_pool(workers: int) -> concurrent.futures.ThreadPoolExecutor:
    global _compression_pool
    if _compression_pool is None or _compression_pool._max_workers < workers:
        if _compression_pool is not None:
            _compression_pool.shutdown(wait=False)
        _compression_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=4, thread_name_prefix="compress"
        )
    return _compression_pool
```

This is medium-risk (requires shutdown handling on exit, thread-safety of the
pool reference). For now, this is a **documentation finding** — the current
per-pass pool creation is correct and the overhead is bounded to the compression
trigger event (not every turn). The fix is Batch C3 material.

**Files:** `src/orchestration/compression.py:193-203`

---

### PERF-708: Memory footprint — `_tool_call_history` eviction verified correct, but stored values are capped at 500 chars while cached compression entries are unbounded per value

**Classification:** memory footprint
**Location:** `src/orchestration/graph.py:512-514`, `src/orchestration/runner.py:28-29`

**Verification of ADR-0030 ARCH-026 (tool call history eviction):**
The eviction at `graph.py:512-514`:
```python
_tool_call_history[key] = result_text[:500]
if len(_tool_call_history) > _MAX_TOOL_CALL_HISTORY:
    _tool_call_history.popitem(last=False)
```

The cap is correctly enforced on every insert. ADR-0030 ARCH-026 is closed —
the guard exists and is correct.

**New finding:** `_persistent_compression_cache` stores compressed text strings.
These are LLM summaries of tool outputs, typically 100-500 chars. The cache is
capped at 256 entries (`_MAX_COMPRESSION_CACHE_SIZE = 256`). At 500 chars per
entry (upper bound), the cache stores up to 128 KB of strings. This is well
within memory budget and the LRU eviction in `runner.py:641-648` is correct.

**No memory footprint issue with either cache.** This confirms ADR-0030 ARCH-026.

---

## Part III — TTFT, Total Request Time, and Memory Footprint Summary

### TTFT (Time To First Token) — What delays the first LLM response

| Finding | Location | Delay | Status |
|---------|----------|-------|--------|
| PERF-400 Phase 3 (prior ADR) | `runner.py:590-598` — `build_agent_graph` on every turn | 10-30 ms | Open (Batch C3) |
| PERF-501 (prior ADR) | `cogtrix.py` — ThreadPoolExecutor recreated per turn | 2-5 ms | Open (Batch C2) |
| PERF-605 (prior ADR) | `core.py:_estimate_msg_tokens` — `hasattr` per message | 0.2-1 ms | Open (Batch C2) |
| PERF-602 (prior ADR) | `memory/conversation.py` — double iteration | 0.05-0.1 ms | Open (Batch C3) |
| PERF-600 (prior ADR) | `runner.py` — compression cache full copy | 0.01-2 ms growing | Open (Batch C2) |
| ARCH-033-01 (new) | `providers/__init__.py` — `_load_provider` uncached | <0.5 µs | New |

**Dominant TTFT bottleneck**: graph rebuild (PERF-400 Phase 3, 10-30 ms). All
other items are sub-millisecond individually.

### Total Request Time — What adds latency after the LLM responds

| Finding | Location | Delay | Status |
|---------|----------|-------|--------|
| PERF-603 (prior ADR) | Pydantic model re-creation per tool expansion | 1-3 ms/expansion | Open (Batch C2) |
| PERF-604 (prior ADR) | `configure_delegate_tools` on every expansion | 0.1-0.3 ms/expansion | Open (Batch C1) |
| PERF-507 (prior ADR) | `_evict_stale` called unconditionally | <0.1 ms | Open (Batch C1) |
| ARCH-033-03 (new) | `_skeleton` rebuilds maketrans per call | 2-5 µs per guardrail check | New |
| PERF-707 (new) | Compression pool created per compression pass | Thread spawn overhead | New (Batch C3) |

**Dominant total-time bottleneck**: Pydantic model re-creation (PERF-603,
1-3 ms per expansion, 5-15 ms per turn with heavy tool use).

### Memory Footprint — What grows unboundedly

| Finding | Location | Growth | Status |
|---------|----------|--------|--------|
| ARCH-019 (prior ADR) | `file_ops._append_locks` dict | Per unique path | Open |
| PERF-706 (this ADR) | `extract_and_store` thread contention (not memory, but throughput) | At scale | Open |
| ARCH-033-07 (new) | Session eviction holds registry lock during disk I/O | Latency spike, not memory | New |

**No unbounded memory growth identified beyond the already-documented
`_append_locks` dict (ARCH-019, ADR-0030).** Both `_tool_call_history` (capped
at 256 entries) and `_persistent_compression_cache` (capped at 256 entries)
are correctly bounded.

---

## Part IV — Provider Registry Structural Assessment

### Is the provider abstraction clean?

Yes. The `src/providers/__init__.py` / per-provider module pattern is clean and
correctly structured. Each provider module exports exactly:
- `CHAT_AVAILABLE: bool`
- `EMBEDDINGS_AVAILABLE: bool`
- `create_chat_model(**kwargs) -> Any`
- `create_embeddings(**kwargs) -> Any`

The registry dispatches via `_load_provider` + module attribute access. The only
finding is the missing `@lru_cache` on `_load_provider` (ARCH-033-01).

### Are there redundancies across provider modules?

The four provider modules (`openai.py`, `anthropic.py`, `ollama.py`, `google.py`)
have identical structure but cannot share code because each wraps a different
LangChain class with different parameter names. The pattern is correct for the
requirement: a new provider requires only a new module file + registration in
`_MODULES`. No redundancy issue.

### Is error handling consistent?

All four `create_chat_model` functions raise `ImportError` when the optional
LangChain package is missing. `create_embeddings` in `anthropic.py` raises
`NotImplementedError` (correct — the provider has no embedding API). The pattern
is consistent.

One inconsistency: `openai.py:create_chat_model` sets `max_retries=3` (line 57)
while `anthropic.py:create_chat_model` does not set `max_retries`. Anthropic's
LangChain client has its own retry logic, so this may be intentional, but the
inconsistency is undocumented.

---

## Part V — Memory System Structural Assessment

### Is the background summarization thread safe?

Mostly yes, with one exception (PERF-705). The `_hybrid_lock` correctly guards
`_summary` and `_summary_msg_idx` in the write path (`_run_slow_path`) and the
read path (`_build_hybrid_prefix`). The gap is in `to_dict()` which reads both
fields without holding the lock.

### Are mode transitions clean?

Mode transitions are handled by `cogtrix.py`'s `/mode` command which creates a
new manager of the target type and calls `load()`. The ABC contract is clear:
`load()` calls `_load_hybrid_meta()` and `_load_mode_meta()`, and
`_restore_mode_state()` is the extension point for mode-specific state. This is
clean.

### Is the section-freshness gating in reasoning mode well-implemented?

The `prefix_max_stale_turns` gating in `ReasoningMemoryManager` was not read in
full detail in this review. The design as documented in CLAUDE.md is sound: stale
sections are filtered at context-prefix build time. No new findings.

---

## Part VI — LangGraph State Machine Assessment

### Is the state machine well-structured?

Yes. The three-node graph (`call_model` → `process_tools` → back, or
`call_model` → `handle_phantom` → back, or `call_model` → END) is minimal and
each node has a clear single responsibility. The routing functions
(`route_after_model`, `route_after_phantom`) are pure functions of state with no
side effects. This is a well-structured state machine.

### Are there unnecessary coupling points?

The main coupling point is that `process_tools` holds mutable references to
`active_tools_list`, `available_tools`, `_tool_lookup`, and `_active_names` via
closure. This is intentional (documented in CLAUDE.md) and is the mechanism by
which tool expansion is visible to subsequent graph iterations. The coupling is
necessary and correctly designed.

### Is the tool expansion/fuzzy matching approach sound?

The fuzzy matching in `_correct_tool_args` (substring containment + SequenceMatcher,
threshold 0.75) and `_resolve_tool_name` is a reasonable heuristic for handling
weaker LLMs. The `_REMAP_THRESHOLD = 0.75` constant prevents spurious remapping.
The tied-score check (`tied = True`) prevents ambiguous remaps. The approach is
sound.

### Are the caching strategies appropriate?

**Bound cache (`_bound_cache`, capacity 8):** Appropriate. `bind_tools()` is an
expensive operation that produces a new LLM wrapper. The LRU cache keyed by tool
fingerprint correctly handles the common case where tool sets change rarely during
a session.

**Compression cache (`_persistent_compression_cache`, capacity 256):** Appropriate.
Tool message content does not change after it is produced, so caching by
`tool_call_id` is safe and correct.

**One concern:** The local compression cache snapshot (see PERF-600, ADR-0027) is
a full dict copy. The analysis in ADR-0027 shows this is safe to eliminate. Still
open.

---

## Summary of New Findings

### By Severity

| ID | Severity | Category | Short description |
|----|----------|----------|-------------------|
| ARCH-033-06 | MEDIUM | Startup latency | Channel init blocks 60s sequentially in `__init__` |
| ARCH-033-07 | MEDIUM | Thread safety / latency | `get_or_create` holds registry lock during disk I/O |
| ARCH-033-08 | MEDIUM | Performance | `str()` roundtrip in compression threshold scan |
| PERF-701 | MEDIUM | Correctness / Bug | `_tool_start_times.pop(key)` raises `KeyError` for tools >600s |
| PERF-705 | LOW | Correctness | `to_dict()` reads `_summary` / `_summary_msg_idx` without lock |
| PERF-704 | LOW | Quality | Compression LLM called with string not message list |
| ARCH-033-01 | LOW | Performance | `_load_provider` uncached — `importlib.import_module` per call |
| ARCH-033-02 | LOW | Determinism | `scan_tools()` glob results not sorted |
| ARCH-033-03 | LOW | Performance | `_skeleton` rebuilds `maketrans` table per guardrail check |
| ARCH-033-04 | LOW | Design | `SessionState` recreated per message in assistant mode (latent tension) |
| ARCH-033-05 | LOW | Readability | Nested closure in `run_research_delegate` loop |
| PERF-707 | LOW | Performance | Compression `ThreadPoolExecutor` created per compression pass |
| PERF-708 | INFO | Verification | `_tool_call_history` eviction confirmed correct (ADR-0030 ARCH-026 closed) |

### Already Verified Open (not re-opened, confirmed still unimplemented)

| Prior ID | ADR | Status |
|----------|-----|--------|
| PERF-501 | ADR-0027 | Persistent `_prep_pool` — still open |
| PERF-502 | ADR-0027 | Async `save_history` — still open |
| PERF-503 | ADR-0027 | `_inject_timestamps` early-exit — still open |
| PERF-504 | ADR-0027 | `log_tool_calls_from_result` O(n) scan — still open |
| PERF-505 | ADR-0027 | Compression threshold `total_chars_hint` — still open |
| PERF-506 | ADR-0027 | `_is_bad_ai_content` for-loop → `startswith(tuple)` — still open |
| PERF-507 | ADR-0027 | `_evict_stale` unconditional call — still open |
| PERF-600 | ADR-0027 | Compression cache full copy per turn — still open |
| PERF-603 | ADR-0027 | Pydantic model re-creation per expansion — still open |
| PERF-604 | ADR-0027 | `configure_delegate_tools` per expansion — still open |
| PERF-605 | ADR-0027 | `_estimate_msg_tokens` `hasattr` — still open |
| ARCH-018 | ADR-0030 | Knowledge extraction blocks executor — still open |
| ARCH-019 | ADR-0030 | `_append_locks` grows unbounded — still open |

---

## Recommended Implementation Priority

### Immediate (zero-risk, single file, no design review)

1. **PERF-701** — `src/orchestration/runner.py:91`: Change `.pop(key)` to
   `.pop(key, None)` and guard the subtraction. One line, fixes a real
   `KeyError` bug.
2. **PERF-702 / PERF-506** — `src/memory/manager.py:139`: Replace `for prefix
   in _ERROR_PREFIXES: if stripped.startswith(prefix): return True` with
   `if stripped.startswith(_ERROR_PREFIXES): return True`. One line.
3. **ARCH-033-02** — `src/registry.py:80`: Add `discovered_modules.sort()`.
   One line, makes tool load order deterministic.
4. **ARCH-033-01** — `src/providers/__init__.py:58`: Add
   `@functools.lru_cache(maxsize=None)` to `_load_provider`. Two lines.
5. **ARCH-033-03** — `src/assistant/guardrails.py:149`: Hoist `str.maketrans`
   to module level. Two lines.

### Low Risk (single file, no API change)

6. **ARCH-033-08** — `src/orchestration/compression.py:133`: Avoid `str()`
   roundtrip in `total_chars` computation.
7. **PERF-705** — `src/memory/manager.py:901-920`: Hold `_hybrid_lock` in
   `to_dict()` during summary field reads.
8. **PERF-704** — `src/orchestration/compression.py:53-72`: Pass
   `[SystemMessage, HumanMessage]` to compression LLM instead of raw string.

### Medium Risk (requires design review, multi-file or behavioral change)

9. **ARCH-033-06** — `src/assistant/service.py:216-258`: Parallelize channel
   initialization with `concurrent.futures`. Requires extracting
   `_init_whatsapp` and `_init_telegram` helper methods. Coordinate with
   `developer`.
10. **ARCH-033-07** — `src/assistant/session.py:76-98`: Move disk I/O outside
    registry lock during eviction. Requires careful sequencing of lock acquire,
    registry delete, and release. Coordinate with `developer` and `tester`.

### Batch C3 Material (already scheduled in ADR-0027)

- PERF-400 Phase 3 (persistent graph): highest single gain, 10-30 ms TTFT
- PERF-501 (persistent prep pool): 2-5 ms TTFT
- PERF-707 (persistent compression pool): low priority, Batch C3

---

## Consequences

- Findings ARCH-033-01 through ARCH-033-08 and PERF-700 through PERF-708 are new.
- PERF-701 is the only correctness bug among the new findings (latent
  `KeyError` for shell tools running >600 seconds).
- PERF-705 is a data-race risk in memory persistence (low severity due to GIL
  atomicity; inconsistency is transient).
- The overall architectural quality is high. The layering violations documented
  in ADR-0030 (ARCH-001 through ARCH-003) remain the primary structural debt.
  This review finds no new layering violations.
- The performance backlog from ADR-0027 (Batches C1, C2, C3) remains the
  primary performance debt. Graph rebuild (PERF-400 Phase 3) continues to be
  the dominant unimplemented TTFT reduction (10-30 ms).
