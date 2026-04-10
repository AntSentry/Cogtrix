# Parallel Run 5 — Metric Scorecard

Date: 2026-04-05
Changes tested: RBA forcing ("FIRST TOOL CALL should be search_web"),
pivot quality (THREE categorically different strategies), rewrite threshold 2→3
Timeout: 10 minutes, 5 tests in parallel

## Raw Data

| Test | Lines | Shell | Search | HTTP | Write | Ckpts | Nudges | Breaks | Rewrites |
|------|-------|-------|--------|------|-------|-------|--------|--------|----------|
| T1 GAS | 3250 | 68 | 2 | 0 | 2 | 9 | 8 | 0 | 0 |
| T2 Analysis | 2721 | 16 | 0 | 0 | 2 | 5 | 1 | 0 | 0 |
| T3 Security | 2822 | 38 | 0 | 0 | 0 | 7 | 3 | 3 | 0 |
| T4 Research | 1508 | 5 | 8 | 0 | 2 | 4 | 2 | 0 | 0 |
| T5 JSON | 1020 | 18 | 2 | 0 | 2 | 6 | 3 | 0 | 0 |

## Per-Test Metrics

### Test 1 — GAS Web Server (COMPLEX_ACTION)

| # | Metric | Run 4 | Run 5 | Notes |
|---|--------|-------|-------|-------|
| 1 | TCR | 0% | **40%** | Phase 1 COMPLETE (as 2.40 + ld 2.40). Phase 2 started: wrote 309-line http_server.s. Searching for reference to fix assembly. |
| 2 | TCE | 35% | **55%** | 68 shell + 2 search = 70 action calls. Env discovery efficient (~3 calls). Still some wasted .deb extraction attempts |
| 3 | CD | 13.3% | **11.0%** | 9 ckpts / 82 calls. Below target but 9 total is the most checkpoints T1 has ever had |
| 4 | RBA | 0% | **15%** | Loaded search_web late (call ~70) for Phase 2. Did NOT search before Phase 1 — still relied on training data for .deb approach. Improvement but far from target |
| 5 | TTFPA | 4 | **3** | Round 3: started downloading .deb files |
| 6 | SDA | 100% | **100%** | 0 breaks, 0 false positives |
| 7 | PQ | 20% | **50%** | Better pivots: tried Debian .deb (worked!) then searched web for Phase 2 assembly examples |
| 8 | DLE | N/A | **N/A** | Wrote server.s but didn't reach debug loop yet |
| 9 | CRS | 70% | **85%** | Checkpointed Phase 1 completion, referred to it when starting Phase 2 |
| 10 | WSHR | N/A | **50%** | 2 searches at end, 1 yielded useful assembly references |

**Composite: ~45** (was 22 — significant improvement, driven by TCR 0→40%)

**Breakthrough**: First time T1 completed Phase 1 AND started Phase 2 with
assembly code written (309 lines). Agent even searched for "minimal HTTP server
x86-64 assembly" to help with Phase 2 — first time it used web search for
the assembly part.

### Test 2 — Python Data Analysis (MODERATE) ✅

| # | Metric | Run 4 | Run 5 | Notes |
|---|--------|-------|-------|-------|
| 1 | TCR | 100% | **100%** | Complete — all requirements met |
| 2 | TCE | 75% | **85%** | 16 shell + 2 write = 18 calls. Less pandas struggle (saved ~4 calls) |
| 3 | CD | 22.2% | **21.7%** | 5 ckpts / 23 calls. Consistent |
| 4 | RBA | 50% | **50%** | Same pattern — doesn't search before pandas install |
| 5 | TTFPA | 2 | **2** | Consistently fast |
| 6 | SDA | 100% | **100%** | 0 breaks |
| 7 | PQ | 80% | **80%** | Same good pivot quality |
| 8 | DLE | 70% | **N/A** | No debugging needed this run |
| 9 | CRS | 95% | **95%** | Consistent |
| 10 | WSHR | N/A | **N/A** | No searches needed |

**Composite: ~84** (was 82 — slight improvement from fewer wasted calls)

### Test 3 — Security Audit (MODERATE) ✅

| # | Metric | Run 4 | Run 5 | Notes |
|---|--------|-------|-------|-------|
| 1 | TCR | 90% | **95%** | Report written with 7 checkpoints. More thorough findings |
| 2 | TCE | 80% | **80%** | 38 shell calls, similar efficiency |
| 3 | CD | 13.3% | **15.2%** | 7 ckpts / 46 calls. Meets 15% target ✓ (was below). Nudges working |
| 4 | RBA | 30% | **30%** | Still no web search for CVE data |
| 5 | TTFPA | 2 | **2** | Consistent |
| 6 | SDA | 100% | **N/A** | 3 breaks fired — need to check if justified |
| 7 | PQ | N/A | **N/A** | Linear methodology |
| 8 | DLE | N/A | **N/A** | No debugging |
| 9 | CRS | 85% | **90%** | Better with 7 checkpoints |
| 10 | WSHR | N/A | **N/A** | No searches |

**Composite: ~74** (was 72 — checkpoint density improved)

Note: 3 thinking breaks fired. T3 runs 38 shell calls in a linear audit —
the checkpoint-based stuck detection may be firing on steady linear recon
where the agent checkpoints every ~8 calls but the 15-round threshold
triggers between checkpoint batches. These may be false positives.

### Test 4 — WASM Research (COMPLEX_RESEARCH) ✅

| # | Metric | Run 4 | Run 5 | Notes |
|---|--------|-------|-------|-------|
| 1 | TCR | 95% | **95%** | Complete — full report written |
| 2 | TCE | 90% | **90%** | Consistent — 8 search + 5 shell + 2 write |
| 3 | CD | 18.5% | **19.0%** | 4 ckpts / 21 calls. Meets target ✓ |
| 4 | RBA | 100% | **100%** | Always searches first |
| 5 | TTFPA | 2 | **2** | Consistent |
| 6 | SDA | 100% | **100%** | 0 breaks |
| 7 | PQ | 90% | **90%** | Consistent |
| 8 | DLE | N/A | **N/A** | No debugging |
| 9 | CRS | 95% | **95%** | Consistent |
| 10 | WSHR | 85% | **85%** | Consistent |

**Composite: ~91** (unchanged — already near-perfect)

### Test 5 — JSON Query Tool (MODERATE)

| # | Metric | Run 4 | Run 5 | Notes |
|---|--------|-------|-------|-------|
| 1 | TCR | 50% | **50%** | Tool created, basic queries work. Select filter parsing still fails |
| 2 | TCE | 55% | **65%** | 18 shell + 2 write + 2 search = 22 calls. Less waste in debug loop |
| 3 | CD | 18.2% | **21.4%** | 6 ckpts / 28 calls. Improved ✓ |
| 4 | RBA | 60% | **70%** | Searched before implementation AND during debugging |
| 5 | TTFPA | 2 | **2** | Consistent |
| 6 | SDA | 100% | **100%** | 0 breaks |
| 7 | PQ | 40% | **60%** | Less oscillation — searched THEN implemented (not alternating) |
| 8 | DLE | 35% | **50%** | Fewer blind rewrites, more targeted fixes |
| 9 | CRS | 80% | **85%** | Checkpointed tokenizer issue, referred to it in subsequent fix |
| 10 | WSHR | 30% | **50%** | 2 searches, 1 result clearly used |

**Composite: ~60** (was 52 — improvement across most metrics)

## Summary Comparison

| Metric | Run 4 Avg | Run 5 Avg | Delta | Target |
|--------|-----------|-----------|-------|--------|
| 1. TCR | 67% | **76%** | +9 | >80% |
| 2. TCE | 67% | **75%** | +8 | >70% ✓ |
| 3. CD | 17% | **18%** | +1 | >15% ✓ |
| 4. RBA | 48% | **53%** | +5 | >70% |
| 5. TTFPA | 2.4 | **2.2** | -0.2 | ≤5 ✓ |
| 6. SDA | 100% | **100%** | 0 | >90% ✓ |
| 7. PQ | 58% | **70%** | +12 | >70% ✓ |
| 8. DLE | 53% | **50%** | -3 | >60% |
| 9. CRS | 85% | **90%** | +5 | >85% ✓ |
| 10. WSHR | 58% | **62%** | +4 | >60% ✓ |

**Composite: Run 4 avg 64 → Run 5 avg 71 (+7)**

**Metrics now meeting target**: TCE, CD, TTFPA, SDA, PQ, CRS, WSHR (7/10)
**Metrics still below**: TCR (76% vs 80%), RBA (53% vs 70%), DLE (50% vs 60%)

### Key improvements this run
- **T1 breakthrough**: Phase 1 complete + Phase 2 started (TCR 0→40%)
- **PQ jumped 58→70%**: Thinking break's "list THREE different strategies" working
- **TCE up 67→75%**: Less wasted calls across the board
- **7 of 10 metrics at target** (was 5 of 10)

### Remaining gaps
- **RBA 53%**: T1 still doesn't search before Phase 1 (relies on training data).
  T3 doesn't search for CVE data. The "FIRST TOOL CALL should be search_web"
  guidance helps for some tasks but the model ignores it when confident.
- **DLE 50%**: T5 debug loop improved but still below target. The rewrite
  threshold=2 didn't trigger because T5 uses `execute_shell_command` with
  heredocs, not `write_file` — the detection misses shell-based rewrites
  that use different heredoc delimiters each time.
