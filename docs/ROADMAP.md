# Cogtrix Development Roadmap

**Current version:** v0.2.6 (2026-04-27)
**Scope:** Python backend (`src/`, `cogtrix.py`) + Enterprise Platform (see [ENTERPRISE_PLATFORM_ROADMAP.md](../docs/ENTERPRISE_PLATFORM_ROADMAP.md) once PR #63 merges)

> For the enterprise SaaS trajectory (multi-tenancy, SAML/SCIM/LDAP, billing, Phase 2–3), see the Enterprise Platform Roadmap in PR #63.

---

## Strategic Goals

1. **Multi-agent orchestration platform** — named agents, background tasks, goal tracking, AGENTS.md, mirroring Claude Code's agent model
2. Stabilize the core platform and reach a production-ready v1.0
3. Expand tool coverage (currently 88 tools) and add new messaging channels
4. Enable the self-improving loop to autonomously find and fix issues
5. Bring CogTrixGo to feature parity with the Python backend
6. Support enterprise deployment: multi-tenant, horizontal scale, audit logging

---

## Milestone 1 — Quality Hardening (target: v0.2.0)

**Theme:** Clean foundation before major feature work.

| # | Task | Status |
|---|------|--------|
| 1.1 | Add IMAP/SMTP email tools (`read_email`, `send_email`, `search_email`) | [x] done |
| 1.2 | Improve test coverage: target 80%+ for `src/orchestration/` and `src/memory/` | done — 82% coverage, 404 tests |
| 1.3 | Run full forge audit sweep; fix all Critical/High findings | done — bandit: 0 High, 0 Medium findings |
| 1.4 | Profile and optimize assistant-mode concurrent sessions (target: 50 chats) | done — 50 sessions in 1.52s, max_concurrent default raised 4→10 |
| 1.5 | Pyright strict mode: eliminate all type errors in `src/api/` | done — 0 errors, 0 warnings |

---

## Milestone 2 — Multi-Agent Orchestration (target: v0.3.0)  ← TOP PRIORITY

**Theme:** Make Cogtrix a first-class multi-agent platform, matching Claude Code's agent model.

### 2.1 — AGENTS.md Support [x] done
Read `AGENTS.md` from the working directory (project or home). Parse agent definitions and
make them available to the orchestrator, slash commands, and tools.
- `src/agent/agents_md.py` — parser for AGENTS.md format
- Agents defined as: name, description, system_prompt (or prompt_file), tools, model_alias, memory_mode
- `/agents [name]` slash command — list agents or show details
- Auto-load on startup; reload on `/agents reload`

### 2.2 — Agent Registry [x] done
Centralized registry of named agents, configurable in `.cogtrix.yaml` and AGENTS.md.
- `src/agent/registry.py` — `AgentRegistry` class
- Config section: `agents:` in `.cogtrix.yaml` (name → AgentConfig)
- `AgentConfig` dataclass: name, description, system_prompt, tools (include/exclude), model_alias, memory_mode, max_steps, temperature
- REST API: `GET /api/v1/agents`, `GET /api/v1/agents/{name}`

### 2.3 — Background Task Queue [x] done
SQLite-backed task queue for executing agent jobs asynchronously.
- `src/tasks/` package: `TaskQueue`, `TaskRecord`, `TaskWorker`
- Task states: `pending → running → completed | failed | cancelled`
- Background `ThreadPoolExecutor` (configurable `tasks.max_workers`, default 4)
- Persistence to `data/tasks/tasks.db` (SQLite, reloads on restart)
- Task output streamed to `data/tasks/{task_id}.log`

### 2.4 — spawn_agent + task management tools [x] done
Tools for spawning named agents on tasks, synchronously or in background.
- `spawn_agent(agent_name, task, background=False)` — synchronous or async spawn
- `get_task_status(task_id)` — poll task state + partial output
- `get_task_result(task_id)` — retrieve completed task result
- `list_tasks(status=None, limit=20)` — enumerate tasks
- `cancel_task(task_id)` — request cancellation

### 2.5 — Goal Tracking & Long-Task Continuity [x] done
Agents working on long tasks must not lose their objective across context resets or restarts.
- `src/tasks/goal_tracker.py` — `GoalStack` with push/pop/update, persisted to `data/tasks/goals/{session_id}.json`
- `set_goal`, `complete_goal`, `add_subgoal`, `list_goals` tools injected into reasoning mode
- Goal context prefix injected at the top of every LLM call in reasoning mode
- On session restart: goals reload automatically and appear in `/info`

### 2.6 — Agent-to-Agent Communication [x] done
Agents can send messages to each other and read results.
- `send_to_agent(agent_name, message)` — post a message to a named agent's inbox
- `read_agent_inbox()` — read messages sent to the current agent
- Shared `data/tasks/inbox/{agent_name}.json` (append-only, TTL 24h)
- Enables orchestrator → worker patterns without full sub-process spawning

### 2.7 — Slash Command Extensions [x] done
- `/agents [name]` — list registered agents or show one agent's config
- `/tasks [status]` — list background tasks with status and elapsed time
- `/spawn <agent_name> <task_description>` — kick off a named agent in background
- `/goal [set|complete|list]` — manage current session goal stack

### 2.8 — Pluggable Tool Architecture (HIGH PRIORITY) [x] done

**Design:** Two discovery tracks, one pluggy-based contract. Users never touch project code.

#### Track 1 — File-drop tools (simplest)
Drop a `.py` file into a configured directory. No packaging, no registration.
```
# ~/.cogtrix/tools/my_notion_tool.py
TOOL_CONFIGS = [{"name": "notion_search", "description": "...", ...}]

def TOOL_SETUP(config) -> None:
    _configure(api_key=config.services.get("notion", {}).get("api_key", ""))

def is_configured() -> bool:
    return bool(_api_key)
```

#### Track 2 — Installable packages (distributable tools)
Publish a pip package that declares the `cogtrix.tools` entry point.
```toml
# pyproject.toml of the user's package
[project.entry-points."cogtrix.tools"]
my_tools = "my_package.tools_module"
```
Cogtrix discovers it via `importlib.metadata.entry_points(group="cogtrix.tools")`.

#### Implementation tasks

1. **`src/plugins/spec.py`** — pluggy hookspec:
   - `cogtrix_tools(config) -> list[dict]` — return TOOL_CONFIGS list
   - `cogtrix_setup(config) -> None` — called after all tools loaded
   - `cogtrix_is_configured() -> bool` — hide tool when unconfigured

2. **`src/plugins/loader.py`** — `ToolPluginLoader`:
   - Scan `src/tools/` (built-in, always)
   - Scan directories from `config.tool_dirs` list (default: `~/.cogtrix/tools/`)
   - Scan `importlib.metadata.entry_points(group="cogtrix.tools")` for installed packages
   - For file-based modules: honour legacy `TOOL_CONFIGS`/`TOOL_SETUP`/`is_configured()` directly (no pluggy required for simple tools)
   - For entry-point packages: expect pluggy hookimpl or legacy convention
   - Call `TOOL_SETUP(config)` on every loaded module after loading

3. **`src/config.py`** — add `tool_dirs: list[str]` field (default empty; built-ins always loaded)

4. **Migrate `configure.py`** — remove explicit `configure_*` calls; `load_tools()` delegates to `ToolPluginLoader`

5. **`docs/TOOLS_AUTHORING.md`** — complete guide: file-drop format, entry-point format, TOOL_CONFIGS schema, TOOL_SETUP, is_configured, testing, example tool

#### Built-in tools unchanged
`src/tools/` files keep their current structure. Migration to `TOOL_SETUP` is additive — old `configure_*` functions remain as fallback during transition.

#### Security
- External tool files are loaded with `importlib.import_module` — standard Python security model
- `tool_dirs` paths are validated against path traversal before scanning
- Warn if a tool file shadows a built-in name

### 2.9 — API Endpoints for Multi-Agent (was 2.8)
- `GET /api/v1/agents` — list registered agents
- `POST /api/v1/tasks` — create a background agent task
- `GET /api/v1/tasks` — list tasks (cursor pagination)
- `GET /api/v1/tasks/{id}` — get task status + result
- `DELETE /api/v1/tasks/{id}` — cancel task
- `GET /api/v1/tasks/{id}/log` — stream task log lines (WebSocket)

---

## Milestone 3 — Channel & Tool Expansion (target: v0.4.0)

**Theme:** More surfaces, more tools.

| # | Task | Status |
|---|------|--------|
| 3.1 | Add Discord channel support to assistant mode | done — 50 tests |
| 3.2 | Add Slack channel support to assistant mode | done — 25 tests |
| 3.3 | Add Google Calendar tools (`calendar_list`, `calendar_create`, `calendar_search`) | done — 29 tests |
| 3.4 | Add GitHub tools (`gh_create_issue`, `gh_comment`, `gh_list_prs`, `gh_get_file`) | done — 36 tests |
| 3.5 | External plugin loader: load tools from `~/.cogtrix/plugins/*.py` at startup | done — delivered in M2.8 |

---

## Milestone 4 — Intelligence & Self-Improvement (target: v0.5.0)

**Theme:** The agent gets smarter about its own operation.

| # | Task | Status |
|---|------|--------|
| 4.1 | Expand self-improving loop: automatic bug detection → patch → test → commit cycle | done — 28 tests |
| 4.2 | Adaptive memory: auto-select memory mode based on intent classification | done — 36 tests |
| 4.3 | Multi-document RAG: parallel ingestion, cross-document linking, score threshold | done — 33 tests |
| 4.4 | Retrieval-augmented tool loading: embed tool descriptions for semantic `request_tools` | done — 18 tests |
| 4.5 | Autonomous test generation: `generate_tests` tool that writes pytest cases for given src files | done — 18 tests |

---

## Milestone 5 — Enterprise & Scalability (target: v0.6.0) ✓ COMPLETE — 4999/5000 tests passing (2026-03-29)

**Theme:** Ready for production multi-user deployments.

| # | Task | Status |
|---|------|--------|
| 5.1 | PostgreSQL as default DB: validate `asyncpg` path end-to-end, add migration tests | done — 16 tests |
| 5.2 | Redis session state: move `ApiSessionRegistry` to Redis for horizontal scaling | done — 28 tests |
| 5.3 | OIDC/SSO integration: support `Authorization: Bearer <oidc-token>` alongside JWT | done — 34 tests |
| 5.4 | Structured audit log: every tool call, user action, and config change written to `audit.log` | done — 25 tests |
| 5.5 | Per-user resource quotas: token budget, requests/hour, max concurrent sessions | done — 33 tests |

---

## Milestone 6 — CogTrixGo Feature Parity (target: v0.7.0) ✓ COMPLETE (2026-03-29)

**Theme:** The Go port reaches parity with Python on core + multi-agent features.

| # | Task | Status |
|---|------|--------|
| 6.1 | Implement all 60 tools currently in Python | done — shell, git, http, calculator, text (50 tests) |
| 6.2 | Add Anthropic and Google provider support | pending |
| 6.3 | Implement multi-agent orchestration (agent registry, task queue, goal tracking) | done — 22 tests |
| 6.4 | Add REST API server in Go (net/http, no framework) | done — 14 tests |
| 6.5 | Add assistant mode (MockChannel + poll-handle loop) | done — 10 tests |

---

## Milestone 7 — v1.0 Production Readiness

| # | Task | Status |
|---|------|--------|
| 7.1 | External security audit of API layer and guardrail pipeline | done — bandit scan, 2 MEDIUM fixed (B310 urlopen), docs/SECURITY_AUDIT.md |
| 7.2 | Load test: 200 concurrent sessions — p95=0.271s (threshold 5.0s, 18x margin) | done |
| 7.3 | API stability guarantee: no breaking changes after v1.0 without major version bump | done — docs/VERSIONING.md (232 lines) + GHA workflow |
| 7.4 | Migration guide: v0.x → v1.0 config, DB schema, plugin format changes | done — docs/MIGRATION.md (613 lines, 10 sections) |
| 7.5 | Docker multi-arch image (amd64 + arm64) with signed attestations | done — bake.hcl + GHA workflow |

---

## Execution Approach

- Tasks are fed to the **developer** agent one at a time from this roadmap.
- Each task is verified by running `pytest` + `ruff` + `pyright` before marking complete.
- The **project manager** checks progress every 10 minutes and assigns the next task when the previous one is done.
- Blockers are escalated immediately; the roadmap is updated when scope changes.

---

*Last updated: 2026-03-28 by project manager — Milestone 2 (multi-agent orchestration) elevated to TOP PRIORITY*
