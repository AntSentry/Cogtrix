# ADR-0045: API Validation Error Translation Layer

**Date:** 2026-03-05
**Status:** Approved with amendments
**Author:** architect

---

## Context

The REST API currently exposes Pydantic v2's raw `RequestValidationError` format to
clients through `_validation_exception_handler` in `src/api/app.py`. The partial fix
already in place replaces generic "String"/"Value" prefixes with field names, but clients
still receive a `details.errors` array containing `loc` tuples, Pydantic internal type
strings, and machine-generated messages. The frontend team requires:

1. Flat or hierarchically nested field-level errors (no `loc` arrays)
2. Human-readable messages for known fields
3. Stable, documented error codes independent of Pydantic internals
4. A discoverable fallback for fields not in the custom registry

---

## Decision

Introduce `src/api/validation.py` as a single-responsibility translation module with
the following responsibilities:

- Define `VALIDATION_FIELD_CODES`: a mapping of Pydantic error type strings to
  stable API error codes.
- Define `FIELD_MESSAGES`: a registry of custom human-readable messages keyed by
  `(field_name, pydantic_type)` tuples.
- Expose `translate_validation_errors(errors: list[dict]) -> dict[str, Any]` which
  converts a raw Pydantic error list into the `details.fields` structure.
- Replace `_rewrite_validation_errors` and `_humanize_field_name` in `app.py`
  entirely. Those two functions are deleted.

---

## Error Shape

The `details` dict inside `APIError` changes from:

```json
{"errors": [{"loc": ["body", "username"], "msg": "...", "type": "string_pattern_mismatch"}]}
```

to:

```json
{
  "fields": {
    "username": [{"code": "INVALID_FORMAT", "message": "Username may only contain letters, digits, hyphens, and underscores."}],
    "config": {
      "max_steps": [{"code": "OUT_OF_RANGE", "message": "Max steps must be between 1 and 200."}]
    }
  }
}
```

Top-level field errors are placed directly under `fields[field_name]`. Nested fields
(e.g. `loc = ["body", "config", "max_steps"]`) produce a nested dict rather than a
dotted string. This matches the tree shape that React form libraries (React Hook Form,
Formik) consume natively without client-side path parsing.

---

## Stable Error Codes

| Pydantic v2 type(s) | Stable code |
|---|---|
| `string_too_short` | `TOO_SHORT` |
| `string_too_long` | `TOO_LONG` |
| `string_pattern_mismatch` | `INVALID_FORMAT` |
| `value_error` | `INVALID_VALUE` |
| `missing` | `REQUIRED` |
| `greater_than_equal`, `less_than_equal`, `greater_than`, `less_than` | `OUT_OF_RANGE` |
| `literal_error` | `INVALID_CHOICE` |
| `json_invalid` | `INVALID_JSON` |
| `int_parsing_error`, `string_type`, `bool_type`, `list_type`, `float_type` | `TYPE_MISMATCH` |
| everything else | `INVALID` |

`TYPE_MISMATCH` is added relative to the original proposal. It distinguishes wrong-type
payloads (e.g. sending a string where an integer is required) from semantic value errors.
This is worth distinguishing because frontend form libraries can surface "Expected a
number" guidance without additional client logic.

---

## Field Name Extraction

The `loc` tuple is processed as follows:

1. Strip leading structural components: `body`, `query`, `path`, `header`.
2. If zero components remain, use the key `"_root"`.
3. If one component remains, the field is top-level: place under `fields[component]`.
4. If two or more components remain (nested model), recurse to build a nested dict:
   `fields[components[0]][components[1]]...`.

---

## Registry Keying

Primary key: `(field_name, pydantic_type)` where `field_name` is the terminal segment
of the stripped `loc` tuple.

This is sufficient for the current schema inventory. The only structural collision risk
is fields sharing a name and constraint type across different request schemas
(e.g. `top_k` in `RAGSearchRequest` vs `KnowledgeSearchRequest`, which have different
upper bounds). For such cases the fallback path is deliberately preferred: the fallback
humanizes the Pydantic default message and appends the `ctx["expected"]` or
`ctx["limit_value"]` when present, which produces a correct constraint-specific message
without a registry entry.

Adding a three-part key `(schema_class_name, field_name, pydantic_type)` is deferred
until a genuine case arises where the same field name requires different messages in
different schemas AND the fallback produces an unacceptable message. The `top_k` case
does not meet this bar — the fallback is correct for both.

---

## Fallback Behaviour

When no registry entry matches `(field_name, pydantic_type)`:

1. Apply the stable code mapping to derive the `code`.
2. Construct the message as: `"{humanized_field_name} {pydantic_msg_remainder}"`,
   capitalizing the field name and stripping generic Pydantic prefixes ("String ",
   "Value ", "Input ").
3. For `literal_error`, append the allowed values from `err["ctx"]["expected"]` when
   present: `"Must be one of: {expected}."`.
4. For `OUT_OF_RANGE` codes, append the limit from `err["ctx"]["limit_value"]` when
   present.

This ensures new fields automatically receive correct messages without registry entries.

---

## `FIELD_MESSAGES` Coverage

Minimum required registry entries covering the highest-traffic and most user-visible
fields:

```python
FIELD_MESSAGES: dict[tuple[str, str], str] = {
    ("username", "string_pattern_mismatch"): "Username may only contain letters, digits, hyphens, and underscores.",
    ("username", "string_too_short"): "Username must be at least 3 characters.",
    ("username", "string_too_long"): "Username must be at most 64 characters.",
    ("username", "missing"): "Username is required.",
    ("password", "string_too_short"): "Password must be at least 8 characters.",
    ("password", "string_too_long"): "Password must be at most 128 characters.",
    ("password", "missing"): "Password is required.",
    ("email", "value_error"): "Please enter a valid email address.",
    ("email", "missing"): "Email address is required.",
    ("content", "string_too_short"): "Message cannot be empty.",
    ("content", "string_too_long"): "Message exceeds the 65,536 character limit.",
    ("query", "string_too_short"): "Search query cannot be empty.",
    ("max_steps", "greater_than_equal"): "Max steps must be at least 1.",
    ("max_steps", "less_than_equal"): "Max steps must be at most 200.",
    ("system_prompt", "string_too_long"): "System prompt may not exceed 32,768 characters.",
}
```

Fields intentionally delegated to fallback (fallback produces correct output):
- `top_k` (limit differs per schema — fallback uses `ctx["limit_value"]`)
- `expires_in_days`, `keep_last`, `label`, `text`
- All `Literal` fields (`mode`, `memory_mode`, `action`) — fallback appends `ctx["expected"]`

---

## Breaking Change Assessment

**Breaking:** `details.errors` (array) is removed. Clients parsing the old shape will
receive a 422 with a `details.fields` object instead.

**Scope:** The API is pre-release with no external consumers. The only consumer is the
internal React frontend, which is being updated in the same sprint.

**Migration path:** None required. The change is coordinated with the frontend team as
part of the same sprint.

---

## Implementation Scope

Files changed:
- `src/api/validation.py` — new module (translation logic, registry, stable codes)
- `src/api/app.py` — import `translate_validation_errors` from `validation.py`;
  delete `_rewrite_validation_errors`, `_humanize_field_name`, and `_GENERIC_PREFIXES`;
  update `_validation_exception_handler` to call `translate_validation_errors`

Files unchanged:
- `src/api/schemas/common.py` — `APIError.details: dict[str, Any] | None` already
  accommodates the new shape
- All schema files — no Pydantic model changes required

---

## Consequences

**Positive:**
- Frontend can map `fields` directly to form state without parsing `loc` arrays.
- Stable codes survive Pydantic version upgrades.
- The fallback ensures zero-maintenance for new fields.
- `app.py` is simplified by removing two helper functions.
- Single responsibility: all validation-error translation logic is in one file.

**Negative / risks:**
- `TYPE_MISMATCH` requires maintaining a list of Pydantic v2 type strings that may
  change across minor Pydantic releases. Mitigate by keeping the fallback as `INVALID`
  for unrecognised type strings so unknown types degrade gracefully.
- The nested-object shape for nested model errors is slightly more complex to produce
  server-side (requires recursive dict construction) but this complexity is bounded and
  isolated to `translation.py`.
- If a future schema adds a field whose name collides with an existing registry entry
  but requires a different message, the three-part key must be introduced at that point.
  The module docstring must document this constraint.
