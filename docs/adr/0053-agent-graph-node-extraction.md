# ADR-0053: Extract `build_agent_graph()` Node Logic Into Testable Orchestration Modules

**Status:** Proposed  
**Date:** 2026-05-01  
**Authors:** Flexo Rodriguez  
**Related Issue:** #224  
**Related Documents:**
- `docs/adr/0047-architecture-review-round-5-march-2026.md`
- `docs/adr/0038-deferred-round4-final-batch-march-2026.md`

## Context

`src/orchestration/graph.py` currently builds the agent runtime through one large `build_agent_graph()` function that defines multiple inner closures and mutates shared state captured from the outer scope. The current shape makes it difficult to test behavior in isolation, reason about state flow, or evolve orchestration logic without touching a large monolithic file.

The issue is not just size. The runtime currently mixes several concerns in one closure-heavy function:

- model invocation and tool binding
- tool dispatch and retry handling
- phantom/fabrication recovery paths
- context compression and cache management
- per-run state mutation through captured mutable containers

Prior architecture reviews already identified this as a long-term refactor candidate rather than a one-line cleanup.

## Decision

Refactor the orchestration graph in phases so that the runtime nodes become independently testable modules and the graph assembly function becomes a thin composition layer.

The intended target shape is:

- `src/orchestration/nodes/call_model.py`
- `src/orchestration/nodes/process_tools.py`
- `src/orchestration/nodes/recovery.py`
- `src/orchestration/nodes/context.py` or similar for shared helpers/state shaping

`build_agent_graph()` should retain only graph assembly, wiring, and compatibility shims while runtime state is passed through explicit state objects or config fields instead of closure capture wherever practical.

## Consequences

### Positive

- Node behavior can be unit tested without building the full graph.
- Shared runtime state becomes explicit instead of hidden in closure locals.
- The orchestration layer becomes easier to review, reason about, and extend.
- Future fixes to tool execution, recovery, or compression should touch smaller modules.

### Negative

- The refactor is larger than a pure bug fix and needs phased rollout.
- Short-term compatibility helpers may be required while existing call sites still expect the current `build_agent_graph()` shape.
- The extraction will require targeted regression tests around graph behavior and node state flow.

### Neutral / Operational

- Existing behavior must be preserved while extracting modules.
- The work should stay behind `next` until the node extraction is stable and tested.

## Scope for the First Phase

The first phase should extract the purest helpers and the least entangled recovery logic before touching the higher-risk tool execution path.

Recommended order:

1. Extract recovery helpers with no direct tool execution side effects.
2. Extract small pure helper functions that are currently nested in `build_agent_graph()`.
3. Move the node wiring into separate module-level functions.
4. Reduce closure capture by introducing explicit runtime context/state carriers.
5. Add or move tests so each node can be validated independently.

## Rejected Alternatives

### Keep the current monolith and add more tests

This improves confidence but does not remove the coupling, hidden state, or refactor fragility.

### Break the file into tiny modules immediately without a plan

This risks churn, import cycles, and accidental behavior changes because the closure state is currently doing real work.

## Follow-Up

Once this ADR is accepted, the implementation should proceed in small steps with regression tests around each extracted node and around the graph assembly path that remains in `src/orchestration/graph.py`.
