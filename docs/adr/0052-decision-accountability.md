# ADR-0052: Decision Accountability and Counter-Argumentation

**Status:** Accepted  
**Date:** 2026-04-12  
**Implemented:** 2026-04-24  
**Authors:** opencode  
**Related Documents:**
- `.idea/cr2-reflect.txt`: Core dialogue describing the need for explicit decision accountability
- `.idea/cr2-reflect/cr2-reflect-implementation-plan.md`: Detailed implementation plan

---

## Context

The current Cogtrix system has a critical gap: it lacks **explicit decision accountability**. While the system can reason, act, chain tools, and produce results, it doesn't provide a structured justification layer that can be independently audited.

**Current behavior:**
- Reasons → Acts → Chains tools → Produces result

**Missing piece:**
- What assumptions were made?
- What evidence supports each step?
- What alternatives were rejected?
- Where uncertainty exists?

**Critical risk:**
Once the system can edit files, run shell commands, or commit code, it needs "traceable reasoning" - not just chain of thought, but explicit counter-argumentation and decision justification.

The system currently implements Tree-of-Thought with Chain-of-Thought Reflection (Plan → Execute → Observe → Reflect → Revise → Retry) in `deep_think.py`, but this doesn't address the need for explicit counter-argumentation and decision justification before acting.

---

## Decision

Implement a **decision accountability and counter-argumentation** framework that:

1. Generates plans with explicit assumptions and evidence
2. Generates counter-plans ("why this might be wrong")
3. Compares plan vs counter-plan
4. Reports uncertainty signals for low-confidence decisions
5. Only proceeds when confidence is high and flaws are addressed

---

## Implementation Details

### Core Components

#### 1. PlanGenerator (`src/orchestration/reflection_delegate.py`)

```python
@dataclass
class PlanGenerator:
    """Generate plans with explicit assumptions and evidence."""
    
    def generate_plan(self, task: str, context: str = "") -> PlanSnapshot:
        """Generate a plan with explicit assumptions and evidence."""
    
    def _extract_assumptions(self, plan: str) -> list[str]:
        """Extract assumptions from plan."""
    
    def _extract_evidence(self, plan: str, context: str) -> list[str]:
        """Extract evidence supporting the plan."""
    
    def _calculate_confidence(self, plan: str, assumptions: list[str], evidence: list[str]) -> float:
        """Calculate confidence in the plan."""
```

#### 2. CounterPlanEvaluator (`src/orchestration/reflection_delegate.py`)

```python
@dataclass
class CounterPlanEvaluator:
    """Evaluate plans by generating counter-arguments."""
    
    def evaluate_plan(self, plan: PlanSnapshot, task: str) -> dict:
        """Generate counter-plan and evaluate original plan."""
    
    def _generate_counter_plan(self, plan: PlanSnapshot, task: str) -> str:
        """Generate counter-plan asking 'why this might be wrong'."""
    
    def _identify_flaws(self, plan: PlanSnapshot, counter_plan: str) -> list[str]:
        """Identify flaws in the original plan."""
    
    def _calculate_confidence_adjustment(self, flaws: list[str]) -> float:
        """Calculate confidence adjustment based on flaws."""
```

#### 3. Configuration (`src/config.py`)

```python
decision_accountability: dict = Field(
    default_factory=lambda: {
        "enabled": True,
        "min_confidence_threshold": 7.0,
        "require_counter_plan": True,
        "report_uncertainty": True
    },
    description="Decision accountability and counter-argumentation settings"
)
```

---

## Files That Can Be Changed

| File | Change Type | Description |
|------|-------------|-------------|
| `src/orchestration/reflection_delegate.py` | NEW | Core infrastructure for plan generation and counter-argumentation |
| `src/orchestration/graph.py` | MODIFIED | Integrate self-debate before acting |
| `src/orchestration/phases.py` | MODIFIED | Add counter-argumentation prompts |
| `src/orchestration/intent.py` | MODIFIED | Detect decision points requiring counter-argumentation |
| `src/agent/core.py` | MODIFIED | Update agent prompts with counter-argumentation instructions |
| `src/config.py` | MODIFIED | Add decision accountability configuration options |
| `src/tools/*.py` | MODIFIED | Update tool execution to include decision justification |

---

## Files That Should NOT Be Changed

| File | Reason |
|------|--------|
| `cogtrix.py` | Only config loading changes |
| `src/orchestration/session_state.py` | State management unrelated |
| `src/orchestration/runner.py` | Execution flow unchanged |
| `src/orchestration/compression.py` | Not related to reflection logic |
| `src/api/*.py` | API contract stays the same |
| `src/memory/*.py` | Memory system unchanged |

---

## Testing Strategy

### Test File: `tests/reflection/test_decision_accountability.py`

**Test Categories:**
- Plan generation tests (4 tests)
- Counter-plan evaluation tests (6 tests)
- Integration tests (2 tests)
- Edge case tests (3 tests)

**Key Test Cases:**
- `test_plan_generation_with_assumptions`: Verify plans include assumptions
- `test_counter_plan_generation`: Verify counter-plan is generated
- `test_flaw_identification`: Verify flaws are correctly identified
- `test_should_proceed_logic`: Verify decision logic is correct

---

## Milestones and Tasks

### Milestone 1: Core Infrastructure (Week 1)
- [x] Create `src/orchestration/reflection_delegate.py`
- [x] Implement PlanGenerator with assumption extraction
- [x] Implement CounterPlanEvaluator with counter-argumentation
- [x] Unit tests for infrastructure (10+ tests)

### Milestone 2: Agent Integration (Week 2)
- [x] Update agent system prompts with counter-argumentation instructions
- [x] Integrate self-debate into graph.py before acting
- [x] Add decision justification to output extraction
- [x] Integration tests (6+ tests)

### Milestone 3: Configuration (Week 3)
- [x] Add configuration options to Config
- [x] Create experiment harness for A/B testing
- [x] Run internal benchmarks on sample queries
- [x] Finalize uncertainty reporting format

### Milestone 4: Documentation and Rollout (Week 4)
- [x] Update user-facing documentation
- [x] Create migration guide for existing workflows
- [x] Deploy to staging environment
- [x] User testing and feedback collection
- [x] Production rollout

---

## Success Criteria

- Plan generation correctly identifies assumptions and evidence
- Counter-plan generation identifies flaws in original plan
- Decision justification reports uncertainty for low-confidence decisions
- Agent only proceeds when confidence is high and flaws are addressed
- No regression in simple query performance
- All existing tests pass

---

## Performance Considerations

- Self-debate adds minimal overhead (<10% latency expected)
- All features behind opt-in configuration
- Efficient data structures for plan tracking

---

## Implementation

| Component | File |
|-----------|------|
| Core infrastructure (M1) | `src/orchestration/reflection_delegate.py` |
| System prompt constant | `ACCOUNTABILITY_PROMPT` in `reflection_delegate.py` |
| Uncertainty note prefix | `UNCERTAINTY_NOTE_PREFIX` in `reflection_delegate.py` |
| System prompt injection (M2) | `src/agent/core.py` — `build_system_prompt(..., decision_accountability_prompt=)` |
| Post-response parsing (M2) | `src/orchestration/graph.py` — `call_model` closure |
| Configuration fields (M3) | `src/config.py` — `decision_accountability_enabled`, `_min_confidence`, `_require_counter_plan`, `_report_uncertainty` |
| YAML parsing (M3) | `src/config.py` — `_apply_config_file()`, `decision_accountability` section |
| AgentRunConfig fields (M3) | `src/orchestration/run_config.py` |
| CLI wiring (M3) | `cogtrix.py` — all `build_system_prompt` callsites + main `run_agent` call |
| API wiring (M3) | `src/api/session_bridge.py` — `_build_run_config()` |
| Unit tests | `tests/reflection/test_decision_accountability.py` (48 tests) |
| Integration tests | `tests/test_adr0052_integration.py` (23 tests) |
| User documentation (M4) | `docs/CONFIGURATION.md` — Decision Accountability section |

---

## Related ADRs

- ADR-0051: Research/Web-Search Strategy Improvement (complements decision accountability)
- ADR-0050: Task Complexity Awareness (complements decision accountability)
- ADR-0048: Workflow System (decision accountability fits into workflow)
