# ADR-0051: Research/Web-Search Strategy Improvement

**Status:** Proposed  
**Date:** 2026-04-11  
**Authors:** opencode  
**Related Documents:**
- `.idea/cr-search.txt`: Core idea description
- `.idea/cr-search-implementation-plan.md`: Detailed implementation plan
- `.idea/research-implementation-plan.md`: Existing implementation plan

---

## Context

The current research strategy has a critical flaw: it treats repeated claims from multiple sources as independent evidence, even when those sources trace back to the same origin. This creates a "everything agrees, so it must be true" trap where:

- 5 sources say X, but 4 trace back to the same origin → weak support
- No explicit search for disconfirming evidence
- No uncertainty signals in final responses

**Required behavior:**
- Track source uniqueness by domain(origin)
- Require explicit contradiction search in research workflows
- Report uncertainty in agent responses
- Adjust confidence scoring based on source diversity metrics

---

## Decision

Implement a **source diversity + contradiction pressure** framework that:

1. Tracks source uniqueness by domain(origin)
2. Requires explicit contradiction search in research workflows
3. Reports uncertainty in agent responses
4. Adjusts confidence scoring based on source diversity metrics

---

## Implementation Details

### Core Components

#### 1. SourceTracker (`src/orchestration/research_delegate.py`)

```python
class SourceTracker:
    """Track source diversity and origin relationships."""
    
    def add_source(self, source_id: str, url: str, content: str) -> None:
        """Add a source and extract domain/origin information."""
    
    def diversity_score(self) -> float:
        """Calculate source diversity score (0.0 to 1.0)."""
    
    def dominant_origin_ratio(self) -> float:
        """Calculate ratio of dominant origin to total sources."""
    
    def get_unique_origins(self) -> list[str]:
        """Get list of unique origins."""
```

#### 2. ContradictionDetector (`src/orchestration/research_delegate.py`)

```python
class ContradictionDetector:
    """Detect contradictions and lack of independent confirmation."""
    
    def check_for_disagreement(self, claims: list[str], sources: list[SourceSnapshot]) -> list[str]:
        """Check for claims lacking independent confirmation."""
    
    def get_confidence_score(self) -> float:
        """Calculate overall confidence based on source diversity."""
```

#### 3. Web Search Enhancement (`src/tools/web_search.py`)

Add domain/origin extraction to search results:
- Extract domain from URLs
- Preserve origin information through the pipeline
- Include domain metadata in search results

#### 4. Configuration (`src/config.py`)

```python
research_diversity: dict = Field(
    default_factory=lambda: {
        "enabled": True,
        "min_diversity_threshold": 0.5,
        "max_dominant_origin_ratio": 0.7,
        "require_contradiction_search": True
    },
    description="Source diversity tracking and contradiction detection settings"
)
```

---

## Files That Can Be Changed

| File | Change Type | Description |
|------|-------------|-------------|
| `src/orchestration/research_delegate.py` | NEW | Core infrastructure for source tracking and contradiction detection |
| `src/orchestration/phases.py` | MODIFIED | Integrate diversity checks into research delegate |
| `src/orchestration/graph.py` | MODIFIED | Update output synthesis with uncertainty scoring |
| `src/orchestration/intent.py` | MODIFIED | Detect diverse research needs |
| `src/agent/core.py` | MODIFIED | Update research agent prompts with diversity instructions |
| `src/config.py` | MODIFIED | Add research diversity configuration options |
| `src/tools/web_search.py` | MODIFIED | Extract domain/origin metadata from search results |

---

## Files That Should NOT Be Changed

| File | Reason |
|------|--------|
| `cogtrix.py` | Only config loading changes, no research logic |
| `src/orchestration/session_state.py` | State management unrelated to research logic |
| `src/orchestration/runner.py` | Execution flow unchanged |
| `src/orchestration/compression.py` | Not related to research logic |
| `src/api/*.py` | API contract stays the same |
| `src/memory/*.py` | Memory system unchanged |

---

## Testing Strategy

### Test File: `tests/research/test_diversity.py`

**Test Categories:**
- Source extraction tests (8 tests)
- Diversity calculation tests (12 tests)
- Contradiction detection tests (10 tests)
- Integration tests (6 tests)
- Edge case tests (5 tests)

**Key Test Cases:**
- `test_single_domain_dominance`: Verify low diversity score for same-origin sources
- `test_multiple_domains_high_score`: Verify high diversity score for different-origin sources
- `test_conflict_detection`: Verify contradiction detection for conflicting claims
- `test_diversity_influences_final_scores`: Verify diversity metrics affect confidence scores

---

## Milestones and Tasks

### Milestone 1: Core Infrastructure (Week 1)
- [ ] Create `src/orchestration/research_delegate.py`
- [ ] Implement SourceTracker with domain extraction
- [ ] Implement ContradictionDetector with claim analysis
- [ ] Unit tests for infrastructure (10+ tests)

### Milestone 2: Agent Integration (Week 2)
- [ ] Update research agent prompts with divergence instructions
- [ ] Integrate diversity tracking into phases.py research phases
- [ ] Add diversity scoring to turn output extraction
- [ ] Integration tests (6+ tests)

### Milestone 3: Configuration (Week 3)
- [ ] Add configuration options to Config
- [ ] Create experiment harness for A/B testing
- [ ] Run internal benchmarks on sample queries
- [ ] Finalize uncertainty reporting format

### Milestone 4: Documentation and Rollout (Week 4)
- [ ] Update user-facing documentation
- [ ] Create migration guide for existing workflows
- [ ] Deploy to staging environment
- [ ] User testing and feedback collection
- [ ] Production rollout

---

## Success Criteria

- Diversity score correctly identifies non-independent sources
- Contradiction search identifies claims lacking independent support
- Agent responses include uncertainty language when appropriate
- No regression in simple query performance
- All existing tests pass

---

## Performance Considerations

- Diversity tracking adds minimal overhead (<5% latency)
- All new features behind opt-in configuration
- Efficient data structures for source tracking

---

## Related ADRs

- ADR-0048: Workflow system (research delegation structure)
- ADR-0050: Task complexity awareness (complements diversity tracking)
- ADR-0035: Performance audit (latency budget considerations)
