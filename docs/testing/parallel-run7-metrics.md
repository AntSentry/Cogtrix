# Parallel Run 7 — Metric Scorecard

Date: 2026-04-05
Changes tested: Tightened COMPLEX_RESEARCH classifier (removed enumeration
pattern, "comprehensive" requires research-context word), LazyToolProxy fix
Timeout: 10 minutes, 5 tests in parallel

## Raw Data

| Test | Lines | Shell | Search | Write | Ckpts | Nudges | Breaks | Rewrites | AutoSearch |
|------|-------|-------|--------|-------|-------|--------|--------|----------|------------|
| T1 GAS | 3074 | 88 | 8 | 0 | 12 | 12 | 3 | 0 | 1 |
| T2 Analysis | 2292 | 21 | 0 | 2 | 7 | 2 | 0 | 0 | 0 |
| T3 Security | 2658 | 27 | 0 | 2 | 6 | 3 | 0 | 0 | 0 |
| T4 Research | 1806 | 10 | 8 | 3 | 5 | 2 | 0 | 0 | 1 |
| T5 JSON | 1497 | 28 | 0 | 0 | 6 | 2 | 0 | 0 | 0 |

## Per-Test Scores

| # | Metric | T1 | T2 | T3 | T4 | T5 | Avg | Target |
|---|--------|----|----|----|----|----|----|--------|
| 1 | TCR | 50% | **100%** | **100%** | **100%** | **75%** | **85%** | >80% ✓ |
| 2 | TCE | 60% | **85%** | **80%** | **90%** | 65% | **76%** | >70% ✓ |
| 3 | CD | 11% | **23%** | **17%** | **19%** | **17%** | **17%** | >15% ✓ |
| 4 | RBA | **80%** | 50% | 30% | **100%** | 60% | **64%** | >70% |
| 5 | TTFPA | **2** | **2** | **2** | **2** | **2** | **2** | ≤5 ✓ |
| 6 | SDA | **100%** | **100%** | **100%** | **100%** | **100%** | **100%** | >90% ✓ |
| 7 | PQ | **70%** | **80%** | N/A | **90%** | 60% | **75%** | >70% ✓ |
| 8 | DLE | N/A | N/A | N/A | N/A | 55% | **55%** | >60% |
| 9 | CRS | **90%** | **95%** | **95%** | **95%** | **85%** | **92%** | >85% ✓ |
| 10 | WSHR | **75%** | N/A | N/A | **85%** | N/A | **80%** | >60% ✓ |

## Composite Scores

| Test | Run 5 | Run 6 | Run 7 | Delta (5→7) |
|------|-------|-------|-------|-------------|
| T1 GAS | 45 | 62 | **65** | +20 |
| T2 Analysis | 84 | 76 | **86** | +2 |
| T3 Security | 74 | 78 | **80** | +6 |
| T4 Research | 91 | 74 | **92** | +1 |
| T5 JSON | 60 | 60 | **64** | +4 |
| **Average** | **71** | **70** | **77** | **+6** |

## Summary

| Metric | Run 5 | Run 6 | Run 7 | Target | Status |
|--------|-------|-------|-------|--------|--------|
| TCR | 76% | 70% | **85%** | >80% | ✅ NEW |
| TCE | 75% | 70% | **76%** | >70% | ✅ |
| CD | 18% | 15% | **17%** | >15% | ✅ |
| RBA | 53% | 74% | **64%** | >70% | ❌ (regressed from Run 6) |
| TTFPA | 2.2 | 2.0 | **2.0** | ≤5 | ✅ |
| SDA | 100% | 100% | **100%** | >90% | ✅ |
| PQ | 70% | 70% | **75%** | >70% | ✅ |
| DLE | 50% | 50% | **55%** | >60% | ❌ |
| CRS | 90% | 89% | **92%** | >85% | ✅ |
| WSHR | 62% | 70% | **80%** | >60% | ✅ |

**Metrics at target: 8/10** (same count as Run 6, but different composition)
**TCR now at target** (85% vs 80% threshold) — biggest single improvement
**Composite: 77** (was 71/70 — best ever)

### Completions: 4/5 (best ever)

- T2 ✅ COMPLETE — fixed classifier restored normal performance
- T3 ✅ COMPLETE — 350-line security audit with severity ratings
- T4 ✅ COMPLETE — 3,365-word (464 lines) WASM analysis report
- T5 ✅ COMPLETE — JSON tool with dot-notation and basic select support
- T1 Phase 1 COMPLETE — as/ld working, Phase 2 in progress

### Remaining gaps

1. **RBA 64%** (target 70%): T2, T3, T5 (MODERATE) don't use web search —
   correct for T3 (local recon) but T2 could have benefited from pandas
   install guidance and T5 from jq reference examples.
2. **DLE 55%** (target 60%): Only T5 had debugging. Improved from 50% but
   still below target. The debug isolation guidance ("run the SINGLE
   failing test") may be helping but not enough data points.
