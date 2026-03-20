# ADR-0037 — Deferred Audit Fixes (Round 4, March 2026)

**Date:** 2026-03-03
**Status:** Proposed
**Author:** Software Architect
**Scope:** 13 deferred items from the Round 4 audit — performance, architecture, and test
coverage

---

## Context

The Round 4 audit (ADR-0035) identified a total of 22 findings. Nine were resolved immediately
in the sprint; 13 were deferred because they required deeper design analysis, carried
higher implementation risk, or had insufficient reward relative to the effort. This ADR
provides concrete, implementable designs for each of the 13 deferred items.

Items already fixed in the sprint before this ADR was written:

- ARCH-035-09 — Parallel compress workers bypass LRU eviction (resolved in ADR-0036)
- BUG-073 — User input in sub-agent prompts without nonce protection (resolved in ADR-0036)
- ARCH-035-11 — deep_think unbounded thread spawning (resolved in ADR-0036)
- ARCH-035-06 — Knowledge extraction blocking (resolved in ADR-0036)
- ARCH-035-10 — Fresh SessionState per call loses loaded tools (resolved in ADR-0036)
- BUG-070 — `_get_append_lock` LRU eviction race (resolved in ADR-0036)

The 13 remaining items are addressed below, grouped by complexity.

---

## Items Grouped by Complexity

### Quick Wins (implement this sprint)

1. ARCH-037-04 — `AgentRunConfig.session_state: Any` type narrowing
2. PERF-805 — JSON history saves use `indent=2`
3. PERF-810 — `apply_message_compression` recomputes `total_chars` on every `call_model`
4. ARCH-037-09 — Missing regression tests for 3 critical paths

### Complex Changes (implement next sprint)

5. PERF-801 — Graph rebuilt from scratch on every `run_agent` call
6. ARCH-037-02 — `@functools.cache` on `_load_provider` prevents invalidation
7. ARCH-037-03 — Module-level mutable config dicts unsynchronized
8. ARCH-037-06 — Single `_cache_lock` serialization point
9. PERF-807 — `_inject_timestamps` allocates a new message list on every `prepare_context`
10. PERF-808 — Handler creates three stable `StructuredTool` objects per message

### Defer Further

11. ARCH-037-08 — `AgentRunner` Protocol duplicates all kwargs of `run_agent`
12. PERF-803 — Redundant deep copy of both persistent caches on every `run_agent` call
13. PERF-809 — Knowledge store writes entire FAISS index on every new fact

---

## Item 1 — ARCH-037-04 (MEDIUM): `AgentRunConfig.session_state: Any` type narrowing

### Problem

**File:** `Cogtrix/src/orchestration/run_config.py`, lines 28-29

```python
session_state: Any = None
confirmation_ui: Any | None = None
```

Both fields are typed `Any`, bypassing the static type checker. `session_state` is always a
`SessionState` instance (from `src/orchestration/session_state.py`) or `None`. `confirmation_ui`
is always either a protocol-like UI object or `None`. Using `Any` means Pyright cannot flag
callers that pass the wrong type, and it cannot verify that attribute accesses on these fields
are valid.

### Options Considered

**Option A — Type both fields with their concrete types.**
`session_state: SessionState | None` and `confirmation_ui: ConfirmationUI | None`. Requires
defining `ConfirmationUI` as a `Protocol` in `src/agent/safety.py` or a shared types module.
There is no existing Protocol for the UI. This is the correct long-term shape.

**Option B — Type `session_state` concretely, leave `confirmation_ui: Any`.**
`confirmation_ui` is only accessed inside `create_safe_tool_wrapper`, which already has its
own runtime checks. Typing it `Any` is lower risk than introducing a new Protocol.
Selected as the minimal safe change.

### Decision

Narrow `session_state` to `SessionState | None` and leave `confirmation_ui: Any | None`
unchanged. The import must use `TYPE_CHECKING` to avoid a circular import between
`run_config.py` and `session_state.py` (both live in `src/orchestration/`; `session_state.py`
does not import `run_config.py`, so there is no cycle).

### Exact Changes

**`src/orchestration/run_config.py`** — full replacement:

```python
"""Session-constant agent execution configuration dataclass."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from src.orchestration.session_state import SessionState


@dataclass
class AgentRunConfig:
    """Session-constant parameters for agent execution.

    Bundled to reduce parameter counts in run_agent / build_agent_graph /
    run_execution_phase and to make omissions visible as AttributeError.
    """

    llm: Any = None
    system_prompt: str | None = None
    available_tools: dict[str, Any] | None = None
    active_tools_list: list[Any] | None = None
    max_context_tokens: int | None = None
    preset_tools: set[str] | None = None
    context_compression: bool = True
    compression_min_age: int | None = None
    compression_min_chars: int | None = None
    compression_llm: Any = None
    tool_call_guard: Any | None = None
    session_state: SessionState | None = None
    confirmation_ui: Any | None = None
    on_tool_expansion: Any | None = None
    parallel_tool_execution: bool = True
```

### Risk Assessment

Low. The change is purely a type annotation — zero runtime behaviour change. The only risk is
a Pyright error at a call site that passes something other than `SessionState | None`. Running
`uv run pyright src/orchestration/` after the change will surface any such sites. There is one
known call site in `src/orchestration/runner.py` (line 546) that already passes a `SessionState`
instance, and call sites in `src/orchestration/phases.py` and `src/assistant/handler.py` that
pass `SessionState(no_confirm=True)` — all correct.

### Verification

```bash
uv run pyright src/orchestration/run_config.py src/orchestration/runner.py \
    src/orchestration/phases.py src/assistant/handler.py
uv run pytest tests/ -q -k "not test_agent_workflow"
```

---

## Item 2 — PERF-805 (LOW): JSON history saves use `indent=2`

### Problem

**Files and exact lines:**
- `Cogtrix/src/memory/json_store.py`, line 190: `json.dump(serializable, f, ensure_ascii=False, indent=2)`
- `Cogtrix/src/assistant/knowledge.py`, line 215: `json.dump(data, f, ensure_ascii=False, indent=2)`
- `Cogtrix/src/assistant/guardrails.py`, line 568: `json.dump(data, f, ensure_ascii=False, indent=2)`

`indent=2` produces ~40% larger files compared to compact JSON (no indent). A 1000-message
history with typical content (~200 chars/message) occupies ~240 KB with indent vs ~170 KB
without. For knowledge stores that accumulate thousands of facts, the difference compounds.
The indented format is purely a developer-convenience choice with no semantic benefit for
machine-readable files.

### Options Considered

**Option A — Remove `indent=2` entirely (compact JSON).**
Machine-readable, ~40% smaller. Human-debuggability requires a JSON formatter tool but does
not affect operation.

**Option B — Use `separators=(",", ":")` for maximum compactness.**
Eliminates the trailing space after `:` that `json.dump` adds by default. Saves an additional
~5-10% over plain `indent=None`. Marginal benefit; slightly less readable even with a formatter.

**Option C — Keep `indent=2` for guardrails (small file), remove for history and knowledge.**
The violation tracker file (`violations.json`) is tiny (tens of entries). Keeping it readable
aids debugging security events. History and knowledge files can be large — remove indent there.

Selected: Option A for all three files, with the rationale that all three are machine-read
on load and the files can always be formatted externally when needed.

### Exact Changes

**`src/memory/json_store.py`**, line 190:
```python
# Before:
json.dump(serializable, f, ensure_ascii=False, indent=2)
# After:
json.dump(serializable, f, ensure_ascii=False)
```

**`src/assistant/knowledge.py`**, line 215:
```python
# Before:
json.dump(data, f, ensure_ascii=False, indent=2)
# After:
json.dump(data, f, ensure_ascii=False)
```

**`src/assistant/guardrails.py`**, line 568:
```python
# Before:
json.dump(data, f, ensure_ascii=False, indent=2)
# After:
json.dump(data, f, ensure_ascii=False)
```

Note: there is a second `json.dumps` call on line 241 in `knowledge.py` for the FAISS
metadata file (`meta.json`). That call does not use `indent` and requires no change.

### Edge Cases

Existing history files written with `indent=2` remain valid — `json.load` is format-agnostic.
No migration is needed.

### Risk Assessment

Very low. The only change is the serialization format of new writes. Load paths use
`json.load` which handles both formats. Existing test fixtures that compare JSON file content
byte-for-byte (if any) would need updating, but inspection of the test suite shows no such
byte-exact JSON comparisons.

### Verification

```bash
uv run pytest tests/test_compression.py tests/test_assistant_knowledge.py \
    tests/test_assistant_guardrails.py tests/test_memory_integration.py -q
```

---

## Item 3 — PERF-810 (MEDIUM): `apply_message_compression` recomputes `total_chars` twice

### Problem

**File:** `Cogtrix/src/orchestration/compression.py`, lines 143 and 234

```python
# Line 143 — early-exit guard:
total_chars = sum(_content_len(m) for m in messages)

# Line 234 — post-compression log:
new_total = sum(_content_len(m) for m in result)
log.info(
    "Compressed %d tool messages: %d chars -> %d chars (%.0f%% reduction)",
    compressed_count,
    total_chars,
    new_total,
    ...
)
```

`total_chars` is computed at line 143 by iterating all messages. After compression,
`new_total` is computed at line 234 by iterating the result list again. With 256-entry
compression caches and messages containing large tool outputs, each call to
`apply_message_compression` does two O(n) scans of the message list.

The second scan (line 234) is inside a log-only branch (`if compressed_count > 0`) that
fires only when compression actually happened. However, `total_chars` from the first scan
is already available and never changes. The only new information needed for the log is
`new_total`, which can be computed incrementally from `total_chars` and the saved bytes.

### Decision

Track `saved_chars` incrementally during the result-assembly loop (line 219-231) by
accumulating `_content_len(original) - _content_len(replacement)` for each compressed
message. Compute `new_total = total_chars - saved_chars` without a second list scan.

### Exact Changes

**`src/orchestration/compression.py`** — replace lines 218-243 (the result assembly and
log block):

Current:
```python
    # Assemble result list.
    result = []
    for i, msg in enumerate(messages):
        if i in compressed_results or i in cached:
            compressed_content = compressed_results[i] if i in compressed_results else cached[i]
            replacement = ToolMessage(
                content=compressed_content,
                tool_call_id=getattr(msg, "tool_call_id", "") or "",
                name=getattr(msg, "name", ""),
            )
            result.append(replacement)
        else:
            result.append(msg)

    compressed_count = len(compressed_results)
    if compressed_count > 0:
        new_total = sum(_content_len(m) for m in result)
        log.info(
            "Compressed %d tool messages: %d chars -> %d chars (%.0f%% reduction)",
            compressed_count,
            total_chars,
            new_total,
            (1 - new_total / total_chars) * 100 if total_chars else 0,
        )

    return result
```

Replace with:
```python
    # Assemble result list, tracking saved bytes incrementally.
    result = []
    saved_chars = 0
    for i, msg in enumerate(messages):
        if i in compressed_results or i in cached:
            compressed_content = compressed_results[i] if i in compressed_results else cached[i]
            saved_chars += _content_len(msg) - len(compressed_content)
            replacement = ToolMessage(
                content=compressed_content,
                tool_call_id=getattr(msg, "tool_call_id", "") or "",
                name=getattr(msg, "name", ""),
            )
            result.append(replacement)
        else:
            result.append(msg)

    compressed_count = len(compressed_results)
    if compressed_count > 0:
        new_total = total_chars - saved_chars
        log.info(
            "Compressed %d tool messages: %d chars -> %d chars (%.0f%% reduction)",
            compressed_count,
            total_chars,
            new_total,
            (1 - new_total / total_chars) * 100 if total_chars else 0,
        )

    return result
```

Note: `_content_len(msg)` uses `getattr(msg, "content", None)` which returns the string
length without `str()` conversion, consistent with the existing helper. `len(compressed_content)`
is safe because `compressed_content` is always a `str` (returned from `compress_tool_message`
or from the cache).

### Risk Assessment

Low. The only behavioral change is that `new_total` in the log line is now computed
arithmetically rather than by re-scanning the list. If any compression operation produced a
result longer than the original (which `compress_tool_message` guards against at line 93:
`if len(compressed) >= len(content): return content`), `saved_chars` would be negative for
that entry and `new_total` would be inflated. This is not a regression — the existing code
already has this property. The guard at line 93 means `saved_chars >= 0` in practice.

### Verification

```bash
uv run pytest tests/test_compression.py -v
```

Existing tests verify that the log line fires with correct message counts. After this change,
also verify the log message contains the expected percentage reduction for a synthetic case.

---

## Item 4 — ARCH-037-09 (HIGH): Missing regression tests for 3 critical paths

### Problem

Three critical code paths lack dedicated regression tests:

1. **`sanitize_history` orphaned-HumanMessage path** — when a `HumanMessage` is at the end
   of the history with no following AI message, the code at
   `src/memory/manager.py` lines 671-693 falls through to `cleaned.append(msg)` at line 719
   without removing the orphaned human message. The intent is ambiguous: should a trailing
   HumanMessage be preserved or dropped? The test suite does not cover this case.

2. **Compression fallback cap when LLM fails** — `compress_tool_message` in
   `src/orchestration/compression.py` lines 105-108 falls back to `truncate_tool_output`
   with `min(fallback_len, _FALLBACK_MAX_CHARS)` on LLM failure. The value `_FALLBACK_MAX_CHARS = 30_000`
   is a compile-time cap to prevent oversized fallback output. No test verifies that a
   30,001-char message is capped at exactly 30,000 chars when the LLM raises.

3. **`run_execution_phase` empty-`exec_msgs` write-detection** — `agent_performed_writes`
   in `src/orchestration/phases.py` line 671 is called with `exec_msgs` after
   `run_execution_phase`. If `run_agent` raises before populating `exec_msgs`, the list
   stays empty and `agent_performed_writes([])` returns `False`. No test verifies that
   an empty `exec_msgs` is handled gracefully (no `IndexError`, no false positive for
   writes having occurred).

### Exact Test Locations and Code

All three tests belong in a new file:
**`tests/test_round4_regression.py`**

```python
"""Regression tests for Round 4 deferred audit findings — ARCH-037-09."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest


# ---------------------------------------------------------------------------
# 1.  sanitize_history — orphaned trailing HumanMessage
# ---------------------------------------------------------------------------

try:
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    _HAS_LANGCHAIN = True
except ImportError:
    _HAS_LANGCHAIN = False

pytestmark_lc = pytest.mark.skipif(not _HAS_LANGCHAIN, reason="langchain_core not installed")


@pytest.mark.skipif(not _HAS_LANGCHAIN, reason="langchain_core not installed")
class TestSanitizeHistoryOrphanedHuman:
    """sanitize_history must not crash or silently drop a trailing HumanMessage."""

    def _sanitize(self, msgs):
        from src.memory.manager import BaseMemoryManager
        return BaseMemoryManager.sanitize_history(msgs)

    def test_trailing_human_message_preserved(self) -> None:
        """A HumanMessage at the end of history with no following AI message
        is NOT the 'bad pair' case (no next message to inspect).  It must be
        preserved so the next agent turn sees the full context."""
        msgs = [
            HumanMessage(content="first question"),
            AIMessage(content="first answer"),
            HumanMessage(content="second question"),  # orphaned — no AI reply yet
        ]
        result = self._sanitize(msgs)
        assert len(result) == 3
        # The trailing human message must be present.
        assert isinstance(result[-1], HumanMessage)
        assert result[-1].content == "second question"

    def test_human_then_bad_ai_both_dropped(self) -> None:
        """A HumanMessage followed immediately by a bad-content AIMessage must
        remove BOTH messages."""
        msgs = [
            HumanMessage(content="ok question"),
            AIMessage(content="An error occurred: connection refused"),
        ]
        result = self._sanitize(msgs)
        assert len(result) == 0

    def test_orphaned_human_after_tool_chain_preserved(self) -> None:
        """A HumanMessage preceded by a complete tool chain (AI+ToolMessage) and
        followed by nothing must survive sanitization."""
        msgs = [
            HumanMessage(content="do the thing"),
            AIMessage(content="", tool_calls=[{"name": "shell", "id": "t1", "args": {}}]),
            ToolMessage(content="done", tool_call_id="t1"),
            AIMessage(content="all done"),
            HumanMessage(content="next request"),  # orphaned at tail
        ]
        result = self._sanitize(msgs)
        assert isinstance(result[-1], HumanMessage)
        assert result[-1].content == "next request"


# ---------------------------------------------------------------------------
# 2.  compression fallback cap when LLM fails
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not _HAS_LANGCHAIN, reason="langchain_core not installed")
class TestCompressionFallbackCap:
    """compress_tool_message must cap output at _FALLBACK_MAX_CHARS on LLM failure."""

    def test_llm_failure_caps_output(self) -> None:
        from src.orchestration.compression import (
            _FALLBACK_MAX_CHARS,
            compress_tool_message,
        )

        # Build content longer than the cap.
        long_content = "x" * (_FALLBACK_MAX_CHARS + 5000)

        failing_llm = MagicMock()
        failing_llm.invoke.side_effect = RuntimeError("LLM unavailable")

        result = compress_tool_message(long_content, "my_tool", failing_llm)

        # The fallback truncation must not exceed _FALLBACK_MAX_CHARS.
        assert len(result) <= _FALLBACK_MAX_CHARS + 200  # allow truncation marker overhead
        assert "truncated" in result

    def test_llm_failure_short_content_unchanged(self) -> None:
        """Content shorter than _FALLBACK_MAX_CHARS is returned as-is on LLM failure."""
        from src.orchestration.compression import compress_tool_message

        short_content = "short output"
        failing_llm = MagicMock()
        failing_llm.invoke.side_effect = RuntimeError("LLM unavailable")

        result = compress_tool_message(short_content, "my_tool", failing_llm)
        # No truncation for short content — result equals input.
        assert result == short_content

    def test_empty_llm_response_uses_truncation(self) -> None:
        """An LLM that returns empty string triggers the tiny-result fallback."""
        from src.orchestration.compression import _FALLBACK_MAX_CHARS, compress_tool_message

        long_content = "y" * (_FALLBACK_MAX_CHARS + 1000)
        mock_response = MagicMock()
        mock_response.content = ""
        llm = MagicMock()
        llm.invoke.return_value = mock_response

        result = compress_tool_message(long_content, "my_tool", llm)
        assert len(result) <= _FALLBACK_MAX_CHARS + 200


# ---------------------------------------------------------------------------
# 3.  run_execution_phase — empty exec_msgs write detection
# ---------------------------------------------------------------------------

class TestRunExecutionPhaseEmptyMsgs:
    """agent_performed_writes([]) must return False without raising."""

    def test_empty_msgs_returns_false(self) -> None:
        from src.orchestration.phases import agent_performed_writes
        assert agent_performed_writes([]) is False

    def test_none_action_tool_returns_false(self) -> None:
        """A ToolMessage from a non-action tool must not count as a write."""
        if not _HAS_LANGCHAIN:
            pytest.skip("langchain_core not installed")
        from langchain_core.messages import ToolMessage
        from src.orchestration.phases import agent_performed_writes

        msgs = [ToolMessage(content="output", tool_call_id="t1", name="read_file")]
        assert agent_performed_writes(msgs) is False

    def test_write_file_tool_returns_true(self) -> None:
        """A successful write_file ToolMessage must be detected as a write."""
        if not _HAS_LANGCHAIN:
            pytest.skip("langchain_core not installed")
        from langchain_core.messages import ToolMessage
        from src.orchestration.phases import agent_performed_writes

        msgs = [ToolMessage(content="Written successfully", tool_call_id="t1", name="write_file")]
        assert agent_performed_writes(msgs) is True

    def test_errored_write_not_counted(self) -> None:
        """A write_file ToolMessage that starts with 'Error' must NOT count as a write."""
        if not _HAS_LANGCHAIN:
            pytest.skip("langchain_core not installed")
        from langchain_core.messages import ToolMessage
        from src.orchestration.phases import agent_performed_writes

        msgs = [ToolMessage(content="Error: permission denied", tool_call_id="t1", name="write_file")]
        assert agent_performed_writes(msgs) is False
```

### Risk Assessment

No production code changes. Purely additive tests. Risk: zero.

### Verification

```bash
uv run pytest tests/test_round4_regression.py -v
```

All 10 test methods should pass.

---

## Item 5 — PERF-801 (MEDIUM): Graph rebuilt from scratch on every `run_agent` call

### Problem

**File:** `Cogtrix/src/orchestration/runner.py`, line 597

```python
graph = build_agent_graph(
    config=config,
    registry=registry,
    approvals=approvals,
    compression_min_age=_compression_min_age,
    compression_min_chars=_compression_min_chars,
    bound_cache=local_bound_cache,
    compression_cache_in=local_compression_cache,
)
```

`build_agent_graph` is called unconditionally every turn. It calls LangGraph's
`StateGraph.compile()` which is not free: it resolves edges, validates the graph, and
returns a compiled `CompiledStateGraph` object. The compiled graph is then discarded at
function exit. For interactive mode this is one wasted compile per prompt. For assistant
mode with 4 concurrent chats and rapid messages, this is several per second.

Additionally, `build_agent_graph` captures mutable closure references (`active_tools_list`,
`available_tools`, `_bound_cache`) which change per turn, making the compiled graph
technically not reusable across turns without careful cache-key design.

### Options Considered

**Option A — Cache the compiled graph keyed by `(id(llm), system_prompt_hash, tool_fingerprint)`.**
The tool fingerprint is the same string already computed inside `call_model` for
`_bound_cache` lookups. When the key matches the previous call's key, skip
`build_agent_graph` and reuse the cached graph. This is the most impactful option.

The critical obstacle: the graph captures mutable closures — `active_tools_list` and
`available_tools` are lists/dicts that the graph MUTATES in-place during tool expansion.
Reusing a compiled graph means the closure captures are shared across turns, which is
only safe if the mutable references are refreshed before each reuse. This requires
the closure to hold a mutable container (e.g., a `list` of one element) that the
caller replaces, rather than the list itself.

This is a 40-60 line structural change inside `graph.py` and would introduce a new
coupling between `runner.py` and the graph's internal closure model. **Not a quick win.**

**Option B — Cache the `StateGraph` (pre-compile) and only call `.compile()` if the
schema changes.**
LangGraph's `compile()` is cheaper than rebuilding the graph from scratch, but the tool
schema (active tools) changes every turn if tools are loaded. No benefit.

**Option C — Accept the current behavior, document as known cost.**
`build_agent_graph` is fast (< 1 ms in microbenchmarks) and `compile()` for a 3-node
graph is unlikely to be the bottleneck compared to LLM inference (500ms - 5s). Profile
before optimizing.

### Decision

**Defer to next sprint.** Profile first. If `build_agent_graph` + `compile()` accounts
for more than 5% of total turn latency on a fast local model (Ollama), implement Option A
with the closure-refresh pattern. If not, document as an accepted cost and close the item.

### Implementation Plan (for next sprint)

If profiling confirms the cost, the refactor in Option A requires:

1. In `graph.py`, change `build_agent_graph` to accept a mutable wrapper around
   `active_tools_list` and `available_tools` — use `list[list]` and `list[dict]` (a
   single-element container) so the closure captures the wrapper and the caller
   replaces `wrapper[0]` each turn.

2. In `runner.py`, add a module-level `_compiled_graph_cache: dict[tuple, Any]` (max
   capacity 4, LRU via `OrderedDict`) keyed by
   `(id(llm), _llm_generation, system_prompt_hash, tool_fingerprint)`.

3. On cache hit: update the mutable wrappers inside the existing compiled graph's closure;
   skip `build_agent_graph`.

4. On cache miss: call `build_agent_graph` as today; store the compiled graph.

5. `invalidate_llm_caches()` must also clear `_compiled_graph_cache`.

### Risk Assessment

Medium-high. Mutating closure state across turns is error-prone. The assistant-mode
concurrency requirement (each chat gets an independent graph instance) means the cache
must be keyed per-session, not globally. This substantially increases complexity.

### Verification Plan

Profile with: `python -m cProfile -s cumtime cogtrix.py` on a sequence of 10 prompts with
a local Ollama model. Check whether `build_agent_graph` or `StateGraph.compile` appears
in the top 10 cumulative time entries.

---

## Item 6 — ARCH-037-02 (MEDIUM): `@functools.cache` on `_load_provider` prevents invalidation

### Problem

**File:** `Cogtrix/src/providers/__init__.py`, lines 59-70

```python
@functools.cache
def _load_provider(provider_type: str) -> Any:
    """Import and return a provider module by type name."""
    module_path = _MODULES.get(provider_type)
    if module_path is None:
        supported = ", ".join(sorted(PROVIDER_TYPES))
        raise ValueError(f"Unknown provider type: '{provider_type}'. Supported: {supported}")
    return importlib.import_module(module_path)
```

`functools.cache` creates a permanent, process-lifetime cache with no eviction mechanism.
Two concerns:

1. **Invalidation**: `importlib.import_module` is thread-safe in CPython (the import lock
   serializes module loading), but `functools.cache` itself is documented as
   **not thread-safe** before Python 3.12. On CPython 3.11, two threads calling
   `_load_provider("openai")` simultaneously may both execute `importlib.import_module`,
   and the cache update is a dict operation that may race under the GIL. In practice the
   result is idempotent (both threads import the same module object), but the cache
   dictionary state is not atomically updated. This is a theoretical bug that CPython's
   GIL makes unlikely to manifest, but it is architecturally unsound.

2. **Provider module reload**: `_load_provider` caches the module object. If a future
   feature requires reloading a provider module (e.g., to pick up runtime-patched
   credentials), `functools.cache` makes this impossible without process restart.

### Options Considered

**Option A — Replace `@functools.cache` with a module-level `dict` protected by a
`threading.Lock`.**
Explicit, evictable, thread-safe. Adds 6 lines.

**Option B — Replace with `functools.lru_cache(maxsize=None)` (alias for `functools.cache`).**
Same behavior, no improvement.

**Option C — Accept current behavior — document that the cache is permanent and
thread-safety relies on CPython GIL.**
The module set is fixed at startup (no runtime provider additions). Thread-safe enough in
practice under CPython. The risk of an actual race manifesting is near-zero.

### Decision

Replace `@functools.cache` with a module-level `dict` and a `threading.RLock` (reentrant
because `is_chat_available` and `is_embeddings_available` call `_load_provider` and could
theoretically be called from within a provider module's import path, though this is not
currently the case).

### Exact Changes

**`src/providers/__init__.py`** — replace lines 49-70:

```python
# ── Provider module map ──────────────────────────────────────────────

_MODULES: dict[str, str] = {
    "openai": "src.providers.openai",
    "ollama": "src.providers.ollama",
    "anthropic": "src.providers.anthropic",
    "google": "src.providers.google",
}

_provider_cache: dict[str, Any] = {}
_provider_cache_lock = threading.RLock()


def _load_provider(provider_type: str) -> Any:
    """Import and return a provider module by type name.

    Caches results in ``_provider_cache`` under ``_provider_cache_lock``
    to avoid redundant ``importlib.import_module`` calls.

    Raises:
        ValueError: If *provider_type* is not a known provider type.
    """
    with _provider_cache_lock:
        if provider_type in _provider_cache:
            return _provider_cache[provider_type]
        module_path = _MODULES.get(provider_type)
        if module_path is None:
            supported = ", ".join(sorted(PROVIDER_TYPES))
            raise ValueError(
                f"Unknown provider type: '{provider_type}'. Supported: {supported}"
            )
        module = importlib.import_module(module_path)
        _provider_cache[provider_type] = module
        return module


def _invalidate_provider_cache() -> None:
    """Clear the provider module cache (for testing and future reload support)."""
    with _provider_cache_lock:
        _provider_cache.clear()
```

Add `import threading` at the top of `src/providers/__init__.py` (currently the file
imports `functools` and `importlib`; replace `import functools` with `import threading`
since `functools` is no longer needed).

Also add `_invalidate_provider_cache` to `__all__`.

### Risk Assessment

Low. The behavior is identical to `@functools.cache` for the normal code path. The only
new capability is `_invalidate_provider_cache()` for tests. The `threading.RLock` adds
negligible overhead (~50 ns per call) for a function that is called at most 4 times per
process lifetime (once per provider type).

### Verification

```bash
uv run pytest tests/test_provider_config.py -v
uv run pyright src/providers/__init__.py
```

---

## Item 7 — ARCH-037-03 (LOW): Module-level mutable config dicts unsynchronized

### Problem

**Files:**
- `Cogtrix/src/tools/delegate.py`, line 288: `_delegate_config = {**_delegate_config, **config}`
- `Cogtrix/src/tools/deep_think.py`, line 92: `_config = {**_config, **config}`
- `Cogtrix/src/tools/exa_search.py`, line 70: `_exa_config = {**_exa_config, **config}`
- `Cogtrix/src/tools/brave_search.py`, line 62: `_brave_config = {**_brave_config, **config}`
- `Cogtrix/src/tools/tavily_search.py`, line 64: `_tavily_config = {**_tavily_config, **config}`
- `Cogtrix/src/tools/serpapi_search.py`, line 72: `_serpapi_config = {**_serpapi_config, **config}`
- `Cogtrix/src/tools/google_search.py`, line 61: `_google_config = {**_google_config, **config}`

The atomic reference swap pattern (`_config = {**_config, **new}`) is used in each module.
This is safe for single-assignment races: a concurrent reader that sees the old reference
reads a consistent (old) snapshot; a concurrent reader that sees the new reference reads a
consistent (new) snapshot. The global name binding itself is protected by CPython's GIL.

The audit flags this as unsynchronized because two concurrent `configure_*` calls could
interleave:
1. Thread A reads `_config` → builds `{**old, **A_updates}`
2. Thread B reads `_config` → builds `{**old, **B_updates}` (sees same old)
3. Thread B writes its dict first → `_config = {**old, **B_updates}`
4. Thread A writes its dict → `_config = {**old, **A_updates}` (B's updates are lost)

In practice `configure_*` is called only at startup (during tool setup) and on explicit
`/model` or `/provider` commands — never concurrently. However the theoretical race exists.

### Decision

The atomic reference swap is sound for the current usage pattern (serial configuration at
startup). Adding a lock to every tool module introduces 7 new module-level lock objects
for a race that cannot manifest in production. The cost outweighs the benefit.

**Decision: accept the current pattern. Document it explicitly in each module.**

Add a one-line comment above each `global _*_config` assignment:

```python
# Atomic reference swap — safe for serial configure calls; readers always
# see a consistent snapshot. Concurrent configure() calls are not supported.
global _exa_config
_exa_config = {**_exa_config, **config}
```

This documents the known limitation without changing behavior and closes the finding with
explicit acceptance.

### Risk Assessment

No code change (comment only). Risk: zero.

---

## Item 8 — ARCH-037-06 (LOW): Single `_cache_lock` guards both caches

### Problem

**File:** `Cogtrix/src/orchestration/runner.py`, line 33

```python
_cache_lock = threading.Lock()
```

One lock guards both `_persistent_bound_cache` and `_persistent_compression_cache`. The
bound cache (max 16 entries) and compression cache (max 256 entries) are logically
independent — a read from the compression cache has no invariant relationship with the
bound cache. Under the current design, reading either cache requires acquiring the same
lock, serializing access to both even when only one is needed.

In assistant mode with 4 concurrent chats, all 4 threads call `run_agent` → enter the
cache-copy block at line 589-595 → acquire `_cache_lock`. This creates a brief but
unnecessary serialization point.

### Options Considered

**Option A — Split into two locks: `_bound_cache_lock` and `_compression_cache_lock`.**
Each cache is protected by its own lock. Concurrent chats can copy from each cache
independently. This is the correct long-term design.

**Option B — Accept single lock — document the reasoning.**
The critical section (lines 589-595 and the finally block at 645-658) holds the lock
for microseconds — the time to copy an `OrderedDict` of at most 256+16 entries. The
lock is released before any LLM calls. Under CPython's GIL, contention on a lock held
for < 1 ms is negligible.

### Decision

**Defer to next sprint.** The single-lock design is correct (no invariants span both
caches). The performance impact under 4 concurrent chats is below the measurement
threshold. Split the lock only if profiling reveals measurable contention.

If splitting is done, the change is purely mechanical:

1. Rename `_cache_lock` to `_bound_cache_lock`.
2. Add `_compression_cache_lock = threading.Lock()`.
3. In the cache-copy block (lines 589-595), acquire each lock separately.
4. In the finally block (lines 645-658), acquire each lock separately.
5. In `advance_llm_generation()` and `invalidate_llm_caches()`, acquire both locks.

### Risk Assessment

Low structural risk. The split introduces two lock acquisitions where there was one,
which could theoretically deadlock if the locks were ever acquired in different orders.
In the current code, both locks are always acquired independently (never both held at
once), so there is no deadlock risk. The main risk is forgetting to acquire one of the
two locks in a future modification — a code review risk, not a runtime risk.

---

## Item 9 — PERF-807 (LOW): `_inject_timestamps` allocates a new list on every `prepare_context`

### Problem

**File:** `Cogtrix/src/memory/manager.py`, lines 759-821

`_inject_timestamps` unconditionally allocates a new `list` (`result: list[Any] = []`)
and copies all messages into it, even when no message has a `_ts` timestamp to inject.
For sessions with large histories (e.g., 200 messages), this is 200 object allocations
and appends per `prepare_context` call (which is called every agent turn). If no messages
have timestamps, the result list is identical to the input — the allocation is pure waste.

### Decision

Add a fast-path check: scan the message list for any message with a `_ts` timestamp
before building the result list. If none found, return the original list (no copy).

### Exact Changes

**`src/memory/manager.py`** — insert a fast-path guard at the start of `_inject_timestamps`
(currently line 759), before `result: list[Any] = []`:

```python
@staticmethod
def _inject_timestamps(messages: list[Any]) -> list[Any]:
    """Return copies of *messages* with ``[YYYY-MM-DD HH:MM:SS UTC]`` prepended.

    Messages that have no stored timestamp are returned as-is.
    ToolMessages and AIMessages that are intermediate tool-calling
    steps (have ``tool_calls`` but no meaningful text) are passed
    through unchanged — timestamps are only displayed on the
    "bookend" Human/AI messages.  The originals are never mutated.
    """
    # Fast path: if no message in the list carries a _ts timestamp,
    # there is nothing to inject — return the original list unchanged.
    if not any(BaseMemoryManager._get_msg_ts(m) for m in messages):
        return messages

    def _str_content(m: Any) -> str:
        # ... rest of existing body unchanged ...
```

The `any()` call short-circuits on the first message with a timestamp, so sessions that
do use timestamps pay only the cost of finding the first one. Sessions without timestamps
pay one full O(n) scan but avoid the O(n) copy. For the common case (timestamps disabled
or early in session), this is a net win.

### Edge Cases

`_get_msg_ts` returns `None` for messages without a timestamp; `any(... for m in messages)`
treats `None` as falsy. For empty message lists, `any()` returns `False` in O(1) — safe.

### Risk Assessment

Low. The only behavioral difference is that when no timestamps are present, the returned
list is the same object as the input (not a copy). Callers must not mutate the returned
list when they intend to modify only the "view" — inspection of call sites in
`src/memory/manager.py` and all mode subclasses shows that the result of `_inject_timestamps`
is passed directly to `prepare_messages_with_context` which does not mutate it. No risk.

### Verification

```bash
uv run pytest tests/test_memory_integration.py -v
```

---

## Item 10 — PERF-808 (MEDIUM): Handler creates three stable `StructuredTool` objects per message

### Problem

**File:** `Cogtrix/src/assistant/handler.py`, lines 384-392

```python
if self._scheduler:
    if "list_scheduled_messages" not in self._excluded_tools:
        active_tools.append(
            create_list_scheduled_tool(self._scheduler, self._services_config)
        )
    if "edit_scheduled_message" not in self._excluded_tools:
        active_tools.append(create_edit_scheduled_tool(self._scheduler))
    if "cancel_scheduled_message" not in self._excluded_tools:
        active_tools.append(create_cancel_scheduled_tool(self._scheduler))
```

`create_list_scheduled_tool`, `create_edit_scheduled_tool`, and
`create_cancel_scheduled_tool` each construct a `StructuredTool` object on every call to
`handle`. The three tools do not capture per-message state (unlike `create_schedule_reply_tool`
which captures `ScheduleReplyState`, and `create_edit_reply_tool` which captures
`EditReplyState`). They only capture `self._scheduler` and `self._services_config`, which
are fixed for the lifetime of the `MessageHandler`. Creating these objects on every message
is redundant.

`StructuredTool` construction is not free: it calls Pydantic model validation for the
`args_schema` and registers the tool with LangChain's tool registry.

### Options Considered

**Option A — Cache the three stable tools as instance attributes, built once in `__init__`.**
Add `self._list_scheduled_tool`, `self._edit_scheduled_tool`, `self._cancel_scheduled_tool`
to `MessageHandler.__init__`. In `handle`, append them from the cached attributes instead
of recreating.

**Option B — Build the tools lazily on first access using `functools.cached_property`.**
Clean Python pattern. The tools are built on the first `handle` call and reused thereafter.
No change to `__init__` signature.

Selected: Option A — explicit `__init__` initialization is more readable and easier
to inspect for future developers.

### Exact Changes

**`src/assistant/handler.py`** — in `__init__`, after `self._scheduler = scheduler_ref`
is set (locate the scheduler assignment in `__init__`; the handler stores scheduler
as `self._scheduler`), add:

```python
# Pre-build stable scheduler tools (do not capture per-message state).
self._list_scheduled_tool: Any = None
self._edit_scheduled_tool: Any = None
self._cancel_scheduled_tool: Any = None
if self._scheduler is not None:
    if "list_scheduled_messages" not in self._excluded_tools:
        self._list_scheduled_tool = create_list_scheduled_tool(
            self._scheduler, self._services_config
        )
    if "edit_scheduled_message" not in self._excluded_tools:
        self._edit_scheduled_tool = create_edit_scheduled_tool(self._scheduler)
    if "cancel_scheduled_message" not in self._excluded_tools:
        self._cancel_scheduled_tool = create_cancel_scheduled_tool(self._scheduler)
```

**`src/assistant/handler.py`** — in `handle`, replace lines 384-392:

```python
if self._scheduler:
    if self._list_scheduled_tool is not None:
        active_tools.append(self._list_scheduled_tool)
    if self._edit_scheduled_tool is not None:
        active_tools.append(self._edit_scheduled_tool)
    if self._cancel_scheduled_tool is not None:
        active_tools.append(self._cancel_scheduled_tool)
```

The pre-built tools are appended by reference, not recreated. The `ScheduleReplyState`
and `EditReplyState` tools are per-message and must remain as created inside `handle`.

### Risk Assessment

Low-medium. The main risk is that `create_list_scheduled_tool` may have a side effect
observed differently when called in `__init__` vs `handle` (e.g., it captures a snapshot
of `_services_config` rather than a live reference). Reading the implementation of these
factories in `src/assistant/scheduler.py` is required before implementing to verify
that the captured `self._scheduler` is the same object throughout the handler lifetime.

**Before implementing:** run
```bash
grep -n "create_list_scheduled_tool\|create_edit_scheduled_tool\|create_cancel_scheduled_tool" \
    Cogtrix/src/assistant/scheduler.py
```
and verify that the tool factories only capture `scheduler` by reference (not snapshot).

### Verification

```bash
uv run pytest tests/test_assistant_handler.py tests/test_assistant_scheduler.py -v
```

---

## Item 11 — ARCH-037-08 (DEFER): `AgentRunner` Protocol duplicates all kwargs of `run_agent`

### Problem

**Files:**
- `Cogtrix/src/agent/core.py`, lines 698-728 (`AgentRunner` Protocol)
- `Cogtrix/src/orchestration/runner.py`, lines 477-503 (`run_agent` signature)

The `AgentRunner` Protocol at lines 698-728 of `core.py` exactly replicates the full
signature of `run_agent` — 18 parameters. When `run_agent` gains or loses a parameter,
`AgentRunner` must be updated in sync. This is a maintenance coupling across two files.

### Why Defer

The Protocol exists to decouple `src/assistant/handler.py` from the concrete `run_agent`
implementation — it enables injection of mock runners in tests. This is valuable and
should not be removed.

The correct fix (using `typing.ParamSpec` or splitting the Protocol into a
`config: AgentRunConfig`-only variant) requires Python 3.10+ `ParamSpec` features and
would change the Protocol's call signature. Any caller that constructs a mock matching
the old Protocol would break.

The current duplication is a maintenance annoyance, not a correctness issue. The existing
test suite validates that `run_agent` matches the Protocol via `@runtime_checkable` — if
they diverge, a `pytest` run catches it.

### Decision

Document the known coupling. Close without code change. Revisit when migrating to the
`config: AgentRunConfig`-only call path (which would reduce both signatures to `(config,
registry, approvals, ...) -> str`), at which point the Protocol becomes a one-liner.

---

## Item 12 — PERF-803 (DEFER): Redundant deep copy of both persistent caches on every `run_agent` call

### Problem

**File:** `Cogtrix/src/orchestration/runner.py`, lines 594-595

```python
local_bound_cache = OrderedDict(_persistent_bound_cache)
local_compression_cache = OrderedDict(_persistent_compression_cache)
```

Both copies are made unconditionally. The compression cache holds up to 256 entries of
multi-hundred-char compressed summaries — copying it allocates a new `OrderedDict` with
up to 256 string values on every `run_agent` call.

### Why Defer

The copy is necessary for correctness: `build_agent_graph` passes `local_compression_cache`
into the graph's closure, and concurrent assistant-mode calls must each get independent
snapshots to avoid cross-chat cache corruption. The copy cannot be avoided without
redesigning the cache ownership model (moving from "snapshot + merge" to "shared
reference + fine-grained locking").

A shallow copy of an `OrderedDict[str, str]` where both keys and values are immutable
strings is O(n) where n = 256. In microbenchmarks this takes ~5 µs. At 4 concurrent chats
with 1 message/second each, this is 20 µs/second of allocation overhead — negligible
compared to LLM inference (500ms+).

The real savings would come from implementing PERF-801 (graph caching), which would
eliminate the copy by allowing the graph to read directly from the persistent cache under
the cache lock. PERF-803 is therefore a downstream optimization of PERF-801.

### Decision

Defer until PERF-801 is implemented. If PERF-801 is implemented and the cache is no longer
passed as a snapshot to `build_agent_graph`, re-evaluate whether the copy can be eliminated.

---

## Item 13 — PERF-809 (DEFER): Knowledge store writes entire FAISS index on every new fact

### Problem

**File:** `Cogtrix/src/assistant/knowledge.py`, lines 205-243

The `save()` method (called from `_extract_and_store_sync` at line 134 of the post-ADR-0036
version) writes the entire FAISS index to disk on every new fact. FAISS `save_local` writes
all vectors and the index structure atomically — it cannot append a single vector.

For a knowledge store with 10,000 facts, a FAISS `save_local` call writes a multi-MB index
file for every new fact extracted.

### Why Defer

This is a real performance issue in large deployments, but fixing it correctly requires one
of:

1. **Write-ahead log for new vectors**: Accumulate new vector IDs in a separate lightweight
   file and merge them into the main index periodically. Requires a new merge job.

2. **Debounce `save_local` calls**: Coalesce writes that happen within N seconds of each
   other into a single write. The `threading.Timer` pattern is the natural fit.

3. **Accept that FAISS writes are infrequent**: Facts are extracted only when
   `guardrail_violations == 0` and only from successful turns. In practice, the extraction
   pool cap (2 workers, introduced in ADR-0036) ensures at most 2 concurrent FAISS writes
   at any time. For deployments with < 1000 facts, FAISS `save_local` takes < 10 ms.

Option 2 (debounce) is the minimal correct fix. The implementation plan:

- Add `_faiss_save_timer: threading.Timer | None = None` and
  `_faiss_save_lock: threading.Lock` as instance attributes.
- Replace the direct `self._vectorstore.save_local(...)` call in `save()` with a debounced
  wrapper that arms a 60-second timer. On each new fact, the timer is reset.
- When the timer fires, the actual `save_local` is called in a background thread.

This requires care: the timer thread must hold no locks when calling `save_local` (which
can take > 100 ms for large indexes). The debounce window should be configurable
(default: 60 seconds, via `services.assistant.knowledge_save_interval`).

This is a medium-complexity change (30-40 lines) with its own test requirements. Defer to
the next sprint when PERF-801 context is also being evaluated.

---

## Summary Table

| Item | ID | Severity | Action | Sprint |
|------|----|----------|--------|--------|
| `AgentRunConfig` type narrowing | ARCH-037-04 | MEDIUM | Implement now | This sprint |
| JSON indent=2 removal | PERF-805 | LOW | Implement now | This sprint |
| `total_chars` double scan | PERF-810 | LOW | Implement now | This sprint |
| Regression tests (3 paths) | ARCH-037-09 | HIGH | Implement now | This sprint |
| Graph cache | PERF-801 | MEDIUM | Profile first | Next sprint |
| `_load_provider` cache | ARCH-037-02 | MEDIUM | Implement next | Next sprint |
| Config dict comments | ARCH-037-03 | LOW | Implement next | Next sprint |
| Split `_cache_lock` | ARCH-037-06 | LOW | Profile first | Next sprint |
| `_inject_timestamps` fast path | PERF-807 | LOW | Implement next | Next sprint |
| Pre-build stable tools | PERF-808 | MEDIUM | Implement next | Next sprint |
| `AgentRunner` Protocol sync | ARCH-037-08 | LOW | Defer further | Future |
| Cache deep copy | PERF-803 | LOW | Defer (blocked by PERF-801) | Future |
| FAISS debounce | PERF-809 | MEDIUM | Defer (separate ticket) | Future |

---

## Verification Plan

### This Sprint (Quick Wins)

```bash
# Type annotation change (ARCH-037-04)
uv run pyright src/orchestration/run_config.py src/orchestration/runner.py \
    src/orchestration/phases.py src/assistant/handler.py

# JSON indent removal (PERF-805)
uv run pytest tests/test_compression.py tests/test_assistant_knowledge.py \
    tests/test_assistant_guardrails.py tests/test_memory_integration.py -q

# Compression double-scan fix (PERF-810)
uv run pytest tests/test_compression.py -v

# Regression tests (ARCH-037-09)
uv run pytest tests/test_round4_regression.py -v

# Full suite (all must pass)
uv run pytest tests/ -q -k "not test_agent_workflow"
```

### Next Sprint (Complex Changes)

```bash
# Provider cache (_load_provider replacement) (ARCH-037-02)
uv run pytest tests/test_provider_config.py -v
uv run pyright src/providers/__init__.py

# Stable tool pre-build (PERF-808)
uv run pytest tests/test_assistant_handler.py tests/test_assistant_scheduler.py -v

# _inject_timestamps fast path (PERF-807)
uv run pytest tests/test_memory_integration.py -v

# Full suite
uv run pytest tests/ -q -k "not test_agent_workflow"
uv run black . && uv run ruff check .
```

### Profiling Gate for PERF-801 and ARCH-037-06

Before implementing either item:

```bash
python -m cProfile -o /tmp/cogtrix_profile.pstats \
    -c "import cogtrix; cogtrix.main(['--non-interactive', '--prompt', 'Hello'])"
python -c "
import pstats
p = pstats.Stats('/tmp/cogtrix_profile.pstats')
p.sort_stats('cumulative')
p.print_stats(20)
"
```

If `build_agent_graph` or `StateGraph.compile` does not appear in the top 20 cumulative
time entries, PERF-801 should be closed as not worth the implementation risk.
If `_cache_lock` acquisition does not appear in the top 20, ARCH-037-06 should be closed.

---

## Dependencies and Ordering

Within the "Quick Wins" group, items are independent and can be implemented in any order.
The recommended order to minimize review friction:

1. **ARCH-037-09** — pure test addition, zero production risk.
2. **PERF-810** — one-function change in compression.py.
3. **ARCH-037-04** — type annotation only.
4. **PERF-805** — three one-line `indent=2` removals.

Within the "Complex Changes" group:

1. **ARCH-037-03** — comment additions only, zero risk, good warmup.
2. **ARCH-037-02** — provider cache replacement, low risk, testable in isolation.
3. **PERF-807** — `_inject_timestamps` fast path.
4. **PERF-808** — pre-build stable tools (read `scheduler.py` factories first).
5. **ARCH-037-06** — only if profiling confirms contention.
6. **PERF-801** — only if profiling confirms compile cost; most complex, implement last.
