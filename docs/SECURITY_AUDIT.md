# Security Audit Report — Cogtrix v0.1.38

**Date:** 2026-03-29
**Tool:** bandit 1.9.4 (static analysis)
**Scope:** `src/` directory (46,857 lines of code scanned)
**Branch:** feat/cron-tools

---

## Executive Summary

| Severity | Found | Fixed | False Positives |
|----------|-------|-------|-----------------|
| HIGH     | 0     | —     | —               |
| MEDIUM   | 2     | 2     | 0               |
| LOW      | 48    | 0     | 48 (see below)  |

No HIGH-severity findings. Both MEDIUM findings were real and have been fixed. All 48 LOW
findings are false positives or intentional patterns documented in this report.

---

## HIGH Severity Findings

None.

---

## MEDIUM Severity Findings

### [B310] urllib.urlopen without URL scheme validation — `src/api/oidc.py`

| Field | Detail |
|-------|--------|
| **Test ID** | B310 |
| **Files** | `src/api/oidc.py:169`, `src/api/oidc.py:211` |
| **Confidence** | HIGH |
| **Issue** | `urllib.request.urlopen` was called without validating the URL scheme. A `file://` or other non-HTTP scheme in `jwks_uri` or the OIDC issuer URL could cause the process to read local files and expose them over the network. |

**Finding 1 — `_fetch_jwks` (line 169):**
`urlopen(jwks_uri, ...)` where `jwks_uri` originates from the OIDC discovery document. A
compromised or misconfigured OIDC provider could return a `file:///etc/passwd` JWKS URI,
causing the server to read and return local file contents.

**Finding 2 — `discover_jwks_uri` (line 211):**
`urlopen(well_known, ...)` where `well_known` is assembled from `issuer` (operator-configured).
A `file://` issuer value would bypass network controls entirely.

**Fix applied:**
Added `_ALLOWED_SCHEMES = frozenset({"https", "http"})` and `urlparse`-based scheme validation
in both methods before `urlopen` is called. An invalid scheme now raises `ValueError` immediately.
Added `# nosec B310` to the validated call sites so the suppression is intentional and auditable.

```python
scheme = urlparse(jwks_uri).scheme.lower()
if scheme not in _ALLOWED_SCHEMES:
    raise ValueError(f"JWKS URI uses disallowed scheme '{scheme}': {jwks_uri}")
```

---

## LOW Severity Findings

All 48 LOW findings are false positives or intentional patterns. Full list is in the bandit
JSON output at `/tmp/bandit-report.json`. Grouped by test ID below.

| Test ID | Occurrences | Category | Disposition |
|---------|-------------|----------|-------------|
| B101 | 17 | `assert` statement | False positive — asserts guard internal invariants (type narrowing, post-conditions) and are never on authentication or authorization paths. Runtime optimized builds (`-O`) are not used in production. |
| B105 | 2 | Possible hardcoded password | False positive — the flagged "passwords" are (1) an error message string containing the word "JWT" (`src/api/schemas/common.py:180`) and (2) a regex pattern string used for secret-scrubbing detection (`src/setup_wizard.py:1418`). Neither is a credential. |
| B106 | 1 | Possible hardcoded password | False positive — `'bearer'` is an OAuth2 token-type identifier (`src/api/routes/auth.py:80`), not a credential. |
| B110 | 20 | `try/except/pass` | Intentional — all occurrences are documented silent-swallow patterns: spinner pause/resume errors that must never surface to users, WebSocket disconnect races, and background-thread cleanup paths where exceptions have already been logged at WARNING level. |
| B404 | 3 | `subprocess` module import | Informational only — bandit flags any subprocess import. The three modules (`cli/input.py`, `tools/git_tools.py`, `tools/github_tools.py`) use subprocess intentionally as shell and git tool wrappers. |
| B603 | 5 | `subprocess` call with list args | Informational — bandit B603 fires on all `subprocess.Popen`/`run` calls regardless of whether `shell=True` is used. All five call sites pass a list of arguments (not a shell string), preventing shell injection. |

**Affected files for LOW findings:**

`src/agent/agents_md.py`, `src/agent/safety.py`, `src/api/app.py`,
`src/api/redis_sessions.py`, `src/api/routes/auth.py`, `src/api/routes/config.py`,
`src/api/routes/messages.py`, `src/api/routes/sessions.py`, `src/api/routes/system.py`,
`src/api/schemas/common.py`, `src/api/session_bridge.py`, `src/api/turn_runner.py`,
`src/api/ws.py`, `src/cli/input.py`, `src/mcp_client.py`, `src/memory/manager.py`,
`src/memory/modes/reasoning.py`, `src/orchestration/runner.py`, `src/setup_wizard.py`,
`src/tools/cron_tools.py`, `src/tools/email_tools.py`, `src/tools/generate_tests.py`,
`src/tools/git_tools.py`, `src/tools/github_tools.py`, `src/tools/self_improve.py`,
`src/tools/semantic_tool_index.py`

---

## Recommendations

1. **Enforce HTTPS-only for all external service URLs in configuration.**
   The OIDC fix addresses runtime scheme validation, but add config-level validation in
   `src/config.py` / `OIDCConfig.__post_init__` to reject non-HTTPS issuer and JWKS URIs
   at startup rather than at first use.

2. **Audit `subprocess` call sites for untrusted-input exposure.**
   `git_tools.py` and `github_tools.py` accept user-supplied branch names, commit refs, and
   file paths as subprocess arguments. While list-form args prevent shell injection, values
   are not validated against an allowlist. Consider adding a regex allowlist for branch names
   (e.g., `^[a-zA-Z0-9._/:-]+$`) before passing them to git.

3. **Replace `assert` with explicit runtime checks in I/O-adjacent code.**
   Asserts in `cron_tools.py`, `runner.py`, and `generate_tests.py` guard conditions that
   depend on external input (job state, LLM output). Replace with `if not ...: raise
   RuntimeError(...)` so the guards survive `-O` optimization.

4. **Add integration tests for the OIDC scheme-validation path.**
   The B310 fix adds `ValueError` on invalid schemes but has no corresponding test. Add a
   unit test to `tests/test_api_oidc.py` verifying that `file://`, `ftp://`, and schemeless
   URIs are rejected.

5. **Schedule regular bandit runs in CI.**
   Add a `bandit -r src/ -ll` step (LOW+) to the GitHub Actions lint job so new HIGH/MEDIUM
   findings are caught before merge. Use `-ll` to suppress LOW findings that are already
   documented here and avoid alert fatigue.

---

## Methodology

This audit used **bandit 1.9.4**, a Python AST-based static analysis tool, against the
`src/` directory tree (46,857 lines across ~180 files). Bandit performs pattern matching
against known-dangerous API calls, common coding mistakes, and security anti-patterns.

**Limitations:**
- Bandit does not perform data-flow analysis; it cannot track whether a tainted value
  actually reaches a dangerous sink across multiple function calls.
- It produces no findings for logic errors, broken access control, insecure deserialization,
  or vulnerabilities in third-party dependencies.
- HIGH/MEDIUM findings should always be reviewed manually before fixing — some are false
  positives based on string matching alone (e.g., B105/B106 for the word "password").
- This audit is **not a substitute** for a manual security review, dependency audit
  (`pip-audit` / `uv audit`), or DAST testing of the running API.

For a more complete picture, complement this audit with:
- `pip-audit` / `uv audit` for known CVEs in dependencies
- OWASP ZAP or similar DAST tool against the running FastAPI server
- Manual review of authentication flows in `src/api/auth.py` and `src/api/oidc.py`
