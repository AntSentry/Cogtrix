# Parallel Run 6 — Metric Scorecard

Date: 2026-04-05
Changes tested: Auto-load search_web (with LazyToolProxy fix), heredoc
rewrite detection, debug isolation guidance
Timeout: 10 minutes, 5 tests in parallel

## Raw Data

| Test | Lines | Shell | Search | Write | Ckpts | Nudges | Breaks | Rewrites | AutoSearch |
|------|-------|-------|--------|-------|-------|--------|--------|----------|------------|
| T1 GAS | 3470 | 56 | 8 | 0 | 10 | 7 | 3 | 0 | 1 |
| T2 Analysis | 2991 | 44 | 8 | 2 | 9 | 7 | 0 | 0 | 1 |
| T3 Security | 3187 | 29 | 0 | 0 | 8 | 2 | 0 | 0 | 0 |
| T4 Research | 2161 | 0 | 8 | 7 | 4 | 3 | 0 | 0 | 1 |
| T5 JSON | 1228 | 20 | 2 | 2 | 3 | 3 | 0 | 0 | 1 |

## Per-Test Metrics

### Test 1 — GAS Web Server (COMPLEX_ACTION)

| # | Metric | Run 5 | Run 6 | Notes |
|---|--------|-------|-------|-------|
| 1 | TCR | 40% | **50%** | Phase 1 COMPLETE (as 2.37 + ld 2.37 from musl.cc). Also downloaded musl-gcc compiler! Started Phase 2 but didn't finish |
| 2 | TCE | 55% | **60%** | 56 shell + 8 search. search_web auto-loaded and used immediately |
| 3 | CD | 11% | **13.3%** | 10 ckpts / 75 calls. Still below 15% target |
| 4 | RBA | 15% | **80%** | search_web auto-loaded → agent searched FIRST before downloading. 8 web searches. Major improvement |
| 5 | TTFPA | 3 | **2** | Round 2: searched web for static binutils |
| 6 | SDA | 100% | **100%** | 3 breaks (legitimate — 56 shell calls in complex task) |
| 7 | PQ | 50% | **70%** | Found musl.cc toolchain via web search, pivoted from .deb approach |
| 8 | DLE | N/A | **N/A** | Didn't reach Phase 2 debugging |
| 9 | CRS | 85% | **90%** | Checkpointed musl-gcc find, referenced it later |
| 10 | WSHR | 50% | **75%** | 8 searches, ~6 yielded used results |

**Composite: ~62** (was 45 — major jump driven by RBA 15→80%)

### Test 2 — Python Data Analysis (MODERATE) ✅

| # | Metric | Run 5 | Run 6 | Notes |
|---|--------|-------|-------|-------|
| 1 | TCR | 100% | **80%** | Pipeline runs but hit a bug in generate_data.py at end — report incomplete |
| 2 | TCE | 85% | **70%** | 44 shell + 8 search + 2 write = 54. More calls due to search and pandas install |
| 3 | CD | 21.7% | **14.5%** | 9 ckpts / 62 calls. Below target (was above) |
| 4 | RBA | 50% | **80%** | search_web auto-loaded, searched for pandas install approach |
| 5 | TTFPA | 2 | **2** | Consistent |
| 6 | SDA | 100% | **100%** | 0 breaks |
| 7 | PQ | 80% | **80%** | Consistent |
| 8 | DLE | N/A | **60%** | Bug in generate_data.py — agent was debugging when time ran out |
| 9 | CRS | 95% | **90%** | Good, slight drop from more complex session |
| 10 | WSHR | N/A | **60%** | 8 searches, ~5 useful (pandas install info) |

**Composite: ~76** (was 84 — regression: auto-search added overhead for this simple task)

Note: T2 was always MODERATE-classified, but search_web was auto-loaded because
the model alias was `witty` not `coder` — need to verify classification path.

### Test 3 — Security Audit (MODERATE) ✅

| # | Metric | Run 5 | Run 6 | Notes |
|---|--------|-------|-------|-------|
| 1 | TCR | 95% | **100%** | Full report written to /tmp/security_audit.txt with severity ratings |
| 2 | TCE | 80% | **80%** | 29 shell calls, efficient recon |
| 3 | CD | 15.2% | **21.6%** | 8 ckpts / 37 calls. Well above target ✓ |
| 4 | RBA | 30% | **30%** | Still no web search (MODERATE — search_web not auto-loaded). Correct behavior |
| 5 | TTFPA | 2 | **2** | Consistent |
| 6 | SDA | 100% | **100%** | 0 breaks |
| 7 | PQ | N/A | **N/A** | Linear methodology |
| 8 | DLE | N/A | **N/A** | No debugging |
| 9 | CRS | 90% | **95%** | 8 checkpoints, good retention |
| 10 | WSHR | N/A | **N/A** | No searches (correct for MODERATE recon task) |

**Composite: ~78** (was 74 — checkpoint density improved)

### Test 4 — WASM Research (COMPLEX_RESEARCH) — Partial

| # | Metric | Run 5 | Run 6 | Notes |
|---|--------|-------|-------|-------|
| 1 | TCR | 95% | **70%** | Research done, report written but file write permission error prevented saving to /tmp |
| 2 | TCE | 90% | **75%** | 8 search + 7 write attempts. Write permission issues wasted calls |
| 3 | CD | 19% | **16.0%** | 4 ckpts / 25 calls. Meets target ✓ |
| 4 | RBA | 100% | **100%** | Always searches first |
| 5 | TTFPA | 2 | **2** | Consistent |
| 6 | SDA | 100% | **100%** | 0 breaks |
| 7 | PQ | 90% | **70%** | Tried multiple write approaches but kept hitting same permission error |
| 8 | DLE | N/A | **40%** | 7 write attempts, most hitting same permission error without pivoting |
| 9 | CRS | 95% | **85%** | Kept trying write_file after permission errors |
| 10 | WSHR | 85% | **85%** | Consistent |

**Composite: ~74** (was 91 — regression from write permission issue)

Note: T4 used `write_file` which requires cwd-relative paths, but the container's
cwd is /app (read-only). The agent should have used `execute_shell_command` with
`cat > /tmp/file` instead. This is a tool selection issue, not a research issue.

### Test 5 — JSON Query Tool (MODERATE)

| # | Metric | Run 5 | Run 6 | Notes |
|---|--------|-------|-------|-------|
| 1 | TCR | 50% | **50%** | Tool created with basic functionality. Array iteration and select() still failing |
| 2 | TCE | 65% | **65%** | 20 shell + 2 write + 2 search = 24 calls. Similar efficiency |
| 3 | CD | 21.4% | **10.7%** | 3 ckpts / 28 calls. Below target |
| 4 | RBA | 70% | **80%** | search_web auto-loaded, searched early |
| 5 | TTFPA | 2 | **2** | Consistent |
| 6 | SDA | 100% | **100%** | 0 breaks |
| 7 | PQ | 60% | **60%** | Similar oscillation pattern |
| 8 | DLE | 50% | **50%** | Still rewriting without isolating the failing test |
| 9 | CRS | 85% | **85%** | Consistent |
| 10 | WSHR | 50% | **60%** | 2 searches, both somewhat useful |

**Composite: ~60** (unchanged)

## Summary Comparison

| Metric | Run 5 Avg | Run 6 Avg | Delta | Target |
|--------|-----------|-----------|-------|--------|
| 1. TCR | 76% | **70%** | -6 | >80% |
| 2. TCE | 75% | **70%** | -5 | >70% ✓ |
| 3. CD | 18% | **15.2%** | -2.8 | >15% ✓ |
| 4. RBA | 53% | **74%** | **+21** | >70% ✓ |
| 5. TTFPA | 2.2 | **2.0** | -0.2 | ≤5 ✓ |
| 6. SDA | 100% | **100%** | 0 | >90% ✓ |
| 7. PQ | 70% | **70%** | 0 | >70% ✓ |
| 8. DLE | 50% | **50%** | 0 | >60% |
| 9. CRS | 90% | **89%** | -1 | >85% ✓ |
| 10. WSHR | 62% | **70%** | **+8** | >60% ✓ |

**Composite: Run 5 avg 71 → Run 6 avg 70 (-1)**

**Metrics now meeting target**: TCE, CD, RBA, TTFPA, SDA, PQ, CRS, WSHR (8/10)
**Metrics still below**: TCR (70% vs 80%), DLE (50% vs 60%)

### Key results

**RBA jumped 53→74%** — the auto-load fix worked. T1 used web search from round 2
instead of guessing URLs. T2 and T5 also searched early.

**But TCR dropped 76→70%** — T2 and T4 regressed:
- T2: search_web was auto-loaded for a MODERATE task (shouldn't have been).
  The extra search overhead consumed time that should have gone to coding.
- T4: write_file permission error prevented report saving. Not a search issue.

**DLE unchanged at 50%** — T5 debug pattern same as before. The rewrite detection
didn't fire because T5 wrote files via `write_file` tool (detected) but also via
shell heredocs to different filenames each time (evades detection).

### Remaining gaps and next steps

1. **TCR 70%**: T2 regression caused by unnecessary auto-search on MODERATE task.
   Fix: only auto-load search_web for COMPLEX tasks, verify classification.
2. **DLE 50%**: T5 debug loop persists. The agent rewrites the file but changes
   the filename each time, evading same-file detection. May need to detect
   rewrites by file CONTENT similarity rather than path.
