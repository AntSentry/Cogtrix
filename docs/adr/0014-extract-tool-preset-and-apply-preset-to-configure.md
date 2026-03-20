# ADR 0014 — Extract TOOL_PRESETS and _apply_tool_preset from cogtrix.py into src/tools/configure.py

- **Status:** Implemented
- **Date:** 2026-02-26
- **Deciders:** Architect
- **Relates to:** Module responsibility, cogtrix.py size reduction, missing abstraction

---

## Context

`cogtrix.py` lines 2220–2263 define two items that belong to the tool
configuration layer, not the CLI entry point:

```python
# cogtrix.py line 2220
TOOL_PRESETS: dict[str, set[str]] = {
    "reasoning": set(),
    "code": set(),
    "conversation": set(),
}

# cogtrix.py line 2236
def _apply_tool_preset(
    registry: ToolRegistry,
    mode: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    ...
```

`TOOL_PRESETS` maps memory mode names to the set of tool names that should be
pre-loaded into the agent's active set for that mode. `_apply_tool_preset`
uses this mapping to split a full registry into `(active, available)` dicts.

### Why these belong in `src/tools/configure.py`

`src/tools/configure.py` already owns:
- `load_tools()` — loads tools from the registry
- `build_tool_catalog()` — builds the {name: description} catalog
- `create_request_tools_tool()` — creates the meta-tool with the catalog
- `filter_unconfigured_tools()` — removes tools with missing API keys
- All `configure_*` functions — wire runtime config into tool modules

The `TOOL_PRESETS` constant and `_apply_tool_preset` function are a natural
extension of this responsibility: they determine which tools are active vs.
on-demand based on the memory mode. Keeping them in `cogtrix.py` means:

1. The tool configuration logic is split across two files with no obvious
   boundary.
2. Any other code that needs to know what tools are preset for a mode (e.g.
   the `SessionOrchestrator` proposed in ADR 0012, the assistant service,
   or future tests) must either import from `cogtrix.py` (reverse dependency)
   or duplicate the constant.
3. `TOOL_PRESETS` is referenced six times in `cogtrix.py` alone, and also
   transitively relevant to `src/orchestration/phases.py` (which uses preset
   names to identify protected tools).

### Current coupling

`cogtrix.py` creates a backward-compat alias:

```python
# cogtrix.py line 2263
_create_request_tools_tool = create_request_tools_tool
```

This alias was created when `create_request_tools_tool` was moved from
`cogtrix.py` to `src/tools/configure.py`. The pattern should be repeated for
`TOOL_PRESETS` and `_apply_tool_preset`.

---

## Decision

Move `TOOL_PRESETS` and `_apply_tool_preset` to `src/tools/configure.py`.

In `cogtrix.py`, replace the definitions with imports and backward-compat
aliases:

```python
from src.tools.configure import TOOL_PRESETS, apply_tool_preset as _apply_tool_preset
```

Note: `_apply_tool_preset` is renamed to `apply_tool_preset` (public name,
no leading underscore) in `configure.py` since it is now a public API of
that module.

All six `TOOL_PRESETS.get(...)` call sites in `cogtrix.py` remain unchanged
(they use the imported name).

---

## Consequences

### Positive

- `src/tools/configure.py` becomes the single authoritative location for all
  tool configuration logic including the active/on-demand split.
- `TOOL_PRESETS` is importable from a stable `src/` path, enabling future
  callers (assistant service, `SessionOrchestrator`, tests) to access it
  without touching `cogtrix.py`.
- The existing backward-compat alias pattern (`_create_request_tools_tool`,
  `_compute_tool_output_cap`) is applied consistently.
- `cogtrix.py` loses ~30 lines.

### Negative / Risks

- Any external code that imports `TOOL_PRESETS` directly from `cogtrix`
  (none found by grep) would need updating. Low risk.
- `apply_tool_preset` in `configure.py` takes a `ToolRegistry` parameter,
  giving `configure.py` a dependency on `src/registry.py`. This dependency
  already exists indirectly (via `load_tools` returning a `ToolRegistry`).
  No new coupling is introduced.

---

## Files to Change

| File | Change |
|---|---|
| `src/tools/configure.py` | Add `TOOL_PRESETS` constant and `apply_tool_preset()` function (moved from `cogtrix.py`); make both public |
| `cogtrix.py` | Replace definitions with `from src.tools.configure import TOOL_PRESETS, apply_tool_preset as _apply_tool_preset`; remove the ~30 lines of definition code |
