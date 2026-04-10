# Parallel Run 8 — Metric Scorecard

Date: 2026-04-05
Changes tested: Context-aware periodic reflection (debug mode vs work cycle)
Timeout: 10 minutes, 5 tests in parallel

## Raw Data

| Test | Lines | Shell | Search | Write | Ckpts | Nudges | Breaks | DebugRefl | AutoSearch |
|------|-------|-------|--------|-------|-------|--------|--------|-----------|------------|
| T1 GAS | 1954 | 39 | 8 | 3 | 10 | 5 | 0 | 0 | 1 |
| T2 Analysis | 1312 | 10 | 0 | 2 | 3 | 1 | 0 | 0 | 0 |
| T3 Security | 3357 | 40 | 0 | 0 | 6 | 5 | 0 | 0 | 0 |
| T4 Research | 1501 | 3 | 7 | 4 | 3 | 2 | 0 | 0 | 1 |
| T5 JSON | 1297 | 22 | 2 | 0 | 4 | 3 | 3 | 0 | 0 |

## Per-Test Scores

| # | Metric | T1 | T2 | T3 | T4 | T5 | Avg | Target |
|---|--------|----|----|----|----|----|----|--------|
| 1 | TCR | 50% | **100%** | **100%** | **100%** | **90%** | **88%** | >80% ✓ |
| 2 | TCE | 65% | **90%** | **80%** | **90%** | 65% | **78%** | >70% ✓ |
| 3 | CD | **16.7%** | **20%** | **13%** | **17.6%** | **14.3%** | **16%** | >15% ✓ |
| 4 | RBA | **80%** | 50% | 30% | **100%** | **70%** | **66%** | >70% |
| 5 | TTFPA | **2** | **2** | **2** | **2** | **2** | **2** | ≤5 ✓ |
| 6 | SDA | **100%** | **100%** | **100%** | **100%** | **100%** | **100%** | >90% ✓ |
| 7 | PQ | **70%** | N/A | N/A | **90%** | **65%** | **75%** | >70% ✓ |
| 8 | DLE | N/A | N/A | N/A | N/A | **65%** | **65%** | >60% ✓ |
| 9 | CRS | **90%** | **95%** | **95%** | **95%** | **90%** | **93%** | >85% ✓ |
| 10 | WSHR | **75%** | N/A | N/A | **85%** | **60%** | **73%** | >60% ✓ |

## Composite Scores

| Test | Run 7 | Run 8 | Delta |
|------|-------|-------|-------|
| T1 GAS | 65 | **66** | +1 |
| T2 Analysis | 86 | **88** | +2 |
| T3 Security | 80 | **80** | 0 |
| T4 Research | 92 | **92** | 0 |
| T5 JSON | 64 | **74** | **+10** |
| **Average** | **77** | **80** | **+3** |

## Summary

| Metric | Run 7 | Run 8 | Target | Status |
|--------|-------|-------|--------|--------|
| TCR | 85% | **88%** | >80% | ✅ |
| TCE | 76% | **78%** | >70% | ✅ |
| CD | 17% | **16%** | >15% | ✅ |
| RBA | 64% | **66%** | >70% | ❌ (close) |
| TTFPA | 2.0 | **2.0** | ≤5 | ✅ |
| SDA | 100% | **100%** | >90% | ✅ |
| PQ | 75% | **75%** | >70% | ✅ |
| DLE | 55% | **65%** | >60% | ✅ NEW |
| CRS | 92% | **93%** | >85% | ✅ |
| WSHR | 80% | **73%** | >60% | ✅ |

**Metrics at target: 9/10** (was 8/10 — DLE now passes!)
**Only RBA (66%) remains below target.**

### Highlights

- **T5 breakthrough**: 18/20 tests passing (was ~50% before). TCR 50→90%.
  Composite jumped 64→74. The debug-specific work cycle and thinking breaks
  helped the agent focus on specific test failures.

- **DLE 55→65%**: Now at target. T5's debug loop was more focused — the agent
  isolated specific test failures instead of blind rewrites.

- **T2 most efficient ever**: 10 shell + 2 write = 12 calls, complete.
  No search overhead (correctly classified as MODERATE).

- **TCR 88%**: Best ever. 4/5 nearly complete, T5 at 90%.

### Remaining gap

**RBA 66%** (target 70%): MODERATE tasks (T2, T3, T5) don't search the web.
T3 is correct (local recon). T2 completes without search. T5 searched 2 times
(auto-loaded=0, loaded manually) — improvement over 0 searches in earlier runs.

This metric may be at its natural ceiling for this task mix: 2 of 5 tasks are
COMPLEX (auto-search), 3 are MODERATE where web search is optional. RBA is
measuring the right thing but the target may need adjustment for MODERATE tasks.
