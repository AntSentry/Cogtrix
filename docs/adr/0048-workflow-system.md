# ADR-0048: Workflow System for Assistant Mode

**Status:** Proposed
**Date:** 2026-03-08
**Branch:** (feature branch, to be created)

---

## Context

Assistant mode currently supports per-contact system prompt overrides via
`contact_prompts` in the channel config section. There is no way to bundle a
system prompt, a dedicated knowledge base, and a tool policy together as a
reusable, named unit. Business use cases such as "bike-selling workflow" or
"support desk workflow" require exactly this bundle, associated with one or
more contacts, and optionally auto-detected from conversation context.

The existing building blocks are:

- `_resolve_contact_prompt()` in `src/assistant/handler.py` — looks up a
  per-contact prompt string or file path from `config.services.<channel>.contact_prompts`.
- `SharedKnowledgeStore` in `src/assistant/knowledge.py` — global fact store,
  shared across all chats, stored in `data/knowledge/`.
- `query_knowledge_base` tool in `src/tools/rag.py` — searches FAISS indexes
  from a configurable `vectordb_dir` plus per-document API upload indexes.
- `ChatSession` in `src/assistant/session.py` — per-chat session with isolated
  `ConversationMemoryManager`; its `session_key` is `{channel}::{chat_id}`.
- `MessageHandler` in `src/assistant/handler.py` — orchestrates guardrails,
  knowledge recall, prompt resolution, and agent invocation per message.

---

## Options Considered

### Option A — Extend `contact_prompts` in-place

Add `knowledge_base_path` and `excluded_tools` fields alongside each
`contact_prompts` entry. Simple, but couples workflow config to the per-channel
phonebook; every channel would need to repeat the same workflow definition;
no CRUD API; no auto-detection.

### Option B — First-class Workflow objects (chosen)

Introduce a `WorkflowRegistry` that loads YAML/JSON workflow definitions from
`data/workflows/`. A chat is bound to a workflow by `session_key` in a binding
file (`data/workflows/bindings.json`). `contact_prompts` entries are treated as
implicit single-prompt workflows during resolution (backward compat). Auto-detection
is a keyword/regex match on the first N turns, delegated to the workflow definition.

### Option C — Workflows stored in the DB

Suitable if the project already has a PostgreSQL deployment with migrations. The
current assistant mode does not depend on the API DB layer (`src/api/db/`) —
assistant mode runs standalone. Introducing a DB dependency for assistant mode
would create an unwanted coupling. File-based storage matches the existing pattern
(`data/history/`, `data/knowledge/`, `data/assistant/`).

---

## Decision

Adopt Option B. Workflows are YAML files in `data/workflows/<id>/workflow.yaml`.
Chat-to-workflow bindings are stored in `data/workflows/bindings.json` (atomic
write). The `WorkflowRegistry` lives in `src/assistant/workflows.py`. Resolution
logic is added to `MessageHandler`; `_resolve_contact_prompt` is refactored into
`_resolve_workflow`. The API exposes full CRUD under `/api/v1/assistant/workflows/`.

---

## Data Model

### Workflow definition (`workflow.yaml`)

```yaml
id: "bike-sales"                     # Required. URL-safe slug, matches directory name.
name: "Bike Sales Assistant"         # Required. Human-readable label.
description: "..."                   # Optional. Shown in API/UI.

system_prompt: |                     # Optional. Overrides global system_prompt.
  You are a specialist bike sales advisor...
system_prompt_file: null             # Alternative: path to a .txt file.

knowledge_base: true                 # Optional. If true, per-workflow FAISS index is
                                     # searched in addition to the global index.
                                     # Index lives at data/workflows/<id>/vectordb/faiss_index/

tool_policy:                         # Optional. Overrides global excluded_tools for this workflow.
  excluded_tools: []
  additional_approved_tools: []      # Adds to global approvals for this workflow's chats.

auto_detect:                         # Optional. Keyword/regex patterns to auto-assign.
  enabled: false
  keywords: []                       # Case-insensitive substring matches on first message.
  patterns: []                       # Python regex patterns, applied in order, first match wins.
  min_confidence: 1                  # Number of matched keywords required to trigger assignment.
```

Field precedence (highest to lowest):
1. `system_prompt` (inline string)
2. `system_prompt_file` (file path)
3. Falls back to global system prompt

### Chat-workflow binding (`data/workflows/bindings.json`)

```json
{
  "whatsapp::+1234567890@c.us": {
    "workflow_id": "bike-sales",
    "assigned_at": "2026-03-08T10:00:00Z",
    "assigned_by": "manual"
  }
}
```

`assigned_by` is one of `"manual"` (API call or config migration), `"auto"` (pattern
match), or `"contact_prompt"` (migrated from legacy `contact_prompts`).

---

## Storage Layout

```
data/
  workflows/
    bindings.json                     # Chat-to-workflow map (atomic write)
    bike-sales/
      workflow.yaml                   # Workflow definition
      vectordb/
        faiss_index/                  # Per-workflow FAISS index (optional)
          index.faiss
          index.pkl
    support-desk/
      workflow.yaml
      vectordb/
        faiss_index/
```

The `WorkflowRegistry` resolves `data_dir` from `Config.data_dir` at
construction time, same as `SharedKnowledgeStore`. Path containment is
enforced via `Path.resolve().is_relative_to()` before any file access.

---

## Runtime Integration

### New module: `src/assistant/workflows.py`

Responsibilities:
- `WorkflowDefinition` — dataclass mirroring the YAML schema above.
- `WorkflowRegistry` — loads all `data/workflows/*/workflow.yaml` files on init
  (hot-reload via `reload()` method, called on API write). Maintains a
  `dict[str, WorkflowDefinition]` and a separate `dict[str, str]` for bindings
  (keyed by `session_key`).
- `WorkflowRegistry.resolve(session_key, msg_text)` — the single resolution
  method called by `MessageHandler`. Returns a `ResolvedWorkflow` named tuple:
  `(workflow_id, system_prompt, knowledge_base_dir, tool_policy)`. Resolution
  order:
  1. Check binding file for `session_key` — return that workflow.
  2. If no binding, check `contact_prompts` for the message's contact identity
     (backward-compat path). If found, wrap in an ephemeral `WorkflowDefinition`
     with `assigned_by="contact_prompt"`.
  3. If auto-detection is enabled on any workflow, score each workflow against
     `msg_text`. If a workflow reaches `min_confidence`, bind it persistently
     and return it.
  4. Return `ResolvedWorkflow(workflow_id=None, ...)` — the handler uses the
     global system prompt and global FAISS index.
- `WorkflowRegistry.bind(session_key, workflow_id, assigned_by)` — writes to
  `bindings.json` via `atomic_write_json`. Protected by a `threading.RLock`.
- `WorkflowRegistry.unbind(session_key)` — removes a binding and saves.

### Changes to `src/assistant/handler.py`

`_resolve_contact_prompt` is replaced by `_resolve_workflow(msg)` which delegates
to `WorkflowRegistry.resolve()`. The result is a `ResolvedWorkflow`; the handler
uses its fields instead of hardcoded `self._system_prompt` and
`self._knowledge_store`.

The knowledge recall block in `_prepare_context` gains a second source: the
per-workflow FAISS index, queried via a helper `_query_workflow_kb(workflow_dir,
question, k)`. Results from both global and workflow KB are merged (deduped by
text hash), with workflow-KB results ranked first.

`_prepare_agent_call` passes the resolved `effective_prompt` from the workflow,
exactly where it already reads `contact_prompt`.

The `tool_policy` from the resolved workflow is applied by intersecting
`self._available_tools` and `self._active_tools` with the workflow's
`excluded_tools` override, and by extending the per-call `approvals` set with
`additional_approved_tools`. This intersection happens inside `_run_agent` before
building `AgentRunConfig`, keeping the per-call scope isolated.

`MessageHandler.__init__` gains one new parameter:
`workflow_registry: WorkflowRegistry | None = None`.

### Changes to `src/assistant/session.py`

`ChatSession` gains one new field:
`workflow_id: str | None = None`

This is populated after `WorkflowRegistry.resolve()` binds a workflow, so the
API endpoint for listing chats can surface the current workflow per session.

### Changes to `src/assistant/service.py`

`AssistantService.__init__` constructs a `WorkflowRegistry` and passes it to
`MessageHandler`. The registry is accessible at `self._workflow_registry` for
the API route layer.

---

## API Design

All endpoints follow the existing `APIResponse[T]` envelope and cursor-based
pagination (`CursorPage[T]`). Mutations require `require_admin`.

### New router: `src/api/routes/workflows.py`

Mounted at `/api/v1/assistant/workflows`.

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | `/` | user | List all workflow definitions (paginated). |
| POST | `/` | admin | Create a new workflow. |
| GET | `/{workflow_id}` | user | Get a single workflow definition. |
| PUT | `/{workflow_id}` | admin | Replace a workflow definition. |
| DELETE | `/{workflow_id}` | admin | Delete a workflow (and its binding entries). |
| POST | `/{workflow_id}/documents` | admin | Upload a document to the workflow's KB (multipart). |
| GET | `/{workflow_id}/documents` | user | List documents in the workflow's KB (paginated). |
| DELETE | `/{workflow_id}/documents/{doc_id}` | admin | Delete a document from the workflow's KB. |
| GET | `/bindings` | user | List all chat-to-workflow bindings (paginated). |
| PUT | `/bindings/{session_key:path}` | admin | Assign or reassign a workflow to a chat. |
| DELETE | `/bindings/{session_key:path}` | admin | Remove a chat-to-workflow binding. |

`{session_key:path}` uses FastAPI's path converter because session keys contain
`::` and channel-specific identifiers may contain `/`.

Document upload for workflow KBs reuses the existing `src/api/tasks/rag.py`
ingestion pipeline. The only difference is the target FAISS directory:
`data/workflows/{workflow_id}/vectordb/faiss_index/` instead of the global
`data/api/uploads/{doc_id}/vectordb/faiss_index/`.

### New schemas: `src/api/schemas/workflow.py`

```python
class WorkflowToolPolicy(BaseModel):
    excluded_tools: list[str] = []
    additional_approved_tools: list[str] = []

class WorkflowAutoDetect(BaseModel):
    enabled: bool = False
    keywords: list[str] = []
    patterns: list[str] = []
    min_confidence: int = 1

class WorkflowOut(BaseModel):
    id: str
    name: str
    description: str | None
    has_system_prompt: bool       # True if system_prompt or system_prompt_file is set
    knowledge_base: bool          # True if per-workflow KB is configured
    tool_policy: WorkflowToolPolicy
    auto_detect: WorkflowAutoDetect
    document_count: int           # Number of docs in the workflow KB
    created_at: datetime
    updated_at: datetime

class WorkflowCreateRequest(BaseModel):
    id: str                       # URL-safe slug; must be unique
    name: str
    description: str | None = None
    system_prompt: str | None = None
    system_prompt_file: str | None = None
    knowledge_base: bool = False
    tool_policy: WorkflowToolPolicy = WorkflowToolPolicy()
    auto_detect: WorkflowAutoDetect = WorkflowAutoDetect()

class WorkflowBindingOut(BaseModel):
    session_key: str
    workflow_id: str
    assigned_at: datetime
    assigned_by: Literal["manual", "auto", "contact_prompt"]

class WorkflowBindRequest(BaseModel):
    workflow_id: str
```

### Updated `ChatSessionOut`

Add one optional field to the existing schema:

```python
workflow_id: str | None = Field(
    default=None,
    description="Active workflow ID for this chat; null if using default.",
)
```

### New error codes (added to `common.py`)

```python
"WORKFLOW_NOT_FOUND": "The requested workflow does not exist.",
"WORKFLOW_ID_CONFLICT": "A workflow with this ID already exists.",
"WORKFLOW_BINDING_NOT_FOUND": "No binding exists for this session key.",
```

---

## Config Migration

Existing `contact_prompts` entries are not removed from the config file.
`WorkflowRegistry.resolve()` falls back to the `contact_prompts` lookup when no
binding exists for a session key. The returned `ResolvedWorkflow` is marked
`assigned_by="contact_prompt"`, which means it is ephemeral — it is NOT written
to `bindings.json`. This preserves the existing behavior without requiring users
to migrate.

An optional `POST /api/v1/assistant/workflows/migrate-contact-prompts` admin
endpoint can be added later to convert `contact_prompts` entries into first-class
workflow definitions and bindings. This is deferred to a follow-up sprint.

---

## Chat-Workflow Binding — Assignment Paths

| Path | Who triggers it | Persistence |
|------|-----------------|-------------|
| Config `contact_prompts` | Config file | Ephemeral (per-message lookup) |
| Auto-detect on first message | `WorkflowRegistry.resolve()` | Persisted to `bindings.json` |
| Manual API call | `PUT /api/v1/assistant/workflows/bindings/{session_key}` | Persisted to `bindings.json` |
| Chat creation (default workflow) | Config: `services.assistant.default_workflow` | Persisted to `bindings.json` |

The optional `services.assistant.default_workflow` config key sets the fallback
workflow for all chats that have no binding. If unset, the handler uses the global
system prompt (current behavior).

Auto-detection fires only on the FIRST message in a session (i.e., when
`session.workflow_id is None` and no binding exists in the registry). Once
bound, the binding persists across session eviction/reload.

---

## Key Implementation Files

| File | Change type | Description |
|------|-------------|-------------|
| `src/assistant/workflows.py` | New | `WorkflowDefinition`, `ResolvedWorkflow`, `WorkflowRegistry` |
| `src/assistant/handler.py` | Modify | Replace `_resolve_contact_prompt` with `_resolve_workflow`; inject workflow KB into `_prepare_context`; apply `tool_policy` in `_run_agent`; add `workflow_registry` param |
| `src/assistant/session.py` | Modify | Add `workflow_id: str | None = None` field to `ChatSession` |
| `src/assistant/service.py` | Modify | Construct `WorkflowRegistry`; pass to `MessageHandler`; expose at `self._workflow_registry` |
| `src/api/routes/workflows.py` | New | 11 endpoints described above |
| `src/api/routes/assistant.py` | Modify | Add `workflow_id` to `_build_chat_session_out`; mount `workflows` router |
| `src/api/schemas/workflow.py` | New | `WorkflowOut`, `WorkflowCreateRequest`, `WorkflowBindingOut`, `WorkflowBindRequest`, `WorkflowToolPolicy`, `WorkflowAutoDetect` |
| `src/api/schemas/assistant.py` | Modify | Add `workflow_id: str | None` to `ChatSessionOut` |
| `src/api/schemas/common.py` | Modify | Add 3 new error codes |
| `src/utils/atomic_write.py` | No change | Reused by `WorkflowRegistry.bind()` for `bindings.json` |
| `src/api/app.py` | Modify | Register `workflows` router from `src/api/routes/workflows.py` |
| `docs/CONFIGURATION.md` | Document | `services.assistant.default_workflow`, workflow YAML schema |

---

## Consequences

### Positive

- Workflows bundle all per-contact configuration into a single named, reusable
  unit that is independently testable.
- `contact_prompts` continues to work unchanged — no migration required.
- Per-workflow FAISS indexes are queried through the existing `_collect_faiss_dirs`
  mechanism in `src/tools/rag.py` with a new injection point from `MessageHandler`,
  keeping the RAG tool stateless.
- The `WorkflowRegistry` is the single source of truth for workflow-to-session
  binding; no state duplication across handler calls.
- Auto-detection is isolated in the registry and can be upgraded to LLM-based
  classification without touching `MessageHandler`.

### Negative / Risks

- `bindings.json` is a single-writer file. Concurrent assistant mode + API mutations
  must both go through `WorkflowRegistry.bind()` (its `threading.RLock` handles this,
  but async API routes must use `asyncio.to_thread`).
- FAISS index directories per workflow increase startup scan time in
  `_collect_faiss_dirs` proportionally to the number of workflows with KBs.
  This is linear in the number of workflows and acceptable for typical deployments
  (< 50 workflows).
- Workflow YAML validation must be strict to prevent a malformed file from
  crashing the registry on reload. Invalid files should be logged and skipped
  rather than raising.

### Out of Scope (deferred)

- LLM-based auto-detection (pattern matching is sufficient for V1).
- Per-workflow memory mode (all sessions use the mode from `services.assistant.memory`).
- Workflow-level rate limiting or guardrail overrides.
- Migrating existing `contact_prompts` entries via the API.
- Workflow versioning or rollback.

---

## Coordination Notes

- The `ai_designer` agent must specify the auto-detection prompt strategy and
  threshold tuning if LLM-based classification is pursued in V2.
- The `api_designer` agent must review the endpoint contracts in this ADR before
  implementation begins and update `docs/api/openapi.json` and
  `docs/api/client-contract.md`.
- The `developer` agent should implement `WorkflowRegistry` first (unit-testable
  in isolation), then wire it into `MessageHandler`, then build the API layer.
- The `tester` agent must add regression tests for: binding persistence, backward-compat
  `contact_prompts` fallback, auto-detect binding on first message, per-workflow
  FAISS query isolation, and API CRUD correctness.
