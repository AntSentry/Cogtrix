def apply_tool_preset(
    registry: ToolRegistry,
    mode: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    \"\"\"Split a full registry into *active* and *available* tools.

    Args:
        registry: Full tool registry with all tools loaded.
        mode: Memory mode name (e.g. 'reasoning', 'code', 'conversation').

    Returns:
        (active_tools, available_tools) — both are {name: tool} dicts.
    \"\"\"
    from src.registry import LazyToolProxy

    preset = TOOL_PRESETS.get(mode, set())

    active: dict[str, Any] = {}
    available: dict[str, Any] = {}
    for name, tool in registry.tools.items():
        if name in preset:
            if isinstance(tool, LazyToolProxy):
                tool = tool._resolve()
                if tool is None:
                    continue
            active[name] = tool
        else:
            available[name] = tool
    return active, available