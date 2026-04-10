# Cogtrix

Modular AI assistant with 60 built-in tools, multi-provider LLM support, and hybrid memory.

## Build & Run

```bash
uv sync                           # install dependencies
uv run python cogtrix.py          # launch interactive session
uv run python cogtrix.py --debug  # with debug logging
```

## Test

```bash
uv run pytest tests/ -q                                              # all tests
uv run pytest tests/ -q -m "not agent_workflow and not live_llm and not docker"     # unit tests only (fast)
uv run pytest tests/ -m live_llm -v --timeout=300                   # live LLM tests (requires Gemma container)
uv run pytest tests/path/to/test_file.py -v                          # single file
```

### pytest markers

| Marker | Scope | Requires |
|--------|-------|----------|
| `agent_workflow` | Integration — full agent message lifecycle | Live LLM endpoint |
| `live_llm` | Integration — backed by the local Gemma 3 270M container | Container at `localhost:18080` |
| `docker` | Integration — Docker daemon-dependent tests | Running Docker daemon |

To start the Gemma container locally:

```bash
docker run -d --name gemma-test -p 18080:8080 \
    ghcr.io/northlandpositronics/cogtrix-gemma3-270m:latest
```

CI runs `live_llm` tests in a dedicated `test-live` job (job #7) that spins up the GHCR Gemma container as a GHA service container and waits for `/health` before executing `pytest -m live_llm`.

## Lint & Format

```bash
uv run black .                    # format
uv run ruff check .               # lint
uv run ruff check . --fix         # lint with auto-fix
uv run pyright cogtrix.py src/    # type check
```

## Code Style

- Black formatter (line-length 100)
- Ruff linter (config in pyproject.toml)
- Type hints required on all public functions
- No comments that just narrate what the code does — only explain non-obvious intent

## Architecture

- `src/_version.py` — single source of truth for `__version__` and `__copyright__`;
  imported by `cogtrix.py`, `banner.py`, and `setup_wizard.py` (eliminates reverse
  dependency from `src/` → `cogtrix`)
- `cogtrix.py` — main entry point, interactive REPL loop, slash commands, tool
  safety wrapper, and session orchestration (~4500 lines); `/setup`, `/model`, and
  `/provider` handlers call `configure_tavily`, `configure_exa`, `configure_brave`,
  `configure_serpapi`, and `configure_python_exec_tool` so all search/exec tools
  are reconfigured after provider or model changes; `session_state` is passed to all
  `create_safe_tool_wrapper` call sites to ensure consistent state propagation
- `src/orchestration/` — agent execution pipeline (extracted from cogtrix.py):
  - `run_config.py` — `AgentRunConfig` dataclass bundling 15 session-constant
    parameters (`llm`, `system_prompt`, `available_tools`, `active_tools_list`,
    `max_context_tokens`, `preset_tools`, `context_compression`,
    `parallel_tool_execution`, etc.); accepted by `run_agent`,
    `build_agent_graph`, `run_execution_phase`, and `AgentRunner` Protocol via
    `config: AgentRunConfig | None = None` (individual kwargs kept for backward
    compatibility)
  - `session_orchestrator.py` — `SessionOrchestrator` class with `snapshot()` /
    `rollback()` for mode/model/provider/session switching; `SessionSnapshot`
    dataclass captures mutable state for rollback on failure; rollback checks
    `snap.tools is not None` (not truthiness) to correctly restore an empty tool list
  - `runner.py` — `run_agent()` entry point, response extraction, error formatting,
    phantom-call detection, tool-call logging (`ToolCallLogger` — uses a
    `threading.Lock` (`self._lock`) to protect `_tool_start_times` from concurrent
    modification during parallel tool execution; all timestamps use `time.monotonic()`
    to avoid NTP clock-adjustment drift); `log_tool_calls_from_result` accepts
    a `prior_count` argument to slice only new messages and avoid re-logging already
    seen tool calls; persistent `_persistent_bound_cache` (LRU eviction at 16 entries)
    and `_persistent_compression_cache` (LRU eviction at 256 entries) survive across
    graph rebuilds and are protected by `_bound_cache_lock` and `_compression_cache_lock`
    (`threading.Lock`) for thread safety in assistant mode; `_llm_generation` counter
    is read inside `_bound_cache_lock` to prevent TOCTOU with `invalidate_llm_caches()`;
    provider/model switches call `invalidate_llm_caches()`
    which clears both the bound-tools cache and the compression cache
  - `graph.py` — LangGraph `StateGraph` builder (`build_agent_graph`), tool
    expansion/fuzzy-matching in `process_tools` node, `ToolManagementRequest`;
    `call_model` caches `bind_tools()` results keyed by a tool-name fingerprint
    (`_bound_cache`) using LRU eviction via `OrderedDict` (capacity 8) protected by a
    per-graph `_bound_cache_lock` (`threading.Lock`) to prevent concurrent mutation
    if the execution model ever changes (BUG-233) — cache
    hits avoid redundant `bind_tools()` calls on every LLM invocation; `_tool_call_key()` normalizes
    the tool name to its canonical value via `_tool_lookup.get()` so alias and canonical calls share
    the same dedup cache key (BUG-234); `process_tools` supports parallel tool execution via
    `_get_tool_executor()` (PERF-1006) which returns a module-level
    `ThreadPoolExecutor(max_workers=8)` reused across steps instead of a per-step pool;
    parallel futures use `future.result(timeout=600)` (10-minute cap) to prevent
    indefinite hangs — on timeout an error `ToolMessage` is produced to preserve
    LangGraph's 1:1 `tool_call_id` mapping (BUG-202);
    `_correct_tool_args()` applies Pydantic alias resolution (checks `FieldInfo.alias`
    and `validation_alias` to remap alias keys to canonical field names before fuzzy
    match), fuzzy name remapping (substring containment with length guards +
    `SequenceMatcher`, threshold 0.75, float-epsilon tie detection via
    `abs(ratio - best_ratio) < 1e-9`), and type coercion (list/dict → JSON string
    when schema expects `str`) for misnamed tool arguments;
    `_tool_call_history` (guarded by `_history_lock`) enables duplicate tool call
    detection — identical calls return cached results with a warning prefix;
    `_tool_call_key()` helper extracts deduplication key computation to avoid
    redundant `json.dumps` serialization in `_check_duplicate` and `_store_call_result`;
    `_store_call_result` uses the resolved (post-fuzzy-match) tool name as the
    cache key so deduplication works for both alias and canonical name;
    `_DUPLICATE_EXEMPT` set bypasses deduplication for tools that must always
    return fresh results: `request_tools`, `report_progress`, `queue_reply`,
    `list_scheduled_messages`, `edit_scheduled_message`, `cancel_scheduled_message`; LRU cache merges always call
    `move_to_end()` after `update()` (BUG-067/034) to maintain correct MRU ordering
    when an existing key is refreshed; `handle_phantom` and `process_tools` nodes
    inject mid-conversation guidance as `HumanMessage` (not `SystemMessage`) to
    comply with strict provider requirements (Qwen3, vLLM models that reject
    `SystemMessage` outside position 0)
  - `phases.py` — post-agent pipeline stages: research delegation (uses shallow-copied
    tool objects to avoid shared-state mutation), forced deep thinking, execution phase,
    step-limit recovery; `force_delegation` accepts an optional `llm` parameter — when
    provided (e.g. from API mode where `AgentRunConfig` has no `get_provider_config()`),
    the LLM is used directly instead of calling `build_llm_for_decomposition`;
    `build_llm_for_decomposition` delegates to provider registry;
    imports public API functions from `delegate.py`: `create_delegate_llm`,
    `get_delegate_tools`, `resolve_delegate_defaults`, `resolve_model_alias`,
    `run_delegate_agent`
  - `intent.py` — intent detection: `user_wants_deep_think()`,
    `user_wants_delegation()` (filters navigation/discovery phrases to reduce false
    positives), `prompt_requests_action()` (rejects past-tense verbs and passive voice
    to prevent false-positive execution phase triggers),
    `classify_think_task()` with 23 `ThinkCategory` definitions
  - `compression.py` — context compression: `apply_message_compression()`,
    `compress_tool_message()`, `truncate_tool_output()`; MCP tool names are sanitized
    via `re.sub(r"[\r\n\x00]", "", tool_name)[:100]` before use in prompts; non-string
    ToolMessage content is skipped without error; langchain imports are guarded by a
    module-scope `_HAS_LANGCHAIN` flag; truncation floor is
    `max(len*3//4, min(len, 200))` to prevent zero-length fallback output;
    `_get_compression_pool()` lazily initializes a module-level
    `ThreadPoolExecutor(max_workers=4)` (PERF-1005) with double-checked locking —
    threads are only spawned when compression actually runs, not at import time;
    `as_completed(futures, timeout=total_timeout)` prevents hung compression LLM
    calls from blocking the agent turn indefinitely (BUG-207) — on pool-level
    `TimeoutError` a WARNING is logged and unfinished messages fall back to
    `truncate_tool_output`
  - `session_state.py` — `SessionState` dataclass consolidating session-scoped
    mutable state (`denials`, `deny_all`, `approvals`, `loaded_tools`,
    `pinned_tools`, `all_tool_originals`); replaces 7 former module-level globals
    in `cogtrix.py`; two-tier tool loading: agent-loaded tools (in `loaded_tools`
    only) are cleared at prompt boundaries via `reset_for_new_prompt()`, while
    pinned tools (in both `loaded_tools` and `pinned_tools`) persist across
    prompt cycles until explicitly unloaded
- `src/prompt/optimizer.py` — one-shot LLM prompt rewriter (`optimize_prompt()`);
  milestone lines in LLM output are validated against `^\d+\.\s+` before being
  treated as structured steps, preventing malformed numbering from corrupting output
- `src/cli/` — CLI utilities (extracted from cogtrix.py):
  - `args.py` — `parse_arguments()`, `ColorHelpFormatter`, ANSI color helpers;
    `--activate-tools LIST` pins comma-separated tools as active at startup
  - `banner.py` — startup banner (`print_startup`, `LOGO_LINES`)
  - `input.py` — `read_multiline()`, `run_inline_shell()`, readline history; history path
    resolved lazily via `_history_dir()` / `_history_file()` (not import-time constants);
    `run_inline_shell` kills the subprocess on timeout (`proc.kill()`) and handles
    whitespace-only commands gracefully
- `src/ui/spinner.py` — `ActivityIndicator` animated spinner for the terminal; skips
  ANSI output when stdout is not a TTY (`sys.stdout.isatty()` check) unless `FORCE_COLOR`
  is set; `_thread.start()` is called inside the lock to prevent TOCTOU with concurrent
  `stop()` calls
- `src/tools/configure.py` — tool configuration factories: `load_tools()`,
  `build_tool_catalog()`, `apply_output_cap()`, `filter_unconfigured_tools()`,
  `TOOL_PRESETS`, `apply_tool_preset()`, and `configure_*` functions for each
  tool module (including `configure_file_ops_tool()`);
  `rag_should_auto_activate()` returns `True` when a FAISS knowledge base exists,
  `_update_rag_tool_description()` patches the tool description with live index stats;
  `configure_rag_tool()` catches `(ImportError, OSError)` so a permission error or
  TOCTOU race on a FAISS directory does not crash startup or mid-session reconfiguration
  (BUG-211)
- `src/providers/` — modular LLM provider registry (one module per provider type)
- `src/agent/core.py` — `CogtrixState` schema, `AgentRunner` Protocol (includes
  `parallel_tool_execution` parameter), system prompt builder (generic task
  instructions + batching guidance — deep_think and delegation guidance lives
  in the respective tool descriptions), LLM factory, legacy ReAct builder for
  delegates
- `src/agent/safety.py` — SafeTool wrapper for human confirmation; `pause_spinner`
  and `resume_spinner` calls are wrapped in `try/except` so spinner errors never
  surface to the user; error messages include `type(e).__name__` for diagnostics;
  WARNING-level log includes a traceback for unexpected exceptions
- `src/config.py` — hierarchical config (CLI > env > file > defaults);
  `ProviderConfig` holds connection info only (`name`, `type`, `base_url`, `api_key`,
  `tool_instructions`); `ModelConfig` holds inference params (`provider`, `model`,
  `temperature`, `context_window`, `max_tokens`, `timeout`);
  `timeout` (default 180s, min 10) is the per-call LLM request timeout — prevents
  indefinite hangs when the backend disconnects; first call per turn gets
  `max(timeout, 300)` for prompt eval headroom; on timeout, one retry at 300s
  (`_LLM_RETRY_TIMEOUT`) before raising `RuntimeError`;
  `Config.active_model_alias` selects the
  active model; `resolve_llm_config()` and `resolve_llm_config_for(alias)` are the
  primary LLM resolution methods; `_parse_providers_section()` auto-migrates model
  fields from provider entries to the models registry;
  `resolve_data_path()` uses `.resolve()` + `is_relative_to()` for path traversal
  containment and returns the resolved absolute path to prevent TOCTOU symlink
  attacks between validation and file open; `_parse_ollama_address` raises an explicit error for invalid port
  values (no silent fallback)
- `src/registry.py` — dynamic tool discovery from `src/tools/`; glob results are
  `sorted()` for deterministic tool registration order across platforms
- `src/setup_wizard.py` — interactive `--setup` wizard: provider bootstrap, LLM-guided
  Q&A, YAML validation and write; `tmp_path` is assigned before `yaml.dump` to ensure
  the temp file reference is always valid in the finally block; system prompt template
  uses `string.Template` with `$`-placeholders (BUG-074) instead of `str.format()` to
  prevent `KeyError` on YAML configs containing braces; `_is_safe_url()` (BUG-077)
  blocks `--setup-docs` URLs that resolve to private/loopback addresses (SSRF guard);
  `_is_safe_ollama_url()` (BUG-229/230) validates Ollama endpoint URLs before any
  `urlopen` call — permits loopback (local Ollama) but blocks RFC-1918 private,
  link-local, reserved, and unspecified addresses; applied in both `_detect_environment`
  (env-var probe, BUG-229) and `_list_ollama_models` (user-typed URL, BUG-230);
  `_read_masked_input()` echoes `*` per character via `tty.setcbreak` + `os.read`;
  `_read_char()` assembles full UTF-8 codepoints (1–4 bytes) before decoding (BUG-235);
  `_drain_escape()` uses `select(timeout=0.05)` then reads until final byte in `0x40–0x7E`
  for CSI sequences and one byte for SS3 sequences, preventing arrow/function-key bytes
  leaking into the input buffer (BUG-228); empty API key is valid — callers treat it as
  `None` and providers pass a `"not-required"` placeholder for unauthenticated endpoints (BUG-231);
  `_bootstrap_llm()` preserves all entered values in a `last` dict that seeds defaults
  on retry when the connection test fails; `_test_connection()` propagates real provider
  errors to the caller (BUG-001) — the API wizard endpoint returns 422 when step 1 LLM
  initialization fails, rather than masking the error as 500
- `src/memory/` — hybrid memory (sliding window + incremental summary + optional vector recall);
  summarization and embedding run on a background daemon thread (`memory-slow-path`) so they
  never block the user response; a meaningful-content gate (`_MIN_MEANINGFUL_MSGS_FOR_SUMMARY`,
  `_MIN_MEANINGFUL_CHARS_FOR_SUMMARY`) prevents summarization from firing on short or
  tool-heavy exchanges — the gate scans only the unsummarized batch, not the full history;
  `_slow_path_failures` counter backs off after 3 consecutive failures so a broken summarization
  model does not busy-loop; `_schedule_slow_path` computes `total` and `window_start` inside
  `_hybrid_lock` to prevent a concurrent `update()` from corrupting the batch boundaries;
  `to_dict()` reads `_summary` and `_summary_msg_idx` under
  `_hybrid_lock`; `from_dict()` also acquires `_hybrid_lock` before writing these fields to
  prevent races with the background summarizer thread; `sanitize_history()` orphaned-chain fix
  (BUG-033/064): back-scanning now also removes the triggering `HumanMessage` that preceded
  an orphaned AI→tool chain, and forward-scanning skips complete tool chains rather than
  individual messages to avoid leaving dangling `ToolMessage` entries; mode-specific state
  (goals, decisions, reasoning chains, code tasks, conversation entities) is persisted to
  `{session_id}_mode_state.json` via `_save_mode_meta()` / `_load_mode_meta()` and restored
  on session restart via `_restore_mode_state()` overrides in each mode subclass
- `src/memory/modes/` — conversation, code, reasoning memory modes; reasoning mode
  uses section-freshness gating (F5) — each prefix section records the turn it was
  last modified, and stale sections (older than `prefix_max_stale_turns`, default 3)
  are omitted from the context prefix to reduce per-call token overhead; `_estimate_tokens()`
  calls in `code.py` and `reasoning.py` are gated behind `if __debug__` to avoid overhead
  in production
- `src/tools/` — all tool implementations (file_ops, git_tools, shell, web_search, deep_think,
  delegate, http_request, etc.); `file_ops.py` enforces a dual-root path security model — reads are
  allowed from both `cwd` and the application install directory (`_APP_DIR`), writes are
  restricted to `cwd` only (extendable via `--allow-write-path`, `COGTRIX_ALLOWED_WRITE_PATHS`
  env var, or `allowed_write_paths` config option); `set_allowed_write_dirs()` configures extra
  write roots at startup; this enables Docker containers running with `-w /tmp` to still
  read project docs at `/app`; `list_directory` validates glob results with `is_relative_to()`
  to prevent path traversal via patterns like `../*`; `append_file` serializes concurrent
  calls to the same path via a per-path `_RefLock` (ref-counted `threading.Lock` wrapper)
  obtained from `_get_append_lock()`; `_append_locks` is an LRU `OrderedDict` capped
  at 256 entries — eviction skips entries with `ref_count > 0` to prevent use-after-eviction;
  `http_request.py` uses the `ipaddress` module for comprehensive IP validation (loopback,
  private, link-local, reserved, unspecified ranges) plus DNS resolution checking of every
  returned address to prevent SSRF attacks; `_BLOCKED_HEADERS` frozenset strips `Host`,
  `X-Forwarded-*`, and `X-Real-IP` from caller-supplied headers, and `\r\n` is stripped from
  all header values to prevent header injection;
  HTML extraction uses 8 pre-compiled module-level regex constants and `html.unescape()`
  for entity decoding; `_RE_HTML_TAG` includes a `{0,2000}` length cap to prevent
  backtracking; `_recent_failures` is capped at 1000 entries with FIFO eviction;
  the DNS pin hook logs a WARNING on ImportError
  rather than silently degrading; `shell.py` uses `command` as the primary
  field name in `ShellCommandInput` (not `cmd` — avoids LangChain's
  `_parse_input` bug where Pydantic alias fields are silently dropped from
  kwargs); uses `subprocess.Popen` with `start_new_session=True` and
  `os.killpg()` on timeout to kill the entire process group (prevents orphaned
  grandchild processes from shell pipelines); resolves `working_directory` via
  `Path(...).resolve()` before the `os.path.isdir()` check to handle symlinks
  correctly;
  `web_search.py` `_suppress_native_stderr` holds the lock only during the `os.dup2` call
  and releases it before the search runs to reduce contention; `deep_think.py` uses a
  module-level `_progress_callback` (set via `set_progress_callback()`) instead of importing
  the spinner directly — cogtrix.py wires the spinner-aware callback at startup;
  `_progress_callback` is protected by `_progress_lock` (`threading.Lock`) to prevent
  cross-contamination in concurrent assistant-mode sessions; `_deep_think_sem`
  (`threading.Semaphore(_DEEP_THINK_MAX_CONCURRENT)`, capacity 4) caps total concurrent
  deep-think LLM calls across all assistant-mode sessions — `_call_llm` acquires/releases
  in the caller `try/finally`; `_call_llm_parallel` acquires N slots upfront (one per
  prompt) and releases all N in the caller `finally` block (not inside worker threads)
  to prevent semaphore leaks when LLM calls hang indefinitely; the acquire loop is
  capped at `_DEEP_THINK_MAX_CONCURRENT` to prevent deadlock when `len(prompts)`
  exceeds semaphore capacity — all prompts are still submitted to the pool
  (`max_workers` limits concurrency; excess prompts queue);
  `delegate.py` detects recursion
  errors from sub-agents, parses JSON fences via `find()` instead of `startswith()`, and
  logs agent creation failures at WARNING with a descriptive error string; `_evict_stale_breakers`
  is excluded from `__all__`; `calculator.py` caps `_safe_factorial()` argument at 1,558
  and `_safe_pow()` exponent magnitude at 1,000 (`abs(exp) >= 1000`) to
  prevent runaway computation; `json_tool.py` `_get_by_path` raises `KeyError` for dot-only
  paths (e.g. `"."`, `".."`); `_telegram_client.py` calls `raise_for_status()` before `.json()`
  to surface HTTP errors before attempting deserialization; `_telegram_client.py` also exposes
  `delete_message(chat_id, message_id)` for use by the Telegram channel's `filter_mode: blacklist`
  handler; `_whatsapp_client.py` exposes `get_chat_messages(chat_id, limit, *, download_media,
  filter_from_me, filter_timestamp_gte)` using `GET /api/{session}/chats/{chatId}/messages`
  (per-chat message fetch for two-phase polling), `delete_message(chat_id, message_id)` via
  `DELETE /api/{session}/chats/{chatId}/messages/{messageId}`, and `archive_chat(chat_id)` via
  `POST /api/{session}/chats/{chatId}/archive`; `rag/ingest.py` returns early when
  the splitter produces no chunks to avoid empty-batch embedding calls;
  `cron_tools.py` implements `CronScheduler` (background daemon thread, `threading.Lock`-guarded
  job dict, `_fire()` / `_tick()` loop) and three tools: `cron_add`, `cron_list`, `cron_remove`;
  `configure_cron_tool()` wires an LLM factory closure (updated on every model switch via
  `_cron_llm_ref`) so fired jobs always use the current provider/model; persistence uses
  `atomic_write_json` to prevent corrupt `data/cron/jobs.json` on crash; job IDs are truncated
  UUIDs (`uuid4()[:8]`); `croniter` is an optional dependency — missing it raises `RuntimeError`
  with an install hint;
  `checkpoint.py` implements `CheckpointStore` and `create_checkpoint_tool()` — records
  progress findings that are injected before every LLM call (survives compression);
  auto-injected into `active_tools_list` at graph build time; budget-exempt;
  `extend_run.py` implements `ExtendRunState` and `create_extend_run_tool()` — mid-run
  self-extension mechanism; NOT auto-injected (caused tool confusion when always-active);
  the runner checks `ExtendRunState.requested` after RecursionError to either continue
  with higher step limit or delegate subtasks via `force_delegation`
- `src/assistant/` — assistant mode (headless WhatsApp/Telegram daemon)
- `src/assistant/guardrails.py` — security guardrails for assistant mode (InputGuard, OutputGuard, ChatRateLimiter, EncodingDetectionGuard, ToolCallGuard, ViolationTracker, LLMJudge, GuardrailPipeline); `ViolationTracker._save_snapshot()` is called inside the lock in both `record_violation` and `_save` to prevent concurrent writes from producing a corrupt snapshot; `LLMJudge._check_availability()` was refactored into `_check_availability_locked()` (BUG-076/087) called while already holding the `RLock`, eliminating a reentrant lock path that masked errors in recursive call chains
- `src/mcp_client.py` — MCP server lifecycle, tool discovery, and LangChain integration
- `src/rag/` — RAG document ingestion; default embedding provider is `"ollama"`; the embedding model is resolved from the `models` registry via `Config.resolve_embedding_config()`
- `src/utils/atomic_write.py` — `atomic_write_json(path)` context manager for safe atomic
  JSON writes; yields a `(tmp_path, fd)` pair, tracks fd ownership, and renames the temp
  file to the target on `__exit__` only when no `BaseException` occurred; used by
  `scheduler.py`, `file_ops.py`, `manager.py`, and `cron_tools.py` to prevent corrupt JSON
  on crash or signal
- `src/logging_config.py` — structured logging with secret scrubbing
- `src/api/` — REST + WebSocket API layer (FastAPI); see the API Layer section below

## API Layer

The `src/api/` package is a FastAPI application that exposes Cogtrix capabilities over HTTP and WebSocket. It is the backend for the React web frontend and supports programmatic access via API keys.

**File layout:**

- `src/api/app.py` — application factory (`create_app()`); mounts all routers under `/api/v1` (REST) and `/ws/v1` (WebSocket); configures CORS, global exception handlers, and the lifespan context manager (DB setup, tool registry init, session registry start, graceful shutdown); `_http_exception_handler` maps non-dict exception detail to a status-appropriate code via `_STATUS_CODE_MAP` (400 → `BAD_REQUEST`, 401 → `UNAUTHORIZED`, 403 → `FORBIDDEN`, 404 → `NOT_FOUND`, etc.) instead of returning `code="INTERNAL_ERROR"` for all 4xx responses (P1)
- `src/api/auth.py` — JWT validation (`HS256`, 1-hour access tokens, 30-day refresh tokens), `get_current_user` / `require_admin` FastAPI dependencies, `get_current_user_optional` (re-raises on invalid tokens — no silent degradation to anonymous access), `validate_api_key` (commits `last_used_at` explicitly so the timestamp persists even for read-only endpoints), and `verify_session_owner`; JWT secret read from `COGTRIX_JWT_SECRET` (minimum 32 chars)
- `src/api/session_bridge.py` — `ApiSession` dataclass (holds live LLM, memory manager, `AgentRunConfig`, `ws_queue`, `cancel_event`, `agent_state`, `active_confirmation_ui`, and `registry` — the `ToolRegistry` instance from `app.state`, populated at `warm_session` time so `run_agent` can call `registry.requires_confirmation()` during tool auto-expansion without crashing on `NoneType` or `dict`); `ws_queue` is bounded (`asyncio.Queue(maxsize=10_000)`) to prevent unbounded memory growth in REST-only sessions (BUG-FORGE-004); `active_confirmation_ui` holds the per-turn `ApiConfirmationUI` instance so the WebSocket message handler can route `tool_confirm` and `cancel` messages to the correct confirmation UI (BUG-FORGE-001); `ApiSessionRegistry` — process-level in-memory registry with `get_or_warm()` (lazy warm from DB with per-session `asyncio.Event` to prevent duplicate concurrent warm calls), `evict_idle()` (30-minute TTL, checked every 5 minutes; skips sessions with an in-flight agent turn to prevent memory divergence), and `save_all()` on shutdown; `warm_session()` builds full `ApiSession` from a DB record — `_build_memory_manager` and `_build_llm` are both wrapped with `asyncio.to_thread` to prevent blocking the event loop during session initialization; `warm_session()` also populates `session_state.all_tool_originals` from `available_tools` as a fresh copy so that unload/disable operations can restore canonical tool objects, mirroring CLI behaviour (BUG-199); `get_or_warm()` saves the discarded `ApiSession` via `_save_memory()` when a concurrent warmer wins the race — prevents a memory manager resource leak (P1)
- `src/api/confirmation.py` — `ApiConfirmationUI` implements the `ConfirmationUI` Protocol from `safety.py`; replaces the CLI Rich panel with a `tool_confirm_request` WebSocket message; `read_choice()` blocks the agent thread with 0.5 s poll intervals, timing out after 5 minutes (defaults to deny); `_POLL_INTERVAL` (0.5 s) and `_TIMEOUT_SECONDS` (300) are module-level constants (BUG-AUDIT-002); `_cancel_requested` flag protected by `threading.Lock`; `render_prompt()` resets `_cancel_requested = False` at entry so a cancel from a prior turn never silently denies future confirmations
- `src/api/turn_runner.py` — `run_message_turn()` entry point for one agent turn; calls `session_state.reset_for_new_prompt()` at turn start to clear ephemeral (agent-loaded, non-pinned) tools and reset `deny_all`, matching CLI prompt boundary behaviour (BUG-198); runs `run_agent` via `asyncio.to_thread` (never blocks the event loop); `_enqueue_agent_state` uses `put_nowait` (not blocking `await put()`) to prevent deadlock on the bounded queue in REST-only sessions (PERF-5010); `error` messages also use `put_nowait` with `QueueFull` handling, and the `done` message uses `asyncio.wait_for(put(), timeout=5.0)` catching only `TimeoutError` — `QueueFull` is unreachable on `put()` (BUG-209, BUG-AUDIT-001); streams `agent_state`, `done`, and `error` messages through `session.ws_queue`; publishes `session.active_confirmation_ui` at turn start and clears it at turn end so the WebSocket handler can route `tool_confirm`/`cancel` messages to the correct per-turn confirmation UI (BUG-FORGE-001); persists AI message to DB and updates session token counts; `session.last_activity` is set to `time.time()` at the end of a successful turn so the idle-eviction TTL is correctly reset (BUG-120); supports three execution modes: `"normal"` (standard agent run), `"think"` (deep reasoning via `_run_think_pipeline`), and `"delegate"` (parallel sub-agent delegation via `_run_delegate_pipeline`); think mode classifies the task via `classify_think_task`, optionally runs a research delegate for web-tool-intensive turns, then invokes `force_deep_think` — all via `asyncio.to_thread`; `_run_think_pipeline` checks `session.cancel_event.is_set()` between each pipeline phase (classify → research → deep_think) and raises `CancelledError` early; both `_run_think_pipeline` and `_run_delegate_pipeline` have `except asyncio.CancelledError` handlers that reset `session.agent_state = "idle"` and re-raise so the session is never left stuck in an intermediate state (e.g. `"analyzing"`, `"researching"`, `"deep_thinking"`, `"delegating"`) after cancellation; `_run_delegate_pipeline` also checks `session.cancel_event.is_set()` before dispatching; delegate mode passes `run_config.llm` directly to `force_delegation` (ARCH-047-01) so delegation works in API mode where `AgentRunConfig` has no `get_provider_config()`; intermediate agent states (`analyzing`, `deep_thinking`, `researching`, `delegating`) are streamed to the WebSocket for frontend progress visibility (BUG-122); `_build_history()` calls `prepare_context(user_input)` and reads `.messages` on the returned `MemoryContext` dataclass (P0); `asyncio.CancelledError` is re-raised after cleanup so `asyncio.Task.cancel()` propagates correctly (P0); memory update uses `mm.update(text, response_text)` + `mm.save()` batched in `_update_and_save()` and dispatched via `asyncio.to_thread` (P1)
- `src/api/ws.py` — `ConnectionManager` singleton (one WebSocket per session; second connection replaces first with graceful close); `connect()` releases `_lock` before closing the displaced WebSocket to avoid holding the async lock across I/O; typed `ServerMessage` / `ClientMessage` Pydantic envelopes; 30-second reconnect buffer with seq-based replay via `replay_missed()`; server message types: `token`, `tool_start`, `tool_end`, `tool_confirm_request`, `agent_state`, `memory_update`, `error`, `done`, `pong`, `log_line`; client message types: `user_message`, `tool_confirm`, `ping`, `cancel`; `MemoryUpdatePayload.tokens_used` example is `1200` (int, not string) to produce a valid OpenAPI schema (P2)
- `src/api/callbacks.py` — `WebSocketCallbackHandler` (LangChain `BaseCallbackHandler`) accumulates token counts and enqueues `token` / `tool_start` / `tool_end` messages on the session queue; `_enqueue` uses `call_soon_threadsafe` + synchronous `_try_put_nowait` (PERF-5004) — avoids per-token coroutine allocation from the old `run_coroutine_threadsafe` path; `_tool_starts` dict and `tool_call_count` are protected by `_tool_starts_lock` (`threading.Lock`) for thread safety during parallel tool execution; tool duration is measured with `time.monotonic()` (consistent with `ToolCallLogger` in `runner.py` — immune to NTP clock-adjustment drift); `on_llm_start` prompt character computation (`sum(len(p) for p in prompts)`) is gated behind `if log.isEnabledFor(logging.DEBUG):` so the O(n) string scan is skipped entirely in production unless debug logging is active (P2); `on_llm_end` handles both object and dict `usage_metadata` via `isinstance` check (BUG-FORGE-003); `on_llm_new_token` emits `TokenPayload(text=token, final=self.tool_call_count > 0 and len(self._tool_starts) == 0)` so the WebUI can distinguish preamble tokens (before tool calls) from the final response — `final` is only `True` when tool calls have been seen AND none are in-flight (BUG-218)
- `src/api/pagination.py` — cursor-based pagination helpers (`encode_cursor`, `decode_cursor`, `paginate_list`); cursors are opaque base64url strings; list endpoints that have a natural sort order (e.g. RAG documents) use a compound `(created_at, id)` keyset cursor to guarantee stable ordering when two rows share the same timestamp
- `src/api/routes/` — one module per resource group:
  - `auth.py` — registration, login, refresh, logout, profile, API key CRUD (8 endpoints)
  - `sessions.py` — session lifecycle: create, list, get, update, delete (5 endpoints); delete calls `manager.disconnect(session_id)` to close any orphaned WebSocket connection before archiving the record; `patch_session` acquires `turn_lock` around LLM swap to prevent races with in-flight agent turns (BUG-FORGE-002), and calls `_build_llm` via `asyncio.to_thread` when provider or model changes to prevent blocking the event loop; `patch_session` validates the requested model alias via `config.resolve_llm_config_for()` before touching the DB — an invalid alias produces 422 `MODEL_NOT_FOUND` instead of silently committing an unusable config
  - `messages.py` — send message (REST), list history, clear history (3 REST endpoints); WebSocket session stream at `/ws/v1/sessions/{session_id}`; WebSocket handler routes `tool_confirm` and `cancel` messages through `sess.active_confirmation_ui` (BUG-FORGE-001)
  - `memory.py` — get memory state, switch mode, clear memory (3 endpoints); `clear_memory` and `switch_memory_mode` wrap all blocking memory I/O (`mm.clear()`, `old_mm.save()`, `new_mm.load()`) with `asyncio.to_thread`
  - `tools.py` — list tools, load, enable, disable (4 endpoints); API-loaded tools
    are pinned (persist across prompt cycles); `_classify_tool_status` returns
    `"pinned"` for tools in `session_state.pinned_tools` and only reports
    `"auto_approved"` when the tool is also in `loaded_tools`; `patch_session_tools`
    acquires `turn_lock` around all `run_config` mutations to prevent races with
    in-flight agent turns (BUG-196)
  - `config.py` — read/write config sections, provider management, model aliases (12 endpoints); `reload_config` runs `Config()` file I/O via `asyncio.to_thread`; `check_provider_health` runs `create_chat_model()` via `asyncio.to_thread` to prevent network I/O (e.g. Ollama API introspection) from stalling the event loop (P1); `_read_raw_yaml()` async helper offloads config file I/O to a thread pool — `_config_to_out` signature changed from `is_admin: bool` to `raw_yaml: str | None` so async I/O stays in the caller
  - `users.py` — user management: list all, create, update role, delete (4 admin-only endpoints); `_user_to_out()` uses `getattr()` with defaults for safe ORM-to-schema conversion
  - `workflows.py` — workflow CRUD, per-workflow document management, chat-to-workflow bindings (11 endpoints); all blocking `WorkflowRegistry` calls wrapped with `asyncio.to_thread`; `_get_registry()` raises 503 if registry not initialized; document uploads validate extension (`.pdf`, `.txt`, `.md`, `.markdown`, `.csv`) and size (50 MB cap)
  - `assistant.py` — start/stop assistant service, channel management, phonebook, outbound messaging, simulate, campaigns (24 endpoints); `POST /outbound` sends operator-initiated messages via `handle_outbound` (admin only); `POST /simulate` runs the full agent pipeline against a synthetic message without delivering anything to a real channel — supports `direction: inbound|outbound`, optional `persist: bool` (default false), returns `SimulateOut` (response, suppressed, deferred, blocked_by_guardrails, guardrail_reason, duration_ms, memory_persisted) — admin only; 6 campaign endpoints (`GET /campaigns`, `POST /campaigns`, `GET /campaigns/{id}`, `PATCH /campaigns/{id}`, `DELETE /campaigns/{id}`, `POST /campaigns/{id}/launch`) provide CRUD and launch for multi-contact outbound campaigns; `_resolve_contact` unifies phonebook lookup for both outbound and campaign target resolution (prefers active channels); `_validate_campaign_id` enforces UUID regex on all campaign path params; `status_filter` query param is typed as `CampaignStatus` for Pydantic validation; all blocking `CampaignManager` calls wrapped with `asyncio.to_thread`; `edit_scheduled` and `cancel_scheduled` require `require_admin` (not just `get_current_user`) to prevent non-admin users from modifying any chat's scheduled message queue; `stop_assistant()` wraps blocking shutdown I/O with `asyncio.to_thread`; `start_assistant()` returns 503 `SERVICE_UNAVAILABLE` (not 409) when server configuration or tool registry is absent (infrastructure failure), or when the service fails to start — 409 `ASSISTANT_ALREADY_RUNNING` is reserved for the case where the service is already running; `start_assistant()` creates the LLM via `asyncio.to_thread(create_chat_model_from_configs, ...)` to prevent blocking the event loop on provider initialization; `violation_tracker.save()`, `knowledge_store.save()`, `scheduler.edit_message()`, and `scheduler.cancel_message()` are all wrapped with `asyncio.to_thread` to prevent blocking the event loop during JSON persistence; dict iteration over `session_mgr._sessions`, `scheduler._queue`, and `deferral_mgr._records` uses `_snapshot_sessions()`, `_snapshot_scheduler_queue()`, and `_snapshot_deferral_records()` snapshot helpers (copy under lock, iterate copy) to prevent `RuntimeError` from concurrent mutation; `get_chat_messages` uses `get_messages()` when available to correctly derive message count; `remove_from_blacklist`, `list_knowledge`, `search_knowledge`, and `delete_fact` acquire the real object lock (`violation_tracker._lock` or `knowledge_store._lock`) — previously created anonymous `threading.Lock()` as fallback, providing zero mutual exclusion (P0 fake-lock fix)
  - `rag.py` — upload documents, list, delete, query knowledge base (5 endpoints); `_get_uploads_dir()` resolves the uploads root from `COGTRIX_DATA_DIR` env var (default `data/api/uploads`), called lazily per request instead of at import time; `_validate_doc_id()` enforces a UUID regex guard on all document ID path parameters to prevent path traversal; document list uses a compound `(created_at, id)` keyset cursor; `_doc_to_out` disk I/O (file stat) runs via `asyncio.to_thread` during list pagination
  - `mcp.py` — list servers, connect, disconnect, restart, list tools (5 endpoints)
  - `system.py` — server info, shutdown (2 REST endpoints); live log WebSocket at `/ws/v1/logs`
  - `health.py` — liveness (`/health`) and readiness (`/health/ready`) probes (2 endpoints)
- `src/api/db/` — database layer:
  - `engine.py` — async SQLAlchemy engine (`aiosqlite` default, `asyncpg` for PostgreSQL); URL from `COGTRIX_DB_URL`; `get_db()` FastAPI dependency yields `AsyncSession`
  - `models.py` — ORM models: `User`, `ApiSessionRecord`, `Message`, `RefreshToken`, `ApiKey`
  - `repositories/` — repository pattern: `UserRepository`, `SessionRepository`, `MessageRepository`, `RefreshTokenRepository`, `ApiKeyRepository`; `UserRepository.create_with_role_election()` uses an atomic `INSERT…SELECT` to elect the first user as admin, preventing a concurrent-registration race; `UserRepository` also provides `list_all()`, `update_role()`, and `delete()` for the admin user management API
- `src/api/schemas/` — Pydantic request/response models organized by domain (`auth`, `session`, `message`, `memory`, `tool`, `config`, `assistant`, `rag`, `mcp`, `system`, `common`, `user`, `workflow`); `SessionCreateRequest.name` uses `default_factory=_default_session_name` (auto-generates `"Session YYYY-MM-DD HH:MM"`); `ConfigOut` includes `system_prompt` and `guardrails` fields for WebUI consumption; `UserCreateRequest` validates `EmailStr`, username pattern `^[a-zA-Z0-9_-]+$` (min 3, max 64), password min 8 chars, and role pattern `^(user|admin)$`
- `src/api/tasks/` — background task helpers (e.g., `rag.py` for async document ingestion)

**Key patterns:**

- All REST responses use the `APIResponse[T]` envelope: `{"data": T | null, "error": APIError | null}`
- Paginated list responses use `CursorPage[T]`: `{"items": [...], "next_cursor": str | null, "has_more": bool, "total": int | null}`; endpoints with a natural sort key use a compound `(created_at, id)` keyset cursor for stable ordering
- DB session is created per-request via `Depends(get_db)` and threaded into helper functions as an explicit argument — no module-level session singletons
- `SessionState(no_confirm=True)` for all API sessions; tool confirmation is handled by `ApiConfirmationUI` over WebSocket instead
- `ApiSessionRegistry` holds one `asyncio.Lock` for mutations and one `asyncio.Event` per warming session to prevent duplicate `warm_session()` calls under concurrent requests
- Session memory is always saved via `asyncio.to_thread` (never blocking the event loop); eviction and shutdown use the same path; the same rule applies to all blocking I/O in async route handlers — memory add/save in `turn_runner`, memory mode switches, session warming, assistant stop, file stat calls in RAG endpoints, `Config()` file I/O in `reload_config`, network I/O in `check_provider_health`, LLM init in `start_assistant` and `patch_session`, and config file I/O in `_read_raw_yaml` all run via `asyncio.to_thread`
- Thread-safe dict iteration pattern: routes that read `session_mgr._sessions`, `scheduler._queue`, or `deferral_mgr._records` call a dedicated `_snapshot_*()` helper that copies the dict under the object's own lock then iterates the copy — this prevents `RuntimeError` from concurrent mutation without holding the lock across iteration
- UUID regex guard (`_validate_doc_id()`) is applied to all RAG document ID path parameters before any filesystem or DB access to prevent path traversal
- `ConnectionManager.connect()` releases `_lock` before closing a displaced WebSocket connection; holding an async lock across I/O can deadlock other coroutines waiting to send
- Session delete calls `manager.disconnect(session_id)` before archiving to close any orphaned WebSocket connection
- Alembic manages schema migrations in production; `Base.metadata.create_all` is used as a convenience in development
- Environment variable `COGTRIX_JWT_SECRET` (≥ 32 chars) is required at startup; the app raises `RuntimeError` before accepting connections if it is missing or too short
- CORS origins default to `localhost:5173`, `localhost:3000`, and `https://app.cogtrix.ai`; overridden via `COGTRIX_CORS_ORIGINS` (comma-separated)
- The `docker-entrypoint.sh` intercepts `api` or `--api` as the first argument, runs `alembic upgrade head`, then starts uvicorn with `COGTRIX_API_HOST`, `COGTRIX_API_PORT`, and `COGTRIX_API_WORKERS`; in API mode it creates `/tmp/.cogtrix-api-mode` sentinel before `exec` so the HEALTHCHECK can distinguish API from CLI mode (BUG-236); when no config file and no API key env var are set and stdin is a TTY, it auto-starts the setup wizard regardless of other args (if Ollama is reachable on the host via `--network host` without env-var config, the wizard runs and auto-detects it — this is intentional, BUG-232)
- The `Dockerfile` healthcheck probes `GET /api/v1/health` via Python stdlib `urllib` (no curl/wget needed in the slim image) with a 4-second socket timeout and explicit HTTP status check; exits 0 immediately in CLI mode (no sentinel file present) so orchestrators do not mark CLI containers as unhealthy (BUG-236); enables `depends_on: condition: service_healthy` in docker-compose
- Interactive API docs at `/api/v1/docs` (Swagger UI) and `/api/v1/redoc` (ReDoc); OpenAPI schema at `/api/v1/openapi.json`

**Session lifecycle:**

1. `POST /api/v1/sessions` — creates a `ApiSessionRecord` in the DB (idle state)
2. First request to the session calls `get_or_warm()` — loads memory, creates LLM, builds `AgentRunConfig`
3. `POST /api/v1/sessions/{id}/messages` or WebSocket `user_message` — runs `run_message_turn()`
4. Background eviction after 30 minutes of inactivity; `save_all()` on shutdown

## Key Patterns

- Tools are registered via `TOOL_CONFIG` / `TOOL_CONFIGS` dicts in each `src/tools/*.py` module
- The agent starts with only `request_tools`; all other tools are loaded on demand
- Agent execution uses a custom LangGraph `StateGraph` built by `build_agent_graph()` in `src/orchestration/graph.py`
- The graph has 3 nodes: `call_model`, `process_tools`, `handle_phantom` with conditional routing
- `run_agent()` in `src/orchestration/runner.py` invokes the graph via `graph.stream(stream_mode="values")` to preserve state on RecursionError
- Tool expansion happens inline inside the `process_tools` node: `_resolve_tool_name` auto-loads an on-demand tool when the agent calls one not yet in the active set, and `_detect_tool_request` processes explicit `request_tools` invocations to scan only the current iteration's `result_msgs` (not the full conversation history) and normalizes bare string arguments to single-element lists so `{"add": "web_search"}` works the same as `{"add": ["web_search"]}` (BUG-204); the `on_tool_expansion` callback decouples the spinner update from the orchestration layer — `graph.py` has no UI imports
- `request_tools` does not embed the tool-name list in its static description (removed to save ~128 tokens per cycle); calling it with no arguments returns the full on-demand catalog with one-line descriptions so the agent can browse before deciding what to load
- Session-scoped mutable state (`denials`, `deny_all`, `approvals`, `loaded_tools`, `pinned_tools`, `all_tool_originals`) lives in `SessionState` (`src/orchestration/session_state.py`) — a dataclass passed into `build_agent_graph()` and `create_safe_tool_wrapper()`; no module-level globals in the tool execution path; two-tier tool loading: agent-loaded tools are cleared at prompt boundaries, pinned tools persist until explicitly unloaded
- Tool configuration factories (`configure_*`) live in `src/tools/configure.py`; cogtrix.py calls them at startup and on provider/model switches; `configure_*` functions use atomic reference swap (`_config = {**_config, **new}`) so concurrent reads always see a consistent snapshot
- Memory managers inherit from `BaseMemoryManager` (ABC) in `src/memory/manager.py`; session IDs are sanitized via `_sanitize_session_id()` (shared helper in `manager.py`) before use as filesystem paths — percent-encodes non-safe characters for bijectivity, replaces `..` sequences, truncates to 200 chars (with trailing percent-triplet protection), and enforces `resolve()` + prefix containment
- `create_safe_tool_wrapper` in `src/agent/safety.py` wraps the confirmation prompt in a `try/finally` block so `ui.resume_spinner()` is guaranteed even if `KeyboardInterrupt` or `UserCancelledRun` is raised; `deny_all`/`denials` are checked inside `_confirmation_lock` to eliminate TOCTOU; spinner pause/resume calls are individually wrapped in `try/except` to prevent spinner errors from aborting the confirmation flow
- Config files: `.cogtrix.yaml` or `.cogtrix.json` in cwd, home, or `~/.config/cogtrix/`

### Provider Registry

LLM provider creation is centralized in `src/providers/` — a modular package
where each provider type has its own module:

- `src/providers/__init__.py` — registry with `create_chat_model()`,
  `create_chat_model_from_configs(provider_config, model_config)` (dual-config factory),
  `create_embeddings()`, `create_embeddings_from_config()`, and `PROVIDER_TYPES`;
  `_load_provider()` is decorated with `@functools.cache` to avoid redundant module reimports
- `src/providers/defaults.py` — default models, embedding models, base URLs,
  env var names, and OpenAI-compatible presets (xAI, Groq)
- `src/providers/openai.py` — OpenAI and compatible APIs (xAI, vLLM, Groq, Together); passes `"not-required"` placeholder when `base_url` is set and no `api_key` provided, satisfying the OpenAI SDK's mandatory key check without requiring users to invent a fake key for unauthenticated endpoints (BUG-231)
- `src/providers/ollama.py` — Ollama local inference
- `src/providers/anthropic.py` — Anthropic Claude
- `src/providers/google.py` — Google Gemini; logs a warning when `base_url` is provided
  (not supported by the Google SDK)

All LLM creation in `core.py`, `delegate.py`, `deep_think.py`, and embedding
creation in `rag/ingest.py` and `tools/rag.py` delegate to this registry.
Adding a new provider means adding a module and registering it in `__init__.py`.

Supported provider types: `openai`, `ollama`, `anthropic`, `google`.
OpenAI-compatible services (xAI, Groq, vLLM) use `type: openai` with a custom
`base_url`.

Default models:
- **openai**: `gpt-4.1-mini` (chat), `text-embedding-3-small` (embedding)
- **ollama**: `qwen3:8b` (chat), `nomic-embed-text` (embedding)
- **anthropic**: `claude-sonnet-4-5` (chat, no embedding API)
- **google**: `gemini-2.5-flash` (chat), `text-embedding-004` (embedding)

Environment variables for API keys: `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`,
`GEMINI_API_KEY`, `XAI_API_KEY`.

Provider-specific parameters: `context_window` is forwarded to Ollama as `num_ctx`
in `create_chat_model()` and `create_chat_model_from_configs()` — it is silently
dropped for OpenAI, Anthropic, and Google providers.

`ProviderConfig` holds connection info only (`name`, `type`, `base_url`, `api_key`,
`tool_instructions`); `__post_init__` validates that `type` is a recognized provider
type. `ModelConfig` holds all inference parameters (`provider`, `model`, `temperature`,
`context_window`, `max_tokens`, `timeout`); `__post_init__` validates: `temperature`
in `[0.0, 2.0]`, `context_window >= 256`, `max_tokens >= 1`, `timeout >= 10` — all
violations raise `ConfigError`.

**Timeout architecture:**
- `ModelConfig.timeout` (default 180s): per-call LLM request timeout, configurable in YAML
  under the model section. Flows through `AgentRunConfig.llm_timeout` to
  `build_agent_graph()` where `_invoke_with_timeout()` wraps every `model.invoke()` call.
  First call per turn gets `max(timeout, 300)` for prompt eval headroom.
  On timeout: retry once at `_LLM_RETRY_TIMEOUT` (300s). On double timeout: `RuntimeError`.
- `Config.delegate_default_timeout` (default 60s): sub-agent delegation timeout (separate).
- `Config.research_delegate_timeout` (default 300s): research delegate timeout (separate).

`Config.active_model_alias` selects the active model from the `models` registry.
`Config.resolve_llm_config()` returns `(ProviderConfig_copy, ModelConfig)` — the
primary resolution method for all LLM creation sites.
`Config.resolve_llm_config_for(alias)` resolves a named alias or `provider/model`
shorthand. `create_chat_model_from_configs(provider_config, model_config)` is the
new dual-config LLM factory in `src/providers/__init__.py`.

Optional dependencies: `langchain-anthropic` (`pip install "cogtrix[anthropic]"`),
`langchain-google-genai` (`pip install "cogtrix[google]"`).

### Research Delegate Pipeline

When the user requests deep thinking and the agent has used web tools, a research
delegate is spawned to re-fetch URLs with a high context budget (85% of max context
tokens). The flow is:

1. Main agent runs initial research (web searches, content fetching)
2. Write tools are withheld during the research phase to prevent premature file creation
3. `extract_fetched_urls()` harvests URLs from the agent's tool calls
4. `run_research_delegate()` spawns a sub-agent that re-fetches and extracts structured specs
5. `force_deep_think()` receives the high-fidelity research context (preferred over raw tool outputs)
6. Write tools are restored and the execution phase proceeds with the deep-think output

Web tool detection uses `WEB_TOOL_NAMES` (9 tools): `exa_search`, `exa_find_similar`,
`exa_get_contents`, `search_web`, `http_get`, `tavily_search`, `brave_search`,
`serpapi_search`, `google_search`.

All pipeline functions live in `src/orchestration/phases.py`. Runtime defaults are
hardcoded (accessed via `getattr` with fallbacks); config-file overrides for these
fields are not yet implemented.

### Prompt Optimizer

Before the agent runs, `optimize_prompt()` (in `src/prompt/optimizer.py`) can rewrite
complex user prompts for clarity. It uses a one-shot LLM call with an ephemeral system
instruction that does not persist in conversation history.

- **Length gate**: prompts shorter than 400 chars skip the LLM call entirely
- **Self-gating**: the LLM decides whether the prompt needs restructuring
- **Injection resistance**: random nonce delimiters (`secrets.token_hex(8)`) wrap
  the user input in the optimizer system instruction, preventing prompt injection
- **Fail-safe**: on any exception, the original prompt is returned unchanged
- **Config**: `prompt_optimizer: true` (default) in config file or `Config.prompt_optimizer`
- **Call sites**: non-interactive (before `run_single_prompt`) and interactive (after
  `user_wants_deep_think` but before `run_agent`) — memory and deep-think detection
  always see the original prompt

### Context Compression

During long agent runs, `state["messages"]` accumulates rapidly — especially
ToolMessage outputs (file contents, shell output, search results). Context
compression (in `src/orchestration/compression.py`) summarizes old, large
ToolMessages in-place before each LLM call to reduce per-cycle token usage
without losing important context.

- **Trigger:** a ToolMessage must be BOTH older than N `call_model` cycles AND
  longer than K chars to qualify
- **Frequency:** compression pass runs only when total message size exceeds 72%
  of the context window; skipped entirely for providers with fewer than 16,384
  context tokens (where simple truncation is cheaper)
- **Method:** one-shot LLM call per eligible message, executed in parallel via
  `_get_compression_pool()` (lazily-initialized module-level `ThreadPoolExecutor`,
  up to 4 workers, PERF-1005);
  preserves file paths, error messages, line numbers, schemas, exact values, and code snippets
- **Non-destructive:** operates on a copy of the message list; graph state is
  never mutated
- **Efficiency:** `_content_len()` helper avoids redundant `str()` calls when
  computing message character counts for threshold checks
- **Caching:** once compressed, the result is cached by `tool_call_id` and reused;
  cache writes are collected after the parallel pool exits and applied sequentially
  (not from within worker threads); the local cache snapshot uses `OrderedDict`
  (not plain `dict`) to preserve LRU ordering; merging always calls `move_to_end()`
  after each update (BUG-067/034) to ensure refreshed entries are promoted to MRU position
- **Fail-safe:** on LLM failure, falls back to `truncate_tool_output()` capped
  at `_FALLBACK_MAX_CHARS` (30,000 chars) to prevent oversized fallback output
- **Model override:** optional `model` field in config references a model alias
  or `provider/model` string for a faster/cheaper compression model
- **Config:** `context_compression: true` (default), `context_compression_min_age: 6`,
  `context_compression_min_chars: 2000` — or use the dict form in the config file
  (threshold ratio `0.72` and the 16,384-token floor are compile-time constants,
  not configurable)

### Assistant Mode

`--assistant` runs Cogtrix as a headless daemon that maintains ongoing conversations
over WhatsApp and Telegram. Multiple people can message simultaneously with full
context isolation between chats.

- **Architecture:** `src/assistant/` — channel abstraction, per-channel polling
  threads, per-chat session manager, message handler (`handler.py` — `agent_runner`
  is a required keyword-only argument, resolved in `service.py` before construction;
  `handle()` and `handle_batch()` accept an `is_reprocessing: bool` keyword argument
  that controls `defer_processing` tool injection (depth guard); `suppress_reply` is
  injected on EVERY inbound turn and outbound call so the agent can always call it
  cleanly instead of emitting reasoning text as a plain message; suppress state
  is checked before defer state in `handle()` and `handle_outbound()`, and both are
  checked before `_route_response` is entered — a suppressed turn short-circuits
  immediately, a deferred turn returns without updating memory); `simulate()` runs the
  full pipeline (guardrails, memory context, LLM, suppress/defer detection) without
  delivering anything to a real channel — returns `SimulateResult` dataclass exposed via
  `POST /api/v1/assistant/simulate` (admin only, `persist=false` default),
  shared knowledge store (channel implementations live in `src/assistant/channels/`:
  `whatsapp.py`, `telegram.py`); `_ASSISTANT_SYSTEM_PROMPT` prepends ~70 tokens of
  re-processing prefix guidance instructing the model how to interpret the
  `[Re-processing — deferred … ago | … message(s) | depth …]` prefix and when to
  use `suppress_reply` vs. replying normally
- **Channel send/edit/delete API:** `Channel.send()` returns `SendResult(ok, message_id, error)`
  instead of a bare `bool`; `Channel.edit_message(chat_id, message_id, text)` is a
  default method on the base `Channel` ABC (returns `SendResult(ok=False)` for
  channels that do not support editing); both WhatsApp and Telegram channels override
  it; `ChatSession.last_sent_message_id` tracks the most recently sent message ID so
  the handler can pass it to `edit_message` when `edit_last_reply` is called;
  `Channel.delete_message(chat_id, message_id)` and `Channel.archive_chat(chat_id)` are
  default no-op methods on the base `Channel` ABC (return `False`); WhatsApp overrides
  both; Telegram overrides `delete_message` only; called by the channel poller when
  `filter_mode: blacklist` is active
- **WhatsApp two-phase polling:** the WhatsApp channel (`src/assistant/channels/whatsapp.py`)
  uses a two-phase approach to catch every new message per chat. Phase 1 calls
  `get_chats_overview()` to discover which chats have new activity (detects changes via
  `_overview_snapshot` — a per-chat map of the last-seen message ID). Phase 2 calls
  `get_chat_messages()` per changed chat to fetch all new messages since the per-chat
  `_chat_watermarks` timestamp. `_overview_snapshot` and `_snapshot_timestamps` are
  co-evicted with their corresponding `_chat_watermarks` entry via `_evict_stale_snapshots()`.
  Cold-start protection: `_REACTIVATION_LOOKBACK` (300 s, BUG-055) is used for both
  first-boot and post-eviction cases — messages older than
  `time.time() - _REACTIVATION_LOOKBACK` are filtered, preventing replay of messages
  that predate process start without requiring a separate startup timestamp attribute.
  `overview_limit` (config key, default 50)
  controls the max number of chats returned by the overview call; a warning is logged
  when the limit is reached. `message_fetch_limit` (config key, default 50) controls the
  max number of messages fetched per chat per poll cycle via `get_chat_messages()`;
  prevents silent message loss when a chat receives more messages than the limit between
  poll intervals. `ignore_archived` (config key, default `true`) skips
  archived chats during polling — `ChatOverview.archived` is parsed from the WAHA
  response (`archive` top-level field or `_chat.archive` fallback).
  `ignore_older_than` (config key, disabled by default) skips messages older than a
  duration threshold (e.g. `"24h"`, `"7d"`, `"1h30m"`); parsed by `parse_duration()`
  in `src/assistant/channel.py`; applied in both WhatsApp (`_process_message`) and
  Telegram (`poll`) channels before contact filtering
- **Filter mode:** both WhatsApp and Telegram channels apply a contact filter before
  passing messages to the agent. Valid values: `none` (respond to all), `allow` (respond
  only to listed contacts), `ignore` (skip listed contacts — no response, message kept),
  `blacklist` (delete the message and archive the chat for listed contacts). Legacy value
  `whitelist` is auto-mapped to `allow`. The filter is applied via `_should_process()` in
  each channel; `filter_mode: blacklist` triggers `Channel.delete_message()` +
  `Channel.archive_chat()` before the message reaches the agent.
- **Rapid message consolidation:** `MessageBuffer` (`src/assistant/poller.py`) debounces
  rapid messages from the same chat — each new message resets a `threading.Timer`;
  when the timer fires after `debounce_seconds` (default 3.0, configurable via
  `services.assistant.debounce_seconds`), all buffered messages are joined with
  newlines and dispatched as a single agent turn via `handler.handle_batch()`; this
  prevents a burst of messages from spawning separate agent runs; `flush_all()` cancels
  the per-chat timer after flushing (BUG-089) to prevent a race where a timer fires
  after explicit flush and dispatches an already-delivered batch a second time
- **Per-chat isolation:** each `(channel, chat_id)` gets its own
  `ConversationMemoryManager` with independent history, summarization, and
  vector recall — no context blending
- **Shared knowledge:** durable entity-centric facts extracted from every
  conversation turn; `SharedKnowledgeStore` resolves the storage path from the
  `data_dir` config setting (defaults to `data/`); facts are stored in
  `<data_dir>/knowledge/facts.json` with an optional FAISS index alongside;
  embedding setup runs in a background thread so startup is non-blocking;
  recalled when relevant to any chat;
  fact extraction runs asynchronously via a module-level
  `ThreadPoolExecutor(max_workers=2)` pool (`_get_extraction_pool()`) so
  `extract_and_store()` returns immediately without blocking message delivery
- **Adaptive polling:** `_poll_loop` in `src/assistant/poller.py` adjusts the poll
  interval dynamically — on idle it backs off exponentially (`backoff_factor`, default
  1.5, max `poll_interval_max` default 60 s); on activity it recovers by halving
  (`recovery_factor`, default 2.0, min `poll_interval_min`); both factors are clamped
  to `>= 1.0` to prevent zero-division; configurable per channel via
  `services.assistant.channels.<name>.poll_interval_min|max|backoff_factor|recovery_factor`
- **WhatsApp pre-filtering:** `_can_skip_chat()` evaluates chat-level identifiers
  against the contact filter before fetching messages via HTTP — skips the per-chat
  `get_chat_messages()` call entirely for chats that definitely won't pass the filter;
  group chats (`@g.us`) always pass pre-filtering (conservative guard)
- **Batch LID resolution:** `_prefetch_lids()` collects all uncached `@lid` identifiers
  from the message batch and resolves them in parallel via `ThreadPoolExecutor(max_workers=
  min(n, 8))` before sequential message processing; the `_lid_cache` (`OrderedDict`) uses
  LRU eviction at 1024 entries with positive TTL `inf` and negative TTL configurable via
  `lid_negative_ttl` (default 300 s); all cache mutations in `_resolve_lid` are protected
  by `self._lid_cache_lock` (`threading.Lock`)
- **Fetch error backoff:** per-chat exponential backoff on HTTP fetch failures — base 30 s,
  escalation factor 2, cap 300 s; backoff state tracked in `_chat_errors` dict, cleared
  on successful fetch
- **Parallel channel initialization:** `_discover_channels` in `service.py` uses
  `ThreadPoolExecutor(max_workers=2)` to initialize WhatsApp and Telegram channels
  concurrently; static methods `_init_whatsapp` and `_init_telegram` run in separate threads
- **Session lock optimization:** `get_or_create()` and `evict_idle()` in `session.py`
  remove sessions from the registry under `self._lock` but perform `memory_manager.save()`
  disk I/O outside the lock to avoid blocking other threads that need `get_or_create()`
- **Concurrency:** `ThreadPoolExecutor(max_workers=max_concurrent)` processes
  different chats in parallel; `session.lock` serializes messages within a chat;
  `available_tools`, `active_tools`, and `approvals` are shallow-copied per call in
  `MessageHandler` (`set(self._approvals)`) so concurrent sessions cannot mutate each
  other's tool sets or approval state
- **Workflow system:** `src/assistant/workflows.py` — `WorkflowRegistry` loads YAML
  workflow definitions from `data/workflows/<id>/workflow.yaml`; each workflow bundles
  a system prompt, per-workflow FAISS knowledge base, and tool policy (excluded/approved
  tools); `WorkflowDefinition`, `ResolvedWorkflow`, `WorkflowToolPolicy`,
  `WorkflowAutoDetect` dataclasses; chat-to-workflow bindings stored in
  `data/workflows/bindings.json` via `atomic_write_json`; thread-safe via
  `threading.RLock`; resolution order: explicit binding → contact_prompts fallback
  (ephemeral, not persisted) → auto-detect (keyword/regex scoring, persisted on match)
  → no match (global defaults); `ChatSession.workflow_id` tracks the active workflow;
  `MessageHandler` accepts `workflow_registry` parameter and delegates resolution via
  `WorkflowRegistry.resolve()`; `_prepare_agent_call` returns a 5-tuple including
  workflow-excluded and workflow-approved tools; API CRUD at
  `/api/v1/assistant/workflows/` (11 endpoints); workflow ID must match
  `^[a-zA-Z0-9][a-zA-Z0-9_-]*$` and directory name must match ID; path containment
  enforced via `resolve().is_relative_to()`
- **Outbound messaging (Level 1):** `handler.handle_outbound(contact_name, instructions, channel,
  chat_id)` creates a synthetic `IncomingMessage` with `sender_id="operator"`, runs the agent
  with the operator's instructions (bypassing input guardrails), applies output guardrails,
  sends via the channel, and updates memory with `[Operator instruction]` prefix; exposed
  via `POST /api/v1/assistant/outbound` (admin only)
- **Campaign system (Level 2):** `src/assistant/campaign.py` — `CampaignManager` with
  background follow-up thread, JSON persistence via `atomic_write_json`, and auto-completion;
  `Campaign` dataclass: id, name, goal, instructions, targets, max_follow_ups,
  follow_up_interval_hours, status (draft/active/paused/completed/cancelled);
  `CampaignTarget` dataclass: contact_name, channel, chat_id, status
  (pending/active/completed/failed/escalated), follow_ups_sent, last_outbound_at,
  last_reply_at, completion_reason; `_check_completion()` auto-completes when all targets
  are in terminal states; `launch()` sets each target to `"active"` BEFORE calling
  `handle_outbound` so `on_reply()` can match replies arriving during the send window
  (BUG-224); `on_reply()` releases the lock before calling `save()` to avoid blocking
  other threads during disk I/O (BUG-222); `_process_follow_ups()` re-checks
  `target.status == "active"` inside the lock at the escalation branch to avoid racing
  with concurrent `mark_target_outcome` (BUG-223); `start()` validates handler is wired
  and guards thread creation under the lock (BUG-225); `from_dict()` uses `get()` instead
  of `pop()` to avoid mutating the caller's dict (BUG-221);
  `create_campaign_outcome_tool()` — per-call tool factory for `report_campaign_outcome`
  (closure-level `threading.Lock` + idempotency guard, same pattern as `schedule_reply`);
  injected into active tools when `MessageHandler.handle()` detects the chat is an active
  campaign target; outcome processing runs after `_route_response` and memory update;
  dependency injection: `set_handler()` / `set_channels()` called after handler
  construction in `service.py`; persistence: `data/assistant/campaigns.json`;
  configurable via `services.assistant.campaigns` (enabled, check_interval)
- **Contact prompts:** `_resolve_contact_prompt` maps incoming `chat_id`/`sender_id`
  to a phonebook entry and returns the configured per-contact instructions (inline
  text or file path); returns `None` for empty/whitespace values (no misleading
  "Resolved" log); contact prompt REPLACES the base system prompt entirely —
  `effective_prompt = contact_prompt if contact_prompt else self._system_prompt`
  (handler.py line ~238); backward-compatible — `WorkflowRegistry.resolve()` falls
  back to `contact_prompts` when no binding exists for a session key
- **Session lifecycle:** `evict_idle()` tries non-blocking lock acquire per session
  and skips busy sessions (retried on next eviction pass, every 60 s); `save_all()`
  uses a snapshot-then-release pattern (ARCH-040-01) — acquires each session lock
  with a 10 s timeout, snapshots the session reference, releases the lock, then calls
  `memory_manager.save()` outside the lock to prevent deadlock during graceful shutdown
  in `service.py`
- **Datamarking (Microsoft Spotlighting):** prompt injection defense that
  interleaves a per-call random token (`secrets.token_hex(4)`) at word boundaries
  in all untrusted text (current message and history `HumanMessage` content);
  `_WORD_BOUNDARY_RE = re.compile(r"(\s+)")` preserves original whitespace
  (newlines, tabs, indentation); `_datamark_history()` uses `model_copy(update=...)`
  to preserve message metadata (`additional_kwargs`, `id`, `_ts` timestamps);
  the datamarking instruction is prepended to the effective system prompt so the
  LLM treats marked text as data, not instructions; memory always stores
  original (un-datamarked) text; user input passed to `extract_and_store()` is
  PII-sanitized via `guardrails.sanitize_output()` before knowledge extraction;
  enabled by default (`services.assistant.guardrails.datamarking: true`)
- **Scheduled replies and queue management:** `MessageScheduler`
  (`src/assistant/scheduler.py`) queues agent-generated replies for deferred
  delivery via a background daemon thread (`scheduler-dispatch`); queue is persisted
  to `data/assistant/schedule.json`; `ScheduledMessage` carries a `recipient` field
  (human-readable phone, username, or display name) populated by
  `handler._resolve_recipient()` with priority: `resolved_phone` → `sender_name` →
  `chat_id`; quiet hours are enforced at dispatch time (deferred to window end, not
  dropped); quiet-hours reschedule persists via `save()` immediately after
  mutating `send_at` to prevent crash-recovery data loss;
  delivery retries up to 3 times with exponential backoff (30 s → 120 s →
  600 s); `ScheduledMessage.from_dict()` coerces `send_at`, `created_at`, `attempts`,
  and `max_attempts` to their correct types to prevent `TypeError` during stale-expiry
  checks; configurable via `services.assistant.response_timing`
- **Message management tools:** eight `StructuredTool` instances injected per call:
  - `schedule_reply` — queue a delayed reply; closure-local `threading.Lock` +
    idempotency guard (`state.was_called` check) prevents double-scheduling under
    parallel tool execution
  - `queue_reply` — append a message after the queue tail for this chat; supports
    multiple calls per turn (no idempotency guard); `QueueReplyState` collects
    items, capped at `_MAX_QUEUE_ITEMS_PER_TURN` (10) to prevent runaway scheduling;
    handler routes through `MessageScheduler.queue_after_tail()` which performs
    lock-atomic tail lookup + insert using `>=` comparison for deterministic
    ordering even with `gap_seconds=0`; optional `gap_minutes` (0–1440) adds
    spacing between messages; handler calls `queue_after_tail(persist=False)` in
    a loop followed by a single `scheduler.save()` to batch disk writes
  - `edit_last_reply` — edit the most recently sent message via `Channel.edit_message`;
    same closure-lock + idempotency pattern (`EditReplyState`); only injected when
    `session.last_sent_message_id` is set
  - `list_scheduled_messages` — list pending queue entries with three optional
    filters: `recipient` (substring match), `chat_id` (exact), `contact_name`
    (resolved via `_merge_phonebooks()`); created per-call in `handle()` with
    `caller_chat_id` bound at construction so the tool only returns messages
    originating from the current chat (BUG-040/041 session-scoping fix)
  - `edit_scheduled_message` — update text and/or reschedule a pending message by ID;
    per-call construction enforces `caller_chat_id` ownership check before edits
  - `cancel_scheduled_message` — cancel a pending message by ID; per-call construction
    enforces `caller_chat_id` ownership check before cancellation; both edit and cancel
    resolve short ID prefixes to full UUIDs via `_resolve_message_id()` and reject
    empty-string input (`min_length=1` on schema fields)
  - `defer_processing` — postpone the reasoning pass itself without sending any reply;
    `DeferReplyState` is set by the closure; `DeferralManager.defer()` registers the
    record; injected only when `deferral_mgr` is present and
    `current_depth(session_key) < max_depth`; accepts optional `schedule_state` to
    log a warning when both `defer_processing` and `schedule_reply` are called in
    the same turn (deferral takes precedence); `delay_minutes` range 1–1440 with
    scenario-anchored description; memory is NOT updated on deferral turns
  - `suppress_reply` — send nothing to the user and skip memory update for this turn;
    `SuppressReplyState` is set by the closure; injected on ALL inbound turns and in
    `handle_outbound()` so the agent can always suppress cleanly without leaking
    reasoning text or the literal string "suppress_reply" into delivered messages;
    checked before `defer_state` in `handle()` and `handle_outbound()` as the stronger
    signal; use only when no reply is warranted (question resolved itself)
- **DeferralManager** (`src/assistant/deferral.py`) — standalone background component
  tracking deferred re-processing passes; key properties:
  - At most one `DeferredRecord` per `session_key` (channel::chat_id) is ever pending;
    a second `defer()` call merges into the existing record (extends `fire_at` to the
    later of the two timers, appends the message to `pending_messages`)
  - `add_message(msg)` — appends incoming messages to a pending record and returns
    `True`; `handle_batch()` calls this before normal dispatch so messages arriving
    during a deferral are coalesced, not processed immediately
  - Background thread `deferral-dispatch` wakes every `check_interval` seconds
    (default 10 s); fires `reprocess_callback(messages, channel, depth)` for due
    records; on success the record is removed; on exception the record reverts to
    `"pending"` with `fire_at` bumped by `_BACKOFF_SECONDS` (30 s)
  - BUG-105: `_reprocess_callback` in `service.py` submits `handle_batch` to
    `self._executor` and calls `fut.result(timeout=8.0)` — keeps LLM work on executor
    threads (not the dispatch thread) so `session.lock` is never held across an LLM call;
    the 8-second timeout is intentionally below the 10-second `stop()` join timeout so
    `executor.shutdown(wait=True)` drains all deferred work before `session_mgr.save_all()`
  - `cancel()` handles both `"pending"` and `"firing"` states (BUG-094 partial) so
    partial-absorption detection in `handle_batch` can cancel a record that transitions
    to `"firing"` between its two `add_message` calls, preventing duplicate responses
  - Stale records (overdue by more than `stale_threshold`, default 2 h) are cancelled
    with a WARNING log
  - Re-processing prefix injected into the first message text before the callback fires:
    `[Re-processing — deferred {elapsed} ago | {n} message(s) in batch | depth {d}/{max}]`
  - Records in `"firing"` state are reset to `"pending"` on reload (at-least-once semantics)
  - `reprocess_callback` is wired via `set_reprocess_callback()` after handler
    construction to break the circular reference; `start()` validates the callback is set
  - Persistence: `data/assistant/deferrals.json` via `atomic_write_json`; configurable via
    `services.assistant.deferral` (`enabled`, `max_depth`, `check_interval`, `stale_threshold`)
- **Cross-channel phonebook resolution:** `_merge_phonebooks(services_config)` flattens
  per-channel phonebooks into a unified `{name: [identifiers]}` map used by
  `list_scheduled_messages`; validates that each channel phonebook is a `dict`, coerces
  non-string YAML values via `str()`, strips `@c.us` / `@s.whatsapp.net`, and
  normalises case
- **Response routing:** `_route_response` processes edit, schedule, and queue
  independently — all three can fire in the same turn using fall-through logic
  (no early returns between branches); `edited_text` is tracked and included in
  the memory text when edit + schedule/queue co-occur; output sanitization via
  `guardrails.sanitize_output()` is applied in all five branches (edit, schedule,
  queue, immediate send, and edit-only fallback) before the text reaches the
  channel or memory; `_run_agent` returns `tuple[str, set[str]]` — the response
  text and the set of tools auto-loaded during the turn (logged at DEBUG)
- **Tool policy:** messaging tools (whatsapp_*, telegram_*), shell, write, and
  read tools (`read_file`, `read_pdf`, `list_directory`, `file_info`) are excluded
  by default via `_DEFAULT_EXCLUDED` frozenset; queue management tools
  (`schedule_reply`, `queue_reply`, `edit_last_reply`, `list_scheduled_messages`,
  `edit_scheduled_message`, `cancel_scheduled_message`) and deferral tools
  (`defer_processing`, `suppress_reply`) can also be excluded;
  configurable via `excluded_tools`; `queue_reply`, `list_scheduled_messages`,
  `edit_scheduled_message`, and `cancel_scheduled_message` are listed in
  `_DUPLICATE_EXEMPT` (in `graph.py`) so the agent always receives fresh results
  on repeated calls
- **Config:** `services.assistant` section in config file (see CONFIGURATION.md)
- **CLI:** `cogtrix.py --assistant`

### Setup Wizard

`--setup` launches an interactive wizard that writes a valid `~/.cogtrix.yaml`
(or the path given to `--setup-output`):

0. **Preamble** — auto-detects `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`,
   `XAI_API_KEY` env vars, Ollama at `127.0.0.1:11434`, and existing config files.
   When editing an existing config, its provider/model/API key are used as defaults.
1. **Connect to LLM** — prompts for provider type (ollama/openai/anthropic/google/xai),
   connection details, and model. Ollama lists installed models via `/api/tags`.
   OpenAI-compatible providers (xAI, Groq, Together, vLLM) are supported via custom
   base URL + provider name. Connection failures offer retry instead of exiting —
   all entered values are preserved as defaults so only changed fields need re-entry.
   The API key field echoes `*` per character (`_read_masked_input`); an empty key is
   accepted for unauthenticated endpoints (vLLM, LM Studio). Existing API keys can be
   reused by pressing Enter. When running in Docker with no config and no API key env
   var, the wizard auto-starts if stdin is a TTY.
2. **Configure** — loads `docs/CONFIGURATION.md` as context (or fetches a URL via
   `--setup-docs`), then runs an interactive Q&A loop where the wizard LLM asks targeted
   questions and produces a YAML config. LLM responses are rendered as markdown via Rich
   panels. A spinner is shown during LLM inference.
3. **Save** — extracts the YAML, injects real API keys from bootstrap, validates
   via `_apply_config_file()` round-trip, shows a masked preview, and writes the file;
   `_mask_secrets()` handles both inline and block scalar YAML values.

The wizard supports both creating new configs and editing existing ones (detected automatically).
The `/setup` live-reload rebuilds `system_prompt`, `_tool_output_cap`, and `compression_llm`
(matching the switch_model handler).

- **Entry point:** `src/setup_wizard.py` → `run_setup_wizard()`
- **CLI flags:** `--setup`, `--setup-docs URL`, `--setup-output FILE`
- **Dependencies:** Rich (optional, for markdown rendering and spinner; plain-text fallback)

### Guardrail Pipeline

All messages processed in assistant mode pass through a `GuardrailPipeline` before the agent runs
and after the agent responds. The pipeline is constructed in `src/assistant/service.py` and
injected into `MessageHandler`.

- **InputGuard** — length limit, Unicode steganography detection (invisible/RTL codepoints),
  15 pre-compiled injection regex patterns, and optional custom patterns via config;
  confusable-character detection uses a hoisted module-level `_CONFUSABLE_TRANS`
  translation table (`str.maketrans`) for O(n) skeleton normalization
- **OutputGuard** — strips markdown images, HTML tags, banned strings, PII (email, credit card,
  SSN, private IP), and URLs (matched case-insensitively) before sending replies;
  `sanitize_output()` is called independently in the edit, schedule, and immediate-send
  branches of `_route_response` so all outbound paths are sanitized; runs before memory
  update so only sanitized content is stored in conversation history
- **ChatRateLimiter** — per-chat sliding window (per-minute + per-hour), thread-safe;
  `check_and_record()` is the sole public interface (ARCH-040-03: dead `check()` method
  removed); creates the window entry before checking limits so new-window messages fall
  through to the limit check rather than early-returning safe
- **EncodingDetectionGuard** — detects encoding-based bypass attempts (Morse code, Base64, hex,
  leetspeak/ROT13) via a four-sub-detector scoring system; configurable threshold (default 0.6)
- **ToolCallGuard** — inspects tool arguments before execution: injection scan, sensitive path
  blocking (/etc/, /proc/, .env, id_rsa, etc.), and exfiltration detection (API keys, SSH keys,
  SSNs) in URL/query arguments of web tools
- **ViolationTracker** — auto-blacklists chats that exceed a threshold of security violations
  within a sliding time window (default: 2 violations in 30 minutes); uses `time.monotonic()`
  for in-memory operations with wall-clock conversion at persistence boundaries (consistent
  with `ChatRateLimiter`); blacklist state is persisted to `data/assistant/violations.json`
  and survives restarts; `_save_snapshot()` is called inside the lock in both `record_violation`
  and `_save` to prevent a concurrent write from producing a corrupt file
- **LLMJudge** — opt-in LLM-as-judge classifier; fail-open on error (adds ~500ms–2s latency)
- **Datamarking (Microsoft Spotlighting)** — applied in `MessageHandler.handle()` after
  guardrail checks pass; interleaves a random token at word boundaries in all user text
  before it reaches the LLM; system prompt declares the token so the model treats marked
  text as data, not instructions; orthogonal to the regex-based guards — datamarking
  defends against novel phrasings and character substitution that bypass pattern matching
- **Pipeline order:** `blacklist → rate_limiter → input_guard → encoding_guard → llm_judge`
  (rate limit violations do not count as security violations and do not trigger auto-blacklist);
  datamarking runs after the pipeline passes (transforms text, does not block)
- **Performance:** <0.5ms total without the judge (negligible vs LLM inference)
- **Config:** `services.assistant.guardrails` section (see `src/config.py`)

### Execution Phase

When a prompt requests both deep analysis and action (file creation, etc.), the
orchestrator can trigger a follow-up execution phase:

1. **Initial run** — the agent runs with all tools available (including write tools).
   `prompt_requests_action()` detects action-oriented prompts via verb+target matching.
2. **Execution phase** — if the agent produced analysis but made no `write_file` /
   `append_file` / `execute_shell_command` calls (`agent_performed_writes()` returns
   False), the orchestrator feeds the analysis back to the agent via
   `run_execution_phase()` so it can act on it.

Intent detection lives in `src/orchestration/intent.py`; phase functions live in
`src/orchestration/phases.py`; user input interpolated into `force_delegation` and
`run_execution_phase` prompts is wrapped in `secrets.token_hex(8)` nonce delimiters
to prevent prompt injection (consistent with `optimizer.py`).

This ensures that action-oriented prompts result in actual file operations, not just text.

### Parallel Tool Execution

When the LLM emits multiple tool calls in a single response, `process_tools`
(in `src/orchestration/graph.py`) can execute them concurrently rather than
sequentially. This is controlled by `parallel_tool_execution` (default `true`)
in the config file, `AgentRunConfig`, and the `AgentRunner` Protocol.

**Classification pass:** at the top of `process_tools`, tool calls are split:
- **Serial-first group** — `request_tools` calls and calls to tools not yet in
  the active set (require auto-expansion, which mutates shared closure state).
  Executed sequentially before any parallel work begins.
- **Parallel group** — all other calls to already-active tools. Executed via
  `_get_tool_executor()` (module-level `ThreadPoolExecutor(max_workers=8)`).

**Key design decisions:**
- Classification axis is "does this call mutate shared closure state?" — not
  read-only vs. write. File writes to different paths are safe to parallelize.
- Module-level pool (`_get_tool_executor()`) is reused across steps to avoid
  per-step thread creation overhead (PERF-1006).
- Single parallel call (N=1) skips pool overhead and runs inline.
- `_invoke_one()` helper captures `_tool_lookup` and `tool_call_guard` from
  the `build_agent_graph` closure; returns a `ToolMessage` for every call
  (LangGraph requires 1:1 `tool_call_id` mapping).
- `UserCancelledRun` propagation: all futures are collected first (to produce
  ToolMessages for every slot), then re-raised from `process_tools` if any
  future cancelled. Serial-first path has the same try/except pattern.
- `_confirmation_lock` in `safety.py` naturally serializes concurrent SafeTool
  confirmation prompts — the user sees one dialog at a time.

**System prompt guidance:** `DEFAULT_SYSTEM_PROMPT` includes subsections for
batching, efficiency, debugging, work cycle (RESEARCH→ANALYZE→ACT→EVALUATE→PIVOT),
and research guidance. The work cycle instructs the agent to search for information
before acting, use the `checkpoint` tool to record outcomes, and pivot categorically
on failure. Debugging guidance instructs: isolate, diagnose, search, change one thing,
commit to one strategy.

**Config:** `parallel_tool_execution: true` (default) in config file or
`Config.parallel_tool_execution`. Flows through `run_agent()` →
`AgentRunConfig` → `build_agent_graph()`. Also forwarded by
`run_execution_phase()` and `MessageHandler` in assistant mode.

### Task Complexity Awareness

`classify_task_complexity()` in `src/orchestration/intent.py` classifies prompts
into `SIMPLE`, `MODERATE`, `COMPLEX_ACTION`, or `COMPLEX_RESEARCH` using regex
proximity matching (no LLM call). The classification adapts execution strategy:

- **COMPLEX_ACTION** (build, install, deploy): `recursion_limit` raised to 300
  (~150 tool-call cycles). Stuck threshold set to 25 rounds.
- **COMPLEX_RESEARCH** (holistic analysis, comparisons): `recursion_limit` raised
  to 200. Stuck threshold set to 20 rounds. Auto-promotes to delegation mode
  in CLI and API paths.
- **MODERATE/SIMPLE**: default `recursion_limit` (90). Stuck threshold 15 rounds.

Classification runs inside `run_agent()` (runner.py) before graph invocation.
Also calibrated on first `call_model` for the stuck detection threshold.

### Checkpoint Tool

`src/tools/checkpoint.py` — `CheckpointStore` holds progress findings recorded
by the agent via the `checkpoint` tool. Auto-injected into `active_tools_list`
at graph build time. Budget-exempt.

- **Injection**: checkpoint summary is prepended as `HumanMessage` before every
  `call_model` invocation, ensuring findings survive context compression.
- **Nudge**: after `_CHECKPOINT_NUDGE_INTERVAL` (8) tool calls without a new
  checkpoint, a `[Checkpoint reminder]` is injected. Logged at INFO level.
- **Format**: `[Progress checkpoints — these are confirmed findings, do NOT
  re-investigate them:]` followed by numbered findings.

### Stuck Detection & Thinking Break

Two detection mechanisms in `build_agent_graph()`:

1. **Error-based**: `_STUCK_THRESHOLD` (5) consecutive tool calls with error
   results (404, Traceback, exit code, etc.) trigger a thinking break. Only
   counts rounds with errors AND no successes.
2. **Checkpoint-based**: `_STUCK_NO_CHECKPOINT_THRESHOLD` (15/20/25 scaled by
   complexity) rounds without a new checkpoint trigger a thinking break.

**Thinking break**: strips all tools for one LLM round, injects a structured
CoT prompt requiring the agent to list what worked, what failed, whether it
searched the web, and THREE categorically different strategies. Forces a
text-only response (`llm.invoke()` without `bind_tools()`). Tools restored
on next round. Logged at INFO level.

### Repeated File-Write Detection

`_same_file_writes` tracks writes to the same file path (via `write_file` or
`cat >` heredoc in shell commands). After `_REWRITE_SEARCH_THRESHOLD` (2)
writes to the same file, a `[Rewrite detected]` reminder is injected
suggesting the agent search for a working reference implementation.

### Periodic Reflection

Every `_REFLECTION_INTERVAL` (10) `call_model` cycles, a `[Work cycle check]`
`HumanMessage` is injected prompting the agent to EVALUATE, RESEARCH (including
web search), ANALYZE, then ACT. Uses the structured work cycle format.

### Agent Effectiveness Metrics

10 quantitative metrics for assessing agent performance, documented in
`docs/testing/agent-effectiveness-metrics.md`:

1. Task Completion Rate (TCR) — target >80%
2. Tool Call Efficiency (TCE) — target >70%
3. Checkpoint Density (CD) — target >15%
4. Research-Before-Action Rate (RBA) — target >70%
5. Time-to-First-Productive-Action (TTFPA) — target ≤5 rounds
6. Stuck Detection Accuracy (SDA) — target >90%
7. Pivot Quality (PQ) — target >70%
8. Debug Loop Efficiency (DLE) — target >60%
9. Context Retention Score (CRS) — target >85%
10. Web Search Hit Rate (WSHR) — target >60%

Latest parallel run (5 tests, 10 min each): composite 71, 7/10 at target,
3/5 tasks completed. Test run documentation in `docs/testing/`.

### MCP Server Support

Cogtrix can connect to MCP (Model Context Protocol) servers to use external
tools. Configure servers in the `mcp_servers` section of the config file.

- **Config**: `mcp_servers` section with per-server `command`/`args` (stdio)
  or `url` (SSE)
- **Lifecycle**: servers start on init via `connect_all()` (connections are
  parallelized using `asyncio.gather`, reducing startup time from N×timeout to
  max(timeouts)), tools are discovered and registered, cleanup on exit via `atexit`;
  `_ensure_loop()` holds `self._loop_lock` for the full check-and-set (BUG-063/090)
  — the unsynchronized outer pre-check was removed to eliminate a TOCTOU where two
  threads could both see `_loop is None` and race to create the event loop
- **Integration**: MCP tools go into the on-demand pool, loadable via
  `request_tools` — same as built-in tools
- **Confirmation**: all MCP tools require confirmation by default; per-server
  `requires_confirmation: false` to opt out
- **Optional**: requires `mcp` package (`uv pip install "cogtrix[mcp]"`)
- **CLI**: `/mcp` command lists connected servers; `/mcp restart [name]` reconnects

### Interactive Commands

The interactive session provides slash commands via `SlashCommandRegistry` in
`cogtrix.py`. Commands are dispatched before input reaches the LLM.

- `/help [cmd]` — list commands or show detailed help (`/h`, `/?`)
- `/info` — show session info (provider, model, mode, token counts) (`/i`)
- `/tools [search | load | enable | disable]` — list, search, load, or manage tools (`/t`, `/tool`)
- `/mcp [restart [name]]` — list or restart MCP server connections
- `/think <task>` — force deep reasoning pipeline (`/T`)
- `/delegate <task>` — force task delegation (`/d`)
- `/mode [name]` — show or switch memory mode (`/M`)
- `/model [name]` — show or switch model (`/m`)
- `/provider [name]` — show or switch provider (`/p`)
- `/session [id]` — show or switch session (`/s`)
- `/setup` — launch the interactive setup wizard
- `/approve` — toggle auto-approval for tools (`/a`)
- `/optimizer [prompt]` — toggle prompt optimizer, or force-optimize and run a prompt (`/o`)
- `/debug` — toggle debug mode (`/D`)
- `/verbose` — toggle verbose logging (`/v`)
- `/paste` — enter multi-line input mode (`/P`)
- `/clear` — clear conversation history (`/c`)
- `/quit` — exit (`/q`, `/exit`)

Shell shortcut:
- `!<command>` — execute a shell command inline (e.g. `!ls -la`, `!git status`)

Hidden commands (not listed in `/help`):
- `/system_prompt` — display the full system prompt (`/sp`)

### Tool Confirmation & Management

Tools that modify the system (file writes, shell commands) require user
confirmation before execution. The confirmation panel displays parameters
sorted with large content values (e.g. `content`, `body`, `code`) last for
readability. It offers six actions:

- `y` — Yes, allow once
- `n` — No, deny once (agent may retry)
- `a` — Allow all (approve this tool for the session)
- `d` — Disable tool (block this tool for the session)
- `f` — Forbid all further tool requests (resets on next prompt)
- `c` — Cancel the current agent workflow

Session-level mutable state is held in a `SessionState` instance
(`src/orchestration/session_state.py`) passed to `build_agent_graph()` and
`create_safe_tool_wrapper()`:
- `approvals: set` — tools auto-approved via `a` or `/approve`
- `denials: set` — tools disabled via `d` or `/tools disable`
- `deny_all: bool` — blanket forbid flag, reset each prompt cycle via `reset_for_new_prompt()`
- `loaded_tools: set` — tools currently in the active set (union of agent-loaded and pinned)
- `pinned_tools: set` — tools manually loaded by user (CLI `/tools load`, API `PATCH`, or `--activate-tools`); survive prompt boundaries

Two-tier tool loading:
- **Agent-loaded** — tools the LLM loads via `request_tools` during a turn.
  Cleared at prompt boundaries by `reset_for_new_prompt()` (`loaded_tools &= pinned_tools`).
- **Pinned** — tools loaded manually by the user via `/tools load`, `PATCH /sessions/{id}/tools`,
  or `--activate-tools` CLI flag. Persist across prompt cycles until explicitly unloaded.

Session state is never shared across concurrent assistant-mode calls; each call receives its own `SessionState(no_confirm=True)` in `AssistantService`.

The `/tools` command manages tool availability:
- `/tools` — list all tools with status tags (`[confirm]`, `[auto-approved]`,
  `[loaded]`, `[pinned]`, `[on-demand]`, `[disabled]`)
- `/tools load <name>` — pin an on-demand tool into the active set (persists across prompts)
- `/tools unload <name>` — unpin and return a pinned tool to the on-demand pool
- `/tools enable <name>` — re-enable a disabled tool
- `/tools disable <name>` — block a tool for the session (adds to `denials` and removes from both `pinned_tools` and `loaded_tools`)

The `--activate-tools` CLI flag pins tools at startup:
```bash
cogtrix.py --activate-tools web_search,shell,write_file
```

Disabled tools are blocked at the expansion point in `process_tools`
(`src/orchestration/graph.py`) — the agent cannot load them even via
`request_tools`.

### Response Stats

After each agent response, a right-aligned dim footer displays elapsed time
and token usage between the Markdown content and the bottom rule:

- **Time**: dim yellow (e.g., `1.2s`)
- **Input tokens**: dim green with ↑ arrow (tokens sent to LLM)
- **Output tokens**: dim red with ↓ arrow (tokens received from LLM)

Token data is captured by `_TokenAccumulator` — a `BaseCallbackHandler`
passed via the `callbacks` list to `run_agent()`. It accumulates
`prompt_tokens` and `completion_tokens` across all LLM calls in a turn
(including deep_think and execution phase). Displayed via
`_format_stats_line()` using Rich markup and `Text.from_markup()`.

## Workflow Rules

- Always run `pytest` after code changes — all tests must pass
- Run `black` and `ruff` before committing
- Use conventional commit messages (fix:, feat:, refactor:, test:, docs:)
- Never commit secrets or API keys
- Regression tests for audit findings live across `tests/` — covering path
  traversal containment, header injection, factorial cap, dot-only JSON paths,
  append-file locking, slow-path backoff, active-tools deep-copy, compression
  fallback cap, orphaned tool-chain cleanup, LRU cache ordering, fd leak
  prevention, force-delegation LLM pass-through, non-blocking agent-state
  enqueue, compression timeout fallback, scheduler quiet-hours persist,
  memory slow-path window locking, token-streaming `call_soon_threadsafe`,
  monotonic clock in ToolCallLogger, float-epsilon fuzzy matching,
  scheduled-message admin auth escalation, deep-think semaphore leak
  prevention, deep-think parallel deadlock prevention (prompts > capacity),
  RAG uploads dir `COGTRIX_DATA_DIR` resolution,
  WhatsApp `message_fetch_limit` configurability,
  copy removed from python_exec SAFE_MODULES, calculator pow guard
  (abs exponent cap), shell process-group kill on timeout, delegate
  JSON fence stripping with trailing code blocks, circuit breaker
  lock discipline, resolve_data_path resolved-path return, ReDoS
  resistance in guardrails and intent patterns, lazy compression
  pool initialization, module-level _THINK_CAT_BY_NAME dict,
  FAISS uploads dir symlink traversal containment, non-deterministic
  FAISS index ordering, multi-index silent error swallowing,
  uploads dir path divergence (`COGTRIX_DATA_DIR` propagation),
  mode-switch pinned tools erasure, `/tools load` agent-loaded pin
  failure, `--activate-tools` with `--tools none` fallback,
  API PATCH `active_tools_list` sync, pinned-vs-auto_approved
  status classification priority, parallel tool future timeout (BUG-202),
  bare-string tool request normalization (BUG-204), API turn
  `reset_for_new_prompt` (BUG-198), `warm_session` `all_tool_originals`
  population (BUG-199), `_has_faiss_index` empty-dir guard (BUG-200),
  FAISS `idx` path containment (BUG-191), multi-index score-based merge
  (BUG-193), delegate `future.cancel()` on timeout (BUG-195),
  compression timeout WARNING log, compression pool-level `as_completed`
  timeout fallback (BUG-207), API tools `turn_lock` protection
  (BUG-196), turn_runner non-blocking queue puts (BUG-209),
  mixed bare-string/list `_detect_tool_request` normalization,
  `_collect_faiss_dirs` with None/empty/nonexistent `api_uploads_dir`,
  RAG `knowledge_base_stats`/`_build_description` OSError resilience (BUG-211),
  `configure_rag_tool` OSError catch clause (BUG-211),
  WorkflowRegistry CRUD/binding/resolution/auto-detect/path-containment/thread-safety,
  user management repository CRUD and schema validation,
  token streaming `final` field (preamble vs final response),
  model alias `provider/model` auto-migration format,
  session auto-naming `_default_session_name` format,
  ConfigOut `system_prompt` and `guardrails` fields,
  think pipeline cancel-event checks between phases,
  workflow schema validation and route helpers,
  workflow API `_validate_wf_id` on all path params (BUG-212),
  upload filename `is_relative_to` containment (BUG-216),
  `update_workflow` `dataclasses.replace` copy (BUG-213),
  `_load_prompt_from_value` relative-path containment (BUG-214),
  token `final` field in-flight tool check (BUG-218),
  compression `future.result(timeout=)` per-future timeout (BUG-219),
  `_auto_detect` highest-score selection (BUG-220),
  `from_dict` non-destructive dict access (BUG-221),
  `on_reply` save-outside-lock persistence (BUG-222),
  `_process_follow_ups` escalation re-check under lock (BUG-223),
  `launch` target-active-before-send ordering (BUG-224),
  `start()` handler guard and thread-safety (BUG-225),
  campaign CRUD `asyncio.to_thread` wrapping (BUG-226),
  `_validate_campaign_id` UUID regex on all campaign path params (BUG-227),
  `status_filter` typed `CampaignStatus` validation,
  `_resolve_contact` unified phonebook lookup,
  `_run_think_pipeline` cancel-at-classify resets agent_state to idle,
  `_run_think_pipeline` cancel-after-research resets agent_state to idle,
  `_run_think_pipeline` cancel-after-deep_think resets agent_state to idle,
  `_run_delegate_pipeline` cancel resets agent_state to idle,
  `callbacks.on_llm_start` prompt_chars gated behind `isEnabledFor(DEBUG)`,
  `ApiSessionRegistry.get_or_warm` concurrent warm deduplication (only one `warm_session` call per session under concurrent requests),
  `ApiSessionRegistry.evict_idle` skips sessions with in-flight agent turn,
  `ApiSession.ws_queue` bounded at creation,
  `ApiSession.cancel_event` and `turn_lock` created automatically,
  `callbacks.py` tool duration uses `time.monotonic()` not `time.time()`,
  `patch_session` model alias validated before DB commit (422 `MODEL_NOT_FOUND`),
  `start_assistant` returns 503 for infrastructure failures (not 409),
  wizard step 1 LLM failure returns 422 not 500 (BUG-001),
  `process_tools` and `handle_phantom` inject guidance as `HumanMessage`
  (not `SystemMessage`) for strict-provider compatibility,
  `violation_tracker.save`, `knowledge_store.save`, `scheduler.edit_message`,
  `scheduler.cancel_message` all wrapped in `asyncio.to_thread`,
  lazy `%`-formatting across 46 log call sites (eliminates string evaluation
  when log level is filtered),
  dead `QueueFull` except clause removed from `done`-message handler in `turn_runner.py` —
  `asyncio.Queue.put()` never raises `QueueFull`, only `TimeoutError` via `wait_for`
  (BUG-AUDIT-001),
  `_POLL_INTERVAL` hoisted from `while`-loop body to module-level constant in
  `confirmation.py` — eliminates ~600 redundant assignments per confirmation timeout
  (BUG-AUDIT-002),
  `_is_safe_ollama_url()` guard on `OLLAMA_BASE_URL` env probe in `_detect_environment`
  — blocks RFC-1918/link-local SSRF while allowing loopback (BUG-229),
  `_is_safe_ollama_url()` guard on user-typed Ollama URL in `_list_ollama_models`
  — defense-in-depth for wizard URL input (BUG-230),
  `"no-key"` api_key placeholder renamed to `"not-required"` in `openai.py`
  — descriptive placeholder never appears confusingly in SDK error messages (BUG-231),
  Docker HEALTHCHECK gated on `/tmp/.cogtrix-api-mode` sentinel — CLI-mode containers
  no longer marked unhealthy (BUG-236),
  `/tmp/.cogtrix-api-mode` sentinel created in `docker-entrypoint.sh` API branch
  before `exec` so probe can distinguish modes (BUG-232/236),
  `_bound_cache` in `build_agent_graph` closure protected by `_bound_cache_lock`
  (`threading.Lock`) — consistent with module-level `_persistent_bound_cache` pattern (BUG-233),
  `_tool_call_key()` normalizes alias to canonical name via `_tool_lookup.get()`
  — alias and canonical calls share the same dedup cache key (BUG-234),
  `suppress_reply` injected on all inbound turns (not just `is_reprocessing=True`) and
  in `handle_outbound()` so the agent never leaks reasoning text as a delivered message,
  `handle_outbound` suppress path records `[Outbound suppressed by agent]` in memory
  and skips `channel.send()`,
  `MessageHandler.simulate()` full-pipeline simulation without channel delivery —
  covers guardrail block, suppress, defer, memory persist, sanitize_output path;
  `POST /api/v1/assistant/simulate` API endpoint (admin, 401/403/409/503 guards)

## Subagents

During implementation, delegate tasks to the following subagents based on their expertise:

- Use `architect` agent to design component boundaries, review structural changes, and produce Architecture Decision Records before implementation begins.
- Use `ai_designer` agent to design prompt strategies, tool-load policies, memory configurations, and multi-agent coordination patterns.
- Use `developer` agent to implement features and write code inside `src/` and `cogtrix.py`.
- Use `tester` agent to run tests, lint, and validate quality after code changes.
- Use `manager` agent to plan sprints, coordinate all agents, track progress, and write reports.
- Use `docs_writer` agent to create and update documentation after feature merges, API changes, ADRs, or prompt engineering updates.
- Use `interface_designer` agent to design CLI prompts, output formats, color schemes, and interaction flows before any change that affects the terminal interface.
- Use `web_designer` agent to define the visual design system, page architecture, and component hierarchy for the web interface.
- Use `graphic_designer` agent to produce SVG mockups and visual assets from the web designer's layout briefs.
- Use `web_coder` agent to implement React components and pages from approved SVG mockups and design system specs.
- Use `bug_hunter` agent to exhaustively audit Python backend code for logical bugs, edge cases, race conditions, and security vulnerabilities — automatically after every sprint and on demand for deep dives.
- Use `forge` agent to run a fully autonomous holistic audit — finds and fixes all bugs, performance issues, and architectural problems across the backend without interruption,
  then prints a single summary report.
- Use `api_designer` agent to design REST + WebSocket API endpoints, produce OpenAPI schemas, 
  generate FastAPI stubs, and maintain the client contract for the React web frontend.

### Typical workflow

1. **manager** receives a request and scopes it into tasks.
2. **architect** reviews structural impact and produces an ADR if needed.
3. **ai_designer** specifies any LLM interaction changes (prompts, tool policy, memory config).
4. **developer** implements against the specs from architect and ai_designer.
5. **tester** validates; failures are routed back to developer by manager.
6. **docs_writer** updates CLAUDE.md, CHANGELOG, README, and any affected module docs once the manager confirms the sprint is closed.
7. **interface_designer** produces a UX spec in `docs/ux/` for any change with a visible terminal surface, coordinating with `ai_designer` on agent-state indicators.

### Web feature workflow

1. **manager** scopes the feature and identifies which pages or components are affected.
2. **web_designer** updates the design system if needed and briefs the `graphic_designer`.
3. **graphic_designer** produces SVG mockups; `web_designer` reviews and approves.
4. **web_coder** implements in React against the approved mockups.
5. **tester** runs the quality suite (`lint`, `type-check`, `test`, `build`).
6. **docs_writer** updates documentation once the sprint is confirmed closed.
7. **bug_hunter** performs a post-sprint sweep of all changed files; Critical/High findings are delegated to `developer` + `tester` before the sprint is signed off.

### API integration workflow

1. **api_designer** reads the relevant backend modules and designs the endpoint contract.
2. **architect** reviews integration points — confirms no coupling violations.
3. **ai_designer** validates the WebSocket message types match the agent state machine.
4. **developer** implements business logic into the FastAPI stubs.
5. **tester** validates the implementation against the OpenAPI schema.
6. **web_coder** consumes `docs/api/client-contract.md` to build the frontend API client.
7. **docs_writer** updates operator documentation if configuration changes are needed.
