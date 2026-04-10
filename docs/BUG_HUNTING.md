# Cogtrix Bug Hunting Process

A structured process for a team of engineers to systematically find and fix bugs in the Cogtrix codebase. Each section is a self-contained assignment that one engineer can own. Work in parallel, report findings in a shared tracker, and converge at the end for cross-review.

---

## How to Use This Document

1. **Assign sections** — each engineer takes one or more sections below.
2. **Run Cogtrix in reasoning mode** for analysis-heavy tasks:
   ```bash
   uv run python cogtrix.py -M reasoning -s bughunt-<section>
   ```
3. **Use `/think`** for complex analysis that benefits from multi-angle reasoning.
4. **Log everything** — run with `--debug --log bughunt.log` to capture full traces.
5. **Report format** — for each bug found, record: file, line, severity (critical/high/medium/low), description, reproduction steps, and proposed fix.
6. **Verify** — after fixing, run the full quality gate:
   ```bash
   uv run black cogtrix.py src/ tests/
   uv run ruff check cogtrix.py src/ tests/
   uv run pyright cogtrix.py src/
   uv run pytest tests/ -v
   ```

---

## Section 1: Configuration and Startup

**Owner:** ___  
**Scope:** `src/config.py`, config loading in `cogtrix.py`, environment variables

### Checklist

- [ ] Load config from every supported location (`.cogtrix.json`, `.cogtrix.yaml`, `.cogtrix.yml` in cwd, home, `~/.config/cogtrix/`) and confirm priority order is correct
- [ ] Test the legacy `inference` key alongside the preferred `providers` key — verify `providers` wins when both are present; also test the `model_aliases` alias for `models`
- [ ] Pass invalid values to every numeric config field (`num_ctx: -1`, `temperature: 99`, `working_memory_size: 0`) and confirm they are clamped or rejected with a clear error
- [ ] Set contradictory config: CLI flags vs environment variables vs file — verify the documented priority (CLI > env > file > defaults) holds in every case
- [ ] Set `COGTRIX_OLLAMA` to various formats (`host`, `host:port`, `http://host:port`) and verify all resolve correctly
- [ ] Run `--check-config` with valid and invalid configs — verify exit codes and error messages
- [ ] Test `research_delegate` config: `cap_ratio` outside 0.5–0.95, `timeout` outside 60–600, `enabled: false`
- [ ] Test `rag.model` referencing a `models` entry whose provider does not exist — verify graceful fallback via `resolve_embedding_config()`
- [ ] Remove all config files and all env vars — verify clean fallback to Ollama defaults
- [ ] Test config file with unknown/extra keys — verify they are silently ignored, not crash

### What to Look For

- Type coercion bugs (string where int expected, missing `bool()` cast)
- Missing bounds checking on numeric fields
- Config precedence violations
- Crash on missing or malformed config files
- Secrets leaking into logs or error messages

---

## Section 2: Memory System

**Owner:** ___  
**Scope:** `src/memory/manager.py`, `src/memory/modes/`, `src/memory/json_store.py`, `src/memory/context.py`, `src/memory/summarizer.py`, `src/memory/recall.py`

### Checklist

- [ ] Start a session, send exactly `working_memory_size + 1` messages — verify the oldest message is evicted and the sliding window is correct
- [ ] Verify summarization triggers after at least 10 messages have fallen out of the sliding window (`_SUMMARY_BATCH_SIZE = 10`), AND the meaningful-content gate passes (at least 4 meaningful messages OR 5000 meaningful characters)
- [ ] Simulate a summarization LLM failure (e.g., disconnect Ollama mid-summary) — verify the previous summary is retained and conversation continues
- [ ] Switch memory modes at runtime (`/mode code`, `/mode reasoning`, `/mode conversation`) — verify state is preserved correctly and system prompt updates
- [ ] Save a session, kill the process, restart with the same `-s` ID — verify full restoration of history, summary, and vector index
- [ ] Corrupt a session JSON file (truncate it, make it invalid JSON) — verify graceful recovery or clear error
- [ ] Test with `summarization: false` and `vector_recall_k: 0` — verify both features disable cleanly
- [ ] Test vector recall with embedding model switch between sessions — verify stale index is discarded
- [ ] Verify timestamps are correctly stamped on user messages (at `prepare_context` time) and AI messages (at `update` time)
- [ ] Test `_inject_timestamps()` with old session files that have no timestamps — verify backward compatibility
- [ ] Code mode: send messages mentioning filenames and errors — verify `files_touched` and `error_tracking` update correctly
- [ ] Reasoning mode: verify goal hierarchy and decision log populate from conversation content
- [ ] Test token-aware trimming: set a very small `num_ctx` and send a long message — verify it's truncated with `[…truncated…]` rather than crashing

### What to Look For

- Off-by-one errors in sliding window boundaries
- Race conditions in summary/vector index writes
- Memory leaks from accumulating messages without eviction
- Broken serialization/deserialization of message metadata
- Type errors from missing `Optional` handling in `MemoryContext`

---

## Section 3: Tool Registry and On-Demand Loading

**Owner:** ___  
**Scope:** `src/registry.py`, `src/tools/configure.py` (`create_request_tools_tool()`), `src/orchestration/graph.py` (`_detect_tool_request()`), `src/agent/safety.py`

### Checklist

- [ ] Start with `--tools none` — verify zero tools loaded, agent can still chat
- [ ] Start with `--tools minimal` — verify only the basic set is loaded
- [ ] Start with `--tools "search_web,calculate"` — verify exactly those two tools are active
- [ ] In a normal session, ask the agent to use a tool that requires on-demand loading — verify `request_tools` activates it before the next turn
- [ ] Ask the agent to release a tool, then request it again — verify the round-trip works
- [ ] Test fuzzy name matching: call a tool by an approximate name (e.g., `list_dir` instead of `list_directory`) — verify auto-resolution
- [ ] Remove an API key for a search provider (e.g., unset `TAVILY_API_KEY`) — verify the tool disappears from the catalog without errors
- [ ] Test `is_configured()` for every tool module that exports it — verify it returns `False` when the key is missing and `True` when present
- [ ] Verify safety confirmation works: call `write_file` and `execute_shell_command` — confirm the prompt appears (unless `-y` is set)
- [ ] Approve a tool with `all` — verify it's auto-approved for the rest of the session
- [ ] Deny a tool — verify the denial message reaches the agent and it doesn't retry indefinitely
- [ ] Test tool loading with a malformed `src/tools/*.py` file (syntax error) — verify other tools still load

### What to Look For

- Tools silently failing to register (swallowed `ImportError`)
- Double-registration of tools (duplicate names)
- Safety wrapper bypass (tool runs without confirmation when it should require it)
- Stale tool references after release/re-request cycles
- Fuzzy matching returning the wrong tool

---

## Section 4: Agent Orchestration and Deep Think Pipeline

**Owner:** ___  
**Scope:** `src/orchestration/phases.py` (`force_deep_think`, `run_research_delegate`, `run_execution_phase`), `src/orchestration/intent.py` (`user_wants_deep_think`, `classify_think_task`, `prompt_requests_action`), `src/tools/deep_think.py`

### Checklist

- [ ] Send a prompt with "think deeply" — verify `user_wants_deep_think()` detects it and `deep_think` is invoked
- [ ] Send a prompt with "think deeply" AND "create the file" — verify write tools are withheld during research, then restored for execution
- [ ] Verify `extract_fetched_urls()` correctly extracts URLs from `exa_get_contents` (urls arg), `http_get` (url arg), and `exa_search` result text
- [ ] Test `run_research_delegate()` with `research_delegate_enabled: false` — verify it's skipped
- [ ] Test `run_research_delegate()` with no delegate tools configured — verify graceful skip with log warning
- [ ] Test `run_research_delegate()` timeout — set a very short timeout and verify it returns empty without crashing
- [ ] Verify the research delegate's output cap patching is restored in the `finally` block even if the delegate throws an exception
- [ ] Test `force_deep_think()` with `research_context` provided — verify it takes precedence over `tool_outputs`
- [ ] Test `force_deep_think()` with empty `research_context` — verify fallback to `tool_outputs`
- [ ] Run `/think` with a simple task — verify the 3-phase pipeline (branch → develop → converge) completes
- [ ] Run `/think` with `max_iterations=1` — verify early convergence
- [ ] Test deep_think JSON parsing fallbacks: branch phase returns invalid JSON, develop phase returns markdown-wrapped JSON, converge phase returns plain text
- [ ] Test `classify_think_task()` with tool-intensive vs pure-reasoning tasks — verify correct classification
- [ ] Verify `deep_think_had_good_context()` correctly identifies when deep_think received empty or trivial context
- [ ] Test the execution phase: after deep_think produces output, verify `agent_performed_writes()` detects whether files were created, and `run_execution_phase()` re-prompts the agent if needed

### What to Look For

- Write tools not being restored after exceptions in the research phase
- Research delegate patching side effects on the main agent's tools
- Deep think returning meta-descriptions ("I would analyze...") instead of actual analysis
- Infinite loops if the agent keeps requesting tools during execution phase
- Context window overflow when research delegate returns very large output

---

## Section 5: Individual Tool Correctness

**Owner:** ___  
**Scope:** `src/tools/*.py`

### Checklist

For **each tool module**, verify:

- [ ] Input validation: pass empty strings, `None` equivalents, extremely long strings, special characters (`\0`, unicode, path traversal `../../../etc/passwd`)
- [ ] Error handling: simulate network failures (for web/search tools), file-not-found (for file tools), permission denied
- [ ] Return type: every tool must return `str` — verify no tool returns `None`, `int`, `dict`, or raises an unhandled exception

#### File Operations (`src/tools/file_ops.py`)
- [ ] `write_file` and `read_file` with paths containing spaces, unicode, symlinks
- [ ] `write_file` to a read-only location — verify clear error, not crash
- [ ] `patch_file` with `old_str` not found in file — verify clear error, not crash
- [ ] `patch_file` with path traversal attempt — verify the safety layer catches it
- [ ] `list_directory` on a non-existent path — verify error message
- [ ] `file_info` on a symlink — verify it resolves correctly
- [ ] Path traversal attempt (`../../etc/passwd`) — verify the safety layer catches it

#### Git Operations (`src/tools/git_tools.py`)
- [ ] `git_status` in a non-git directory — verify clear error, not crash
- [ ] `git_diff` with an invalid path argument — verify graceful handling
- [ ] `git_log` with `max_count` at boundaries (1, 100, above limit) — verify clamping
- [ ] `git_commit` with an empty message — verify rejection
- [ ] `git_create_branch` with a branch name that already exists — verify clear error
- [ ] `git_checkout` with a ref that doesn't exist — verify clear error, not crash
- [ ] Verify `git_add`, `git_commit`, `git_create_branch`, `git_checkout` each require user confirmation

#### Shell and Python (`src/tools/shell.py`, `src/tools/python_exec.py`)
- [ ] Long-running command (e.g., `sleep 60`) — verify timeout handling
- [ ] Command that produces megabytes of output — verify truncation
- [ ] Python code with infinite loop — verify timeout kills it
- [ ] Python code that tries to import dangerous modules — verify sandbox restrictions

#### Search Tools (`src/tools/web_search.py`, `src/tools/tavily_search.py`, `src/tools/exa_search.py`, etc.)
- [ ] Search with empty query — verify graceful handling
- [ ] Search with very long query (>1000 chars) — verify no crash
- [ ] Network timeout during search — verify error message, not exception
- [ ] Verify `max_results` parameter is respected and clamped

#### HTTP Tools (`src/tools/http_request.py`)
- [ ] `http_get` to a URL that returns binary data — verify it doesn't crash
- [ ] `http_get` to a URL that returns a 10MB page — verify output truncation
- [ ] `http_post` with malformed JSON body — verify error handling
- [ ] `http_get` to `localhost` / internal IPs — verify behavior (security consideration)

#### Delegation (`src/tools/delegate.py`)
- [ ] Delegate to a model alias that doesn't exist — verify clear error
- [ ] Delegate with `use_tools: true` — verify the sub-agent gets tools
- [ ] `delegate_parallel` with more tasks than available models — verify fallback behavior
- [ ] Delegation timeout — verify it returns partial results, not crash
- [ ] Verify `allowed_models` restriction is enforced

#### Messaging (`src/tools/whatsapp.py`, `src/tools/telegram.py`)
- [ ] Send to a number/chat not in allow list when `filter_mode: allow` — verify rejection
- [ ] Rate limit: send more messages than `rate_limit` per hour — verify throttling
- [ ] `max_message_length` truncation — verify long messages are truncated, not rejected
- [ ] Phonebook lookup with unknown nickname — verify clear error

### What to Look For

- Unhandled exceptions propagating to the agent (should always return error strings)
- Resource leaks (unclosed file handles, HTTP sessions)
- Missing timeout on network calls
- Tools returning non-string types
- Injection vulnerabilities (shell injection, path traversal)

---

## Section 6: Interactive CLI and Slash Commands

**Owner:** ___  
**Scope:** `cogtrix.py` (REPL loop, `SlashCommandRegistry`, slash command handlers)

### Checklist

- [ ] Test every slash command with no arguments and with arguments: `/help`, `/help think`, `/info`, `/tools`, `/tools search`, `/mode`, `/mode code`, `/model`, `/model fast`, `/provider`, `/provider openai`, `/session`, `/session new-one`, `/debug`, `/verbose`, `/approve`, `/optimizer`, `/paste`, `/clear`, `/quit`
- [ ] Test command aliases: `/h`, `/?`, `/i`, `/t`, `/tool`, `/T`, `/M`, `/m`, `/p`, `/s`, `/v`, `/a`, `/D`, `/o`, `/P`, `/c`, `/d`, `/q`, `/exit`
- [ ] Type an unknown command (`/foobar`) — verify helpful error, not crash
- [ ] `/mode` switch to a non-existent mode (`/mode turbo`) — verify error and current mode retained
- [ ] `/model` switch to a non-existent model — verify error and rollback to previous model
- [ ] `/provider` switch to a non-existent provider — verify error and rollback
- [ ] `/paste` — enter multi-line mode, paste content, submit — verify it works
- [ ] `/clear` — verify history is cleared and agent still works
- [ ] Send empty input (just press Enter) — verify no crash
- [ ] Send very long input (>10,000 chars) — verify it's handled
- [ ] Ctrl+C during agent processing — verify clean interruption, not corrupt state
- [ ] Ctrl+D (EOF) — verify clean exit
- [ ] Test `--prompt` (non-interactive) mode with a simple query — verify output and clean exit
- [ ] Test `--prompt-file` with a file that doesn't exist — verify error message
- [ ] Test `--output` flag — verify response is written to file
- [ ] Test `--no-stream` — verify output is complete and non-incremental

### What to Look For

- Crashes on unexpected input (empty, very long, binary, unicode)
- State corruption after failed mode/model/provider switches
- Readline history issues (duplicate entries, missing entries)
- Spinner not stopping after errors
- Output file not flushed on exit

---

## Section 7: Logging and Observability

**Owner:** ___  
**Scope:** `src/logging_config.py`, `ToolCallLogger` in `src/orchestration/runner.py`

### Checklist

- [ ] Run with `--log` — verify `cogtrix.log` is created and contains INFO-level entries
- [ ] Run with `--log custom.log` — verify the custom path is used
- [ ] Run with `--debug` — verify DEBUG-level entries appear (tool inputs/outputs, context info)
- [ ] Verify API keys are scrubbed from log output: set `OPENAI_API_KEY`, trigger a log line that would include it, check the log file
- [ ] Verify request IDs (`[a1b2c3d4]`) are consistent within a single user query
- [ ] Run without `--log` — verify no log file is created and no logging errors appear on stderr
- [ ] Generate a very long agent response — verify log truncation works (not a 100MB log file)
- [ ] Verify `--verbose` adds token counts and thinking content to logs

### What to Look For

- Secrets appearing in plain text in logs
- Missing request ID correlation
- Log file growing unboundedly
- Logging calls that crash on `None` values (missing `.format()` args)

---

## Section 8: RAG Pipeline

**Owner:** ___  
**Scope:** `src/rag/ingest.py`, `src/tools/rag.py`

### Checklist

- [ ] Ingest a directory with mixed file types (PDF, MD, TXT, CSV) — verify all are processed
- [ ] Ingest a directory with unsupported files (`.docx`, `.png`) — verify they're skipped with a message, not crash
- [ ] Ingest an empty directory — verify clear message
- [ ] Ingest a directory that doesn't exist — verify error message
- [ ] Query the knowledge base after ingestion — verify relevant chunks are returned
- [ ] Query with `k=1` and `k=10` — verify the parameter is respected
- [ ] Re-ingest after adding new documents — verify the index is rebuilt
- [ ] Test with Ollama embeddings and OpenAI embeddings — verify both paths work
- [ ] Test with a named model entry in `rag.model` pointing to a named provider — verify `resolve_embedding_config()` resolution to type/base_url
- [ ] Ingest a very large PDF (>100 pages) — verify memory doesn't explode
- [ ] Query the knowledge base when no index exists — verify clear error

### What to Look For

- Memory exhaustion on large document sets
- Embedding dimension mismatches between ingestion and query
- Stale index after re-ingestion (old chunks appearing)
- Missing error handling for network failures during embedding

---

## Section 9: Concurrency and Resource Safety

**Owner:** ___  
**Scope:** Cross-cutting — `deep_think.py` (ThreadPoolExecutor), `delegate.py`, `cogtrix.py` (spinner, signal handlers)

### Checklist

- [ ] Deep think with `num_branches=5` — verify parallel LLM calls don't corrupt shared state
- [ ] `delegate_parallel` with 3+ tasks — verify results are correctly associated with tasks
- [ ] Interrupt deep think with Ctrl+C — verify threads are cleaned up and spinner stops
- [ ] Verify the spinner doesn't leak threads on repeated start/stop cycles
- [ ] Test signal handlers (SIGINT, SIGTERM) — verify graceful shutdown, memory saved
- [ ] Run two Cogtrix sessions with the same session ID simultaneously — verify file locking or at minimum no data corruption
- [ ] Verify `ThreadPoolExecutor` in deep_think respects the worker cap and `_DEEP_THINK_MAX_CONCURRENT` semaphore (4)
- [ ] Test research delegate's tool patching under concurrent access — verify the `finally` block restores originals

### What to Look For

- Thread leaks (check with `threading.enumerate()` after deep_think)
- Data races on shared mutable state (tool lists, config objects)
- Deadlocks from nested locks
- Zombie processes from shell/python tool timeouts

---

## Reporting Template

For each bug found, fill out:

```
## BUG-<NNN>: <Short title>

**Severity:** Critical / High / Medium / Low
**Section:** <Section number and name>
**File:** <path:line>
**Found by:** <engineer name>

### Description
<What is wrong>

### Reproduction
<Steps to trigger the bug>

### Expected Behavior
<What should happen>

### Actual Behavior
<What happens instead>

### Proposed Fix
<How to fix it>

### Test
<How to verify the fix>
```

---

## Convergence Checklist

After all sections are complete:

- [ ] All individual section checklists are signed off
- [ ] All reported bugs are logged with severity and proposed fixes
- [ ] Critical and high-severity bugs are fixed
- [ ] Full quality gate passes:
  ```bash
  uv run black --check cogtrix.py src/ tests/
  uv run ruff check cogtrix.py src/ tests/
  uv run pyright cogtrix.py src/
  uv run pytest tests/ -v
  ```
- [ ] No new test regressions introduced by fixes
- [ ] Fixes have corresponding tests where practical
- [ ] Documentation updated if behavior changed
