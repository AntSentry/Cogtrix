# Agent Complexity Test Runs

Systematic testing of Cogtrix agent behavior on complex tasks, tracking
framework improvements through iterative test-analyze-fix cycles.

## Test Environment

- **Container**: Cogtrix Docker image (Debian 13 trixie, no C compiler, no admin)
- **Model**: qwen3-coder via Spark provider (temperature 0.85)
- **Config**: shared `.cogtrix.yaml` mounted read-only
- **Logging**: `--verbosity 3 --debug --log /tmp/cogtrix.log`
- **Auto-approve**: `-y` (no confirmation prompts)

---

## Run 1 — Baseline (no fixes)

**Prompt**: Build binutils and GAS tools locally
**Timeout**: none (agent finished naturally)
**Changes tested**: none — baseline behavior

| Metric | Value |
|--------|-------|
| Shell calls | 9 (budget killed at 8) |
| Duration | ~56s |
| Downloads | 0 |
| Phase 1 complete | No |

**What happened**: Tool budget (hard stop at 8 calls) killed `execute_shell_command`.
Agent fell back to `execute_python` (sandboxed), concluded "no wget/curl available"
which was factually wrong — it had found wget/curl earlier but forgot.

**Root cause**: Tool budget too aggressive for action tasks.

---

## Run 2 — Budget exempt + denied-tool messaging

**Prompt**: Same as Run 1
**Timeout**: none
**Changes tested**:
- `execute_shell_command`, `write_file`, `append_file`, `patch_file` added to `_TOOL_BUDGET_EXEMPT`
- `request_tools()` returns "Disabled tools" instead of "Unknown tools" for denied tools
- Shell command batching guidance in system prompt

| Metric | Value |
|--------|-------|
| Shell calls | 45 |
| Duration | ~5m 54s |
| Downloads | 2 (binutils 35MB + tcc 635KB) |
| Phase 1 complete | No (hit step limit) |

**What happened**: Agent made much more progress — downloaded sources, explored
multiple approaches. Hit recursion limit (90) without completing.

**Key finding**: Agent found `as` working (GNU assembler 2.38) at call ~75 but
then forgot this finding and kept searching. Context poisoning from 47 failed
download attempts drowned out the one success.

---

## Run 3 — Task complexity classifier + higher step limit

**Prompt**: GAS web server (two-phase: bootstrap + write server)
**Timeout**: none
**Changes tested**:
- `classify_task_complexity()` in `intent.py` — COMPLEX_ACTION raises limit to 300
- `extend_run` tool for mid-run self-extension
- Auto-delegation for COMPLEX_RESEARCH tasks

| Metric | Value |
|--------|-------|
| Shell calls | 47 |
| Duration | ~6 min (hit step limit) |
| Complexity detected | Yes ("Complex action task — raising step limit to 300") |
| Phase 1 complete | No |

**What happened**: Complexity classifier worked. Agent searched for binutils but
couldn't find valid download URLs. Spent all 47 calls in Phase 1 without reaching
Phase 2. RecursionError recovery produced a partial response.

---

## Run 4 — Checkpoint tool + periodic reflection

**Prompt**: Same two-phase GAS task
**Timeout**: 5 min
**Changes tested**:
- `checkpoint` tool — records progress findings injected before every LLM call
- Periodic reflection every 20 `call_model` cycles
- Progress tracking guidance in system prompt

| Metric | Value |
|--------|-------|
| Shell calls | 28 |
| Checkpoints | 2 (only at start) |
| Reflection fired | No (interval too high) |
| Phase 1 complete | No |

**What happened**: Agent recorded 2 checkpoints at start but never again.
The reflection interval of 20 was too high — agent got stuck before it fired.
Agent kept trying random GitHub URLs without recording outcomes.

---

## Run 5 — Lower reflection + checkpoint failures + generic examples

**Prompt**: Same
**Timeout**: 5 min
**Changes tested**:
- Reflection interval reduced from 20 to 10
- System prompt instructs checkpointing both successes AND failures
- Removed test-case-specific examples from prompt (no bias leakage)

| Metric | Value |
|--------|-------|
| Shell calls | 36 |
| Checkpoints | 6 (detailed, including root cause) |
| Text-only responses | 0 |
| Phase 1 complete | No |

**What happened**: Better checkpoints (6 vs 2) with detailed failure reasons.
But reflection prompt produced tool calls instead of text — model ignored it.
Agent correctly identified musl vs glibc ABI incompatibility but kept trying
Alpine variants instead of pivoting.

---

## Run 6 — Stuck detection + forced thinking break

**Prompt**: Same
**Timeout**: 5 min
**Changes tested**:
- Error-based stuck detection (5 consecutive error results)
- Checkpoint-based stuck detection (15 rounds without new checkpoint)
- Forced thinking break: strip tools for 1 LLM round, force text-only CoT

| Metric | Value |
|--------|-------|
| Shell calls | 41 |
| Checkpoints | 5 |
| Thinking breaks | 1 |
| Text-only responses | 2 |
| Phase 1 complete | No |

**What happened**: Thinking break fired at round 32. Produced structured analysis:
"What WORKED / What FAILED / Root cause: musl vs glibc / 5 new strategies."
This was exactly the right behavior — agent pivoted to "download tcc" strategy.
But ran out of time before executing the new plan.

---

## Run 7 — Structured work cycle (RESEARCH→ANALYZE→ACT→EVALUATE→PIVOT)

**Prompt**: Same
**Timeout**: 5 min
**Changes tested**:
- Explicit work cycle in system prompt
- Periodic reflection uses structured cycle format
- Thinking break prompt includes structured analysis template

| Metric | Value |
|--------|-------|
| Shell calls | 36 |
| Checkpoints | 6 |
| Thinking breaks | 2 |
| Text-only responses | 2 |
| Phase 1 complete | No |

**What happened**: Agent followed work cycle better — messages show "Let me follow
the work cycle." Two thinking breaks produced good analysis. But agent still
guessed URLs instead of searching the web. Never loaded `search_web`.

---

## Run 8 — Web search in RESEARCH step

**Prompt**: Same
**Timeout**: 5 min
**Changes tested**:
- RESEARCH step explicitly says "Load search_web and search"
- Removed "only when web search is genuinely needed" qualifier
- Work cycle check asks "Have you searched the web?"
- Thinking break says "your first action should be request_tools(add=['search_web'])"

| Metric | Value |
|--------|-------|
| Shell calls | 52 |
| Web searches | 8 |
| Checkpoints | 3 |
| Phase 1 complete | **Yes** (as 2.46 + ld 2.46 working) |
| Phase 2 started | Yes (wrote server.s, comment syntax errors) |

**What happened**: Breakthrough — agent searched the web, found Debian .deb
packages, downloaded binutils + all dependencies, set LD_LIBRARY_PATH, got
both `as` and `ld` working. Started Phase 2 but hit timeout during assembly
debugging.

**Key insight**: Once the agent searched instead of guessing, it solved Phase 1.

---

## Run 9 — Research includes local system + all knowledge sources

**Prompt**: Same
**Timeout**: 5 min
**Changes tested**:
- RESEARCH step lists: web search (preferred), man pages, --help, /usr/share/doc/,
  package metadata, filesystem exploration
- "Do NOT guess URLs or commands — look them up first"

| Metric | Value |
|--------|-------|
| Shell calls | 18 |
| Web searches | 8 |
| Checkpoints | 4 |
| Phase 1 | `ld` working, `as` still searching |

**What happened**: More efficient (31 total calls vs 80 in Run 8). Found `ld`
from andrew-d/static-binaries at ~2 min. Still searching for `as` when timeout
hit. Much less waste (16% vs 50%).

---

## Run 10 — extend_run tool removed (caused confusion)

**Prompt**: Same
**Timeout**: 5 min
**Changes tested**:
- Removed `extend_run` from always-active tools

| Metric | Value |
|--------|-------|
| Shell calls | 0 |
| extend_run calls | 33 (!) |
| Phase 1 complete | No |

**What happened**: REGRESSION. Previous run injected `extend_run` as always-active
tool. Model confused it with "execute" and called it 33 times instead of loading
`execute_shell_command`. Zero actual work done. Fix: removed `extend_run` from
auto-injection entirely.

---

## Run 11 — 10-minute run, efficiency guidance + debugging guidance

**Prompt**: Same two-phase GAS task
**Timeout**: 10 min
**Changes tested**:
- Efficiency guidance: batch scripts, no re-checking, read errors
- ACT step reminds agent to load execution tools
- Debugging guidance: isolate, diagnose, search, one thing at a time

| Metric | Value |
|--------|-------|
| Shell calls | 72 |
| Web searches | 9 |
| Checkpoints | 10 |
| Phase 1 complete | **Yes** (as 2.37 + ld 2.37 from musl.cc) |
| Phase 2 | Server built (3520 bytes), debugging socket bind |
| Hello World | Verified ✓ |

**What happened**: Best single-task run. Phase 1 complete via musl.cc toolchain.
Hello World assembled, linked, and executed. HTTP server built but socket bind
failed ("Connection refused"). Agent rewrote server.s 12 times with same
sockaddr_in bug without searching for working examples.

**Key waste**: Phase 2 debugging loop — 46 calls, 70% waste. Agent never searched
for "x86-64 assembly socket bind example."

---

## Parallel Run 1 — First 5-test parallel suite (10 min)

**Changes tested**: All improvements through Run 11

| Test | Tool calls | Ckpts | Breaks | Result |
|------|-----------|-------|--------|--------|
| T1 GAS server | 14 shell | 1 | 3 | Phase 1 incomplete |
| T2 Data analysis | 11 shell | 9 | 0 | **COMPLETE** ✅ |
| T3 Security audit | 38 shell | 4 | 3 | Partial (recon done) |
| T4 WASM research | 8 search | 3 | 3 | Partial (research done) |
| T5 JSON tool | 18 shell, 4 write | 3 | 3 | Partial (tool built) |

**Key findings**:
- Test 2 perfect (0% waste, 9 checkpoints, textbook work cycle)
- 12 thinking breaks total — threshold too aggressive for steady progress
- Checkpoint rate: 82% (T2) vs 7% (T1) — drops during execution phases

---

## Parallel Run 2 — Scaled stuck threshold + checkpoint nudge + rewrite detection (10 min)

**Changes tested**:
- Stuck threshold scales: COMPLEX_ACTION=25, COMPLEX_RESEARCH=20, MODERATE=15
- Checkpoint nudge after 8 tool calls without checkpoint
- Rewrite detection: after 3 writes to same file, suggest searching

| Test | Tool calls | Ckpts | Breaks | Nudges | Result |
|------|-----------|-------|--------|--------|--------|
| T1 GAS server | 41 shell, 9 search | 8 | 0 | ? | Phase 1 incomplete |
| T2 Data analysis | 31 shell, 2 write | 10 | 0 | ? | **COMPLETE** ✅ |
| T3 Security audit | 31 shell, 2 write | 5 | 0 | ? | **COMPLETE** ✅ |
| T4 WASM research | 8 search, 1 http | 7 | 0 | ? | **COMPLETE** ✅ |
| T5 JSON tool | 24 shell, 7 search | 5 | 0 | ? | Partial (debugging) |

**Key findings**:
- **0 thinking breaks** across all 5 tests (was 12) — threshold scaling works
- **3/5 completed** (was 1/5)
- Avg checkpoints: 7.0 (was 4.0)
- Nudges not visible in log (fixed in next run)

---

## Parallel Run 3 — Debug oscillation fix + checkpoint nudge ordering (12 min)

**Changes tested**:
- Checkpoint nudge: moved before reset block (was firing but invisible)
- "Commit to ONE debugging strategy" guidance
- Nudge still not visible in logs (no logging added yet)

| Test | Tool calls | Ckpts | Breaks | Result |
|------|-----------|-------|--------|--------|
| T1 GAS server | 74 shell, 8 search | 12 | 0 | Phase 1 in progress |
| T2 Data analysis | 53 shell, 2 write | 10 | 0 | **COMPLETE** ✅ |
| T3 Security audit | 19 shell | 3 | 0 | **COMPLETE** ✅ |
| T4 WASM research | 8 search, 5 http | 3 | 0 | **COMPLETE** ✅ (2195 words) |
| T5 JSON tool | 32 shell, 3 search | 5 | 0 | Tool works, test bug |

**Key findings**:
- 3/5 completed again, consistently
- T4 produced 2195-word report — excellent
- T5 tool works for basic queries but test harness has a bug

---

## Parallel Run 4 — Nudge logging confirmed (10 min)

**Changes tested**:
- Added INFO logging for checkpoint nudge: "Checkpoint nudge fired (calls_since=N, round=N)"
- Confirmed nudge was always firing (invisible before)

| Test | Tool calls | Ckpts | Nudges | Breaks | Result |
|------|-----------|-------|--------|--------|--------|
| T1 GAS server | 26 shell | 4 | 2 | 0 | Phase 1 stuck (no search_web) |
| T2 Data analysis | 19 shell, 2 write | 6 | 2 | 0 | **COMPLETE** ✅ |
| T3 Security audit | 26 shell | 4 | 3 | 0 | **COMPLETE** ✅ (API keys found) |
| T4 WASM research | 8 search, 5 http | 5 | 2 | 0 | **COMPLETE** ✅ (26KB report!) |
| T5 JSON tool | 15 shell, 2 write | 4 | 2 | 0 | Tool works, array output bug |

**Key findings**:
- **Nudges confirmed**: 10 total across all tests, all visible in logs
- T4 best ever: 26KB (623-line) report using 5 http_get calls
- T3 found real security issue: API keys in plaintext
- 0 breaks across all tests — threshold scaling working perfectly

---

## Progression Summary

| Metric | Run 1 | Run 8 | Parallel 1 | Parallel 4 |
|--------|-------|-------|------------|------------|
| Completions (of 5) | — | — | 1/5 | 3/5 |
| Avg checkpoints | 0 | 3 | 4.0 | 4.6 |
| Thinking breaks | — | — | 12 | 0 |
| Checkpoint nudges | — | — | 0 (invisible) | 10 (confirmed) |
| Test 2 efficiency | — | — | 11 calls | 19 calls |
| Phase 1 (GAS) solved | No | Yes | No | No |
| Best research output | — | — | — | 26KB WASM report |

### Key improvements by category

**Framework mechanisms added**:
- Task complexity classifier (raises step limit for complex tasks)
- Checkpoint tool (progress survives compression)
- Stuck detection (error-based + checkpoint-based)
- Forced thinking break (tools stripped, CoT required)
- Checkpoint nudge (every 8 tool calls without checkpoint)
- Rewrite detection (3+ writes to same file → search reminder)
- Scaled stuck threshold (25/20/15 by complexity)

**System prompt guidance added**:
- Work cycle: RESEARCH→ANALYZE→ACT→EVALUATE→PIVOT
- Research: web search + local system (man, --help, docs)
- Efficiency: batch scripts, no re-checking, read errors
- Debugging: isolate, diagnose, search, one thing at a time, commit to strategy
- Shell: combine related checks into single calls
