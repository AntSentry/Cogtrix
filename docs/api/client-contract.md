# Cogtrix API Client Contract

Audience: React frontend developers (`web_coder` agent)
API version: v1
Last updated: 2026-03-08

---

## 1. Configuration

```typescript
// src/lib/api/config.ts

export const API_BASE_URL = import.meta.env.VITE_API_BASE_URL ?? 'http://localhost:8000';
export const WS_BASE_URL  = import.meta.env.VITE_WS_BASE_URL  ?? 'ws://localhost:8000';

export const API_V1  = `${API_BASE_URL}/api/v1`;
export const WS_V1   = `${WS_BASE_URL}/ws/v1`;
```

---

## 2. Authentication

### 2.1 How to attach the JWT

Include the access token in every REST request:

```typescript
headers: {
  'Authorization': `Bearer ${accessToken}`,
  'Content-Type': 'application/json',
}
```

For WebSocket connections the browser API does not allow custom headers.
Pass the token as a query parameter:

```typescript
new WebSocket(`${WS_V1}/sessions/${sessionId}?token=${accessToken}`);
```

### 2.2 Token storage

Store both tokens in memory (not localStorage) to avoid XSS exposure.
Persist the refresh token in an HttpOnly cookie when possible.

```typescript
// src/lib/api/tokens.ts
let accessToken: string | null = null;
let refreshToken: string | null = null;

export function setTokens(pair: TokenPair): void {
  accessToken = pair.access_token;
  refreshToken = pair.refresh_token;
}
export function getAccessToken(): string | null { return accessToken; }
export function clearTokens(): void { accessToken = null; refreshToken = null; }
```

### 2.3 Authentication behaviour notes

- **First registered user**: The first `POST /api/v1/auth/register` call receives `role: admin`. All subsequent registrations receive `role: user`.
- **Refresh token rotation**: `POST /api/v1/auth/refresh` invalidates the submitted refresh token before issuing a new pair. If the response is lost (e.g. network timeout), the old token cannot be reused — the client must re-login.
- **Logout scope**: `POST /api/v1/auth/logout` revokes **all** refresh tokens for the user, not just the current session. A user logged in on multiple devices will be signed out everywhere.
- **API keys**: API key management endpoints (`GET/POST/DELETE /api/v1/auth/api-keys`) are implemented, but API key authentication is not yet wired into request validation. Use JWT bearer tokens for all requests.

### 2.4 Handling 401 / TOKEN_EXPIRED

When any request returns 401 with error code `TOKEN_EXPIRED`:
1. Pause the failing request.
2. Call `POST /api/v1/auth/refresh` with the stored refresh token.
3. If refresh succeeds, store the new token pair and retry the original request.
4. If refresh fails (400/401), clear tokens and redirect to `/login`.

```typescript
// src/lib/api/client.ts
async function request<T>(url: string, opts: RequestInit): Promise<T> {
  const res = await fetch(url, { ...opts, headers: authHeaders() });
  if (res.status === 401) {
    const body = await res.json() as APIResponse<null>;
    if (body.error?.code === 'TOKEN_EXPIRED') {
      await refreshAccessToken();               // throws if refresh fails
      const retry = await fetch(url, { ...opts, headers: authHeaders() });
      return (await retry.json() as APIResponse<T>).data!;
    }
    throw new ApiError(body.error!);
  }
  const body = await res.json() as APIResponse<T>;
  if (body.error) throw new ApiError(body.error);
  return body.data!;
}
```

---

## 3. TypeScript Types

### 3.1 Shared envelope types

```typescript
// src/lib/api/types/common.ts

export interface APIError {
  code: string;
  message: string;
  details?: Record<string, unknown> | null;
}

export interface ResponseMeta {
  request_id: string;
  timestamp: string; // ISO 8601 UTC
}

export interface APIResponse<T> {
  data: T | null;
  error: APIError | null;
  meta: ResponseMeta;
}

export interface CursorPage<T> {
  items: T[];
  next_cursor: string | null;
  has_more: boolean;
  total: number | null;
}
```

### 3.2 Authentication types

```typescript
// src/lib/api/types/auth.ts

export interface RegisterRequest {
  username: string;   // 3–64 chars, [a-zA-Z0-9_-]
  email: string;
  password: string;   // 8–128 chars
}

export interface LoginRequest {
  username: string;
  password: string;
}

export interface TokenPair {
  access_token: string;
  refresh_token: string;
  token_type: 'bearer';
  expires_in: number;  // seconds
}

export interface RefreshRequest {
  refresh_token: string;
}

export interface UserOut {
  id: string;
  username: string;
  email: string;
  role: 'admin' | 'user';
  created_at: string;
}

export interface APIKeyCreateRequest {
  label: string;
  expires_in_days?: number | null;
}

export interface APIKeyOut {
  id: string;
  label: string;
  key: string | null;        // only present on creation
  key_prefix: string;
  created_at: string;
  expires_at: string | null;
  last_used_at: string | null;
}
```

### 3.3 Session types

```typescript
// src/lib/api/types/session.ts

export type MemoryMode = 'conversation' | 'code' | 'reasoning';
export type AgentState = 'idle' | 'thinking' | 'analyzing' | 'researching' | 'deep_thinking' | 'writing' | 'delegating' | 'done' | 'error';

export interface TokenCounts {
  input_tokens: number;
  output_tokens: number;
  context_window: number;
}

export interface SessionConfig {
  model?: string | null;
  memory_mode?: MemoryMode | null;
  system_prompt?: string | null;
  prompt_optimizer?: boolean | null;
  parallel_tool_execution?: boolean | null;
  context_compression?: boolean | null;
  max_steps?: number | null;
}

export interface SessionOut {
  id: string;
  name: string;
  owner_id: string;
  state: AgentState;
  config: SessionConfig;
  token_counts: TokenCounts;
  active_tools: string[];
  created_at: string;
  updated_at: string;
  archived_at: string | null;
}

export interface SessionCreateRequest {
  name?: string;
  config?: SessionConfig;
}

export interface SessionPatchRequest {
  name?: string | null;
  config?: SessionConfig | null;
}
```

### 3.4 Message types

```typescript
// src/lib/api/types/message.ts

export interface ToolCallRecord {
  tool_call_id: string;
  tool_name: string;
  input: Record<string, unknown>;
  output: string | null;
  duration_ms: number | null;
  error: string | null;
}

export type MessageRole = 'user' | 'assistant' | 'system' | 'tool';

export interface MessageOut {
  id: string;
  session_id: string;
  role: MessageRole;
  content: string;
  tool_calls: ToolCallRecord[];
  token_counts: { input: number; output: number } | null;
  created_at: string;
}

export interface SendMessageRequest {
  content: string;                           // 1–65536 chars
  mode?: 'normal' | 'think' | 'delegate';
  optimize_prompt?: boolean | null;
}

export interface ClearHistoryRequest {
  keep_last?: number | null;
}

export type ToolConfirmAction = 'allow' | 'deny' | 'allow_all' | 'disable' | 'forbid_all' | 'cancel';
```

### 3.5 Tool types

```typescript
// src/lib/api/types/tool.ts

export type ToolStatus = 'active' | 'on_demand' | 'disabled' | 'auto_approved' | 'pinned';

export interface ToolParameterSchema {
  name: string;
  type: string;
  description: string;
  required: boolean;
  default: unknown | null;
  enum: unknown[] | null;
}

export interface ToolOut {
  name: string;
  description: string;
  short_description: string;
  status: ToolStatus;
  requires_confirmation: boolean;
  parameters: ToolParameterSchema[];
  module: string | null;
  is_mcp: boolean;
  mcp_server: string | null;
}

export interface ToolSummary {
  name: string;
  short_description: string;
  status: ToolStatus;
  requires_confirmation: boolean;
  is_mcp: boolean;
}

export interface ToolActionRequest {
  load?: string[] | null;
  unload?: string[] | null;
  enable?: string[] | null;
  disable?: string[] | null;
  auto_approve?: string[] | null;
  revoke_approval?: string[] | null;
}
```

### 3.6 Memory types

```typescript
// src/lib/api/types/memory.ts

export interface MemoryStateOut {
  session_id: string;
  mode: MemoryMode;
  summary: string | null;
  window_messages: number;
  summarized_messages: number;
  tokens_used: number;
  context_window: number;
  vector_recall_enabled: boolean;
  mode_meta: Record<string, unknown>;
  updated_at: string;
}

export interface MemoryModeSwitchRequest {
  mode: MemoryMode;
}
```

### 3.7 Config / provider / model types

```typescript
// src/lib/api/types/config.ts

export interface ProviderOut {
  name: string;
  type: 'openai' | 'ollama' | 'anthropic' | 'google';
  base_url: string | null;
  has_api_key: boolean;
}

export interface ProviderHealthOut {
  name: string;
  reachable: boolean;
  latency_ms: number | null;
  error: string | null;
}

export interface ModelOut {
  alias: string;
  provider: string;
  model_name: string;
  num_ctx: number | null;
  temperature: number | null;
  max_tokens: number | null;
  is_active: boolean;
}

export interface ConfigOut {
  active_model: string | null;
  memory_mode: string;
  prompt_optimizer: boolean;
  parallel_tool_execution: boolean;
  context_compression: boolean;
  debug: boolean;
  verbose: boolean;
  config_file_path: string | null;
  providers: ProviderOut[];
  models: ModelOut[];
  raw_yaml: string | null;  // admin only
}

export interface ConfigPatchRequest {
  debug?: boolean | null;
  verbose?: boolean | null;
  prompt_optimizer?: boolean | null;
  parallel_tool_execution?: boolean | null;
  context_compression?: boolean | null;
}

export interface WizardStartRequest {
  docs_url?: string | null;
  edit_existing?: boolean;
}

export interface WizardStepRequest {
  answer?: string | null;
  data?: Record<string, unknown> | null;
}

export interface WizardStepOut {
  wizard_id: string;
  step: number;
  total_steps: number;
  step_name: string;
  question: string | null;
  yaml_preview: string | null;
  complete: boolean;
  warnings: string[];
}
```

### 3.8 Workflow types

```typescript
// src/lib/api/types/workflow.ts

export interface WorkflowToolPolicy {
  excluded_tools: string[];
  additional_approved_tools: string[];
}

export interface WorkflowAutoDetect {
  enabled: boolean;
  keywords: string[];
  patterns: string[];
  min_confidence: number;
}

export interface WorkflowOut {
  id: string;
  name: string;
  description: string;
  system_prompt: string | null;
  system_prompt_file: string | null;
  knowledge_base: boolean;
  tool_policy: WorkflowToolPolicy;
  auto_detect: WorkflowAutoDetect;
  created_at: string;
  updated_at: string;
}

export interface WorkflowCreateRequest {
  id: string;              // URL-safe slug matching ^[a-zA-Z0-9][a-zA-Z0-9_-]*$
  name: string;
  description?: string;
  system_prompt?: string | null;
  system_prompt_file?: string | null;
  knowledge_base?: boolean;
  tool_policy?: Partial<WorkflowToolPolicy>;
  auto_detect?: Partial<WorkflowAutoDetect>;
}

export interface WorkflowUpdateRequest {
  name?: string;
  description?: string;
  system_prompt?: string | null;
  system_prompt_file?: string | null;
  knowledge_base?: boolean;
  tool_policy?: Partial<WorkflowToolPolicy>;
  auto_detect?: Partial<WorkflowAutoDetect>;
}

export interface WorkflowBindingRequest {
  session_key: string;     // e.g. "whatsapp::14155551234@c.us"
}

export interface WorkflowDocumentOut {
  name: string;
  size: number;
  uploaded_at: string;
}
```

### 3.9 User management types

```typescript
// src/lib/api/types/user.ts

export interface UserCreateRequest {
  username: string;        // ^[a-zA-Z0-9_-]+$ (3–64 chars)
  email: string;           // valid email
  password: string;        // min 8 chars
  role?: 'user' | 'admin'; // default: 'user'
}

export interface UserUpdateRoleRequest {
  role: 'user' | 'admin';
}
```

### 3.10 WebSocket message types

```typescript
// src/lib/api/types/websocket.ts

// --- Server → Client ---

export type ServerMessageType =
  | 'token'
  | 'tool_start'
  | 'tool_end'
  | 'tool_confirm_request'
  | 'agent_state'
  | 'memory_update'
  | 'error'
  | 'done'
  | 'pong'
  | 'log_line';

export interface ServerMessage<P = Record<string, unknown>> {
  type: ServerMessageType;
  session_id: string;
  payload: P;
  seq: number;
  ts: string;
}

export interface TokenPayload       { text: string; final: boolean }
export interface ToolStartPayload   { tool: string; tool_call_id: string; input: Record<string, unknown> }
export interface ToolEndPayload     { tool: string; tool_call_id: string; duration_ms: number; error: string | null }
export interface ToolConfirmRequestPayload {
  confirmation_id: string;
  tool: string;
  parameters: Record<string, unknown>;
  message: string;
}
export interface AgentStatePayload  { state: AgentState }
export interface MemoryUpdatePayload { mode: string; tokens_used: number; summarized: boolean }
export interface ErrorPayload       { code: string; message: string }
export interface DonePayload {
  message_id: string;
  total_tokens: number;
  input_tokens: number;
  output_tokens: number;
  duration_ms: number;
  tool_calls: number;
}

// --- Client → Server ---

export type ClientMessageType = 'user_message' | 'tool_confirm' | 'ping' | 'cancel';

export interface ClientMessage<P = Record<string, unknown>> {
  type: ClientMessageType;
  payload: P;
}

export interface UserMessagePayload { text: string; mode?: 'normal' | 'think' | 'delegate' }
export interface ToolConfirmPayload  { confirmation_id: string; action: ToolConfirmAction }
```

---

## 4. WebSocket Usage — Full Example

```typescript
// src/lib/api/sessionSocket.ts

import type {
  ServerMessage, ClientMessage,
  TokenPayload, ToolConfirmRequestPayload, DonePayload,
  ToolConfirmPayload, AgentStatePayload,
} from './types/websocket';

export class SessionSocket {
  private ws: WebSocket | null = null;
  private lastSeq = -1;
  private pingInterval: ReturnType<typeof setInterval> | null = null;

  constructor(
    private sessionId: string,
    private getToken: () => string,
    private handlers: {
      onToken: (text: string) => void;
      onToolStart: (tool: string, input: Record<string, unknown>) => void;
      onToolEnd: (tool: string, durationMs: number, error: string | null) => void;
      onToolConfirmRequest: (payload: ToolConfirmRequestPayload) => void;
      onAgentState: (state: string) => void;
      onDone: (payload: DonePayload) => void;
      onError: (code: string, message: string) => void;
      onDisconnect: () => void;
    }
  ) {}

  connect(): void {
    const token = this.getToken();
    const url = `${WS_V1}/sessions/${this.sessionId}?token=${encodeURIComponent(token)}&last_seq=${this.lastSeq}`;
    this.ws = new WebSocket(url);

    this.ws.onopen = () => {
      // Start keepalive ping every 30s
      this.pingInterval = setInterval(() => this.send({ type: 'ping', payload: {} }), 30_000);
    };

    this.ws.onmessage = (event: MessageEvent<string>) => {
      const msg = JSON.parse(event.data) as ServerMessage;
      this.lastSeq = msg.seq;

      switch (msg.type) {
        case 'token':
          this.handlers.onToken((msg.payload as TokenPayload).text);
          break;
        case 'tool_start':
          this.handlers.onToolStart(
            (msg.payload as any).tool,
            (msg.payload as any).input
          );
          break;
        case 'tool_end':
          this.handlers.onToolEnd(
            (msg.payload as any).tool,
            (msg.payload as any).duration_ms,
            (msg.payload as any).error
          );
          break;
        case 'tool_confirm_request':
          this.handlers.onToolConfirmRequest(msg.payload as ToolConfirmRequestPayload);
          break;
        case 'agent_state':
          this.handlers.onAgentState((msg.payload as AgentStatePayload).state);
          break;
        case 'done':
          this.handlers.onDone(msg.payload as DonePayload);
          break;
        case 'error':
          this.handlers.onError((msg.payload as any).code, (msg.payload as any).message);
          break;
      }
    };

    this.ws.onclose = () => {
      if (this.pingInterval) clearInterval(this.pingInterval);
      this.handlers.onDisconnect();
    };
  }

  sendMessage(text: string, mode: 'normal' | 'think' | 'delegate' = 'normal'): void {
    this.send({ type: 'user_message', payload: { text, mode } });
  }

  confirmTool(confirmationId: string, action: ToolConfirmPayload['action']): void {
    this.send({ type: 'tool_confirm', payload: { confirmation_id: confirmationId, action } });
  }

  cancel(): void {
    this.send({ type: 'cancel', payload: {} });
  }

  disconnect(): void {
    this.ws?.close(1000);
  }

  private send(msg: ClientMessage): void {
    if (this.ws?.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(msg));
    }
  }
}
```

---

## 5. Pagination — Infinite Scroll Pattern

All list endpoints support cursor-based pagination.
Use the `next_cursor` value as the `cursor` query parameter in the next request.

```typescript
// src/lib/api/pagination.ts

export async function fetchAllPages<T>(
  fetchPage: (cursor: string | null) => Promise<CursorPage<T>>
): Promise<T[]> {
  const items: T[] = [];
  let cursor: string | null = null;

  do {
    const page = await fetchPage(cursor);
    items.push(...page.items);
    cursor = page.next_cursor;
  } while (cursor !== null);

  return items;
}

// React hook for infinite scroll:
export function useInfiniteList<T>(
  fetchFn: (cursor: string | null) => Promise<CursorPage<T>>
) {
  const [items, setItems] = React.useState<T[]>([]);
  const [cursor, setCursor] = React.useState<string | null>(null);
  const [hasMore, setHasMore] = React.useState(true);
  const [loading, setLoading] = React.useState(false);

  const loadMore = React.useCallback(async () => {
    if (loading || !hasMore) return;
    setLoading(true);
    try {
      const page = await fetchFn(cursor);
      setItems(prev => [...prev, ...page.items]);
      setCursor(page.next_cursor);
      setHasMore(page.has_more);
    } finally {
      setLoading(false);
    }
  }, [cursor, hasMore, loading, fetchFn]);

  return { items, hasMore, loading, loadMore };
}
```

---

## 6. Error Handling Guide

### HTTP Status Codes

| Status | Error Code       | UI action |
|--------|------------------|-----------|
| 400    | INVALID_CURSOR   | Restart pagination from the beginning |
| 400    | INVALID_DOCUMENT_ID | Show "Invalid document ID" inline error |
| 400    | VALIDATION_ERROR | Display field-level validation errors from `details.fields` (see below) |
| 401    | UNAUTHORIZED     | Redirect to /login |
| 401    | TOKEN_EXPIRED    | Silently refresh token and retry |
| 403    | FORBIDDEN        | Show "Access denied" toast |
| 404    | *_NOT_FOUND      | Show "Not found" inline message |
| 409    | TURN_IN_PROGRESS | Show "Please wait for the current response to complete" toast; retry after `done` |
| 409    | ASSISTANT_ALREADY_RUNNING | Show "Assistant is already running" toast |
| 409    | ASSISTANT_NOT_RUNNING | Show "Assistant is not running" toast |
| 413    | PAYLOAD_TOO_LARGE | Show "File too large (max 50 MB)" error |
| 415    | UNSUPPORTED_MEDIA_TYPE | Show "Unsupported file type" error (allowed: .pdf, .txt, .md, .markdown, .csv) |
| 422    | VALIDATION_ERROR | Display field-level errors (same format as 400) |
| 500    | INGEST_FAILED    | Show "Document processing failed" error toast |
| 500    | MEMORY_CLEAR_FAILED | Show "Could not clear memory" error toast |
| 501    | NOT_IMPLEMENTED  | Feature not yet available; show informational toast |
| 503    | PROVIDER_UNREACHABLE | Show "LLM provider is offline" banner |
| 503    | MCP_RESTART_FAILED | Show "MCP server restart failed" error toast |
| 500    | INTERNAL_ERROR   | Show generic error toast; log `meta.request_id` |

### WebSocket Close Codes

| Close code | UI action |
|------------|-----------|
| 4000       | Session registry unavailable (server starting) — retry after delay |
| 4001       | Redirect to /login |
| 4003       | Show "Access denied" and redirect to sessions list |
| 4004       | Session not found — navigate to sessions list |
| 1001       | Server going away (shutdown) or replaced by new connection — attempt reconnect |
| 1011       | Show "Server error" and attempt reconnect |

### Validation error format

When the error code is `VALIDATION_ERROR`, the `details` field contains a `fields` object keyed by field name. Each field maps to an array of error objects with a stable `code` and a human-readable `message` safe to display directly in the UI.

```typescript
// src/lib/api/types/validation.ts

export interface FieldError {
  code: ValidationCode;
  message: string;  // Human-readable — display directly in the UI
}

// Nested fields use nested objects (e.g. config.max_steps):
// details.fields.config.max_steps = [{ code: "OUT_OF_RANGE", message: "..." }]
export type FieldErrors = Record<string, FieldError[] | Record<string, FieldError[]>>;

export interface ValidationDetails {
  fields: FieldErrors;
}

export type ValidationCode =
  | 'TOO_SHORT'       // min_length constraint violated
  | 'TOO_LONG'        // max_length constraint violated
  | 'INVALID_FORMAT'  // pattern constraint violated
  | 'INVALID_VALUE'   // value_error (e.g. invalid email)
  | 'REQUIRED'        // required field missing
  | 'OUT_OF_RANGE'    // ge/le/gt/lt constraint violated
  | 'INVALID_CHOICE'  // Literal/enum value not in allowed set
  | 'INVALID_JSON'    // malformed JSON body
  | 'TYPE_MISMATCH'   // wrong type (e.g. string where int expected)
  | 'INVALID';        // catch-all for unrecognized constraint types
```

**Example response:**
```json
{
  "data": null,
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "Request body or query parameter validation failed.",
    "details": {
      "fields": {
        "username": [
          { "code": "INVALID_FORMAT", "message": "Username may only contain letters, digits, hyphens, and underscores." }
        ],
        "password": [
          { "code": "TOO_SHORT", "message": "Password must be at least 8 characters." }
        ]
      }
    }
  },
  "meta": { "request_id": "...", "timestamp": "..." }
}
```

**Rendering field errors in React:**
```typescript
function renderFieldErrors(details: ValidationDetails | null, fieldName: string): string[] {
  if (!details?.fields) return [];
  const errors = details.fields[fieldName];
  if (Array.isArray(errors)) return errors.map(e => e.message);
  return []; // nested object — drill deeper for sub-fields
}
```

### Error display pattern

```typescript
function handleApiError(error: APIError): void {
  switch (error.code) {
    case 'TOKEN_EXPIRED':
      // handled by the client interceptor — never reaches here
      break;
    case 'SESSION_NOT_FOUND':
      navigate('/sessions');
      toast.error('Session not found');
      break;
    case 'PROVIDER_UNREACHABLE':
      showBanner('LLM provider is offline. Check configuration.');
      break;
    case 'INTERNAL_ERROR':
      toast.error(`Server error (ID: ${requestId})`);
      break;
    default:
      toast.error(error.message);
  }
}
```

---

## 7. Endpoint Reference Summary

### Authentication

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| POST | /api/v1/auth/register | none | Register new account |
| POST | /api/v1/auth/login | none | Login, receive token pair |
| POST | /api/v1/auth/refresh | none | Refresh access token |
| POST | /api/v1/auth/logout | bearer | Revoke refresh token |
| GET  | /api/v1/auth/me | bearer | Get current user profile |
| GET  | /api/v1/auth/api-keys | bearer | List API keys |
| POST | /api/v1/auth/api-keys | bearer | Create API key |
| DELETE | /api/v1/auth/api-keys/{id} | bearer | Revoke API key |

### Sessions

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| POST | /api/v1/sessions | bearer | Create session |
| GET | /api/v1/sessions | bearer | List sessions (paginated; `?include_archived=true` to include archived) |
| GET | /api/v1/sessions/{id} | bearer | Get session details |
| PATCH | /api/v1/sessions/{id} | bearer | Update session name/config |
| DELETE | /api/v1/sessions/{id} | bearer | Archive session |

### Messages

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| POST | /api/v1/sessions/{id}/messages | bearer | Send message, queue agent turn — returns **202 Accepted** (`mode`: `normal`=standard, `think`=deep reasoning pipeline, `delegate`=forced parallel delegation) |
| GET | /api/v1/sessions/{id}/messages | bearer | List history (paginated) |
| DELETE | /api/v1/sessions/{id}/messages | bearer | Clear history |
| WS | /ws/v1/sessions/{id} | bearer/token= | Stream agent output |

### Memory

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | /api/v1/sessions/{id}/memory | bearer | Get memory state |
| DELETE | /api/v1/sessions/{id}/memory | bearer | Clear memory |
| PATCH | /api/v1/sessions/{id}/memory | bearer | Switch memory mode |

### Tools

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | /api/v1/tools | bearer | List all tools (`?search=query` to filter; `?include_mcp=false` to exclude MCP tools) |
| GET | /api/v1/tools/{name} | bearer | Get tool details |
| GET | /api/v1/sessions/{id}/tools | bearer | Get session tool status |
| PATCH | /api/v1/sessions/{id}/tools | bearer | Manage session tools |

### Configuration

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | /api/v1/config | bearer | Get config snapshot |
| PATCH | /api/v1/config | admin | Partial config update |
| POST | /api/v1/config/reload | admin | Reload config from disk |
| GET | /api/v1/config/providers | bearer | List providers |
| GET | /api/v1/config/providers/{name} | bearer | Get provider |
| POST | /api/v1/config/provider | admin | Switch active provider (**removed — returns 410 Gone; use `/config/model` instead**) |
| POST | /api/v1/config/providers/{name}/health | bearer | Provider health check |
| GET | /api/v1/config/models | bearer | List models (`?provider=name` to filter by provider) |
| POST | /api/v1/config/model | admin | Switch active model |
| POST | /api/v1/config/wizard | admin | Start setup wizard (**not yet implemented — returns 501**) |
| POST | /api/v1/config/wizard/{id}/step | admin | Advance wizard step (**not yet implemented — returns 501**) |
| DELETE | /api/v1/config/wizard/{id} | admin | Cancel wizard (**not yet implemented — returns 501**) |

### MCP Servers

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | /api/v1/mcp/servers | bearer | List MCP servers |
| POST | /api/v1/mcp/servers | admin | Add MCP server (**not yet implemented — returns 501**) |
| GET | /api/v1/mcp/servers/{name} | bearer | Get server details |
| DELETE | /api/v1/mcp/servers/{name} | admin | Remove server (**not yet implemented — returns 501**) |
| POST | /api/v1/mcp/servers/{name}/restart | admin | Restart server |

### Assistant Mode

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | /api/v1/assistant/status | bearer | Service status |
| POST | /api/v1/assistant/start | admin | Start service |
| POST | /api/v1/assistant/stop | admin | Stop service |
| GET | /api/v1/assistant/chats | bearer | List chat sessions |
| GET | /api/v1/assistant/chats/{key}/messages | bearer | Per-chat history |
| GET | /api/v1/assistant/scheduled | bearer | List scheduled messages |
| PATCH | /api/v1/assistant/scheduled/{id} | bearer | Edit scheduled message |
| DELETE | /api/v1/assistant/scheduled/{id} | bearer | Cancel scheduled message |
| GET | /api/v1/assistant/deferred | bearer | List deferred records |
| DELETE | /api/v1/assistant/deferred/{key} | bearer | Cancel deferred record |
| GET | /api/v1/assistant/contacts | bearer | List phonebook contacts |
| GET | /api/v1/assistant/guardrails | admin | Guardrail status |
| DELETE | /api/v1/assistant/guardrails/blacklist/{id} | admin | Remove from blacklist |
| GET | /api/v1/assistant/knowledge | bearer | List knowledge facts |
| POST | /api/v1/assistant/knowledge/search | bearer | Semantic search |
| DELETE | /api/v1/assistant/knowledge/{id} | admin | Delete fact |

### Workflows

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| POST | /api/v1/assistant/workflows | admin | Create workflow |
| GET | /api/v1/assistant/workflows | bearer | List workflows |
| GET | /api/v1/assistant/workflows/{id} | bearer | Get workflow |
| PATCH | /api/v1/assistant/workflows/{id} | admin | Update workflow |
| DELETE | /api/v1/assistant/workflows/{id} | admin | Delete workflow |
| POST | /api/v1/assistant/workflows/{id}/documents | admin | Upload document to workflow |
| GET | /api/v1/assistant/workflows/{id}/documents | bearer | List workflow documents |
| DELETE | /api/v1/assistant/workflows/{id}/documents/{name} | admin | Delete workflow document |
| POST | /api/v1/assistant/workflows/{id}/bind | admin | Bind chat to workflow |
| DELETE | /api/v1/assistant/workflows/{id}/bind | admin | Unbind chat from workflow |
| GET | /api/v1/assistant/workflows/bindings | bearer | List all bindings |

### User Management

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | /api/v1/users | admin | List all users |
| POST | /api/v1/users | admin | Create user |
| PATCH | /api/v1/users/{id} | admin | Update user role |
| DELETE | /api/v1/users/{id} | admin | Delete user |

### RAG / Documents

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| POST | /api/v1/rag/documents | admin | Upload and ingest document |
| GET | /api/v1/rag/documents | bearer | List documents |
| GET | /api/v1/rag/documents/{id} | bearer | Get document details |
| DELETE | /api/v1/rag/documents/{id} | admin | Delete document |
| POST | /api/v1/rag/search | bearer | Semantic search |

### Health (unauthenticated)

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | /api/v1/health | none | Liveness check |
| GET | /api/v1/health/ready | none | Readiness check |

### System

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | /api/v1/system/info | bearer | System info |
| POST | /api/v1/system/debug | admin | Toggle debug logging |
| WS | /ws/v1/logs | admin | Live log stream |

---

## 8. Server Configuration Notes

### Environment variables

| Variable | Required | Description |
|----------|----------|-------------|
| `COGTRIX_JWT_SECRET` | **yes** | JWT signing secret (min 32 chars). Generate: `python -c "import secrets; print(secrets.token_hex(32))"` |
| `COGTRIX_DB_URL` | no | Database URL (default `sqlite+aiosqlite:///data/api/cogtrix.db`; use `asyncpg://` for PostgreSQL) |
| `COGTRIX_CORS_ORIGINS` | no | Comma-separated allowed origins (overrides defaults: `localhost:5173`, `localhost:3000`, `app.cogtrix.ai`) |
| `COGTRIX_API_HOST` | no | Bind host (default `0.0.0.0`) |
| `COGTRIX_API_PORT` | no | Bind port (default `8000`) |
| `COGTRIX_API_WORKERS` | no | Number of uvicorn workers (default `1`) |
| `COGTRIX_CONFIG_FILE` | no | Path to config file (JSON or YAML) |
| `COGTRIX_DEBUG` | no | Enable debug logging when set to any non-empty value |

### CLI flags

The API server supports these command-line flags via `python -m src.api`:

```bash
python -m src.api                              # defaults
python -m src.api --debug                      # debug logging to cogtrix-api.log
python -m src.api --log                        # info logging to cogtrix-api.log
python -m src.api --log-file /tmp/api.log      # custom log file
python -m src.api --config-file prod.yaml      # explicit config
python -m src.api --host 0.0.0.0 --port 9000   # custom bind address
python -m src.api --workers 4                  # multiple workers
python -m src.api --reload                     # auto-reload (development)
```

### Interactive API explorer

The server exposes auto-generated API documentation:

| URL | Description |
|-----|-------------|
| `/api/v1/docs` | Swagger UI |
| `/api/v1/redoc` | ReDoc |
| `/api/v1/openapi.json` | OpenAPI 3.x schema |

### Assistant auto-start

If `services.assistant.auto_start: true` is set in the config file, the assistant
service starts automatically at boot. Calling `POST /api/v1/assistant/start` when
the service is already running returns `409 ASSISTANT_ALREADY_RUNNING`.
