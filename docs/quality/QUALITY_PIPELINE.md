# Cogtrix Quality Pipeline — Concept and Design

**Version:** 1.0  
**Status:** Design approved  
**Owner:** Turanga Leela  
**Related:** `METRICS.md` (Gate 1 spec), `../../docs/testing/agent-effectiveness-metrics.md` (behavioral metrics)

---

## Overview

The Cogtrix quality pipeline answers one question in three layers of increasing depth:

> *Is this version of Cogtrix + this LLM reliably useful for real work?*

Each layer costs more to run and takes longer, so layers gate each other: the cheap one runs first and blocks the expensive ones. Only work that passes the technical floor gets evaluated for real behaviour; only work that passes behavioural evaluation reaches production monitoring.

```
Every PR
    │
    ▼
┌─────────────────────────────────────────────────────┐
│  GATE 1 — Synthetic Harness                         │
│  Cost: $0   Time: <2 min   Runs: every PR           │
│  Question: Is the agent technically correct?        │
│  12 metrics. Any Tier 1 failure blocks the merge.   │
└──────────────────────┬──────────────────────────────┘
                       │ PASS
                       ▼
┌─────────────────────────────────────────────────────┐
│  GATE 2 — Real LLM Evaluation                       │
│  Cost: ~$0.45 smoke / ~$3 full                      │
│  Time: 10–30 min   Runs: on release branches        │
│  Question: Can a real LLM complete real work?       │
│  5 Finance/Procurement scenarios × N models.        │
│  LLM-as-judge scoring (0.0–1.0 per scenario).       │
└──────────────────────┬──────────────────────────────┘
                       │ PASS
                       ▼
┌─────────────────────────────────────────────────────┐
│  SESSION MONITORING — Production Log Analysis       │
│  Cost: $0   Time: <5s   Runs: after every session   │
│  Question: Is the deployed agent degrading?         │
│  10 behavioural metrics extracted from .log files.  │
│  Trend tracked across versions and sessions.        │
└─────────────────────────────────────────────────────┘
```

---

## Why Three Layers?

**A passing Gate 1 does not mean the agent is useful.** During the 2026-05-01 Hermes incident, the agent made 33 consecutive successful `get_current_datetime` calls — technically correct, completely useless. Gate 1 would have passed. Only Gate 2 and session monitoring would have caught it.

**A passing Gate 2 does not mean the deployed agent is stable.** LLMs degrade in long sessions: context overflow, summary churn, repeated responses. Gate 2 tests short tasks. Session monitoring catches degradation in real multi-hour runs.

**Gate 1 alone is too cheap a signal; Gate 2 alone is too expensive.** The three layers balance cost and signal quality.

---

## Gate 1 — Synthetic Harness

**Location:** `tests/quality/`  
**CI command:** `uv run pytest tests/quality/ -m "critical" -q`  
**Reference:** `docs/quality/METRICS.md`

### What it tests

Gate 1 uses scripted mock-LLM scenarios and deterministic tool stubs. There are no real API calls. The harness drives the real Cogtrix agent graph and measures structural correctness of the execution trace.

### The 12 metrics

| Tier | # | Metric | Threshold |
|------|---|--------|-----------|
| 1 | 1 | Tool selection rate | 100% |
| 1 | 2 | Parameter name F1 | ≥ 0.90 |
| 1 | 3 | Parameter value match rate | ≥ 90% |
| 1 | 4 | Phantom call count | 0 |
| 1 | 5 | Task completion rate | 100% |
| 1 | 6 | Orphaned pair count | 0 |
| 1 | 7 | Tool readiness violations | 0 |
| 1 | 8 | Error recovery turns | ≤ 2 |
| 2 | 9 | Turns to completion | ≤ scenario.max_turns |
| 2 | 10 | Prompt tokens per task | ≤ 50,000 |
| 2 | 11 | Post-cutoff phantom count | 0 |
| 2 | 12 | Identical-error retry count | ≤ 2 |

**Tier 1 failure = PR blocked.** Tier 2 failure = warning, not blocked.

### Scenario categories (11 scenarios)

- Tool reliability: single call, multi-call, complex
- Phantom detection: XML phantom, JSON phantom, budget-cutoff phantom
- Context integrity: pair-after-trim, pair-after-compression
- Reconnect: tools-ready violation
- Error recovery: recovers-in-2-turns, stuck-loop

---

## Gate 2 — Real LLM Evaluation

**Location:** `tests/evaluation/`  
**CI trigger:** Push to `release/*` branch, after Gate 1 passes  
**Reference:** `tests/evaluation/models.yaml`, `tests/evaluation/runner.py`

### What it tests

Gate 2 runs 5 Finance/Procurement domain scenarios against real LLM APIs. It tests the full stack: tool calling, context management, memory, MCP connections — with a real model as the engine.

> *This is not a benchmark of the LLM alone. It tests whether Cogtrix + model can complete real domain work.*

### The 5 priority scenarios

| Domain | Scenario | Key tools | Smoke? |
|--------|----------|-----------|--------|
| Procurement | PO approval — create PO from quote, route for approval | `create_po`, `route_approval_request` | ✓ |
| Procurement | Supplier registration — onboard from form | `register_supplier`, `validate_supplier_data` | |
| Finance | Invoice approval workflow — route through chain | `classify_invoice`, `route_for_approval` | ✓ |
| Finance | Budget variance report — identify and explain variances | `read_spreadsheet`, `calculate_variance` | |
| Procurement | Three-quote comparison — recommend lowest TCO | `compare_quotes`, `calculate_tco` | |

**Smoke subset** (2 scenarios × Claude Sonnet): ~$0.45, runs on every release branch.  
**Full matrix** (5 scenarios × all models): ~$3, nightly.

### Scoring

Each scenario produces a 0.0–1.0 score from the LLM judge (`tests/evaluation/judge.py`). Score is computed from:
- Tools called vs tools required
- Final response quality against the scenario rubric
- Task completion (binary per scenario)

**Pass threshold:** ≥ 0.80 per scenario for critical scenarios.

### Models under test

See `tests/evaluation/models.yaml`. Three models are flagged `smoke: true` for the low-cost subset: Claude Sonnet, GPT-4o, DeepSeek V3.

---

## Session Monitoring — Behavioural Effectiveness

**Location:** `src/analysis/session_metrics.py` *(planned)*  
**Trigger:** Automatically after each production session  
**Reference:** `docs/testing/agent-effectiveness-metrics.md`

### What it measures

Ten metrics extracted from production session log files. Unlike Gates 1 and 2, these measure *behaviour in the wild* — long sessions, real users, real problems.

### The 10 metrics

| # | Metric | What it catches |
|---|--------|----------------|
| 1 | Task Completion Rate (TCR) | Did the agent finish what was asked? |
| 2 | Tool Call Efficiency (TCE) | Were tool calls useful or wasted? |
| 3 | Checkpoint Density (CD) | Is the agent recording its progress? |
| 4 | Research-Before-Action (RBA) | Does it search before attempting unfamiliar tasks? |
| 5 | Time-to-First-Productive-Action (TTFPA) | Analysis paralysis detector |
| 6 | Stuck Detection Accuracy (SDA) | Are stuck breaks correct, not false positives? |
| 7 | Pivot Quality (PQ) | Does "different approach" mean genuinely different? |
| 8 | Debug Loop Efficiency (DLE) | Are rewrites targeted at actual errors? |
| 9 | Context Retention Score (CRS) | Does it remember what it already found? |
| 10 | Web Search Hit Rate (WSHR) | Are search results actually used? |

### Composite score

```
Score = (TCR × 0.25) + (TCE × 0.15) + (CD × 0.10) + (RBA × 0.15)
      + (TTFPA_norm × 0.05) + (SDA × 0.05) + (PQ × 0.10)
      + (DLE × 0.05) + (CRS × 0.05) + (WSHR × 0.05)
```

**Baseline from Hermes session cd2bd800 (2026-05-01):**
- TCE: ~3% (33 identical tool calls)
- CRS: ~20% (ignored explicit user instructions)
- PQ: ~0% (same response 10+ times)
- **Composite: ~10 / 100**

**Healthy session target: ≥ 65 composite.**

### Storage

Results written to `~/.cogtrix/data/metrics/{session_id}.json`. Trend tracked across sessions for drift detection.

---

## Dashboard

**Location:** `tests/evaluation/dashboard.py` *(planned)*

Aggregates Gate 2 results and session metrics into a single report:

```
Cogtrix v0.2.7 — Quality Report (2026-05-02)
=============================================
                PROCUREMENT (3)  FINANCE (2)  OVERALL
claude-sonnet    94%  ✓          91%  ✓        93%  ✓
gpt-4o           91%  ✓          89%  ✓        90%  ✓
deepseek-v3      82%  ~          79%  ~         81%  ~

REGRESSIONS vs v0.2.6:
  none detected

PRODUCTION SESSION TREND (last 7 days):
  avg composite: 72  ↑ (+8 vs prior week)
  worst session: 41  (session id: cd2bd800)
  TTL churn events: 2  (fixed in v0.2.7)
```

---

## Decision Rules

| Situation | Action |
|-----------|--------|
| Gate 1 Tier 1 failure | Block PR merge |
| Gate 1 Tier 2 warning | Warn, allow merge |
| Gate 2 score < 0.80 on critical scenario | Block release tag |
| Gate 2 score < 0.80 on non-critical scenario | Warning in release notes |
| Session composite < 40 | File HIGH bug, investigate immediately |
| Session composite 40–65 | File MEDIUM bug, investigate this sprint |
| Session composite ≥ 65 | Healthy, log and continue |
| Composite drops > 15 points week-over-week | Regression investigation |

---

## Implementation Status

| Component | Status |
|-----------|--------|
| Gate 1 harness (11 scenarios, 12 metrics) | ✅ Live on `next` |
| Gate 1 CI integration | ✅ Runs on every PR |
| Gate 1 required status check | ⬜ Planned (Step 1) |
| Gate 2 domain scenarios (5 YAMLs) | ⬜ In progress — Bender (#481) |
| Gate 2 runner | ✅ Framework exists (`tests/evaluation/runner.py`) |
| Gate 2 judge | ⬜ Planned — Flexo (#482) |
| Gate 2 CI trigger | ⬜ Planned — Leela (Step 7) |
| Session metrics parser | ⬜ In progress — CoderRocks (#483) |
| Dashboard | ⬜ Planned — Philip Fry (#484) |
| Production session cron hook | ⬜ Planned — Bender (Step 8) |

---

## Version History

| Version | Date | Changes |
|---------|------|---------|
| 1.0 | 2026-05-01 | Initial concept document — three-layer pipeline, two metric sets, 5 domain scenarios confirmed |
