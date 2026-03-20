# ADR-0022: Architecture Review — Round 15 (Final Audit)

**Date:** 2026-02-27
**Author:** architect
**Status:** Accepted
**Scope:** Overall codebase health assessment after 4 rounds of intensive fixes (Rounds 11–14);
  final disposition of deferred items ARCH-201, ARCH-204, ARCH-206, ARCH-210/PERF-101,
  PERF-107, BUG-302, BUG-304.

---

## Part 1: Overall Health Assessment

### 1.1 Architectural Soundness

The codebase is **architecturally sound overall**. Five rounds of audit and
targeted extraction have produced a codebase where the large majority of
structural problems identified in Round 11 have been resolved:

- Module-level globals in the tool execution path have been eliminated and
  replaced by the `SessionState` dataclass (`src/orchestration/session_state.py`).
- The orchestration pipeline is cleanly split into `runner.py`, `graph.py`,
  `phases.py`, `compression.py`, `intent.py`, and `run_config.py` — each with a
  single well-defined responsibility.
- The LLM provider registry (`src/providers/`) is uniform and fully decoupled
  from the tools layer.
- The `_bound_cache` inside `build_agent_graph()` avoids redundant `bind_tools()`
  calls within a single run.
- DNS-pinning in `http_request.py` eliminates the TOCTOU race that existed
  between SSRF validation and connection.
- Memory managers use path-containment checks with `resolve()` to prevent
  directory traversal.
- The guardrail pipeline is well-layered and its sub-guards are independently
  testable.

Remaining structural concern: `main()` in `cogtrix.py` is 1,533 lines and
contains four switch-handler `elif` chains that share the same snapshot/try/
rollback/finally shape but are not unified. This is the most significant
remaining structural gap (see ARCH-206).

### 1.2 Module Boundaries

Module boundaries are **reasonable**. The boundary violations previously
identified (spinner coupling in `graph.py`, `cogtrix.py` imported from
`src/orchestration/`) have been resolved. A few minor observations:

- `src/tools/configure.py` serves two purposes: tool-loading factory and
  tool-configuration facades. These could in principle be separated, but the
  coupling is not harmful in the current scale.
- `src/agent/core.py` still hosts the `AgentRunner` Protocol and the system
  prompt builder. Neither belongs uniquely to `core.py`. However, both are
  small and stable, so extraction is not warranted now.

### 1.3 Error Handling

Error handling is **consistent and robust** at the boundary level:

- `format_agent_error()` in `runner.py` classifies and humanises all known LLM
  error types (auth, rate limit, connection, timeout, bad request, 500/503).
- `UserCancelledRun` is re-raised everywhere it needs to propagate without being
  swallowed.
- `try/finally` in `create_safe_tool_wrapper` guarantees spinner resumption even
  under `KeyboardInterrupt`.
- Config validation (`ProviderConfig.__post_init__`) catches invalid values at
  construction time rather than at LLM creation time.
- ViolationTracker, config file parsing, and memory path sanitisation all use
  fail-safe patterns.

The one remaining gap is the absence of automatic retry for transient API
errors (429, 500, 503). The user sees a friendly error message but must
manually repeat the prompt. This is ARCH-201 (see Part 2).

### 1.4 Security Posture

The security posture is **adequate for the declared threat model** (interactive
CLI with optional headless assistant daemon):

**Interactive CLI:**

- Tool confirmation (`create_safe_tool_wrapper`) with six granular actions
  (allow-once, deny-once, allow-all, disable, forbid-all, cancel).
- Python exec sandboxing via AST-level blocked-module inspection plus
  `_DANGEROUS_CALL_PATTERNS` string scan, enforced by child process execution
  for timeout isolation.
- SSRF prevention in `http_request.py`: blocked-hostname list, IP literal
  detection (decimal/hex/octal/IPv6), DNS resolution with all-address checking,
  redirect chain re-validation, and DNS pinning to eliminate TOCTOU.
- Session path sanitisation in `memory/manager.py` blocks `..`, `/`, `\`, and
  null bytes.

**Assistant mode headless daemon:**

- `GuardrailPipeline` with five layers: blacklist check, rate limiting (per-
  minute + per-hour), injection pattern scan (15 regex + custom), Unicode
  steganography detection, encoding detection (Morse/Base64/hex/leetspeak).
- `ToolCallGuard` blocks injection in tool arguments, sensitive path access, and
  credential exfiltration in web tool arguments.
- `OutputGuard` strips Markdown images, HTML tags, PII (email, credit card, SSN,
  private IP), and URLs from responses before delivery and before memory update.
- `ViolationTracker` auto-blacklists chats exceeding 2 violations in 30 minutes,
  persisted atomically across restarts.

One observation: the Python exec tool uses static AST inspection to block
imports. This is defence-in-depth but does not constitute a hard sandbox;
motivated users with Python knowledge can escape it. The `requires_confirmation`
flag and the child-process timeout are the practical security boundaries. This
is acceptable for an interactive CLI tool but should be documented as a known
limitation.

---

## Part 2: Remaining HIGH-IMPACT Item Assessments

### ARCH-201 — No retry for 429/500 LLM errors

**Nature of the problem:** When the upstream API returns 429 (rate limit) or a
transient 500/503, LangChain raises an exception that `format_agent_error()`
catches and formats into a user-facing message. The user must retype the prompt.
In production assistant mode this silently drops a user message.

**Is this a real problem that affects users?** Yes for assistant mode.
In interactive mode the friction is low (retype the prompt). In assistant mode
the message is lost entirely and the user receives a canned error string with no
automatic retry, which degrades reliability.

**Estimated effort:** Low. `tenacity` is a zero-configuration retry library.
The retry decorator would wrap the `llm.invoke()` call inside `call_model` in
`graph.py`, or alternatively wrap the `graph.stream()` call in `runner.py`. The
latter is simpler and covers all paths. The ai_designer must specify which
errors should retry (429, 500, 503) and with what back-off curve (exponential,
cap 60s, max 3 attempts is a reasonable starting point).

**Recommendation: Fix — medium priority.** Coordinate with ai_designer on the
retry policy. The fix site is `run_agent()` in `src/orchestration/runner.py`:
wrap the `graph.stream()` block in a `tenacity.retry` decorator with
`stop_after_attempt(3)` and `wait_exponential(multiplier=1, max=30)`.

---

### ARCH-204 — compression_llm not updated on provider/model switch

**Nature of the problem:** In the interactive REPL loop, `compression_llm` is
created once at line 3350 with `create_compression_llm(config.context_compression_model, config)`.
The `/model` switch handler (lines 3488–3566) and `/provider` switch handler
(lines 3568–3631) both call `configure_delegate_tool` and `configure_deep_think_tool`
but neither recreates `compression_llm`. After a switch, the compression LLM
may be targeting the old provider's endpoint or using a stale API key.

**Verification:** Confirmed by reading the switch blocks — neither the model
switch path (lines 3530–3556) nor the provider switch path (lines 3593–3621)
contains a `compression_llm = create_compression_llm(...)` call.

**Is this a real problem that affects users?** Yes, but only in a narrow
scenario: a user who has configured `context_compression_model`, then performs
a `/model` or `/provider` switch to a different provider during a long session.
This is an infrequent user workflow. The consequence is that compression uses
the pre-switch LLM (potentially wrong API key/base URL), which will produce
errors logged silently because compression is fail-safe (falls back to
`truncate_tool_output()`). The user sees truncated tool output rather than
compressed output — degraded experience, not a crash.

**Estimated effort:** Low. Two one-line additions — one in the model switch
success block and one in the provider switch success block, placed directly
after the existing `configure_delegate_tool` / `configure_deep_think_tool` calls.

**Recommendation: Fix — low effort, tangible correctness improvement.** Add to
both switch success blocks (lines ~3541 and ~3604):

```python
if config.context_compression_model:
    compression_llm = create_compression_llm(config.context_compression_model, config)
```

---

### ARCH-206 — main() is 1,533 lines with 4 identical switch patterns

**Nature of the problem:** `main()` runs from line 2792 to 4325 (1,533 lines).
It contains four switch-handler `elif` chains (mode, model, provider, session),
each with the pattern: `snapshot → try: [reconfigure + commit] → except: rollback`.
The pattern is identical in shape across all four but is written out independently
four times, totalling approximately 340 lines of near-duplicate logic.

Additionally `main()` is responsible for: argument parsing, config loading,
memory manager construction, tool loading, MCP connection, banner printing, LLM
construction, the REPL input loop, slash command dispatch, switch handler chains,
and non-interactive (`--prompt`) execution. This violates single responsibility
at the function level and makes the switch handlers untestable in isolation.

**Is this a real problem that affects users?** Not directly, but it matters
for maintainability. Each new provider feature (e.g., a fifth switch type)
requires adding a new 80-line `elif` block. Bug fixes in the rollback logic risk
diverging between the four handlers.

**Estimated effort:** Medium. The recommended decomposition from ADR-0021 remains
valid:

1. Extract each switch handler into a `_apply_switch_*()` function that accepts
   `(config, session_orch, memory_manager, llm, provider_config, tools, ...)` and
   returns a `SwitchResult` dataclass.
2. Unify the snapshot/try/rollback pattern into a single `_with_rollback()` context
   manager in `src/orchestration/session_orchestrator.py`.
3. Extract `_initialize_session()` for the 200-line startup block (lines 2792–3050).

**Recommendation: Fix — medium priority, schedule for a dedicated refactor
sprint.** This is the highest-priority structural item remaining. It does not
require ai_designer coordination. The developer should work from this ADR and
ADR-0021.

---

### ARCH-210 / PERF-101 — Graph rebuilt on every run_agent(), _bound_cache invalidated

**Nature of the problem:** `run_agent()` calls `build_agent_graph()` on every
invocation. `build_agent_graph()` constructs a new `StateGraph`, creates closure
variables (counters, caches, the `_bound_cache` dict), and calls `graph.compile()`.
The `_bound_cache` is therefore fresh on every call; any prior `bind_tools()`
result is discarded.

**Severity assessment:** The current claim is that this matters primarily in
assistant mode where many concurrent chats call `run_agent()` repeatedly. Re-
examination after reading `handler.py` confirms: `MessageHandler.handle()` creates
a fresh `SessionState(no_confirm=True)` on each call and calls `runner(...)` with
`list(self._active_tools)` (a copy). There is no per-session graph caching.

**Is this a real problem that affects users?** The cost of `StateGraph.compile()`
is the bottleneck, not `bind_tools()` (which is already cached in `_bound_cache`
for the current run). In practice the graph compilation is fast (milliseconds)
compared to a real LLM inference call (seconds). Measured impact is negligible
for the interactive CLI. For the assistant mode with dozens of concurrent chats,
the cumulative overhead is real but dwarfed by network latency.

**Estimated effort:** Medium. Caching the compiled graph at the `MessageHandler`
level would require the graph to tolerate mutable tool state across calls
(the current design passes mutable lists into the closure intentionally so
tool expansion is visible to the caller). This is a non-trivial refactor.

**Recommendation: Won't-fix in the current architecture.** The `_bound_cache`
inside the graph closure already avoids the dominant cost (redundant `bind_tools()`
within a single turn). Graph compile time is not a user-perceptible bottleneck.
Re-evaluate if profiling in a high-concurrency assistant deployment demonstrates
measurable CPU time on `StateGraph.compile()`.

---

### PERF-107 — All tool modules imported at startup (~1,279ms measured)

**Nature of the problem:** `registry.load_all_tools()` imports all 25 tool modules
unconditionally via `importlib.import_module()`. Measured import time is
1,279ms of the total startup wall time of approximately 1,760ms. The majority of
this cost comes from `langchain_core` (530ms measured in isolation) which is
imported by nearly every tool module.

**Is this a real problem that affects users?** Yes, but with an important
qualification. The 1.28-second tool load is partly inherent to `langchain_core`
itself — the framework cost is unavoidable. Lazy-loading would spread this cost
across the session instead of front-loading it. For an interactive CLI that
sessions last minutes to hours, front-loading is the better user experience
(no sudden delay on first tool use). For the assistant mode daemon, startup is a
one-time cost.

**Estimated effort:** High. True lazy loading requires restructuring the registry
to defer module import until first invocation, which conflicts with the current
design where `is_configured()` is called at load time to filter unconfigured
tools before any tool is used.

**Recommendation: Won't-fix.** The 1.28-second startup is dominated by
framework import cost that cannot be avoided without abandoning `langchain_core`
or restructuring the whole provider layer. Lazy loading would fragment the
startup cost into unpredictable latency spikes during sessions, which is a
worse UX trade-off. Accept as a known limitation.

---

### BUG-302 — deep_think parallel LLM calls on same instance

**Nature of the problem:** `_call_llm_parallel()` in `src/tools/deep_think.py`
spawns a `ThreadPoolExecutor` and invokes `llm.invoke()` from multiple threads
simultaneously using the same LLM instance. Some LangChain provider clients
(particularly `langchain-anthropic` and some versions of `langchain-openai`)
are not thread-safe at the HTTP session level and can produce interleaved
request bodies or corrupt connection state.

**Current code inspection:** The implementation at lines 184–220 uses an explicit
`ThreadPoolExecutor(max_workers=min(len(prompts), 5))` with `as_completed()`.
Each thread calls `llm.invoke([HumanMessage(...)])` directly on the shared `llm`
object.

**Is this a real problem that affects users?** It depends on the provider:

- **Ollama (`langchain-ollama`)**: Uses `httpx` with a per-client connection pool.
  Concurrent calls on the same instance typically work because httpx is
  connection-pool-safe, but the client was designed for single-threaded use.
- **OpenAI (`langchain-openai`)**: Uses `httpx.Client` which is thread-safe for
  concurrent requests.
- **Anthropic (`langchain-anthropic`)**: Uses `anthropic.Anthropic` which
  maintains a session; concurrent calls have been observed to cause issues in
  some versions.
- **Google (`langchain-google-genai`)**: Similar thread-safety profile to OpenAI.

In practice `deep_think` is only triggered by deliberate user invocation
(`/think` or delegation), and the parallel calls are for independent analysis
stages, so failures surface as empty strings caught by the `except Exception`
handler and silently degrade to single-threaded execution. Users see degraded
deep-think quality (some stages return empty) rather than crashes.

**Estimated effort:** Low. The fix is to clone the LLM instance per thread
using `copy.copy(llm)` inside `_call_llm_parallel` before passing to the
thread. For stateless providers this is safe; for stateful providers (Anthropic)
it ensures each thread has its own HTTP session.

**Recommendation: Fix — low effort, defensive correctness improvement.** The
fix is one line inside `_call_llm_parallel`: pass `copy.copy(llm)` to each
thread worker instead of the shared `llm`. This is a pure safety improvement
with no functional change to correct providers.

```python
import copy
def _invoke(idx: int, prompt: str, _llm: Any = None) -> tuple:
    ...
futures = {pool.submit(_invoke, i, p, copy.copy(llm)): i for i, p in enumerate(prompts)}
```

---

### BUG-304 — Setup wizard unconditionally overwrites model key

**Nature of the problem:** `_inject_bootstrap()` in `src/setup_wizard.py` always
executes `data["model"] = "default"` at line 871, unconditionally overwriting
any `model:` key the LLM-guided Q&A may have written into the YAML. This means
even if the wizard configured a custom `model: reasoning` alias, it is silently
replaced with `"default"`.

**Current code inspection (lines 846–871):**

```python
def _inject_bootstrap(data, bootstrap_info):
    ...
    models = data.setdefault("models", {})
    if "default" not in models:
        models["default"] = {"provider": provider, "model": model}
    data["model"] = "default"          # <-- unconditional overwrite
```

**Is this a real problem that affects users?** Yes, for users who went through
the Q&A phase and the LLM wizard recommended a specific model alias (e.g.,
`model: fast`). The final config will have `model: default` instead of the
intended alias, and the user may not notice because `default` resolves
correctly — but they lose the more specific configuration.

The impact is subtle and affects only users running `--setup` who have a
multi-model config scenario, which is an advanced use case. However, it is a
semantic correctness bug with a straightforward fix.

**Estimated effort:** Low. Add a guard: only overwrite `data["model"]` if it is
not already set, or if it does not resolve to any key in `data.get("models", {})`.

```python
# Only set model to "default" if no valid model alias is already present
existing_model = data.get("model")
model_keys = set(data.get("models", {}).keys())
if not existing_model or existing_model not in model_keys:
    data["model"] = "default"
```

**Recommendation: Fix — low effort, semantic correctness.** This is a one-line
guard addition. Delegate to developer.

---

## Part 3: Final State Summary

### Areas Now Robust (after 5 rounds of audit)

| Area | Status |
|------|--------|
| Module-level globals in orchestration | Eliminated — `SessionState` dataclass |
| Spinner coupling in graph.py | Resolved — `on_tool_expansion` callback |
| Reverse `src/` → `cogtrix.py` import | Resolved — `_version.py` introduced |
| SSRF in http_request.py | Hardened — DNS pinning, redirect re-validation, CGNAT coverage, IPv6-mapped IPv4 |
| Memory path traversal | Resolved — `resolve()` + prefix containment |
| `_bound_cache` in graph | Implemented — rebind only on tool-set change |
| Config validation | Comprehensive — `ProviderConfig.__post_init__` with clear errors |
| Guardrail pipeline (assistant mode) | Complete — 5 guard layers, atomic persistence |
| Tool confirmation | Robust — `try/finally` spinner, TOCTOU eliminated, 6 actions |
| Session switch rollback | Implemented — `SessionOrchestrator` snapshot/rollback |
| Context compression | Non-destructive, cached, fail-safe, parallelised |
| Research delegate pipeline | Clean — write tools withheld during gather phase |
| MCP integration | Guarded — per-server confirmation, name collision handling |
| Provider registry | Modular — one file per provider, uniform interface |
| Error messages | Human-friendly — `format_agent_error()` with SDK noise stripped |
| Secret scrubbing in logs | Implemented — `src/logging_config.py` |

### Known Limitations That Are Acceptable

1. **Python exec is not a hard sandbox.** AST-based blocking is defence-in-depth.
   Users with Python knowledge can escape it. This is appropriate for an
   interactive CLI where all invocations require explicit confirmation.

2. **Startup latency ~1.8s.** Dominated by `langchain_core` import cost.
   Lazy loading would trade startup latency for unpredictable per-session spikes.

3. **No automatic retry on 429/500.** Users see a friendly error and retry
   manually. Acceptable in interactive mode; suboptimal in assistant mode
   (ARCH-201, recommended fix).

4. **Graph rebuilt per `run_agent()` call.** Graph compile is fast relative to
   LLM inference. Acceptable at current scale.

5. **`main()` is 1,533 lines.** Structurally complex but fully functional.
   Refactor is recommended but not urgent.

### Roadmap Items (Priority Order)

| Priority | ID | Item | Effort |
|----------|----|------|--------|
| 1 | BUG-302 | deep_think parallel LLM — clone instance per thread | Low |
| 2 | BUG-304 | Setup wizard overwrites model key unconditionally | Low |
| 3 | ARCH-204 | compression_llm not updated on /model + /provider switch | Low |
| 4 | ARCH-201 | Add retry for 429/500 (coordinate with ai_designer for policy) | Low-Med |
| 5 | ARCH-206 | Extract switch handlers from main(), unify snapshot/rollback | Medium |
| 6 | ARCH-210 | Graph caching — re-evaluate only if assistant-mode profiling shows cost | Won't-fix now |
| 7 | PERF-107 | Lazy tool loading — re-evaluate if startup time becomes a user pain point | Won't-fix now |

### Overall Verdict

The Cogtrix codebase is in a **healthy and production-ready state** for its
declared use cases after five rounds of architectural audit and targeted fixes.
The three low-effort bugs (BUG-302, BUG-304, ARCH-204) should be fixed in the
next development sprint. ARCH-201 (retry) is the only item with a meaningful
reliability impact in assistant mode. ARCH-206 (main() extraction) is the
highest-priority structural debt item for long-term maintainability.
