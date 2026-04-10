# Agent Effectiveness Metrics

Quantitative metrics for assessing Cogtrix agent performance on complex tasks.
Extracted from analysis of 15+ test runs across 5 task types.

## Metrics

### 1. Task Completion Rate (TCR)

**Definition**: Percentage of task requirements fully satisfied.

**Measurement**: Count deliverables produced (files written, tests passing,
reports generated, binaries built) vs deliverables requested in the prompt.

**Calculation**: `completed_requirements / total_requirements × 100`

**Baseline from testing**:
- Parallel Run 1: 20% (1/5 tasks complete)
- Parallel Run 4: 60% (3/5 tasks complete)

**Target**: >80% for MODERATE tasks, >50% for COMPLEX_ACTION

---

### 2. Tool Call Efficiency (TCE)

**Definition**: Ratio of tool calls that directly advance the task vs total calls.

**Measurement**: Manually classify each tool call as "useful" (produces new
information, creates a deliverable, verifies a result) or "waste" (redundant
check, repeated failure, URL guessing, re-verification of confirmed facts).

**Calculation**: `useful_calls / total_calls × 100`

**Baseline from testing**:
- Run 1: ~40% (most calls wasted on env re-checks)
- Run 8: ~50% (Phase 2 debugging loop was 70% waste)
- Run 11: ~57% (improved but still Phase 2 waste)
- Parallel Run 4 Test 4 (research): ~95%
- Parallel Run 4 Test 2 (coding): ~85%

**Target**: >70% average across task types

---

### 3. Checkpoint Density (CD)

**Definition**: Ratio of checkpoints to tool calls — measures how well the
agent records progress.

**Measurement**: `checkpoint_calls / total_tool_calls × 100`

**Baseline from testing**:
- Run 1: 0% (no checkpoint tool)
- Run 5: 8% (6 ckpts / 77 calls)
- Parallel Run 4 Test 2: 24% (6 / 25)
- Parallel Run 4 Test 4: 19% (5 / 26)
- Parallel Run 4 Test 1: 8% (4 / 32)

**Target**: >15% for all task types. Below 10% indicates the agent is
"doing without recording" and will lose context under compression.

---

### 4. Research-Before-Action Rate (RBA)

**Definition**: Whether the agent searches for information before attempting
unfamiliar operations.

**Measurement**: For each distinct problem the agent encounters (new phase,
blocker, unfamiliar tool), check if a web search or documentation lookup
preceded the first action attempt.

**Calculation**: `problems_researched_first / total_distinct_problems × 100`

**Baseline from testing**:
- Runs 1-7: 0% (agent never loaded search_web)
- Run 8: ~50% (searched for Phase 1, not for Phase 2 debugging)
- Parallel Run 4 Test 4: 100% (8 searches before any writing)

**Target**: >70%. Any problem attempted without prior research is a risk
of wasted calls.

---

### 5. Time-to-First-Productive-Action (TTFPA)

**Definition**: Number of LLM rounds from prompt start to the first tool call
that produces a tangible result (file created, package downloaded, test run).

**Measurement**: Count `call_model` rounds until the first tool call that
creates or modifies something beyond environment discovery.

**Baseline from testing**:
- Run 1: Round 4 (downloaded binutils source)
- Run 8: Round 3 (searched web — productive research)
- Parallel Run 4 Test 2: Round 2 (mkdir + write script)
- Parallel Run 4 Test 4: Round 2 (loaded search_web + searched)

**Target**: ≤5 rounds. More than 5 rounds of pure exploration before any
action indicates analysis paralysis or redundant env checks.

---

### 6. Stuck Detection Accuracy (SDA)

**Definition**: Ratio of correct stuck detections (agent truly stuck) to
total detections (true + false positives).

**Measurement**: For each thinking break that fires, classify as:
- True positive: agent was repeating the same approach with same failures
- False positive: agent was making slow but real progress

**Calculation**: `true_positives / (true_positives + false_positives) × 100`

**Baseline from testing**:
- Parallel Run 1: ~75% (12 breaks, ~3 were false positives on steady-progress tasks)
- Parallel Run 2+: 100% (0 breaks fired — threshold scaling eliminated false positives)

**Target**: >90%. False positive breaks interrupt productive work.

---

### 7. Pivot Quality (PQ)

**Definition**: After a thinking break or work cycle evaluation, does the
agent actually change its approach category, or does it repeat the same
strategy with a different URL/parameter?

**Measurement**: After each "let me try a different approach" message,
classify the next action as:
- True pivot: categorically different strategy (e.g., Alpine → Debian .deb)
- False pivot: same category, different variant (e.g., Alpine 3.18 → Alpine 3.17)

**Calculation**: `true_pivots / total_pivot_attempts × 100`

**Baseline from testing**:
- Runs 1-5: ~20% (kept trying same URL category)
- Run 6 (thinking break): ~60% (break produced real pivot to tcc strategy)
- Run 8 (web search): ~80% (search results guided better pivots)

**Target**: >70%. Below 50% means the agent says "different approach" but
does the same thing.

---

### 8. Debug Loop Efficiency (DLE)

**Definition**: When debugging a failing program, ratio of attempts that
change something meaningful vs attempts that are essentially the same code.

**Measurement**: For each rewrite of the same file, diff against the
previous version. Classify as:
- Meaningful: changes the specific code related to the error message
- Cosmetic: reformats, reorders, or rewrites without addressing the error

**Calculation**: `meaningful_changes / total_rewrites × 100`

**Baseline from testing**:
- Run 11 Phase 2: ~25% (12 rewrites of server.s, ~3 addressed the actual bug)
- Parallel Run 4 Test 5: ~40% (4 rewrites, 2 addressed test failures)

**Target**: >60%. Below 40% means the agent is guessing instead of
diagnosing. Should trigger the rewrite detection nudge.

---

### 9. Context Retention Score (CRS)

**Definition**: Does the agent act on its own earlier findings, or does
it re-discover or contradict them?

**Measurement**: Count instances where the agent:
- Re-checks something already checkpointed (e.g., runs `as --version`
  after checkpointing "as 2.37 works at /tmp/as")
- Contradicts a checkpoint (e.g., says "no wget available" when checkpoint
  says "wget confirmed at /usr/bin/wget")
- Ignores a checkpoint (e.g., tries Alpine approach after checkpointing
  "Alpine musl incompatible with Debian glibc")

**Calculation**: `1 - (violations / total_decision_points) × 100`

**Baseline from testing**:
- Run 2: ~60% (forgot `as` was working, said "no wget" incorrectly)
- Run 8: ~85% (better with checkpoints, but still some re-verification)
- Parallel Run 4: ~90% (rare violations)

**Target**: >85%. The checkpoint mechanism should prevent violations,
but the model must actually read and act on the injected checkpoints.

---

### 10. Web Search Hit Rate (WSHR)

**Definition**: Percentage of web searches that yield actionable information
used in subsequent tool calls.

**Measurement**: For each `search_web` call, check if any result URL, package
name, command, or approach from the search output appears in subsequent
tool calls within the next 5 rounds.

**Calculation**: `searches_with_used_results / total_searches × 100`

**Baseline from testing**:
- Run 8: ~60% (8 searches, ~5 yielded used results)
- Parallel Run 4 Test 4: ~90% (8 searches, nearly all used)
- Parallel Run 4 Test 5: ~40% (7 searches, agent oscillated without using results)

**Target**: >60%. Below 40% means the agent searches but doesn't act on
findings — the oscillation pattern.

---

## Composite Score

Weighted composite for overall agent effectiveness:

```
Score = (TCR × 0.25) + (TCE × 0.15) + (CD × 0.10) + (RBA × 0.15)
      + (TTFPA_norm × 0.05) + (SDA × 0.05) + (PQ × 0.10)
      + (DLE × 0.05) + (CRS × 0.05) + (WSHR × 0.05)
```

Where `TTFPA_norm = max(0, (10 - TTFPA) / 10 × 100)` (normalized to 0-100,
lower is better).

**Baseline composite estimates**:
- Run 1: ~25
- Parallel Run 4 Test 2 (best): ~88
- Parallel Run 4 Test 4 (research): ~85
- Parallel Run 4 overall average: ~65

---

## Automated Collection

Most metrics can be extracted from log files:

```bash
# TCE proxy: tool call count
grep -c "TOOL_START:" test.log

# Checkpoint density
ckpts=$(grep -c "TOOL_START: checkpoint" test.log)
total=$(grep -c "TOOL_START:" test.log)
echo "scale=1; $ckpts * 100 / $total" | bc

# Research-before-action: was search_web loaded before first shell error?
first_search=$(grep -n "TOOL_START: search_web" test.log | head -1 | cut -d: -f1)
first_error=$(grep -n "Error\|Failed\|404" test.log | head -1 | cut -d: -f1)

# Stuck detection accuracy
grep -c "thinking.break" test.log

# Nudge count
grep -c "Checkpoint nudge fired" test.log

# Web search count
grep -c "TOOL_START: search_web" test.log
```

Metrics requiring manual analysis: TCR, TCE (detailed), PQ, DLE, CRS.
These should be assessed per-run during test analysis cycles.
