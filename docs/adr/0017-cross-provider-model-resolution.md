# ADR-0017: Cross-Provider Model Resolution for `/model` Command

## Status

Proposed

## Context

When a user types `/model gpt-oss`, the switch-model handler in `cogtrix.py`
(line 3492) assigns `config.model = "gpt-oss"` and then calls `_resolve_model(config)`
(`src/config.py`, line 495). `_resolve_model` looks up `config.model` in
`config.models` — a registry of named model aliases. If `"gpt-oss"` is not a
key in that dict the function treats the string as a literal model name on the
**current** provider and sets `config._active_model = None` (line 509). The
provider never changes. On the next prompt, `create_chat_model_from_config` sends
the literal name to the current provider's API, which fails with a 404 because
the model lives on a different provider.

The `models` registry (`Config.models`) is a `dict[str, ModelConfig]`. Each
`ModelConfig` carries both a `provider` field (which references a key in
`Config.providers`) and a `model` field (the actual model name at that provider).
Therefore the registry already contains everything needed to resolve both the
provider and the model from the user's input. The problem is purely in the lookup
path: `_resolve_model` only checks alias keys, not the `model` field values inside
each `ModelConfig`.

There is also a secondary case: a user may type the raw model name that happens
to be the default model of a configured provider (e.g. `gpt-4.1-mini` set as the
`model:` field of the `openai` provider block). The current code handles this
correctly for the current provider but does not scan other providers.

### Current lookup chain inside `/model <target>`

```
target
  -> config.models[target]?  yes -> _resolve_model switches provider+model
  -> else treat as literal model on current provider
  -> next LLM call potentially fails with 404
```

### Desired lookup chain

```
target
  -> config.models[target]?  yes -> _resolve_model (no change)
  -> else scan config.models[*].model == target?
       -> single match  -> treat as if user typed the alias; switch
       -> multiple matches -> pick first and print disambiguation hint
  -> else scan config.providers[*].model == target?
       -> single match  -> switch to that provider, use its default model
       -> multiple matches -> pick first
  -> else treat as literal on current provider (existing fallback)
```

## Options Considered

### Option A — Extend `_resolve_model` in `src/config.py`

Add a secondary scan in `_resolve_model` that iterates `config.models.items()`
to find any `ModelConfig` whose `.model` field equals the requested string.

Pros: contained in one function, no new abstraction needed, existing rollback
path in `cogtrix.py` already covers failures.

Cons: `_resolve_model` is called at config load time (line 480) as well as during
live switches. The secondary scan is safe at load time but meaningless; a guard
on `config.model` not matching any alias is already present.

### Option B — Introduce `Config.find_model_entry(name)` method

Add a method to `Config` that encapsulates the full resolution chain — alias
lookup, then `model`-field scan, then provider-default scan — and returns a
`(alias | None, ModelConfig | None, provider_name | None)` triple.

The `/model` handler in `cogtrix.py` calls this method before assigning
`config.model`, so `_resolve_model` continues to handle only the alias case.

Pros: clean contract, no double responsibility in `_resolve_model`, testable
independently.

Cons: adds one new method. The triple return type is slightly awkward.

### Option C — Handle the scan entirely in the `switch_model` handler in `cogtrix.py`

Keep `_resolve_model` unchanged. In the `switch_model:` block (lines 3485-3547),
add the cross-provider scan before setting `config.model`.

Pros: zero changes to `src/config.py`.

Cons: business logic (config resolution) bleeds into the 4,300-line CLI module,
violating the existing separation. The same logic would be needed if a
programmatic switch is ever added.

## Decision

**Option B.**

`Config.find_model_entry` is the correct home for cross-provider resolution
because `Config` already owns all provider and model data. Keeping the scan
in the data layer prevents duplication and makes the logic unit-testable.
`_resolve_model` retains its existing responsibility (alias-key resolution at
load time and during live switches) without change.

## Implementation Spec

### 1. New method in `src/config.py`

Add to the `Config` class (after `get_model_config`, around line 353):

```python
def find_model_entry(self, target: str) -> tuple[str | None, "ModelConfig | None"]:
    """Resolve *target* to a (canonical_alias, ModelConfig) pair.

    Resolution order:
    1. Exact alias key match in self.models.
    2. Scan self.models values for .model == target (first match wins).
    3. Scan self.providers values for .model == target (first match wins);
       synthesise a ModelConfig on the fly.

    Returns (alias_or_None, ModelConfig_or_None).  Both fields are None
    when *target* is not found in any configured location.
    """
    # 1. Alias key
    if target in self.models:
        return target, self.models[target]

    # 2. Scan models registry by raw model name
    for alias, mc in self.models.items():
        if mc.model == target:
            return alias, mc

    # 3. Scan provider defaults
    for pname, pc in self.providers.items():
        if pc.model == target:
            return None, ModelConfig(provider=pname, model=target)

    return None, None
```

No imports required beyond what `Config` already has. `ModelConfig` is defined
in the same file.

### 2. Update `switch_model` handler in `cogtrix.py` (lines 3485-3547)

Replace the current opener:

```python
# before (lines 3491-3493)
config.model = new_model
_resolve_model(config)
```

with:

```python
# after
alias, mc = config.find_model_entry(new_model)
if mc is not None and alias != new_model:
    # Found via raw model name or provider default — inform the user
    # and rewrite the request as if they had typed the alias or the
    # provider/model pair directly.
    if console is not None:
        console.print(
            f"[dim]Resolved [bold]{new_model}[/bold] "
            f"-> provider=[bold]{mc.provider}[/bold]"
            + (f", alias=[bold]{alias}[/bold]" if alias else "")
            + "[/dim]"
        )
    else:
        print(f"Resolved {new_model} -> provider={mc.provider}" +
              (f", alias={alias}" if alias else ""))
config.model = alias if alias else new_model
_resolve_model(config)
```

The rest of the `switch_model` block (provider_config resolution, LLM creation,
system prompt rebuild, rollback on failure) is unchanged because `_resolve_model`
already handles provider and `_active_model` assignment once `config.model` is
set to the correct alias or literal.

### 3. Disambiguation when multiple matches exist

`find_model_entry` returns **the first match** by dict-insertion order for cases
2 and 3. No interactive prompt is needed because:

- `Config.models` is ordered (Python 3.7+ dicts preserve insertion order,
  reflecting the config file's declaration order).
- The disambiguation hint already printed in step 2 above tells the user which
  provider was selected.
- If the user wants the second match, they can type `/model <alias>` using the
  exact alias from `/model` (which lists all aliases).

A future improvement could print all matching aliases when more than one is
found, but that is out of scope for this change.

### 4. Provider scan in `_cmd_provider`

The `/provider` handler does not need a parallel change. Its job is to switch to
a named provider block; the model resets to that provider's default via the
existing `provider_config.get_model()` call. Cross-provider scanning is a
concern of the model command only.

### 5. `_resolve_model` is unchanged

`_resolve_model(config)` is called after `config.model` is already set to the
correct alias or raw name by the new code path, so its behaviour is identical to
what happens today for a direct alias match.

## Consequences

**Positive:**
- Users can type a raw model name visible in `/provider` output or in `models:`
  config entries; the system will find it regardless of which provider it lives on.
- No new module or abstraction is introduced — one method and a few lines in the
  handler.
- Fully covered by the existing snapshot/rollback in `cogtrix.py`; on `find_model_entry`
  returning a bad provider name that fails LLM creation the rollback path is unchanged.
- The method is pure (no side effects on `Config`) and is straightforward to unit-test.

**Negative / Risks:**
- If two providers both set `model: gpt-oss` in their `ProviderConfig`, the first
  match silently wins. This is a documentation gap rather than a correctness risk
  because model names are assumed unique across providers in practice.
- The method adds an O(n) scan over `config.models` and `config.providers` on every
  `/model` switch. Both collections are tiny (typically < 20 entries) so the cost
  is negligible.
