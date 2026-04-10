# Bug Fix: Checkpoint Tool Not Available to Agent

## Root Cause

The `checkpoint` tool is created dynamically inside `build_agent_graph()` but it's not properly registered in the tool pipeline in `cogtrix.py`. This means:

1. The checkpoint tool file (`src/tools/checkpoint.py`) exists but doesn't export `TOOL_CONFIG`
2. It's only created inside `build_agent_graph()` at line 736
3. When tools are wrapped with safety interceptors in `cogtrix.py` lines 5498-5512, the checkpoint tool (if present in `active_tools_list`) may be missing
4. The agent sees the checkpoint tool but it's not properly configured, so it fails with "Model tried to call unavailable tool"

## Solution

The checkpoint tool should be created at the same stage in `cogtrix.py` where other tools are loaded and wrapped, not inside `build_agent_graph()`.

### Steps to Fix

**Option 1 (Recommended): Move checkpoint tool creation to cogtrix.py**

Move the checkpoint tool creation logic from `graph.py` to `cogtrix.py`, similar to how other tools are created.

**Changes needed:**

1. In `cogtrix.py`, around line 5498 where tools are wrapped, add checkpoint tool creation
2. Remove checkpoint tool creation from `graph.py` (or make it optional)

**Option 2: Keep dynamic injection but ensure proper wrapping**

Keep checkpoint in `graph.py` but ensure it gets wrapped with safety interceptors.

### Implementation (Option 1 - Recommended)

In `cogtrix.py`, after line 5497 (before wrapping tools with safety), add:

```python
# Add checkpoint tool if not already present
from src.tools.checkpoint import CheckpointStore, create_checkpoint_tool

# Create checkpoint store and tool at CLI level
_checkpoint_store: CheckpointStore = CheckpointStore()
_checkpoint_tool = create_checkpoint_tool(_checkpoint_store)
if _checkpoint_tool is not None:
    tools.append(_checkpoint_tool)
```

And pass `_checkpoint_store` to the graph so it can read/write checkpoints:

```python
# In the make_graph() call, pass checkpoint_store
graph = build_agent_graph(
    ...
    checkpoint_store=_checkpoint_store,  # NEW PARAMETER
)
```

Then in `graph.py`, use the passed checkpoint_store instead of creating a new one.

## Files to Modify

1. `cogtrix.py` - Add checkpoint tool creation and passing to graph
2. `src/orchestration/graph.py` - Accept checkpoint_store as parameter and use it
3. `src/orchestration/run_config.py` - Add checkpoint_store field to AgentRunConfig
