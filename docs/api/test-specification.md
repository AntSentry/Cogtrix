# Cogtrix API Test Specification

**Status:** Authoritative master test plan
**Produced by:** api_designer
**Date:** 2026-03-06
**Scope:** All REST endpoints, WebSocket protocol, Pydantic schema validation, DB repository query paths, and the validation translation layer.

---

## How to Use This Document

Each section covers a schema or endpoint group. Test cases are numbered for traceability.
Prefix convention: `SCH-` for schema-level unit tests, `EP-` for endpoint integration tests,
`DB-` for repository/query tests, `VAL-` for validation translation tests, `WS-` for WebSocket tests.

---

## Part 1 — Schema Validation Tests

### 1.1 `RegisterRequest`

Fields:
- `username`: str, required, min_length=3, max_length=64, pattern=`^[a-zA-Z0-9_-]+$`
- `email`: EmailStr, required
- `password`: str, required, min_length=8, max_length=128

| ID | Description | Input | Expected |
|----|-------------|-------|----------|
| SCH-REG-001 | Happy path | `{username:"alice", email:"alice@example.com", password:"s3cur3P@ss"}` | Valid |
| SCH-REG-002 | Username at minimum length (3 chars) | `{username:"abc", ...}` | Valid |
| SCH-REG-003 | Username at maximum length (64 chars) | `{username:"a"*64, ...}` | Valid |
| SCH-REG-004 | Username too short (2 chars) | `{username:"ab", ...}` | 422, code TOO_SHORT, message "Username must be at least 3 characters." |
| SCH-REG-005 | Username too long (65 chars) | `{username:"a"*65, ...}` | 422, code TOO_LONG, message "Username must be at most 64 characters." |
| SCH-REG-006 | Username with invalid chars — space | `{username:"alice bob", ...}` | 422, code INVALID_FORMAT |
| SCH-REG-007 | Username with invalid chars — @ | `{username:"alice@x", ...}` | 422, code INVALID_FORMAT |
| SCH-REG-008 | Username with invalid chars — dot | `{username:"alice.b", ...}` | 422, code INVALID_FORMAT |
| SCH-REG-009 | Username with valid special chars — hyphen and underscore | `{username:"alice_b-1", ...}` | Valid |
| SCH-REG-010 | Password at minimum length (8 chars) | `{..., password:"12345678"}` | Valid |
| SCH-REG-011 | Password at maximum length (128 chars) | `{..., password:"x"*128}` | Valid |
| SCH-REG-012 | Password too short (7 chars) | `{..., password:"1234567"}` | 422, code TOO_SHORT, message "Password must be at least 8 characters." |
| SCH-REG-013 | Password too long (129 chars) | `{..., password:"x"*129}` | 422, code TOO_LONG, message "Password must be at most 128 characters." |
| SCH-REG-014 | Invalid email — missing @ | `{..., email:"notanemail"}` | 422, code INVALID_VALUE |
| SCH-REG-015 | Invalid email — missing domain | `{..., email:"user@"}` | 422, code INVALID_VALUE |
| SCH-REG-016 | Email normalised to lowercase by repo | `{..., email:"ALICE@EXAMPLE.COM"}` | Valid (stored lowercase) |
| SCH-REG-017 | Missing username | `{email:"...", password:"..."}` | 422, code REQUIRED |
| SCH-REG-018 | Missing email | `{username:"...", password:"..."}` | 422, code REQUIRED |
| SCH-REG-019 | Missing password | `{username:"...", email:"..."}` | 422, code REQUIRED |
| SCH-REG-020 | Username as integer (type error) | `{username:42, ...}` | 422 (Pydantic coerces int to str "42" — length check passes if >= 3; verify str coercion is intentional) |
| SCH-REG-021 | Null username | `{username:null, ...}` | 422, code REQUIRED |
| SCH-REG-022 | Extra field ignored | `{username:"alice", email:"...", password:"...", extra:"x"}` | Valid (extra fields silently ignored per Pydantic default) |
| SCH-REG-023 | Username empty string | `{username:"", ...}` | 422, code TOO_SHORT |
| SCH-REG-024 | Password empty string | `{..., password:""}` | 422, code TOO_SHORT |

### 1.2 `LoginRequest`

Fields:
- `username`: str, required (no length constraints — accepts email or username)
- `password`: str, required

| ID | Description | Input | Expected |
|----|-------------|-------|----------|
| SCH-LOG-001 | Happy path with username | `{username:"alice", password:"s3cur3P@ss"}` | Valid |
| SCH-LOG-002 | Happy path with email | `{username:"alice@example.com", password:"s3cur3P@ss"}` | Valid |
| SCH-LOG-003 | Missing username | `{password:"..."}` | 422, code REQUIRED |
| SCH-LOG-004 | Missing password | `{username:"..."}` | 422, code REQUIRED |
| SCH-LOG-005 | Empty username string | `{username:"", password:"..."}` | Valid at schema level (no min_length on LoginRequest.username) |
| SCH-LOG-006 | Null fields | `{username:null, password:null}` | 422, code REQUIRED |

### 1.3 `APIKeyCreateRequest`

Fields:
- `label`: str, required, max_length=128
- `expires_in_days`: int|null, optional, ge=1, le=3650

| ID | Description | Input | Expected |
|----|-------------|-------|----------|
| SCH-AKC-001 | Happy path no expiry | `{label:"CI key"}` | Valid, expires_in_days=None |
| SCH-AKC-002 | Happy path with expiry | `{label:"CI key", expires_in_days:90}` | Valid |
| SCH-AKC-003 | Minimum expiry (1 day) | `{label:"x", expires_in_days:1}` | Valid |
| SCH-AKC-004 | Maximum expiry (3650 days) | `{label:"x", expires_in_days:3650}` | Valid |
| SCH-AKC-005 | Expiry below minimum (0 days) | `{label:"x", expires_in_days:0}` | 422, code OUT_OF_RANGE |
| SCH-AKC-006 | Expiry below minimum (-1 days) | `{label:"x", expires_in_days:-1}` | 422, code OUT_OF_RANGE |
| SCH-AKC-007 | Expiry above maximum (3651 days) | `{label:"x", expires_in_days:3651}` | 422, code OUT_OF_RANGE |
| SCH-AKC-008 | Label at maximum length (128 chars) | `{label:"x"*128}` | Valid |
| SCH-AKC-009 | Label exceeds maximum (129 chars) | `{label:"x"*129}` | 422, code TOO_LONG, message "Label must be at most 128 characters." |
| SCH-AKC-010 | Missing label | `{}` | 422, code REQUIRED |
| SCH-AKC-011 | Null label | `{label:null}` | 422, code REQUIRED |
| SCH-AKC-012 | Expiry as float | `{label:"x", expires_in_days:1.5}` | 422, code TYPE_MISMATCH |
| SCH-AKC-013 | Expiry as null explicitly | `{label:"x", expires_in_days:null}` | Valid (null = no expiry) |

### 1.4 `SessionCreateRequest`

Fields:
- `name`: str, optional, default=`_default_session_name()` ("Session YYYY-MM-DD HH:MM"), max_length=256
- `config`: SessionConfig, optional, default=SessionConfig()

SessionConfig fields (all optional, all default None):
- `model`: str|None
- `memory_mode`: Literal["conversation","code","reasoning"]|None
- `system_prompt`: str|None, max_length=32768
- `prompt_optimizer`: bool|None
- `parallel_tool_execution`: bool|None
- `context_compression`: bool|None
- `max_steps`: int|None, ge=1, le=200

| ID | Description | Input | Expected |
|----|-------------|-------|----------|
| SCH-SES-001 | Minimal — no body at all | `{}` | Valid; name="Session YYYY-MM-DD HH:MM" (auto-generated), config=all None |
| SCH-SES-002 | Custom name | `{name:"My research session"}` | Valid |
| SCH-SES-003 | Name at max length (256 chars) | `{name:"x"*256}` | Valid |
| SCH-SES-004 | Name exceeds max length (257 chars) | `{name:"x"*257}` | 422, code TOO_LONG |
| SCH-SES-005 | All config fields specified | `{config:{model:"gpt-4.1-mini",memory_mode:"conversation",system_prompt:"You are helpful.",prompt_optimizer:true,parallel_tool_execution:true,context_compression:true,max_steps:25}}` | Valid |
| SCH-SES-006 | Invalid memory_mode | `{config:{memory_mode:"invalid"}}` | 422, code INVALID_CHOICE |
| SCH-SES-007 | max_steps at minimum (1) | `{config:{max_steps:1}}` | Valid |
| SCH-SES-008 | max_steps at maximum (200) | `{config:{max_steps:200}}` | Valid |
| SCH-SES-009 | max_steps below minimum (0) | `{config:{max_steps:0}}` | 422, code OUT_OF_RANGE |
| SCH-SES-010 | max_steps above maximum (201) | `{config:{max_steps:201}}` | 422, code OUT_OF_RANGE |
| SCH-SES-011 | system_prompt at max (32768 chars) | `{config:{system_prompt:"x"*32768}}` | Valid |
| SCH-SES-012 | system_prompt exceeds max (32769 chars) | `{config:{system_prompt:"x"*32769}}` | 422, code TOO_LONG |
| SCH-SES-013 | prompt_optimizer as string "true" | `{config:{prompt_optimizer:"true"}}` | Valid (Pydantic coerces str "true" to bool in some modes — verify expected coercion behavior) |
| SCH-SES-014 | max_steps as float | `{config:{max_steps:1.5}}` | 422, code TYPE_MISMATCH |
| SCH-SES-015 | memory_mode: "code" | `{config:{memory_mode:"code"}}` | Valid |
| SCH-SES-016 | memory_mode: "reasoning" | `{config:{memory_mode:"reasoning"}}` | Valid |

### 1.5 `SessionPatchRequest`

Fields:
- `name`: str|None, optional, max_length=256
- `config`: SessionConfig|None, optional

| ID | Description | Input | Expected |
|----|-------------|-------|----------|
| SCH-PAT-001 | Empty body (no-op patch) | `{}` | Valid; no fields changed |
| SCH-PAT-002 | Name only | `{name:"New name"}` | Valid |
| SCH-PAT-003 | Config only — partial | `{config:{model:"gpt-4.1-mini"}}` | Valid; only model changed |
| SCH-PAT-004 | Name + config | `{name:"X", config:{max_steps:10}}` | Valid |
| SCH-PAT-005 | Name exceeds max | `{name:"x"*257}` | 422 |
| SCH-PAT-006 | max_steps out of range in patch | `{config:{max_steps:0}}` | 422 |
| SCH-PAT-007 | Null name explicitly | `{name:null}` | Valid; name not changed (null = omitted) |

### 1.6 `SendMessageRequest`

Fields:
- `content`: str, required, min_length=1, max_length=65536
- `mode`: Literal["normal","think","delegate"], default="normal"
- `optimize_prompt`: bool|None, default=None

| ID | Description | Input | Expected |
|----|-------------|-------|----------|
| SCH-MSG-001 | Happy path minimal | `{content:"Hello"}` | Valid; mode="normal", optimize_prompt=None |
| SCH-MSG-002 | Content at minimum (1 char) | `{content:"x"}` | Valid |
| SCH-MSG-003 | Content at maximum (65536 chars) | `{content:"x"*65536}` | Valid |
| SCH-MSG-004 | Content empty string | `{content:""}` | 422, code TOO_SHORT, message "Message cannot be empty." |
| SCH-MSG-005 | Content exceeds maximum (65537 chars) | `{content:"x"*65537}` | 422, code TOO_LONG, message "Message exceeds the 65,536 character limit." |
| SCH-MSG-006 | Missing content | `{mode:"normal"}` | 422, code REQUIRED |
| SCH-MSG-007 | Null content | `{content:null, mode:"normal"}` | 422, code REQUIRED |
| SCH-MSG-008 | Mode: "think" | `{content:"x", mode:"think"}` | Valid |
| SCH-MSG-009 | Mode: "delegate" | `{content:"x", mode:"delegate"}` | Valid |
| SCH-MSG-010 | Mode: invalid value | `{content:"x", mode:"stream"}` | 422, code INVALID_CHOICE |
| SCH-MSG-011 | optimize_prompt: true | `{content:"x", optimize_prompt:true}` | Valid |
| SCH-MSG-012 | optimize_prompt: false | `{content:"x", optimize_prompt:false}` | Valid |
| SCH-MSG-013 | optimize_prompt: null | `{content:"x", optimize_prompt:null}` | Valid; uses session setting |
| SCH-MSG-014 | Content with only whitespace — single space | `{content:" "}` | Valid at schema level (min_length=1 is satisfied by the space); agent behavior differs |
| SCH-MSG-015 | Content with Unicode | `{content:"Hello 世界 🌍"}` | Valid |

### 1.7 `ClearHistoryRequest`

Fields:
- `keep_last`: int|None, optional, default=None, ge=0

| ID | Description | Input | Expected |
|----|-------------|-------|----------|
| SCH-CLR-001 | Omit body entirely (null body) | no body | Valid; keep_last=0 applied |
| SCH-CLR-002 | keep_last=0 explicitly | `{keep_last:0}` | Valid; clears all |
| SCH-CLR-003 | keep_last=10 | `{keep_last:10}` | Valid; keeps last 10 |
| SCH-CLR-004 | keep_last=-1 | `{keep_last:-1}` | 422, code OUT_OF_RANGE |
| SCH-CLR-005 | keep_last as null | `{keep_last:null}` | Valid; null means clear all |
| SCH-CLR-006 | keep_last as float | `{keep_last:1.5}` | 422, code TYPE_MISMATCH |

### 1.8 `ToolConfirmRequest`

Fields:
- `confirmation_id`: str, required
- `action`: Literal["allow","deny","allow_all","disable","forbid_all","cancel"], required

| ID | Description | Input | Expected |
|----|-------------|-------|----------|
| SCH-TCF-001 | action: "allow" | `{confirmation_id:"conf_abc", action:"allow"}` | Valid |
| SCH-TCF-002 | action: "deny" | `{..., action:"deny"}` | Valid |
| SCH-TCF-003 | action: "allow_all" | `{..., action:"allow_all"}` | Valid |
| SCH-TCF-004 | action: "disable" | `{..., action:"disable"}` | Valid |
| SCH-TCF-005 | action: "forbid_all" | `{..., action:"forbid_all"}` | Valid |
| SCH-TCF-006 | action: "cancel" | `{..., action:"cancel"}` | Valid |
| SCH-TCF-007 | action: invalid literal | `{confirmation_id:"x", action:"yes"}` | 422, code INVALID_CHOICE |
| SCH-TCF-008 | Missing confirmation_id | `{action:"allow"}` | 422, code REQUIRED |
| SCH-TCF-009 | Missing action | `{confirmation_id:"x"}` | 422, code REQUIRED |
| SCH-TCF-010 | Empty confirmation_id | `{confirmation_id:"", action:"allow"}` | Valid at schema level (no min_length); business logic may reject |

### 1.9 `MemoryModeSwitchRequest`

Fields:
- `mode`: MemoryMode (Literal["conversation","code","reasoning"]), required

| ID | Description | Input | Expected |
|----|-------------|-------|----------|
| SCH-MEM-001 | mode: "conversation" | `{mode:"conversation"}` | Valid |
| SCH-MEM-002 | mode: "code" | `{mode:"code"}` | Valid |
| SCH-MEM-003 | mode: "reasoning" | `{mode:"reasoning"}` | Valid |
| SCH-MEM-004 | mode: invalid | `{mode:"vector"}` | 422, code INVALID_CHOICE |
| SCH-MEM-005 | Missing mode | `{}` | 422, code REQUIRED |
| SCH-MEM-006 | mode: null | `{mode:null}` | 422, code REQUIRED |

### 1.10 `ToolActionRequest`

Fields (all optional, all list[str]|None, default None):
- `load`, `unload`, `enable`, `disable`, `auto_approve`, `revoke_approval`

| ID | Description | Input | Expected |
|----|-------------|-------|----------|
| SCH-TAR-001 | Empty body | `{}` | Valid; all fields None |
| SCH-TAR-002 | load only | `{load:["web_search"]}` | Valid |
| SCH-TAR-003 | disable only | `{disable:["shell"]}` | Valid |
| SCH-TAR-004 | Multiple actions in one request | `{load:["web_search"], disable:["shell"]}` | Valid at schema level; business logic may process in order |
| SCH-TAR-005 | load as string not list | `{load:"web_search"}` | 422, code TYPE_MISMATCH |
| SCH-TAR-006 | Empty list for load | `{load:[]}` | Valid at schema level |
| SCH-TAR-007 | auto_approve list | `{auto_approve:["read_file","web_search"]}` | Valid |
| SCH-TAR-008 | revoke_approval list | `{revoke_approval:["web_search"]}` | Valid |

### 1.11 `MCPServerAddRequest`

Fields:
- `name`: str, required, max_length=64, pattern=`^[a-zA-Z0-9_-]+$`
- `transport`: Literal["stdio","sse"], required
- `url`: str|None, optional
- `command`: str|None, optional
- `args`: list[str], optional, default=[]
- `requires_confirmation`: bool, default=True
- `env`: dict[str,str]|None, optional

| ID | Description | Input | Expected |
|----|-------------|-------|----------|
| SCH-MCP-001 | stdio with command | `{name:"my-server",transport:"stdio",command:"npx",args:["@mcp/fs","/data"]}` | Valid |
| SCH-MCP-002 | sse with url | `{name:"my-server",transport:"sse",url:"http://localhost:9000/sse"}` | Valid |
| SCH-MCP-003 | name with invalid chars — dot | `{name:"my.server",transport:"stdio"}` | 422, code INVALID_FORMAT |
| SCH-MCP-004 | name with space | `{name:"my server",transport:"stdio"}` | 422, code INVALID_FORMAT |
| SCH-MCP-005 | name at max length (64 chars) | `{name:"a"*64, transport:"stdio"}` | Valid |
| SCH-MCP-006 | name exceeds max (65 chars) | `{name:"a"*65, transport:"stdio"}` | 422, code TOO_LONG |
| SCH-MCP-007 | name empty string | `{name:"",transport:"stdio"}` | 422, code TOO_SHORT (length=0 violates pattern; also empty) |
| SCH-MCP-008 | transport invalid | `{name:"x",transport:"grpc"}` | 422, code INVALID_CHOICE |
| SCH-MCP-009 | Missing name | `{transport:"stdio"}` | 422, code REQUIRED |
| SCH-MCP-010 | Missing transport | `{name:"x"}` | 422, code REQUIRED |
| SCH-MCP-011 | requires_confirmation: false | `{name:"x",transport:"stdio",requires_confirmation:false}` | Valid |
| SCH-MCP-012 | env dict | `{name:"x",transport:"stdio",env:{"API_KEY":"secret"}}` | Valid |
| SCH-MCP-013 | env with non-string value | `{name:"x",transport:"stdio",env:{"PORT":8080}}` | 422, code TYPE_MISMATCH (dict[str,str] requires string values) |

### 1.12 `KnowledgeSearchRequest`

Fields:
- `query`: str, required, min_length=1, max_length=1024
- `top_k`: int, default=10, ge=1, le=100

| ID | Description | Input | Expected |
|----|-------------|-------|----------|
| SCH-KSR-001 | Happy path | `{query:"What does Alice eat?"}` | Valid; top_k=10 |
| SCH-KSR-002 | query at minimum (1 char) | `{query:"x"}` | Valid |
| SCH-KSR-003 | query at maximum (1024 chars) | `{query:"x"*1024}` | Valid |
| SCH-KSR-004 | query empty string | `{query:""}` | 422, code TOO_SHORT |
| SCH-KSR-005 | query exceeds max (1025 chars) | `{query:"x"*1025}` | 422, code TOO_LONG |
| SCH-KSR-006 | top_k at minimum (1) | `{query:"x", top_k:1}` | Valid |
| SCH-KSR-007 | top_k at maximum (100) | `{query:"x", top_k:100}` | Valid |
| SCH-KSR-008 | top_k below minimum (0) | `{query:"x", top_k:0}` | 422, code OUT_OF_RANGE |
| SCH-KSR-009 | top_k above maximum (101) | `{query:"x", top_k:101}` | 422, code OUT_OF_RANGE |
| SCH-KSR-010 | Missing query | `{top_k:5}` | 422, code REQUIRED |

### 1.13 `RAGSearchRequest`

Fields:
- `query`: str, required, min_length=1, max_length=2048
- `top_k`: int, default=5, ge=1, le=50
- `document_ids`: list[str]|None, optional

| ID | Description | Input | Expected |
|----|-------------|-------|----------|
| SCH-RAG-001 | Happy path | `{query:"climate strategies"}` | Valid; top_k=5, document_ids=None |
| SCH-RAG-002 | query at max (2048 chars) | `{query:"x"*2048}` | Valid |
| SCH-RAG-003 | query exceeds max (2049 chars) | `{query:"x"*2049}` | 422, code TOO_LONG |
| SCH-RAG-004 | top_k at minimum (1) | `{query:"x", top_k:1}` | Valid |
| SCH-RAG-005 | top_k at maximum (50) | `{query:"x", top_k:50}` | Valid |
| SCH-RAG-006 | top_k above max (51) | `{query:"x", top_k:51}` | 422, code OUT_OF_RANGE |
| SCH-RAG-007 | top_k below min (0) | `{query:"x", top_k:0}` | 422, code OUT_OF_RANGE |
| SCH-RAG-008 | document_ids provided | `{query:"x", document_ids:["uuid-1","uuid-2"]}` | Valid |
| SCH-RAG-009 | document_ids empty list | `{query:"x", document_ids:[]}` | Valid (search all, semantically equivalent to null) |
| SCH-RAG-010 | document_ids as string not list | `{query:"x", document_ids:"uuid-1"}` | 422, code TYPE_MISMATCH |

### 1.14 `ScheduledMessageEditRequest`

Fields:
- `text`: str|None, optional, max_length=4096
- `send_at`: datetime|None, optional

| ID | Description | Input | Expected |
|----|-------------|-------|----------|
| SCH-SME-001 | Both fields | `{text:"Hello", send_at:"2026-06-01T12:00:00Z"}` | Valid |
| SCH-SME-002 | Text only | `{text:"Hello"}` | Valid |
| SCH-SME-003 | send_at only | `{send_at:"2026-06-01T12:00:00Z"}` | Valid |
| SCH-SME-004 | Empty body | `{}` | Valid (no-op at schema level) |
| SCH-SME-005 | text at max (4096 chars) | `{text:"x"*4096}` | Valid |
| SCH-SME-006 | text exceeds max (4097 chars) | `{text:"x"*4097}` | 422, code TOO_LONG, message "Text must be at most 4,096 characters." |
| SCH-SME-007 | send_at: invalid datetime | `{send_at:"not-a-date"}` | 422, code TYPE_MISMATCH |
| SCH-SME-008 | send_at: Unix timestamp as int | `{send_at:1800000000}` | Valid (Pydantic parses Unix timestamps) |
| SCH-SME-009 | text: null explicitly | `{text:null}` | Valid (leaves text unchanged) |

### 1.15 `ModelSwitchRequest` (provider endpoint deprecated)

> **Note:** `POST /api/v1/config/provider` is deprecated and returns `410 GONE` regardless of body. There is no `ProviderSwitchRequest` schema. Endpoint tests should verify the 410 response and `GONE` error code.

| ID | Description | Input | Expected |
|----|-------------|-------|----------|
| SCH-MSW-001 | Valid model switch | `{model:"gpt-4.1-mini"}` | Valid |
| SCH-MSW-002 | Missing model | `{}` | 422, code REQUIRED |
| SCH-MSW-003 | model as null | `{model:null}` | 422, code REQUIRED |

### 1.16 `ConfigPatchRequest`

Fields (all bool|None, all optional):
- `debug`, `verbose`, `prompt_optimizer`, `parallel_tool_execution`, `context_compression`

| ID | Description | Input | Expected |
|----|-------------|-------|----------|
| SCH-CFG-001 | All fields true | `{debug:true,verbose:true,prompt_optimizer:true,parallel_tool_execution:true,context_compression:true}` | Valid |
| SCH-CFG-002 | Empty body | `{}` | Valid; no-op |
| SCH-CFG-003 | debug as string | `{debug:"true"}` | 422, code TYPE_MISMATCH |
| SCH-CFG-004 | All nulls | `{debug:null,verbose:null}` | Valid; resets to default |

### 1.17 `WizardStartRequest` and `WizardStepRequest`

| ID | Description | Input | Expected |
|----|-------------|-------|----------|
| SCH-WIZ-001 | Minimal start | `{}` | Valid; docs_url=None, edit_existing=false |
| SCH-WIZ-002 | With docs_url | `{docs_url:"https://example.com/docs"}` | Valid |
| SCH-WIZ-003 | edit_existing true | `{edit_existing:true}` | Valid |
| SCH-WIZ-004 | Step with answer | `{answer:"openai"}` | Valid |
| SCH-WIZ-005 | Step with data | `{data:{provider_type:"openai",api_key:"sk-..."}}` | Valid |
| SCH-WIZ-006 | Step empty | `{}` | Valid; answer=None, data=None |

### 1.18 `DebugToggleRequest`

Fields:
- `debug`: bool|None, optional, default=None
- `verbose`: bool|None, optional, default=None

| ID | Description | Input | Expected |
|----|-------------|-------|----------|
| SCH-DBG-001 | debug only | `{debug:true}` | Valid; verbose=None |
| SCH-DBG-002 | debug + verbose | `{debug:false, verbose:true}` | Valid |
| SCH-DBG-003 | Missing debug | `{verbose:false}` | Valid; debug=None (toggles current state) |
| SCH-DBG-004 | debug as string | `{debug:"true"}` | 422, code TYPE_MISMATCH |

### 1.19 `AssistantStartRequest`

Fields:
- `force_restart`: bool, default=False

| ID | Description | Input | Expected |
|----|-------------|-------|----------|
| SCH-AST-001 | Empty body | `{}` | Valid; force_restart=false |
| SCH-AST-002 | force_restart true | `{force_restart:true}` | Valid |
| SCH-AST-003 | force_restart as string | `{force_restart:"true"}` | 422, code TYPE_MISMATCH |

### 1.20 `CampaignCreateRequest`

Fields:
- `name`: str, required, min_length=1, max_length=256
- `goal`: str, required, min_length=1, max_length=1024
- `instructions`: str, required, min_length=1, max_length=8192
- `targets`: list[CampaignTargetIn], required, min_length=1, max_length=100
- `max_follow_ups`: int, default=3, ge=0, le=20
- `follow_up_interval_hours`: float, default=24.0, ge=0.5, le=720.0
- `auto_launch`: bool, default=False

| ID | Description | Input | Expected |
|----|-------------|-------|----------|
| SCH-CAM-001 | Happy path | `{name:"Spring sale", goal:"Schedule meetings", instructions:"Reach out about bikes", targets:[{contact_name:"Alice",channel:"whatsapp"}]}` | Valid |
| SCH-CAM-002 | Missing name | `{goal:"...", instructions:"...", targets:[...]}` | 422, code REQUIRED |
| SCH-CAM-003 | Missing goal | `{name:"...", instructions:"...", targets:[...]}` | 422, code REQUIRED |
| SCH-CAM-004 | Missing instructions | `{name:"...", goal:"...", targets:[...]}` | 422, code REQUIRED |
| SCH-CAM-005 | Missing targets | `{name:"...", goal:"...", instructions:"..."}` | 422, code REQUIRED |
| SCH-CAM-006 | Empty targets list | `{..., targets:[]}` | 422 (min_length=1) |
| SCH-CAM-007 | targets exceeds max (101 entries) | 101 target objects | 422 (max_length=100) |
| SCH-CAM-008 | max_follow_ups at minimum (0) | `{..., max_follow_ups:0}` | Valid; 0 = no follow-ups |
| SCH-CAM-009 | max_follow_ups exceeds max (21) | `{..., max_follow_ups:21}` | 422, code OUT_OF_RANGE |
| SCH-CAM-010 | follow_up_interval_hours below min (0.4) | `{..., follow_up_interval_hours:0.4}` | 422, code OUT_OF_RANGE |
| SCH-CAM-011 | follow_up_interval_hours at max (720.0) | `{..., follow_up_interval_hours:720.0}` | Valid |
| SCH-CAM-012 | auto_launch true — creates and immediately launches | `{..., auto_launch:true}` | Valid; campaign.status="active" after creation |
| SCH-CAM-013 | name empty string | `{name:"", ...}` | 422, code TOO_SHORT |
| SCH-CAM-014 | name at max (256 chars) | `{name:"x"*256, ...}` | Valid |

### 1.21 `CampaignUpdateRequest`

Fields (all optional):
- `name`: str|None, max_length=256
- `goal`: str|None, max_length=1024
- `instructions`: str|None, max_length=8192
- `status`: CampaignStatus|None (one of: "draft","active","paused","completed","cancelled")
- `max_follow_ups`: int|None, ge=0, le=20
- `follow_up_interval_hours`: float|None, ge=0.5, le=720.0

| ID | Description | Input | Expected |
|----|-------------|-------|----------|
| SCH-CUP-001 | Empty body (no-op patch) | `{}` | Valid |
| SCH-CUP-002 | Status update to paused | `{status:"paused"}` | Valid |
| SCH-CUP-003 | Invalid status value | `{status:"finished"}` | 422, code INVALID_CHOICE |
| SCH-CUP-004 | name exceeds max | `{name:"x"*257}` | 422, code TOO_LONG |
| SCH-CUP-005 | max_follow_ups out of range | `{max_follow_ups:21}` | 422, code OUT_OF_RANGE |

---

## Part 2 — Endpoint Integration Tests

### 2.1 Auth Endpoints

#### `POST /api/v1/auth/register`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-REG-001 | First user becomes admin | No users in DB | 201; role="admin" |
| EP-REG-002 | Second user becomes regular user | One user exists | 201; role="user" |
| EP-REG-003 | Duplicate username | User "alice" exists | 409, code USERNAME_TAKEN or CONFLICT |
| EP-REG-004 | Duplicate email (case-insensitive) | User with "alice@example.com" exists; register with "ALICE@EXAMPLE.COM" | 409, conflict on email |
| EP-REG-005 | Concurrent first-user registrations | Two simultaneous requests, no users exist | Exactly one gets admin; both succeed with 201 |
| EP-REG-006 | No auth required | No Authorization header | 201 (register is public) |
| EP-REG-007 | Invalid request body | `{username:"ab"}` (too short) | 422 |

#### `POST /api/v1/auth/login`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-LOG-001 | Login with username | User "alice" exists | 200; TokenPair returned |
| EP-LOG-002 | Login with email | User "alice@example.com" exists | 200; TokenPair returned |
| EP-LOG-003 | Wrong password | User exists | 401, code UNAUTHORIZED |
| EP-LOG-004 | Non-existent user | No such user | 401, code UNAUTHORIZED |
| EP-LOG-005 | TokenPair structure | Successful login | access_token present, refresh_token present, token_type="bearer", expires_in>0 |
| EP-LOG-006 | JWT claims structure | Decode access_token | sub=user_id, exp present, iat present, scope present |
| EP-LOG-007 | Email login case-insensitive | User "alice@example.com", login with "ALICE@EXAMPLE.COM" | 200 |

#### `POST /api/v1/auth/refresh`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-REF-001 | Valid refresh token | Login, use refresh_token | 200; new TokenPair |
| EP-REF-002 | Reuse of refresh token (single-use rotation) | Refresh once, reuse the same token | 401; old token revoked |
| EP-REF-003 | Expired refresh token | Token expired (30+ days old) | 401, code TOKEN_EXPIRED |
| EP-REF-004 | Revoked refresh token | Token explicitly revoked | 401 |
| EP-REF-005 | Invalid token value | Random string | 401 |
| EP-REF-006 | No auth header needed | Refresh token in body, no Bearer header | 200 (refresh uses body, not header) |

#### `POST /api/v1/auth/logout`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-OUT-001 | Valid logout | Authenticated | 200; refresh tokens revoked |
| EP-OUT-002 | No auth | No header | 401 |
| EP-OUT-003 | Expired JWT | Expired token | 401, code TOKEN_EXPIRED |

#### `GET /api/v1/auth/me`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-ME-001 | Get own profile | Authenticated | 200; UserOut with correct fields |
| EP-ME-002 | No auth | No header | 401 |
| EP-ME-003 | UserOut structure | Authenticated | id (UUID), username, email, role, created_at all present |

#### API Key endpoints

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-AK-001 | Create API key — no expiry | Authenticated | 201; key field present in response |
| EP-AK-002 | Create API key — with expiry | `{label:"x", expires_in_days:30}` | 201; expires_at populated |
| EP-AK-003 | Raw key returned only on creation | Create, then GET list | Second response has key=null |
| EP-AK-004 | List API keys | Multiple keys created | 200; CursorPage[APIKeyOut] |
| EP-AK-005 | Revoked keys excluded from list | Revoke a key, then list | Revoked key not in list |
| EP-AK-006 | Delete (revoke) API key | Create a key | 200; key.revoked=true |
| EP-AK-007 | Delete non-existent key | Random UUID | 404 |
| EP-AK-008 | Use API key in Authorization header | Create key, use key in Bearer header | 200 |
| EP-AK-009 | Use expired API key | Create with expires_in_days=1, manipulate DB to set expires_at in past | 401, TOKEN_EXPIRED |
| EP-AK-010 | Cannot access other user's keys | User B requests User A's key ID | 403 or 404 |
| EP-AK-011 | No auth for create | No header | 401 |

### 2.2 Session Endpoints

#### `POST /api/v1/sessions`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-SES-001 | Create minimal session | Authenticated | 201; SessionOut with id, state="idle", defaults |
| EP-SES-002 | Create with all config fields | Full SessionCreateRequest | 201; config echoed back |
| EP-SES-003 | Name defaults to auto-generated | No name in body | 201; name="Session YYYY-MM-DD HH:MM" (auto-generated from current UTC time) |
| EP-SES-004 | Session is initially idle | Create session | state="idle" |
| EP-SES-005 | No auth | No header | 401 |
| EP-SES-006 | Expired JWT | Expired token | 401, TOKEN_EXPIRED |
| EP-SES-007 | TokenCounts initialised to zero | Create session | input_tokens=0, output_tokens=0, context_window=0 |
| EP-SES-008 | active_tools initially empty | Create session | active_tools=[] |
| EP-SES-009 | created_at and updated_at populated | Create session | Both timestamps present, ISO 8601 UTC format |
| EP-SES-010 | archived_at is null on creation | Create session | archived_at=null |
| EP-SES-011 | owner_id matches authenticated user | Create session | owner_id == current_user.id |

#### `GET /api/v1/sessions`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-LST-001 | List own sessions | User has 3 sessions | 200; 3 items |
| EP-LST-002 | Other user's sessions not returned | Two users; each has sessions | Each user sees only their own |
| EP-LST-003 | Admin sees all sessions | Admin authenticated | All users' sessions returned |
| EP-LST-004 | Archived sessions excluded by default | Some archived | archived not in list |
| EP-LST-005 | include_archived=true | Some archived | Archived sessions included |
| EP-LST-006 | Pagination — first page | 25 sessions, limit=20 | 20 items, has_more=true, next_cursor present |
| EP-LST-007 | Pagination — second page | 25 sessions, limit=20 | 5 items, has_more=false, next_cursor=null |
| EP-LST-008 | Pagination — empty | No sessions | 0 items, has_more=false |
| EP-LST-009 | Invalid cursor | `?cursor=not-base64!!!` | 400, code INVALID_CURSOR |
| EP-LST-010 | Cursor from deleted session | Session used as cursor then deleted; cursor still used | Graceful: returns 0 items after cursor (repository returns empty when cursor_row is None) |
| EP-LST-011 | limit clamped to max (100) | `?limit=9999` | Max 100 items returned |
| EP-LST-012 | limit clamped to min (1) | `?limit=0` | 1 item returned |
| EP-LST-013 | Ordered by updated_at desc | Create sessions, update one | Most recently updated first |
| EP-LST-014 | No auth | No header | 401 |

#### `GET /api/v1/sessions/{id}`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-GET-001 | Get own session | Session exists | 200; SessionOut |
| EP-GET-002 | Session not found | Random UUID | 404, SESSION_NOT_FOUND |
| EP-GET-003 | Another user's session | User B requests User A's session | 403, FORBIDDEN |
| EP-GET-004 | Admin can get any session | Admin requests any session | 200 |
| EP-GET-005 | Archived session accessible | Archived session, direct GET | 200 (archived sessions are still retrievable by ID) |
| EP-GET-006 | No auth | No header | 401 |
| EP-GET-007 | State reflects live session | Session is warm | agent_state reflects live state |

#### `PATCH /api/v1/sessions/{id}`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-PAT-001 | Rename session | `{name:"New name"}` | 200; name updated |
| EP-PAT-002 | Update config | `{config:{max_steps:10}}` | 200; config merged |
| EP-PAT-003 | Config merge — existing fields preserved | Session has model="gpt-4.1-mini"; patch only max_steps | 200; model still "gpt-4.1-mini" |
| EP-PAT-004 | Empty patch (no-op) | `{}` | 200; no changes |
| EP-PAT-005 | Provider/model change rebuilds LLM | `{config:{model:"gpt-4.1-mini"}}` | 200; live session LLM rebuilt |
| EP-PAT-006 | Patch rejected during active turn | Turn running | 409, code TURN_IN_PROGRESS |
| EP-PAT-007 | Session not found | Random UUID | 404, SESSION_NOT_FOUND |
| EP-PAT-008 | Another user's session | User B requests User A's | 403, FORBIDDEN |
| EP-PAT-009 | Admin patches any session | Admin | 200 |
| EP-PAT-010 | No auth | No header | 401 |
| EP-PAT-011 | Invalid config value | `{config:{max_steps:0}}` | 422 |
| EP-PAT-012 | Unknown model alias | `{config:{model:"nonexistent-model"}}` | 422, code MODEL_NOT_FOUND |

#### `DELETE /api/v1/sessions/{id}`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-DEL-001 | Delete active session | Session exists | 200; archived_at set |
| EP-DEL-002 | Session not in list after delete | Delete, then list | Not in results |
| EP-DEL-003 | Session still accessible by ID | Delete, then GET /{id} | 200 (archived but retrievable) |
| EP-DEL-004 | Running turn cancelled on delete | Agent turn in progress | Turn cancelled, 200 |
| EP-DEL-005 | WebSocket disconnected on delete | WS connected | Connection closed gracefully |
| EP-DEL-006 | Double-delete | Delete twice | 200 on both (archive is idempotent) |
| EP-DEL-007 | Session not found | Random UUID | 404, SESSION_NOT_FOUND |
| EP-DEL-008 | Another user's session | User B requests | 403, FORBIDDEN |
| EP-DEL-009 | Admin deletes any session | Admin | 200 |
| EP-DEL-010 | No auth | No header | 401 |

### 2.3 Message Endpoints

#### `POST /api/v1/sessions/{id}/messages`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-MSG-001 | Send message minimal | Active session | 202; MessageOut returned |
| EP-MSG-002 | Returned message has role="user" | Send message | role="user" |
| EP-MSG-003 | Message persisted to DB | Send message, then list | Message appears in history |
| EP-MSG-004 | mode: "think" | `{content:"x", mode:"think"}` | 202; turn queued with think mode |
| EP-MSG-005 | mode: "delegate" | `{content:"x", mode:"delegate"}` | 202; turn queued with delegate mode |
| EP-MSG-006 | Concurrent send rejected | Two simultaneous sends | Second receives 409, TURN_IN_PROGRESS |
| EP-MSG-007 | Session not found | Random session_id | 404, SESSION_NOT_FOUND |
| EP-MSG-008 | Another user's session | User B sends to User A's session | 403, FORBIDDEN |
| EP-MSG-009 | No auth | No header | 401 |
| EP-MSG-010 | Archived session | Archived session | 404 (session registry won't warm archived) |
| EP-MSG-011 | Empty content | `{content:""}` | 422, TOO_SHORT |
| EP-MSG-012 | Content at max | `{content:"x"*65536}` | 202 |

#### `GET /api/v1/sessions/{id}/messages`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-LSM-001 | List messages, empty session | No messages | 200; items=[], has_more=false |
| EP-LSM-002 | List messages with messages | 3 messages | 200; 3 items, ordered oldest first |
| EP-LSM-003 | Pagination — first page | 60 messages, limit=50 | 50 items, has_more=true, next_cursor present |
| EP-LSM-004 | Pagination — second page | Use next_cursor from previous | Remaining messages, has_more=false |
| EP-LSM-005 | limit parameter — custom | `?limit=10` | Up to 10 items |
| EP-LSM-006 | limit clamped to max (200) | `?limit=500` | 422 (limit has ge=1,le=200 in Query constraint) |
| EP-LSM-007 | limit below min | `?limit=0` | 422 |
| EP-LSM-008 | Invalid cursor | `?cursor=invalid-uuid` | Empty page (non-base64 cursor used as raw UUID — if UUID not found, returns from start) — verify graceful behavior |
| EP-LSM-009 | Session not found | Random session_id | 404, SESSION_NOT_FOUND |
| EP-LSM-010 | Another user's messages | User B requests User A's messages | 403, FORBIDDEN |
| EP-LSM-011 | No auth | No header | 401 |
| EP-LSM-012 | Messages ordered chronologically | Send 3 messages | created_at ascending order confirmed |

#### `DELETE /api/v1/sessions/{id}/messages`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-CLR-001 | Clear all messages | 10 messages exist | 200; list returns 0 items |
| EP-CLR-002 | keep_last=5 | 10 messages exist | 200; list returns 5 most recent |
| EP-CLR-003 | keep_last=0 | 10 messages exist | 200; clears all |
| EP-CLR-004 | keep_last greater than total count | keep_last=100, only 5 messages | 200; all 5 messages preserved |
| EP-CLR-005 | No body | No request body | 200; clears all (body is optional) |
| EP-CLR-006 | Memory manager cleared | Live session with memory | mm.clear() called |
| EP-CLR-007 | Session not found | Random session_id | 404, SESSION_NOT_FOUND |
| EP-CLR-008 | Another user's messages | User B requests | 403, FORBIDDEN |
| EP-CLR-009 | No auth | No header | 401 |
| EP-CLR-010 | keep_last=-1 | `{keep_last:-1}` | 422, OUT_OF_RANGE |

### 2.4 Memory Endpoints

#### `GET /api/v1/sessions/{id}/memory`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-MEM-001 | Get memory state | Session exists, warmed | 200; MemoryStateOut |
| EP-MEM-002 | MemoryStateOut fields present | Warm session | session_id, mode, window_messages, summarized_messages, tokens_used, context_window, vector_recall_enabled, updated_at all present |
| EP-MEM-003 | mode_meta present | Reasoning mode active | mode_meta has relevant keys |
| EP-MEM-004 | Session not found | Random session_id | 404 |
| EP-MEM-005 | Another user's session | User B requests | 403 |
| EP-MEM-006 | No auth | No header | 401 |

#### `PATCH /api/v1/sessions/{id}/memory`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-MSW-001 | Switch to "code" mode | Session in "conversation" mode | 200; mode="code" |
| EP-MSW-002 | Switch to "reasoning" mode | Any session | 200; mode="reasoning" |
| EP-MSW-003 | Switch to same mode | Already in "code" | 200; no-op or re-initializes |
| EP-MSW-004 | Old memory saved before switch | Live session | Old memory manager saved to disk |
| EP-MSW-005 | Invalid mode | `{mode:"vector"}` | 422 |
| EP-MSW-006 | Session not found | Random ID | 404 |
| EP-MSW-007 | Another user's session | User B requests | 403 |
| EP-MSW-008 | No auth | No header | 401 |

#### `DELETE /api/v1/sessions/{id}/memory`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-MCL-001 | Clear memory | Session with history | 200; memory cleared |
| EP-MCL-002 | Memory cleared in live session | Warm session | mm.clear() called |
| EP-MCL-003 | Cold session (not warmed) | Session exists but not in registry | 200 (DB-only clear) |
| EP-MCL-004 | Session not found | Random ID | 404 |
| EP-MCL-005 | Another user's session | User B | 403 |
| EP-MCL-006 | No auth | No header | 401 |

### 2.5 Tool Endpoints

#### `GET /api/v1/tools`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-TL-001 | List all available tools | Tools registered | 200; list of ToolOut |
| EP-TL-002 | ToolOut fields present | Any tool | name, description, short_description, status, requires_confirmation, parameters all present |
| EP-TL-003 | is_mcp=false for built-in | Built-in tool | is_mcp=false, mcp_server=null |
| EP-TL-004 | is_mcp=true for MCP tool | MCP server connected | is_mcp=true, mcp_server populated |
| EP-TL-005 | No auth | No header | 401 |

#### `GET /api/v1/sessions/{id}/tools`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-STL-001 | Get session tools | Session warmed | 200; tools with session-specific status |
| EP-STL-002 | Active tool status | Tool in active set | status="active" |
| EP-STL-003 | On-demand tool status | Tool not loaded | status="on_demand" |
| EP-STL-004 | Disabled tool status | Tool disabled | status="disabled" |
| EP-STL-005 | Auto-approved status | Tool approved | status="auto_approved" |
| EP-STL-006 | Session not found | Random ID | 404 |
| EP-STL-007 | Another user's session | User B | 403 |
| EP-STL-008 | No auth | No header | 401 |

#### `PATCH /api/v1/sessions/{id}/tools`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-TPA-001 | Load a tool | Tool is on-demand | 200; tool status="active" |
| EP-TPA-002 | Unload a tool | Tool is active | 200; tool status="on_demand" |
| EP-TPA-003 | Disable a tool | Tool is active | 200; tool status="disabled" |
| EP-TPA-004 | Enable a disabled tool | Tool is disabled | 200; tool re-enabled |
| EP-TPA-005 | Auto-approve | Tool is active | 200; tool status="auto_approved" |
| EP-TPA-006 | Revoke approval | Tool is auto-approved | 200; back to "active" |
| EP-TPA-007 | Load unknown tool | `{load:["nonexistent_tool"]}` | 404, TOOL_NOT_FOUND |
| EP-TPA-008 | Empty body | `{}` | 200; no changes |
| EP-TPA-009 | Session not found | Random ID | 404, SESSION_NOT_FOUND |
| EP-TPA-010 | Another user's session | User B | 403 |
| EP-TPA-011 | No auth | No header | 401 |

### 2.6 Health Endpoints

#### `GET /api/v1/health`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-HLT-001 | Liveness check | Server running | 200; HealthOut with status="ok" |
| EP-HLT-002 | No auth required | No header | 200 |
| EP-HLT-003 | timestamp present | Any | ISO 8601 UTC timestamp |
| EP-HLT-004 | Response structure | Any | `{data:{status:"ok",timestamp:"..."},error:null,meta:{...}}` |

#### `GET /api/v1/health/ready`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-RDY-001 | All components ready | LLM reachable, DB connected | 200; ready=true |
| EP-RDY-002 | LLM unreachable | Provider down | 503; ready=false, failing component identified |
| EP-RDY-003 | No auth required | No header | 200 or 503 |
| EP-RDY-004 | Components listed | Any | components list with name, ok, latency_ms, detail |
| EP-RDY-005 | Partial failure | One component down | 503; ready=false; other components still shown as ok |

### 2.7 RAG Endpoints

#### `POST /api/v1/rag/documents` (upload)

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-RAG-001 | Upload PDF | Valid PDF file | 202 or 201; DocumentOut with status="pending" or "processing" |
| EP-RAG-002 | Document ID is a valid UUID v4 | Upload succeeds | id matches UUID regex |
| EP-RAG-003 | Upload empty file | 0-byte file | 422 or 400 |
| EP-RAG-004 | No auth | No header | 401 |
| EP-RAG-005 | Document transitions to "indexed" | Background ingest completes | status="indexed", chunk_count>0 |
| EP-RAG-006 | Document transitions to "failed" | Ingest error | status="failed", error populated |

#### `GET /api/v1/rag/documents`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-RAG-007 | List documents | Some docs uploaded | 200; CursorPage[DocumentOut] |
| EP-RAG-008 | Compound cursor stable | Two docs with same created_at | Pagination stable (uses (created_at, id) keyset) |
| EP-RAG-009 | No auth | No header | 401 |

#### `DELETE /api/v1/rag/documents/{id}`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-RAG-010 | Delete document | Document exists | 200 |
| EP-RAG-011 | Non-UUID document ID | `?id=../../etc/passwd` | 422, UUID validation guard |
| EP-RAG-012 | Non-existent document | Random UUID | 404, DOCUMENT_NOT_FOUND |
| EP-RAG-013 | No auth | No header | 401 |

#### `POST /api/v1/rag/search`

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-RAG-014 | Search with results | Documents indexed | 200; RAGSearchResponse with chunks |
| EP-RAG-015 | Filter by document_ids | Valid IDs | Only chunks from specified docs |
| EP-RAG-016 | Empty index | No documents | 200; chunks=[] |
| EP-RAG-017 | No auth | No header | 401 |

### 2.8 MCP Endpoints

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-MCP-001 | List MCP servers | Servers configured | 200; list of MCPServerOut |
| EP-MCP-002 | Connect new server | Valid MCPServerAddRequest | 200 or 201 |
| EP-MCP-003 | Disconnect server | Server connected | 200 |
| EP-MCP-004 | Restart server | Server connected | 200 |
| EP-MCP-005 | Non-existent server | Random name | 404, MCP_SERVER_NOT_FOUND |
| EP-MCP-006 | No auth | No header | 401 |
| EP-MCP-007 | Server status after disconnect | Disconnect a server | status="disconnected", tools=[] |

### 2.9 System Endpoints

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-SYS-001 | GET /api/v1/system/info | Authenticated | 200; SystemInfoOut |
| EP-SYS-002 | SystemInfoOut fields | Any | version, api_version, platform, python_version, debug, verbose, verbosity, uptime_s, started_at |
| EP-SYS-003 | Uptime increases over time | Two calls with delay | uptime_s[1] > uptime_s[0] |
| EP-SYS-004 | Admin-only info endpoint | Non-admin | 403 if admin-gated |
| EP-SYS-005 | No auth | No header | 401 |

### 2.10 Assistant Endpoints

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-ASS-001 | GET /api/v1/assistant/status | Service stopped | 200; status="stopped" |
| EP-ASS-002 | Start assistant | Admin auth | 200; status transitions to "starting" or "running" |
| EP-ASS-003 | Start already running — no force_restart | Running | 409, ASSISTANT_ALREADY_RUNNING |
| EP-ASS-004 | Start with force_restart=true | Running | 200; restarted |
| EP-ASS-005 | Stop assistant | Running | 200; status="stopped" |
| EP-ASS-006 | Stop not running | Stopped | 409, ASSISTANT_NOT_RUNNING |
| EP-ASS-007 | Non-admin start | Regular user | 403, FORBIDDEN |
| EP-ASS-008 | List chat sessions | Running | 200; list of ChatSessionOut |
| EP-ASS-009 | List scheduled messages | Messages queued | 200; list of ScheduledMessageOut |
| EP-ASS-010 | Edit scheduled message | Pending message | 200; message updated |
| EP-ASS-011 | Edit non-pending message (sent/failed) | Status != "pending" | 409 or 404 |
| EP-ASS-012 | Cancel scheduled message | Pending message | 200 |
| EP-ASS-013 | Cancel non-existent message | Random ID | 404, SCHEDULED_MSG_NOT_FOUND |
| EP-ASS-014 | List deferred records | Records exist | 200; DeferredRecordOut list |
| EP-ASS-015 | Cancel deferred record | Record exists | 200 |
| EP-ASS-016 | Cancel non-existent deferred record | Random ID | 404, DEFERRED_MSG_NOT_FOUND |
| EP-ASS-017 | List contacts | Phonebook configured | 200; ContactOut list |
| EP-ASS-018 | GET guardrail status | Admin | 200; GuardrailStatusOut |
| EP-ASS-019 | Remove from blacklist | Chat blacklisted | 200 |
| EP-ASS-020 | Remove non-blacklisted chat | Not in blacklist | 404 or 200 (idempotent) |
| EP-ASS-021 | List knowledge facts | Facts exist | 200; CursorPage[KnowledgeFactOut] |
| EP-ASS-022 | Search knowledge | Facts indexed | 200; KnowledgeFactOut list with relevance_score |
| EP-ASS-023 | Delete knowledge fact | Fact exists | 200 |
| EP-ASS-024 | Delete non-existent fact | Random ID | 404, FACT_NOT_FOUND |
| EP-ASS-025 | No auth | No header | 401 |
| EP-ASS-026 | Chat messages for active session | Chat active | 200; messages list |
| EP-ASS-027 | GET chat messages non-existent session | Unknown session_key | 404 |
| EP-ASS-028 | Simulate inbound message | Service running, admin auth | 200; SimulateOut with non-empty `response`, `blocked_by_guardrails=false`, `duration_ms > 0` |
| EP-ASS-029 | Simulate outbound message | Service running, admin auth, `direction=outbound` | 200; SimulateOut; response is agent reply framed as operator instruction |
| EP-ASS-030 | Simulate — blocked by guardrails | `direction=inbound`, message triggers injection pattern | 200; `blocked_by_guardrails=true`, `guardrail_reason` non-null, `response=""` |
| EP-ASS-031 | Simulate — suppressed | Agent calls `suppress_reply` during turn | 200; `suppressed=true`, `response=""`, `memory_persisted=false` |
| EP-ASS-032 | Simulate — deferred | Agent calls `defer_processing` during turn | 200; `deferred=true`; `memory_persisted=false` even when `persist=true` |
| EP-ASS-033 | Simulate — persist flag | `persist=true`, inbound, normal agent response | 200; `memory_persisted=true` |
| EP-ASS-034 | Simulate — persist skipped on suppress | `persist=true`, agent suppresses | 200; `memory_persisted=false` |
| EP-ASS-035 | Simulate — non-admin | Regular user token | 403, FORBIDDEN |
| EP-ASS-036 | Simulate — service not running | No assistant service active | 409, ASSISTANT_NOT_RUNNING |
| EP-ASS-037 | Simulate — handler not initialised | Service present but handler is None | 503, SERVICE_UNAVAILABLE |
| EP-ASS-038 | Simulate — no auth | No Authorization header | 401, UNAUTHORIZED |
| EP-CAM-001 | List campaigns — no filter | Admin auth | 200; list of CampaignOut |
| EP-CAM-002 | List campaigns — status_filter=draft | Campaigns exist | 200; only draft campaigns returned |
| EP-CAM-003 | List campaigns — invalid status_filter | `status_filter=unknown` | 422, code INVALID_CHOICE |
| EP-CAM-004 | Create campaign | Admin auth, valid body | 201; CampaignOut with status="draft" |
| EP-CAM-005 | Create campaign — non-admin | Regular user | 403, FORBIDDEN |
| EP-CAM-006 | Get campaign by ID | Campaign exists | 200; CampaignOut |
| EP-CAM-007 | Get campaign — unknown ID | Random UUID | 404 |
| EP-CAM-008 | Get campaign — invalid UUID format | `id=not-uuid` | 422 (UUID regex guard) |
| EP-CAM-009 | Update campaign | Admin, valid patch body | 200; CampaignOut updated |
| EP-CAM-010 | Update campaign — non-admin | Regular user | 403, FORBIDDEN |
| EP-CAM-011 | Delete campaign | Admin auth | 200 |
| EP-CAM-012 | Delete campaign — unknown ID | Random UUID | 404 |
| EP-CAM-013 | Launch campaign — draft | Admin auth | 200; status="active" |
| EP-CAM-014 | Launch campaign — already active | Active campaign | 409 or 200 (idempotent — verify behavior) |
| EP-CAM-015 | Launch campaign — non-admin | Regular user | 403, FORBIDDEN |

### 2.11 Config Endpoints

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-CFG-001 | GET /api/v1/config | Authenticated | 200; ConfigOut |
| EP-CFG-002 | raw_yaml present for admin | Admin auth | raw_yaml populated |
| EP-CFG-003 | raw_yaml null for regular user | Non-admin | raw_yaml=null |
| EP-CFG-004 | PATCH config | `{debug:true}` | 200; debug toggled |
| EP-CFG-005 | POST /api/v1/config/reload | Admin | 200; ConfigReloadResponse |
| EP-CFG-006 | List providers | Config loaded | 200; list of ProviderOut |
| EP-CFG-007 | Switch provider (deprecated) | `POST /api/v1/config/provider` with any body | 410 GONE |
| EP-CFG-008 | Switch to unknown model | `POST /api/v1/config/model` with `{model:"fake"}` | 404 or 422 |
| EP-CFG-009 | Check provider health | Any provider configured | 200; ProviderHealthOut |
| EP-CFG-010 | List models | Config loaded | 200; list of ModelOut |
| EP-CFG-011 | Switch model | `{model:"gpt-4.1-mini"}` | 200 |
| EP-CFG-012 | No auth | No header | 401 |
| EP-CFG-013 | Non-admin config write | Regular user PATCH | 403, FORBIDDEN |

---

## Part 3 — WebSocket Tests

### 3.1 Connection Lifecycle

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| WS-CON-001 | Connect with valid JWT in Authorization header | Valid session | Connection accepted; agent_state message sent |
| WS-CON-002 | Connect with valid JWT in ?token= query param | Valid session | Connection accepted |
| WS-CON-003 | Connect with no token | No auth | Server closes with code 4001, reason "Missing bearer token" |
| WS-CON-004 | Connect with invalid JWT | Malformed token | Server closes with code 4001, "Invalid or expired token" |
| WS-CON-005 | Connect with expired JWT | Expired token | Server closes with code 4001 |
| WS-CON-006 | Connect to another user's session | User B connects to User A's session | Server closes with code 4003 |
| WS-CON-007 | Connect to non-existent session | Random session_id | Server closes with code 4004 |
| WS-CON-008 | Admin connects to any session | Admin JWT | Connection accepted |
| WS-CON-009 | Second connection displaces first | Two connections to same session | First connection closed gracefully; second accepted |
| WS-CON-010 | Initial agent_state message | Connect to idle session | First server message: type="agent_state", payload.state="idle" |
| WS-CON-011 | Reconnect with last_seq | Disconnect mid-stream, reconnect | Missed messages replayed (seq > last_seq, within 30s buffer) |
| WS-CON-012 | Reconnect after 30s buffer expires | Reconnect after >30s | No replay; client must re-request history via REST |
| WS-CON-013 | Session not warmed — warms on connect | Cold session | Connection accepted; session warmed |

### 3.2 Client Message Types

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| WS-MSG-001 | Ping → Pong | Send `{type:"ping"}` | Server responds `{type:"pong",payload:{},seq:N}` |
| WS-MSG-002 | user_message sends agent turn | Send `{type:"user_message",payload:{text:"Hello"}}` | Agent turn starts; token stream follows |
| WS-MSG-003 | user_message with mode | `{type:"user_message",payload:{text:"x",mode:"think"}}` | Think pipeline runs |
| WS-MSG-004 | user_message while turn in progress | Second user_message during active turn | Server sends error: type="error", code="TURN_IN_PROGRESS" |
| WS-MSG-005 | user_message with empty text | `{payload:{text:""}}` | No turn started (stripped empty text skipped per code: `if not text: continue`) |
| WS-MSG-006 | user_message with only whitespace | `{payload:{text:"   "}}` | No turn started (stripped to empty) |
| WS-MSG-007 | cancel during active turn | Send `{type:"cancel"}` while turn running | Turn cancelled; cancel_event set |
| WS-MSG-008 | cancel with no active turn | Send cancel when idle | No error; graceful no-op |
| WS-MSG-009 | tool_confirm routed to active UI | tool_confirm_request received, then tool_confirm sent | Confirmation resolved |
| WS-MSG-010 | tool_confirm with wrong confirmation_id | Stale or mismatched id | Silently ignored (no active UI or mismatch) |
| WS-MSG-011 | Malformed JSON | Send non-JSON text | Silently ignored; connection remains open |
| WS-MSG-012 | Unknown message type | `{type:"subscribe"}` | Silently ignored |

### 3.3 Server Message Types

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| WS-SRV-001 | token message structure | Agent streaming | `{type:"token",session_id:ID,payload:{text:"..."},seq:N}` |
| WS-SRV-002 | seq is monotonically increasing | Multiple messages | Each seq > previous seq |
| WS-SRV-003 | seq starts at 1 for new connection | Connect | First message seq=1 |
| WS-SRV-004 | tool_start message | Tool invoked | `{type:"tool_start",payload:{tool:"web_search",input:{...}}}` |
| WS-SRV-005 | tool_end message | Tool completes | `{type:"tool_end",payload:{tool:"web_search",duration_ms:N}}` |
| WS-SRV-006 | agent_state message | State changes | `{type:"agent_state",payload:{state:"thinking"|"researching"|...}}` |
| WS-SRV-007 | memory_update message | Memory updated | `{type:"memory_update",payload:{mode:"conversation",tokens_used:N}}` |
| WS-SRV-008 | done message structure | Turn complete | `{type:"done",payload:{message_id:"uuid",total_tokens:N,duration_ms:N}}` |
| WS-SRV-009 | error message on agent failure | Agent crashes mid-turn | `{type:"error",payload:{code:"...",message:"..."}}` |
| WS-SRV-010 | tool_confirm_request | Tool requires confirmation | `{type:"tool_confirm_request",payload:{confirmation_id:"...",tool:"...",input:{...}}}` |
| WS-SRV-011 | log_line message | Debug logging active | `{type:"log_line",payload:{...}}` |
| WS-SRV-012 | pong response to ping | Client sends ping | `{type:"pong",payload:{},seq:N}` |

### 3.4 Keepalive and Timeout

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| WS-KA-001 | Idle timeout after 300 seconds (default) | No client messages for 300s | Server closes connection |
| WS-KA-002 | Ping resets idle timeout | Send ping every 30s | Connection kept alive |
| WS-KA-003 | Ping interval at 30s | Spec requires client pings | Server remains open if pings received |
| WS-KA-004 | Connection closed when session deleted | DELETE /sessions/{id} | WebSocket disconnected |

---

## Part 4 — Repository / Database Tests

### 4.1 UserRepository

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| DB-USR-001 | create — stores email lowercased | `email="ALICE@EXAMPLE.COM"` | Stored as "alice@example.com" |
| DB-USR-002 | get_by_id — found | User exists | Returns User |
| DB-USR-003 | get_by_id — not found | Random UUID | Returns None |
| DB-USR-004 | get_by_username — case-sensitive | "Alice" vs "alice" | Returns None for "Alice" if stored as "alice" |
| DB-USR-005 | get_by_email — case-insensitive | Email in any case | Found regardless |
| DB-USR-006 | create_with_role_election — first user | No users in DB | role="admin" |
| DB-USR-007 | create_with_role_election — subsequent user | Users exist | role="user" |
| DB-USR-008 | create_with_role_election — concurrent race | Two simultaneous creates on empty table | Exactly one admin; atomicity via INSERT…SELECT |
| DB-USR-009 | Unique constraint — username | Duplicate username | IntegrityError |
| DB-USR-010 | Unique constraint — email | Duplicate email | IntegrityError |

### 4.2 SessionRepository

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| DB-SES-001 | create — defaults | Minimal create | state="idle", token_counts_json=`{"input_tokens":0,...}`, active_tools_json="[]" |
| DB-SES-002 | get_by_id — found | Session exists | Returns ApiSessionRecord |
| DB-SES-003 | get_by_id — not found | Random UUID | Returns None |
| DB-SES-004 | list_by_user — excludes archived by default | Some archived | Archived not returned |
| DB-SES-005 | list_by_user — includes archived with flag | `include_archived=True` | Archived included |
| DB-SES-006 | list_by_user — ordered by updated_at desc | Multiple sessions | Newest first |
| DB-SES-007 | list_by_user — cursor pagination | 25 sessions | First page: 20 (limit+1=21 fetched, 20 returned), has_more correct |
| DB-SES-008 | list_by_user — cursor stable on tie | Two sessions with same updated_at | Secondary sort by id.desc() ensures stable ordering |
| DB-SES-009 | list_by_user — cursor for unknown ID | `after_id` not in DB | Returns from beginning (cursor_row is None) |
| DB-SES-010 | list_all — admin view | Multiple users | All users' sessions |
| DB-SES-011 | update — updated_at refreshed | Update any field | updated_at changes |
| DB-SES-012 | update — returns None for missing | Random session_id | Returns None |
| DB-SES-013 | archive — sets archived_at | Call archive() | archived_at populated |
| DB-SES-014 | count_by_user — counts active only | 3 active, 2 archived | Returns 3 |

### 4.3 MessageRepository

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| DB-MSG-001 | create — sets session_id and role | Create message | Fields match inputs |
| DB-MSG-002 | list_by_session — ordered oldest first | Multiple messages | ascending created_at |
| DB-MSG-003 | list_by_session — cursor pagination | 60 messages, limit=50 | Correct page and has_more |
| DB-MSG-004 | list_by_session — cursor stable on same created_at | Two messages same timestamp | Secondary sort by id.asc() ensures deterministic order |
| DB-MSG-005 | list_by_session — unknown cursor | after_id not in DB | Returns from beginning |
| DB-MSG-006 | delete_by_session — deletes all | 5 messages | Returns rowcount=5; list returns empty |
| DB-MSG-007 | delete_by_session — empty session | 0 messages | Returns rowcount=0; no error |
| DB-MSG-008 | Cascade delete — session delete removes messages | Delete ApiSessionRecord | Messages deleted by CASCADE |

### 4.4 RefreshTokenRepository

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| DB-TOK-001 | create — token stored | Create token | token_hash stored, not raw value |
| DB-TOK-002 | get_by_hash — found | Token exists | Returns RefreshToken |
| DB-TOK-003 | get_by_hash — not found | Random hash | Returns None |
| DB-TOK-004 | revoke — sets revoked=True | Revoke token | revoked=True |
| DB-TOK-005 | revoke_all_for_user — revokes only active | Some revoked, some active | Only active set to True |
| DB-TOK-006 | Unique constraint — token_hash | Duplicate hash | IntegrityError |
| DB-TOK-007 | Cascade delete — user delete removes tokens | Delete User | Tokens deleted by CASCADE |

### 4.5 ApiKeyRepository

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| DB-AK-001 | create — stores hash not raw | Create key | key_hash present, raw key not stored |
| DB-AK-002 | get_by_id — found | Key exists | Returns ApiKey |
| DB-AK-003 | get_by_id — not found | Random UUID | Returns None |
| DB-AK-004 | get_by_hash — found | Key exists | Returns ApiKey |
| DB-AK-005 | list_for_user — revoked excluded | Some revoked | Only non-revoked returned |
| DB-AK-006 | list_for_user — ordered created_at desc | Multiple keys | Newest first |
| DB-AK-007 | list_for_user — cursor pagination | Multiple keys | Correct pagination |
| DB-AK-008 | revoke — sets revoked=True | Revoke key | revoked=True |
| DB-AK-009 | update_last_used — updates timestamp | Auth with key | last_used_at updated |
| DB-AK-010 | Unique constraint — key_hash | Duplicate hash | IntegrityError |
| DB-AK-011 | Cascade delete — user delete removes keys | Delete User | Keys deleted by CASCADE |

---

## Part 5 — Validation Translation Tests

### 5.1 `_CODE_MAP` coverage

| ID | Description | Pydantic error type | Expected code |
|----|-------------|---------------------|---------------|
| VAL-001 | string_too_short | string_too_short | TOO_SHORT |
| VAL-002 | string_too_long | string_too_long | TOO_LONG |
| VAL-003 | Pattern mismatch | string_pattern_mismatch | INVALID_FORMAT |
| VAL-004 | Missing required | missing | REQUIRED |
| VAL-005 | ge constraint | greater_than_equal | OUT_OF_RANGE |
| VAL-006 | le constraint | less_than_equal | OUT_OF_RANGE |
| VAL-007 | gt constraint | greater_than | OUT_OF_RANGE |
| VAL-008 | lt constraint | less_than | OUT_OF_RANGE |
| VAL-009 | Literal error | literal_error | INVALID_CHOICE |
| VAL-010 | int_parsing | int_parsing | TYPE_MISMATCH |
| VAL-011 | float_type | float_type | TYPE_MISMATCH |
| VAL-012 | bool_type | bool_type | TYPE_MISMATCH |
| VAL-013 | list_type | list_type | TYPE_MISMATCH |
| VAL-014 | Unknown error type | something_new | INVALID (fallback) |

### 5.2 `FIELD_MESSAGES` registry

| ID | Description | Field + error | Expected message |
|----|-------------|---------------|-----------------|
| VAL-020 | Username too short | (username, string_too_short) | "Username must be at least 3 characters." |
| VAL-021 | Username too long | (username, string_too_long) | "Username must be at most 64 characters." |
| VAL-022 | Username pattern | (username, string_pattern_mismatch) | "Username may only contain letters, digits, hyphens, and underscores." |
| VAL-023 | Password too short | (password, string_too_short) | "Password must be at least 8 characters." |
| VAL-024 | Password too long | (password, string_too_long) | "Password must be at most 128 characters." |
| VAL-025 | Email invalid | (email, value_error) | "Please enter a valid email address." |
| VAL-026 | Content empty | (content, string_too_short) | "Message cannot be empty." |
| VAL-027 | Content too long | (content, string_too_long) | "Message exceeds the 65,536 character limit." |
| VAL-028 | Session name too long | (name, string_too_long) | "Name must be at most 256 characters." |
| VAL-029 | System prompt too long | (system_prompt, string_too_long) | "System prompt exceeds the 32,768 character limit." |
| VAL-030 | Label too long | (label, string_too_long) | "Label must be at most 128 characters." |
| VAL-031 | Text too long | (text, string_too_long) | "Text must be at most 4,096 characters." |

### 5.3 Fallback message builder

| ID | Description | Error | Expected fallback |
|----|-------------|-------|-------------------|
| VAL-040 | ge with ctx | `{type:"greater_than_equal", ctx:{ge:1}}` | "X must be at least 1." |
| VAL-041 | le with ctx | `{type:"less_than_equal", ctx:{le:100}}` | "X must be at most 100." |
| VAL-042 | gt with ctx | `{type:"greater_than", ctx:{gt:0}}` | "X must be greater than 0." |
| VAL-043 | lt with ctx | `{type:"less_than", ctx:{lt:10}}` | "X must be less than 10." |
| VAL-044 | string_too_short with ctx | `{type:"string_too_short", ctx:{min_length:3}}` | "X must be at least 3 characters." |
| VAL-045 | string_too_long with ctx | `{type:"string_too_long", ctx:{max_length:64}}` | "X must be at most 64 characters." |
| VAL-046 | literal_error with expected | `{type:"literal_error", ctx:{expected:"normal, think, delegate"}}` | "Must be one of: normal, think, delegate." |
| VAL-047 | Pattern without ctx | `{type:"string_pattern_mismatch"}` | "X has an invalid format." |
| VAL-048 | value_error with Value prefix | `{type:"value_error", msg:"Value is not a valid email address"}` | "X is not a valid email address" |

### 5.4 `_extract_field_path` and `_set_nested`

| ID | Description | Input | Expected |
|----|-------------|-------|----------|
| VAL-050 | Strips "body" prefix | `loc=("body","username")` | path=["username"] |
| VAL-051 | Strips "query" prefix | `loc=("query","limit")` | path=["limit"] |
| VAL-052 | Nested field preserved | `loc=("body","config","max_steps")` | path=["config","max_steps"] |
| VAL-053 | Empty loc → _root | `loc=()` | path=["_root"] |
| VAL-054 | Integer index in loc | `loc=("body","items",0,"name")` | path=["items","0","name"] |
| VAL-055 | Multiple errors same field | Two errors for "username" | Both appended to list at fields["username"] |
| VAL-056 | Nested set_nested | path=["config","max_steps"] | `fields["config"]["max_steps"] = [{...}]` |

---

## Part 6 — Authentication Edge Cases

### 6.1 JWT validation

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-JWT-001 | No Authorization header | No header on authenticated endpoint | 401, code UNAUTHORIZED |
| EP-JWT-002 | Authorization header wrong scheme | `Authorization: Basic abc` | 401, UNAUTHORIZED |
| EP-JWT-003 | Malformed JWT — not three segments | `Bearer abc` | 401, UNAUTHORIZED |
| EP-JWT-004 | Expired access token | Token with exp in past | 401, TOKEN_EXPIRED (distinct from UNAUTHORIZED) |
| EP-JWT-005 | JWT wrong algorithm | Token signed with RS256 | 401, UNAUTHORIZED |
| EP-JWT-006 | JWT tampered signature | Valid header.payload, wrong sig | 401, UNAUTHORIZED |
| EP-JWT-007 | JWT missing sub claim | Valid JWT, no sub | 401, UNAUTHORIZED |
| EP-JWT-008 | Admin role claim | JWT with role="admin" | Admin routes accessible |
| EP-JWT-009 | Regular user role | JWT with role="user" | Admin routes return 403 |

### 6.2 Session ownership checks

| ID | Description | Setup | Expected |
|----|-------------|-------|----------|
| EP-OWN-001 | User accesses own session | Correct owner | 200 |
| EP-OWN-002 | User accesses other's session | Wrong owner | 403, FORBIDDEN |
| EP-OWN-003 | Admin accesses any session | Admin role | 200 |
| EP-OWN-004 | Admin accesses archived session | Admin + archived | 200 |

---

## Part 7 — Response Envelope Conformance

Every REST response must conform to the `APIResponse[T]` contract. These tests apply to ALL endpoints.

| ID | Description | Expected |
|----|-------------|----------|
| ENV-001 | Success response has data populated | `data != null, error == null` |
| ENV-002 | Error response has error populated | `data == null, error != null` |
| ENV-003 | meta.request_id is a UUID v4 | Matches UUID regex |
| ENV-004 | meta.timestamp is ISO 8601 UTC | Ends in "Z" or "+00:00" |
| ENV-005 | error.code is SCREAMING_SNAKE_CASE | Matches `^[A-Z][A-Z0-9_]+$` |
| ENV-006 | error.message is a non-empty string | Present and human-readable |
| ENV-007 | error.details present on 422 | `details.fields` present with field errors |
| ENV-008 | Paginated response in CursorPage | items, next_cursor, has_more present |
| ENV-009 | next_cursor null when no more pages | Last page | next_cursor=null, has_more=false |
| ENV-010 | next_cursor present when more pages | Not last page | next_cursor=string, has_more=true |

---

## Part 8 — Pagination Invariants

These invariants must hold across all paginated endpoints (sessions, messages, API keys, RAG documents, knowledge facts).

| ID | Description | Expected |
|----|-------------|----------|
| PAG-001 | All items returned across pages | Concatenate all pages: equals full list |
| PAG-002 | No duplicates across pages | Page boundaries produce no repeated items |
| PAG-003 | No items skipped at page boundaries | Ordered full scan matches page-by-page traversal |
| PAG-004 | has_more=false on last page | Confirmed by empty next page |
| PAG-005 | Empty collection returns has_more=false | Zero items; has_more=false; next_cursor=null |
| PAG-006 | Cursor stable under concurrent writes | New items added during pagination do not cause skips |
| PAG-007 | Compound cursor stable for same-timestamp ties | (created_at, id) keyset used for RAG docs and API keys |
| PAG-008 | Malformed cursor returns 400 | INVALID_CURSOR |
| PAG-009 | Cursor for deleted item | Returns gracefully (empty or from beginning) |
| PAG-010 | limit=1 pagination | Each page has 1 item; N pages for N items |

---

## Part 9 — Security Tests

| ID | Description | Expected |
|----|-------------|----------|
| SEC-001 | RAG document ID path traversal | `id=../../etc/passwd` | 422 (UUID regex guard) |
| SEC-002 | RAG document ID with `..` sequences | Any non-UUID value | 422 |
| SEC-003 | Session ID with path traversal chars | `session_id=../admin` | 404 (no session with that ID) |
| SEC-004 | Passwords never returned in API | GET /auth/me | password_hash not in UserOut |
| SEC-005 | API key raw value not in list | GET /auth/api-keys | key=null |
| SEC-006 | JWT secret not in any response | Any endpoint | No secret material in responses |
| SEC-007 | Refresh token hash not returned | POST /auth/refresh | Only opaque token string returned |
| SEC-008 | CORS rejects disallowed origins | Request from disallowed origin | 403 or CORS headers absent |
| SEC-009 | CORS allows configured origins | Request from localhost:5173 | CORS headers present |
| SEC-010 | Content-Type enforcement | POST without Content-Type: application/json | 422 or 415 |

---

## Part 10 — Error Code Completeness

Every error code defined in `ERROR_CODES` must have at least one test case that triggers it.

| Error code | Triggering test(s) |
|------------|-------------------|
| UNAUTHORIZED | EP-REG-006, EP-JWT-001, WS-CON-003 |
| TOKEN_EXPIRED | EP-JWT-004, WS-CON-005 |
| FORBIDDEN | EP-OWN-002, EP-PAT-008, EP-ASS-007 |
| NOT_FOUND | EP-GET-002 |
| SESSION_NOT_FOUND | EP-GET-002, EP-MSG-007 |
| MESSAGE_NOT_FOUND | (not yet directly testable via current endpoints) |
| TOOL_NOT_FOUND | EP-TPA-007 |
| DOCUMENT_NOT_FOUND | EP-RAG-012 |
| MCP_SERVER_NOT_FOUND | EP-MCP-005 |
| FACT_NOT_FOUND | EP-ASS-024 |
| VALIDATION_ERROR | SCH-REG-004 et al |
| INVALID_CURSOR | EP-LST-009 |
| TOOL_EXPANSION_FAILED | EP-TPA-007 (indirect) |
| MODEL_UNAVAILABLE | EP-PAT-005 (provider down) |
| MODEL_NOT_FOUND | EP-PAT-011 (PATCH session with unknown model alias → 422) |
| GONE | EP-CFG-007 (POST /config/provider → 410) |
| SESSION_NAME_DUPLICATE | EP-SES-DUP (create session with duplicate name → 409) |
| TURN_IN_PROGRESS | EP-PAT-006, EP-MSG-006 |
| PROVIDER_UNREACHABLE | EP-RDY-002 |
| INGEST_FAILED | EP-RAG-006 |
| SERVICE_UNAVAILABLE | EP-ASS-037 |
| ASSISTANT_ALREADY_RUNNING | EP-ASS-003 |
| ASSISTANT_NOT_RUNNING | EP-ASS-006, EP-ASS-036 |
| MCP_RESTART_FAILED | EP-MCP-004 (server down) |
| SCHEDULED_MSG_NOT_FOUND | EP-ASS-013 |
| DEFERRED_MSG_NOT_FOUND | EP-ASS-016 |
| CAMPAIGN_NOT_FOUND | EP-CAM-007, EP-CAM-012 |
| INTERNAL_ERROR | Inject DB error |
| MEMORY_CLEAR_FAILED | EP-MCL-001 with mm.clear() raising |
| CONFIG_INVALID | EP-CFG-008 |

---

## Part 11 — Enterprise Endpoint Tests

### 11.1 Agents

| ID | Endpoint | Description | Auth | Expected |
|----|----------|-------------|------|----------|
| EP-AGT-001 | `GET /api/v1/agents` | List agents | Bearer | 200, list of AgentOut |
| EP-AGT-002 | `GET /api/v1/agents/{name}` | Get agent by name | Bearer | 200, AgentOut |
| EP-AGT-003 | `GET /api/v1/agents/{name}` | Agent not found | Bearer | 404, AGENT_NOT_FOUND |

### 11.2 Tasks

| ID | Endpoint | Description | Auth | Expected |
|----|----------|-------------|------|----------|
| EP-TSK-001 | `POST /api/v1/tasks` | Submit task | Bearer | 201, TaskOut |
| EP-TSK-002 | `GET /api/v1/tasks` | List tasks | Bearer | 200, list of TaskOut |
| EP-TSK-003 | `GET /api/v1/tasks?status=pending` | Filter by status | Bearer | 200, filtered list |
| EP-TSK-004 | `GET /api/v1/tasks/{id}` | Get task | Bearer | 200, TaskOut |
| EP-TSK-005 | `DELETE /api/v1/tasks/{id}` | Cancel task | Bearer | 200 |
| EP-TSK-006 | `GET /api/v1/tasks/{id}/log` | Stream task log | Bearer | 200, text/plain |
| EP-TSK-007 | `GET /api/v1/tasks/{id}` | Cross-user task access | Bearer (other user) | 403, TASK_ACCESS_DENIED |

### 11.3 SAML

| ID | Endpoint | Description | Auth | Expected |
|----|----------|-------------|------|----------|
| EP-SAML-001 | `GET /api/v1/saml/metadata` | SP metadata | None | 200, XML |
| EP-SAML-002 | `GET /api/v1/saml/sso` | Initiate SSO | None | 302 redirect |
| EP-SAML-003 | `POST /api/v1/saml/acs` | ACS callback | None | 302 redirect or error |
| EP-SAML-004 | `GET /api/v1/saml/metadata` | SAML not installed | None | 503, SAML_NOT_INSTALLED |

### 11.4 LDAP

| ID | Endpoint | Description | Auth | Expected |
|----|----------|-------------|------|----------|
| EP-LDAP-001 | `GET /api/v1/ldap/status` | LDAP config status | Admin | 200, configured/ldap3_installed |
| EP-LDAP-002 | `POST /api/v1/ldap/sync` | Trigger sync | Admin | 200 |
| EP-LDAP-003 | `POST /api/v1/ldap/sync` | LDAP not configured | Admin | 503, LDAP_NOT_CONFIGURED |
| EP-LDAP-004 | `POST /api/v1/ldap/sync` | LDAP not installed | Admin | 503, LDAP_NOT_INSTALLED |

### 11.5 Teams

| ID | Endpoint | Description | Auth | Expected |
|----|----------|-------------|------|----------|
| EP-TEAM-001 | `GET /api/v1/teams` | List teams | Admin | 200, list of TeamOut |
| EP-TEAM-002 | `POST /api/v1/teams` | Create team | Admin | 201, TeamOut |
| EP-TEAM-003 | `GET /api/v1/teams/{id}` | Get team | Admin | 200, TeamOut |
| EP-TEAM-004 | `PATCH /api/v1/teams/{id}` | Update team | Admin | 200, TeamOut |
| EP-TEAM-005 | `DELETE /api/v1/teams/{id}` | Delete team | Admin | 200 |
| EP-TEAM-006 | `GET /api/v1/teams/{id}/members` | List members | Admin | 200, list of MemberOut |
| EP-TEAM-007 | `POST /api/v1/teams/{id}/members` | Add member | Admin | 201, MemberOut |
| EP-TEAM-008 | `DELETE /api/v1/teams/{id}/members/{uid}` | Remove member | Admin | 200 |
| EP-TEAM-009 | `GET /api/v1/teams/{id}` | Cross-org team | Admin (other org) | 404, NOT_FOUND |

### 11.6 JIT

| ID | Endpoint | Description | Auth | Expected |
|----|----------|-------------|------|----------|
| EP-JIT-001 | `GET /api/v1/jit/status` | JIT status | Admin | 200, enabled/allowed_domains |
| EP-JIT-002 | `POST /api/v1/jit/test` | Test email | Admin | 200, allowed=true/false |
| EP-JIT-003 | `POST /api/v1/jit/test` | JIT disabled | Admin | 200, allowed=false |

### 11.7 Workspaces

| ID | Endpoint | Description | Auth | Expected |
|----|----------|-------------|------|----------|
| EP-WS-001 | `GET /api/v1/workspaces` | List workspaces | Admin | 200, list of WorkspaceOut |
| EP-WS-002 | `POST /api/v1/workspaces` | Create workspace | Admin | 201, WorkspaceOut |
| EP-WS-003 | `GET /api/v1/workspaces/{id}` | Get workspace | Admin | 200, WorkspaceOut |
| EP-WS-004 | `PATCH /api/v1/workspaces/{id}` | Update workspace | Admin | 200, WorkspaceOut |
| EP-WS-005 | `DELETE /api/v1/workspaces/{id}` | Delete workspace | Admin | 200 |
| EP-WS-006 | `GET /api/v1/workspaces/{id}/members` | List members | Admin | 200, list of WorkspaceMemberOut |
| EP-WS-007 | `POST /api/v1/workspaces/{id}/members` | Add member | Admin | 201, WorkspaceMemberOut |
| EP-WS-008 | `DELETE /api/v1/workspaces/{id}/members/{uid}` | Remove member | Admin | 200 |
| EP-WS-009 | `GET /api/v1/workspaces/{id}/config` | Read config | Admin | 200, dict |
| EP-WS-010 | `PATCH /api/v1/workspaces/{id}/config` | Update config | Admin | 200, dict |

### 11.8 Cross-Workspace

| ID | Endpoint | Description | Auth | Expected |
|----|----------|-------------|------|----------|
| EP-XWS-001 | `POST /api/v1/cross-workspace/messages` | Send message | Bearer | 201 |
| EP-XWS-002 | `GET /api/v1/cross-workspace/inbox/{ws_id}` | Read inbox | Bearer | 200, list |
| EP-XWS-003 | `DELETE /api/v1/cross-workspace/inbox/{ws_id}/{msg_id}` | Delete message | Bearer | 200 |
| EP-XWS-004 | `POST /api/v1/cross-workspace/messages` | Policy disabled | Bearer | 503, CROSS_WS_DISABLED |

### 11.9 Plans

| ID | Endpoint | Description | Auth | Expected |
|----|----------|-------------|------|----------|
| EP-PLAN-001 | `GET /api/v1/plans` | List public plans | Bearer | 200, list of PlanOut |
| EP-PLAN-002 | `GET /api/v1/plans/{id}` | Get plan | Bearer | 200, PlanOut |
| EP-PLAN-003 | `POST /api/v1/plans` | Create plan | Admin | 201, PlanOut |
| EP-PLAN-004 | `PATCH /api/v1/plans/{id}` | Update plan | Admin | 200, PlanOut |
| EP-PLAN-005 | `DELETE /api/v1/plans/{id}` | Deactivate plan | Admin | 200 |
| EP-PLAN-006 | `PATCH /api/v1/organizations/{id}/plan` | Assign plan | Admin | 200 |

### 11.10 Usage

| ID | Endpoint | Description | Auth | Expected |
|----|----------|-------------|------|----------|
| EP-USG-001 | `GET /api/v1/usage/summary` | Monthly summary | Bearer | 200, totals dict |
| EP-USG-002 | `GET /api/v1/usage/records` | Recent records | Admin | 200, list of dict |
| EP-USG-003 | `POST /api/v1/usage/record` | Record event | Admin | 201 |

### 11.11 Enforcement

| ID | Endpoint | Description | Auth | Expected |
|----|----------|-------------|------|----------|
| EP-ENF-001 | `GET /api/v1/enforcement/status` | Plan limits | Bearer | 200, limits/usage/headroom |

### 11.12 Billing

| ID | Endpoint | Description | Auth | Expected |
|----|----------|-------------|------|----------|
| EP-BILL-001 | `POST /api/v1/billing/checkout` | Create checkout | Admin | 200, session URL |
| EP-BILL-002 | `GET /api/v1/billing/portal` | Customer portal | Admin | 200, portal URL |
| EP-BILL-003 | `GET /api/v1/billing/subscription` | Subscription | Admin | 200, subscription dict |
| EP-BILL-004 | `POST /api/v1/billing/webhook` | Stripe webhook | None | 200 |

### 11.13 SCIM 2.0

| ID | Endpoint | Description | Auth | Expected |
|----|----------|-------------|------|----------|
| EP-SCIM-001 | `GET /scim/v2/ServiceProviderConfig` | Capabilities | Admin | 200, SCIM JSON |
| EP-SCIM-002 | `GET /scim/v2/Users` | List users | Admin | 200, SCIMListResponse |
| EP-SCIM-003 | `POST /scim/v2/Users` | Create user | Admin | 201, SCIM user |
| EP-SCIM-004 | `GET /scim/v2/Users/{id}` | Get user | Admin | 200, SCIM user |
| EP-SCIM-005 | `PUT /scim/v2/Users/{id}` | Replace user | Admin | 200, SCIM user |
| EP-SCIM-006 | `PATCH /scim/v2/Users/{id}` | Patch user | Admin | 200, SCIM user |
| EP-SCIM-007 | `DELETE /scim/v2/Users/{id}` | Deactivate user | Admin | 204 |
| EP-SCIM-008 | `GET /scim/v2/Users` | Filter + pagination | Admin | 200, SCIMListResponse |
| EP-SCIM-009 | `POST /scim/v2/Users` | Duplicate user | Admin | 409, uniqueness error |
| EP-SCIM-010 | `PATCH /scim/v2/Users/{id}` | Invalid path | Admin | 400, invalidPath |

### 11.14 Users

| ID | Endpoint | Description | Auth | Expected |
|----|----------|-------------|------|----------|
| EP-USER-001 | `GET /api/v1/users/me/quota` | My quota | Bearer | 200, quota dict |
| EP-USER-002 | `GET /api/v1/users` | List users | Admin | 200, list of UserOut |
| EP-USER-003 | `POST /api/v1/users` | Create user | Admin | 201, UserOut |
| EP-USER-004 | `PATCH /api/v1/users/{id}` | Update role | Admin | 200, UserOut |
| EP-USER-005 | `DELETE /api/v1/users/{id}` | Delete user | Admin | 200 |
| EP-USER-006 | `POST /api/v1/users` | Duplicate username | Admin | 409, CONFLICT |
| EP-USER-007 | `PATCH /api/v1/users/{id}` | Self-demotion | Admin (self) | 400, BAD_REQUEST |

---

## Part 12 — Gaps and Risk Notes

The following items were identified during schema analysis as requiring clarification or additional attention during implementation and testing.

| ID | Item | Risk |
|----|------|------|
| GAP-001 | `LoginRequest.username` has no `min_length` constraint — an empty string passes schema validation | Low; authentication logic will reject it, but the validation layer will not |
| GAP-002 | `ToolConfirmRequest.confirmation_id` has no `min_length` — an empty string passes | Low; business logic must guard |
| GAP-003 | `ClearHistoryRequest` body is optional in `clear_history` (`body: ClearHistoryRequest | None = None`) — verify FastAPI passes a `None` body correctly rather than raising 422 | Medium; test with no Content-Type header |
| GAP-004 | Message cursor in `list_messages` uses raw UUID as cursor (not base64-encoded) — inconsistent with sessions cursor which is base64-encoded | Medium; frontend must handle two different cursor formats |
| GAP-005 | `list_by_session` returns from beginning when `after_id` is an unknown UUID (cursor_row is None) — silent recovery may confuse clients expecting INVALID_CURSOR | Low |
| GAP-006 | `list_by_user` returns from beginning when cursor session ID is unknown — same silent recovery | Low |
| GAP-007 | `SessionConfig.max_steps` allows `ge=1, le=200` but the orchestration runner's actual default is 25 — verify that a session with `max_steps=200` does not exceed underlying LangGraph recursion limits | High |
| GAP-008 | `patch_session` — a `PATCH` with no body fields leaves the session unchanged but still returns 200 with no indication that nothing was updated | Low; document this in client-contract |
| GAP-009 | `WizardStartRequest.docs_url` accepts any string — SSRF guard in `_is_safe_url()` must be tested for loopback, private IP, and DNS rebinding | High |
| GAP-010 | `RAGSearchRequest.document_ids` with an empty list `[]` vs `null` — document whether they are semantically equivalent or if `[]` restricts to zero documents (returning no results) | Medium |
| GAP-011 | `MCPServerAddRequest` does not validate that `url` is present for `transport="sse"` or that `command` is present for `transport="stdio"` at schema level — these constraints are enforced only in business logic | Medium; add schema-level validators or test that missing fields return meaningful errors |
| GAP-012 | `ScheduledMessageEditRequest.send_at` accepts past timestamps at schema level — business logic must validate | Low |
| GAP-013 | `expires_in_days=0` for API keys returns OUT_OF_RANGE (ge=1), but `expires_in_days=null` means no expiry — confirm that `0` is never silently treated as "no expiry" | Low |
| GAP-014 | `TokenCounts.context_window` initialised to 0 on session creation — this is accurate only until the session is warmed and the LLM is initialised | Low; document expected zero value |
| GAP-015 | The `WizardStepRequest` step data dict is fully open (`dict[str,Any]`) — no schema-level validation of wizard step keys | Low; wizard implementation must validate |
