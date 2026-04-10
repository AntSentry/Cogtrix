# ADR 0013 — Extract Version Constants from cogtrix.py Entry Point

- **Status:** Implemented
- **Date:** 2026-02-26
- **Deciders:** Architect
- **Relates to:** Reverse dependency, banner coupling, module responsibility

---

## Context

`src/cli/banner.py` line 28 contains:

```python
def _get_version_info() -> tuple[str, str]:
    from cogtrix import __copyright__, __version__
    return __version__, __copyright__
```

This is a **reverse dependency**: a library module inside `src/cli/` imports
`__version__` and `__copyright__` from `cogtrix.py`, the top-level entry-point
script. The import is deferred inside a function to avoid circular imports at
module load time, but the structural violation exists regardless.

### Why this is a problem

`cogtrix.py` is the interactive REPL entry point. It is not a library. When
`src/cli/banner.py` calls `_get_version_info()`, Python evaluates the `cogtrix`
module's top level if it has not already been imported. The top level includes:

- Creating `_session = SessionState()` (module-level singleton)
- Creating `_rich_ui = _RichConfirmationUI()` (terminal UI singleton)
- Importing and initializing the `_spinner` from `src/ui/spinner`
- Importing all of `src/orchestration/`, `src/tools/configure`, etc.
- All slash command imports and registration

For the banner display use case (showing version in the startup panel), none of
this initialization should be required. The version string is a static constant.

### Broader pattern

A comment at `src/setup_wizard.py` line 47 reads:

```python
# Duplicate the color-support logic from cogtrix.py because importing
# from there would create a circular dependency.
```

This documents a second case where `cogtrix.py` holds information that `src/`
modules need, but importing from `cogtrix.py` is avoided due to the circular
import risk. The workaround is code duplication. This confirms a systematic
structural problem: constants and utilities that belong to the project metadata
layer are stranded in the entry-point script.

### Related note on ADR 0010

ADR 0010 addresses `src/assistant/handler.py` importing `run_agent` from
`cogtrix`. This ADR addresses a different but same-category violation in
`src/cli/banner.py` importing `__version__` and `__copyright__` from `cogtrix`.
Both are fixed by the same architectural principle: nothing in `src/` should
import from `cogtrix.py`.

---

## Options Considered

### Option A — Create `src/_version.py` with version constants

```python
# src/_version.py
__version__ = "0.1.4"   # x-release-please-version
__copyright__ = "Copyright (c) 2025 Cogtrix contributors"
```

`cogtrix.py` imports from there:

```python
from src._version import __version__, __copyright__
```

`src/cli/banner.py` also imports from there:

```python
from src._version import __version__, __copyright__
```

`src/setup_wizard.py` can import color helpers from `src/cli/args.py` (which
already exports `color_enabled`) instead of duplicating the logic.

**Advantage:** single source of truth; no reverse dependency; no evaluation of
`cogtrix.py` entry point from `src/`.

**Disadvantage:** small new file; the `x-release-please-version` marker must
move to `src/_version.py` and the release automation must be updated to target
that file.

### Option B — Store version in `pyproject.toml` and read at runtime

```python
# src/_version.py
from importlib.metadata import version, PackageNotFoundError
try:
    __version__ = version("cogtrix")
except PackageNotFoundError:
    __version__ = "dev"
```

**Advantage:** single canonical source in `pyproject.toml`.

**Disadvantage:** `importlib.metadata` requires the package to be installed;
running directly from source (`python cogtrix.py`) without `uv sync` would show
`"dev"`. Not suitable for the current developer workflow.

### Option C — Move `__version__` to `src/__init__.py`

```python
# src/__init__.py
__version__ = "0.1.4"
__copyright__ = "..."
```

**Advantage:** naturally accessible as `src.__version__`.

**Disadvantage:** `src/__init__.py` is currently empty (a namespace package
marker). Adding versioning there couples version metadata to an internal
namespace package, which is unconventional. Also, `cogtrix.py` exports
`__version__` at the top level for `python -c "import cogtrix; print(cogtrix.__version__)"`,
which requires the constant to be in `cogtrix.py` or re-exported from there.

---

## Decision

Implement **Option A**: create `src/_version.py` as the single source of truth
for version and copyright constants.

Both `cogtrix.py` and `src/cli/banner.py` import from `src/_version.py`.
`cogtrix.py` re-exports them at module level for backward compatibility:

```python
# cogtrix.py
from src._version import __copyright__, __version__
```

`src/cli/banner.py` changes from:

```python
def _get_version_info() -> tuple[str, str]:
    from cogtrix import __copyright__, __version__
    return __version__, __copyright__
```

to:

```python
from src._version import __copyright__, __version__

def _get_version_info() -> tuple[str, str]:
    return __version__, __copyright__
```

The deferred import is no longer needed because there is no circular import
risk when `src/cli/banner.py` imports from `src/_version.py`.

Additionally, update `src/setup_wizard.py` to import the color-support helper
from `src/cli/args.py` (which already exports `color_enabled()`):

```python
# src/setup_wizard.py — replace the duplicated color logic with:
from src.cli.args import color_enabled
```

The release automation (`pyproject.toml` or ``.github/release/release-please-config.json` (and `release-please-manifest.json`) `)
must be updated to target `src/_version.py` as the version file.

---

## Consequences

### Positive

- `src/cli/banner.py` no longer imports from `cogtrix.py`. The reverse
  dependency is eliminated.
- Importing `src.cli.banner` no longer triggers evaluation of `cogtrix.py`'s
  module top level.
- `src/setup_wizard.py` no longer duplicates the color-support detection
  logic.
- `src/_version.py` is a pure data module with no imports — trivially testable
  and importable in any context.

### Negative / Risks

- Release automation must be updated to write the version to `src/_version.py`
  instead of (or in addition to) `cogtrix.py`. Both files need updating on
  each release until any remaining direct version reference in `cogtrix.py`
  is removed.
- The `x-release-please-version` marker comment must move to `src/_version.py`
  to keep the automation working.

---

## Files to Change

| File | Change |
|---|---|
| `src/_version.py` | New file: `__version__` and `__copyright__` constants |
| `cogtrix.py` | Replace inline `__version__` / `__copyright__` with `from src._version import ...` |
| `src/cli/banner.py` | Replace deferred `from cogtrix import ...` with top-level `from src._version import ...`; remove `_get_version_info()` function or simplify it |
| `src/setup_wizard.py` | Replace duplicated color-support logic with `from src.cli.args import color_enabled` |
| ``.github/release/release-please-config.json` (and `release-please-manifest.json`) ` or equivalent | Add `src/_version.py` as a version file target |
