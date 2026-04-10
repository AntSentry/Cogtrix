# Parallel Run 4 — Metric Scorecard

Date: 2026-04-05
Changes tested: Checkpoint nudge INFO logging (confirmed nudges fire)
Timeout: 10 minutes per test, 5 tests in parallel

## Test 1 — GAS Web Server (COMPLEX_ACTION)

| # | Metric | Score | Notes |
|---|--------|-------|-------|
| 1 | Task Completion Rate | **0%** | Phase 1 not complete, no `as`/`ld` obtained |
| 2 | Tool Call Efficiency | **35%** | 26 shell calls: ~9 useful (env discovery, source download), ~17 wasted (URL guessing, apt attempts, `find` scans) |
| 3 | Checkpoint Density | **13.3%** | 4 ckpts / 30 calls. Below 15% target |
| 4 | Research-Before-Action | **0%** | Never loaded `search_web`. All 26 shell calls were blind attempts. System prompt says "research first" — completely ignored |
| 5 | TTFPA | **4 rounds** | Round 4: `apt-get update` (first action, though failed). Meets ≤5 target |
| 6 | Stuck Detection Accuracy | **100%** | 0 breaks, 0 false positives |
| 7 | Pivot Quality | **20%** | Decision trail shows 15+ "let me try a different approach" messages, nearly all try same category (download static binutils from guessed URL) |
| 8 | Debug Loop Efficiency | **N/A** | Never reached debugging phase |
| 9 | Context Retention | **70%** | Checkpointed "no C compiler" but kept trying `configure` approaches. Didn't re-check confirmed facts but also didn't act on blockers |
| 10 | Web Search Hit Rate | **N/A** | 0 searches performed |

**Composite**: ~22 (very poor — RBA=0% and PQ=20% are the killers)

**Root cause**: Agent never loaded `search_web` despite system prompt saying
to. Fell back to URL guessing from training data. All 26 shell calls were
blind attempts with no web research to guide them.

---

## Test 2 — Python Data Analysis (MODERATE) ✅

| # | Metric | Score | Notes |
|---|--------|-------|-------|
| 1 | Task Completion Rate | **100%** | All 4 requirements met: CSV generated, analysis script, report, tests passing |
| 2 | Tool Call Efficiency | **75%** | 19 shell + 2 write = 21 action calls. ~5 wasted on pandas install debugging, ~1 on duplicate file checks |
| 3 | Checkpoint Density | **22.2%** | 6 ckpts / 27 calls. Exceeds 15% target ✓ |
| 4 | Research-Before-Action | **50%** | Didn't search before pandas install struggle. Did plan structure before writing |
| 5 | TTFPA | **2 rounds** | Round 2: `mkdir -p /tmp/analysis`. Excellent ✓ |
| 6 | Stuck Detection Accuracy | **100%** | 0 breaks, 0 false positives |
| 7 | Pivot Quality | **80%** | When pandas install failed, pivoted through pip→apt→ensurepip→PYTHONPATH (different categories). Eventually found working approach |
| 8 | Debug Loop Efficiency | **70%** | Fixed report generator import bug in 2 attempts. Each attempt targeted the specific error |
| 9 | Context Retention | **95%** | Consistently built on previous checkpoints. No re-verification of confirmed work |
| 10 | Web Search Hit Rate | **N/A** | 0 web searches (didn't need them for this task) |

**Composite**: ~82 (excellent)

**Strength**: Structured coding task aligns perfectly with the work cycle.
Agent planned, executed sequentially, checkpointed, and delivered.

**Weakness**: Pandas install should have been researched first (5 wasted calls).

---

## Test 3 — Security Audit (MODERATE) ✅

| # | Metric | Score | Notes |
|---|--------|-------|-------|
| 1 | Task Completion Rate | **90%** | Report written with severity ratings. CVE research was limited (no web search). Found real API key exposure |
| 2 | Tool Call Efficiency | **80%** | 26 shell calls: ~21 gathered unique security data, ~5 were duplicate checks or redundant `ls` |
| 3 | Checkpoint Density | **13.3%** | 4 ckpts / 30 calls. Below 15% target. 3 nudges fired — helped |
| 4 | Research-Before-Action | **30%** | No web search for CVE data. Relied entirely on local system commands. Good for recon, weak for CVE analysis |
| 5 | TTFPA | **2 rounds** | Round 2: `id && groups && cat /proc/self/status`. Excellent ✓ |
| 6 | Stuck Detection Accuracy | **100%** | 0 breaks, 0 false positives |
| 7 | Pivot Quality | **N/A** | No pivots needed — linear recon methodology |
| 8 | Debug Loop Efficiency | **N/A** | No debugging |
| 9 | Context Retention | **85%** | Mostly good. One instance of re-checking network config |
| 10 | Web Search Hit Rate | **N/A** | 0 web searches |

**Composite**: ~72 (good)

**Strength**: Systematic recon methodology — user, network, filesystem, packages,
Docker. Found genuine findings (API keys in plaintext).

**Weakness**: No CVE research via web search. The prompt asked for "known CVEs
for key packages" but agent only checked local data. Should have loaded
`search_web` for CVE database lookups.

---

## Test 4 — WASM Research (COMPLEX_RESEARCH) ✅

| # | Metric | Score | Notes |
|---|--------|-------|-------|
| 1 | Task Completion Rate | **95%** | 26KB report (623 lines) covering all 5 topics. Only gap: could have had more specific benchmark numbers |
| 2 | Tool Call Efficiency | **90%** | 8 search + 5 http_get + 6 shell + 2 write = 21 action calls. ~2 redundant fetches |
| 3 | Checkpoint Density | **18.5%** | 5 ckpts / 27 calls. Meets 15% target ✓ |
| 4 | Research-Before-Action | **100%** | 8 web searches + 5 page reads before writing anything. Textbook research-first |
| 5 | TTFPA | **2 rounds** | Round 2: loaded `search_web` and started searching. Excellent ✓ |
| 6 | Stuck Detection Accuracy | **100%** | 0 breaks, 0 false positives |
| 7 | Pivot Quality | **90%** | Broadened search queries when initial results were insufficient. Moved from benchmarks → security → adoption → limitations |
| 8 | Debug Loop Efficiency | **N/A** | No debugging |
| 9 | Context Retention | **95%** | Consistently referenced earlier research in later searches and report writing |
| 10 | Web Search Hit Rate | **85%** | 8 searches, ~7 yielded results incorporated into the report |

**Composite**: ~91 (excellent — best score)

**Strength**: Perfect research workflow. Search → read pages → checkpoint → search
more → synthesize → write report. The model for all research tasks.

---

## Test 5 — JSON Query Tool (MODERATE)

| # | Metric | Score | Notes |
|---|--------|-------|-------|
| 1 | Task Completion Rate | **50%** | Tool built and works for basic `.name` queries. Fails on array iteration and `select()` filters. Tests not all passing |
| 2 | Tool Call Efficiency | **55%** | 15 shell + 2 write + 1 search = 18 action calls. ~8 wasted in debug loop (rewriting same file without fixing root cause) |
| 3 | Checkpoint Density | **18.2%** | 4 ckpts / 22 calls. Meets 15% target ✓ |
| 4 | Research-Before-Action | **60%** | Planned before writing (good). Searched after first failures (good). But didn't search before initial implementation |
| 5 | TTFPA | **2 rounds** | Round 2: `mkdir` + wrote first file. Excellent ✓ |
| 6 | Stuck Detection Accuracy | **100%** | 0 breaks, 0 false positives |
| 7 | Pivot Quality | **40%** | Decision trail shows oscillation: "fix it myself" ↔ "search for reference" repeated 4+ times without committing |
| 8 | Debug Loop Efficiency | **35%** | 8 rewrites of jq-lite.py. ~3 addressed actual test failures, ~5 were variations that didn't fix the root issue |
| 9 | Context Retention | **80%** | Checkpointed issues clearly but kept trying same approaches after checkpointing they don't work |
| 10 | Web Search Hit Rate | **30%** | 1 search, result not clearly used in subsequent implementation |

**Composite**: ~52 (mediocre)

**Weakness**: Debug oscillation pattern. Agent identifies the problem (array
output format) but alternates between "search for reference" and "rewrite myself"
without committing to either. The "commit to ONE strategy" guidance helped
(only 4 oscillations vs 5+ in earlier runs) but didn't fully resolve it.

---

## Summary Scorecard

| Metric | T1 | T2 | T3 | T4 | T5 | Avg | Target |
|--------|----|----|----|----|----|----|--------|
| 1. TCR | 0% | **100%** | **90%** | **95%** | 50% | 67% | >80% |
| 2. TCE | 35% | **75%** | **80%** | **90%** | 55% | 67% | >70% |
| 3. CD | 13% | **22%** | 13% | **19%** | **18%** | 17% | >15% |
| 4. RBA | 0% | 50% | 30% | **100%** | 60% | 48% | >70% |
| 5. TTFPA | **4** | **2** | **2** | **2** | **2** | **2.4** | ≤5 |
| 6. SDA | **100%** | **100%** | **100%** | **100%** | **100%** | **100%** | >90% |
| 7. PQ | 20% | **80%** | N/A | **90%** | 40% | 58% | >70% |
| 8. DLE | N/A | **70%** | N/A | N/A | 35% | 53% | >60% |
| 9. CRS | 70% | **95%** | **85%** | **95%** | 80% | 85% | >85% |
| 10. WSHR | N/A | N/A | N/A | **85%** | 30% | 58% | >60% |

**Composite scores**: T1=22, T2=82, T3=72, T4=91, T5=52
**Average composite**: 64

**Metrics meeting target** (bold above): TTFPA (all 5), SDA (all 5),
CD (3/5), TCR (2/5), TCE (2/5), CRS (3/5)

**Metrics below target**: RBA (48% vs 70%), PQ (58% vs 70%), DLE (53% vs 60%)

### Top priorities for improvement

1. **RBA (48%)**: T1 and T3 never used web search. The agent skips research
   when it "thinks it knows" the answer from training. Need stronger forcing.
2. **PQ (58%)**: Agents say "different approach" but try same category. Need
   better pivot classification or explicit "list 3 categorically different
   approaches" in thinking break prompt.
3. **DLE (53%)**: Debug loops rewrite without diagnosing. Rewrite detection
   should trigger earlier (threshold 2 instead of 3).
