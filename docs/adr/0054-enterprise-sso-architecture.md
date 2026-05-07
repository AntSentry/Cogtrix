# ADR-0054: Unified Enterprise SSO Architecture (SAML 2.0 + LDAP/AD + OIDC)

**Status:** Proposed
**Date:** 2026-05-07
**Authors:** Turanga Leela
**Related Documents:**
- `ENTERPRISE_PLATFORM_ROADMAP.md` — Phase 2.1 Enterprise SSO
- `docs/api/enterprise.md` — existing enterprise API reference
- `src/api/routes/saml.py` — existing SAML SP implementation
- `src/api/routes/ldap.py` — existing LDAP sync
- `src/api/oidc.py` — existing OIDC validator
- `src/api/jit/provisioning.py` — existing JIT provisioning

## Context

Cogtrix has four independently implemented identity provider integrations:
- **OIDC** (`src/api/oidc.py`): Validates RS256/ES256 tokens against JWKS. Auto-loaded from `.cogtrix.yaml` in `app.py` lifespan. Creates ephemeral `TokenData` — users are never persisted.
- **SAML 2.0** (`src/api/routes/saml.py`, `src/api/saml/`): SP implementation with `python3-saml`. Three endpoints (metadata, SSO redirect, ACS). Provisions users in ACS handler. Not auto-loaded at startup — only configured programmatically via `configure_saml()`.
- **LDAP/AD** (`src/api/routes/ldap.py`, `src/api/ldap/`): Full sync with `ldap3`, connection pooling, group-to-role mapping. Not auto-loaded at startup — only configured via `configure_ldap()`.
- **JIT** (`src/api/routes/jit.py`, `src/api/jit/`): Domain-based auto-provisioning config. Exists as standalone module — not wired into any SSO auth flow.

Each provider duplicates user provisioning logic (resolve org, find-or-create user, assign role) with subtly different implementations. There is no shared interface, no unified config loading, and no per-org multi-IdP support.

Current gaps blocking enterprise deployment:
1. No SLO (Single Logout) endpoint — SAML config has `slo_url` but no route
2. No IdP-initiated SSO — only SP-initiated flow
3. SCIM `_base_url()` depends on SAML config being present (`get_saml_config().scim_base_url`) — tight coupling
4. No security headers middleware (CSP, X-Frame-Options, Referrer-Policy)
5. OIDC users are ephemeral — no session tracking, org assignment, or SCIM management
6. SAML, LDAP, JIT configs are never loaded from `.cogtrix.yaml` at startup
7. No per-org SSO configuration — all providers are globally configured

## Decision

Introduce a **unified IdentityProvider layer** and a **per-org SSO configuration system** in three phases.

### Phase 1 — Unified Provider Interface and Config Loading (non-breaking)

**1.1 Create `src/api/sso/` package with a shared provider protocol.**

```python
# src/api/sso/base.py
class IdentityProvider(Protocol):
    """Shared interface for all SSO providers."""
    provider_type: str  # "oidc", "saml", "ldap"
    async def validate(self, raw_token_or_response: Any) -> SSOClaims: ...
    def map_role(self, claims: SSOClaims) -> str: ...
    def is_configured(self) -> bool: ...
```

`SSOClaims` is a dataclass with `sub`, `email`, `name`, `attributes: dict[str, Any]`.

**1.2 Refactor existing providers to implement the protocol.**

- `OIDCValidator` already has `validate()` and `map_role()` — wrap as adapter.
- SAML: extract `process_saml_response()` result into `SSOClaims`, add adapter.
- LDAP: `sync_users()` is batch — add `validate()` that does single-user auth.
- Each provider keeps its existing config singleton pattern but gains a protocol-compliant wrapper.

**1.3 Add unified config loading in `app.py` lifespan.**

New config sections in `.cogtrix.yaml` (parsed in `src/config.py`):

```yaml
services:
  saml:
    enabled: true
    sp_entity_id: "https://cogtrix.example.com/api/v1/saml/metadata"
    sp_acs_url: "https://cogtrix.example.com/api/v1/saml/acs"
    sp_certificate: "..."
    sp_private_key: "..."
    idp:
      entity_id: "https://idp.example.com/saml2/idp/metadata.php"
      sso_url: "https://idp.example.com/saml2/idp/SSOService.php"
      certificate: "..."
  ldap:
    enabled: true
    server_url: "ldaps://ldap.example.com:636"
    bind_dn: "cn=admin,dc=example,dc=com"
    bind_password: "${LDAP_BIND_PASSWORD}"
    search_base: "dc=example,dc=com"
  jit:
    enabled: true
    allowed_domains: ["example.com"]
    default_role: "member"
```

Auto-load at startup: `configure_saml()`, `configure_ldap()`, `configure_jit()` called during lifespan if `enabled: true`. OIDC already loads — add `services.oidc` section for consistency.

**1.4 Add security headers middleware.**

New middleware in `src/api/middleware/security_headers.py`:

```python
@app.middleware("http")
async def security_headers_middleware(request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    return response
```

Applied in `app.py` after CORS middleware. Configurable via env var `COGTRIX_CSP_REPORT_URI` for CSP report-only mode in initial rollout.

### Phase 2 — Per-Org SSO Configuration (API + storage)

**2.1 Add `org_sso_config` database table.**

```python
class OrgSSOConfig(Base):
    __tablename__ = "org_sso_configs"
    id: str (UUID4 PK)
    org_id: str (FK → organizations.id, UNIQUE, CASCADE)
    provider_type: str  # "oidc", "saml", "ldap"
    config_json: str  # TEXT — provider-specific JSON blob
    is_active: bool
    created_at: datetime
    updated_at: datetime
```

**2.2 Add `GET/PUT /api/v1/orgs/{org_id}/sso` endpoints.**

- `GET` — returns current SSO configuration for the org (or null if using global config)
- `PUT` — upserts `OrgSSOConfig`; validates provider-specific JSON schema
- Superadmin-only (or org admin with `orgs:manage` permission post-RBAC)
- Per-provider JSON schemas validated server-side:
  - OIDC: `issuer`, `client_id`, `client_secret`, `role_claim`
  - SAML: `entity_id`, `sso_url`, `certificate`
  - LDAP: `server_url`, `bind_dn`, `search_base`, `search_filter`

**2.3 Modify auth flow to resolve org-scoped SSO config.**

In `get_current_user()` (`src/api/auth.py:245`), after local JWT decode fails:
1. Determine target org (from request path, header, or `state` parameter in SAML)
2. Load `OrgSSOConfig` for that org if exists, else fall back to global config
3. Validate against the correct provider

### Phase 3 — SLO, IdP-initiated SSO, OIDC User Persistence

**3.1 Add SAML SLO endpoint.**

`POST /api/v1/saml/slo` — accepts `SAMLRequest` (IdP-initiated) or initiates SP-initiated logout. Invalidates Cogtrix JWT and redirects to IdP SLO URL. Requires `invalidate_refresh_tokens_for_user()` call.

**3.2 Handle IdP-initiated SAML SSO at ACS.**

ACS already accepts `POST` with `SAMLResponse`. Add handling for unsolicited (IdP-initiated) responses where `RelayState` is absent — redirect to configured landing URL rather than the SP-initiated return URL.

**3.3 Persist OIDC users.**

Change `get_current_user()` OIDC fallback to call `_provision_user()` (shared with SAML ACS, extracted in Phase 1) instead of returning ephemeral `TokenData`. OIDC users get a `User` row with `password_hash=None`, `org_id` from JIT or OIDC claim mapping.

**3.4 Decouple SCIM from SAML config.**

`SCIMBaseURL` becomes a standalone config field in `services.scim.base_url` instead of deriving from `get_saml_config().scim_base_url`. Falls back to request-derived URL if not configured.

## Consequences

### Positive

- Single interface for adding new IdP types (e.g., future Azure AD native, Google Workspace)
- Per-org SSO enables multi-tenant enterprise deployments with different IdPs per customer
- Config auto-loading at startup (currently manual `configure_*()` calls) makes SAML/LDAP operational
- Security headers middleware closes a compliance gap (SOC 2, FedRAMP, enterprise security reviews)
- OIDC user persistence enables SCIM management, session tracking, and org assignment
- SCIM independence from SAML removes a confusing hidden dependency

### Negative

- `OrgSSOConfig` adds a new DB table and migration
- Protocol wrapping adds a thin adapter layer — small overhead but no runtime cost
- Security headers may break embedded content iframes (Cogtrix has none currently)
- OIDC user persistence requires a migration path for existing ephemeral OIDC sessions

### Neutral / Operational

- Existing SAML/LDAP/JIT APIs remain backward-compatible
- Global config (`.cogtrix.yaml`) remains the default; per-org overrides are additive
- Phase 1 can be shipped independently of Phase 2 and Phase 3

## Implementation Plan

### Task 1: `src/api/sso/` package — protocol + adapter layer
**Owner:** TBD (Flexo or Bender — SSO area)
**Files:** `src/api/sso/__init__.py`, `src/api/sso/base.py` (protocol, SSOClaims dataclass), `src/api/sso/oidc_adapter.py`, `src/api/sso/saml_adapter.py`, `src/api/sso/ldap_adapter.py`
**Acceptance:** All three adapters pass a shared protocol compliance test (`tests/api/test_sso_protocol.py`). Each adapter delegate to the existing implementation without behavior change.

### Task 2: Unified config loading in `src/config.py` + `app.py` lifespan
**Owner:** TBD
**Files:** `src/config.py` (add `services.saml`, `services.ldap`, `services.jit` parsing), `src/api/app.py` (auto-configure in lifespan)
**Acceptance:** SAML metadata endpoint returns 200 after startup with valid `.cogtrix.yaml` config. LDAP status endpoint confirms config present. Integration test: `tests/api/test_sso_startup.py`.

### Task 3: Security headers middleware
**Owner:** TBD
**Files:** `src/api/middleware/security_headers.py`, `src/api/app.py` (middleware registration)
**Acceptance:** All API responses include `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: strict-origin-when-cross-origin`. Test: `tests/api/test_security_headers.py`.

### Task 4: Extract shared user provisioning
**Owner:** TBD
**Files:** `src/api/sso/provisioning.py` (unified `provision_sso_user()` function), refactor `saml.py:185-266` and `ldap/sync.py` to call shared function.
**Acceptance:** SAML ACS and LDAP sync produce identical user records (same columns set, same error codes). Regression: existing SAML + LDAP tests pass.

### Task 5: Per-org SSO — DB model + migration
**Owner:** TBD
**Files:** `src/api/db/models.py` (add `OrgSSOConfig`), Alembic migration, `src/api/db/repositories/org_sso_config.py`
**Acceptance:** Migration applies cleanly. Repository CRUD tests pass.

### Task 6: Per-org SSO — API endpoints
**Owner:** TBD
**Files:** `src/api/routes/sso.py` (new route file), `src/api/schemas/sso.py` (request/response schemas)
**Acceptance:** `GET /api/v1/orgs/{org_id}/sso` returns null for orgs without config. `PUT` validates provider-specific JSON schema and stores. Integration test with DB.

### Task 7: Auth flow — resolve org-scoped SSO config
**Owner:** TBD
**Files:** `src/api/auth.py` (modify `get_current_user()`), `src/api/sso/resolver.py`
**Acceptance:** User authenticating against Org A's SAML config succeeds. Same credentials against Org B's OIDC config work independently. Regression: existing auth tests pass.

### Task 8: SAML SLO + IdP-initiated SSO
**Owner:** TBD (Bender — SAML area)
**Files:** `src/api/routes/saml.py` (add SLO endpoint, modify ACS), `src/api/saml/provider.py` (add `process_slo_request()`)
**Acceptance:** SP-initiated logout redirects to IdP SLO URL. IdP-initiated logout invalidates Cogtrix session. Test: `tests/api/test_saml_slo.py`.

### Task 9: OIDC user persistence
**Owner:** TBD
**Files:** `src/api/auth.py` (modify OIDC fallback), `src/api/oidc.py` (add `provision_oidc_user()`)
**Acceptance:** First OIDC login creates User row. Second login reuses existing row. `GET /api/v1/users/{id}` returns the user. Test: `tests/api/test_oidc_persistence.py`.

### Task 10: SCIM decoupling from SAML
**Owner:** TBD
**Files:** `src/api/routes/scim.py` (replace `get_saml_config().scim_base_url`), `src/config.py` (add `services.scim.base_url`)
**Acceptance:** SCIM endpoints work when SAML is not configured. Test: `tests/api/test_scim.py` runs without `configure_saml()`.

## Out of Scope (separate ADRs/work)

- Multi-IdP per org simultaneously (SAML + OIDC) — Phase 2.1 in roadmap, needs ADR-0054 phase 2
- LDAP authentication (bind-as-user) vs sync — `ldap/sync.py` is sync-only; auth mode is separate work
- CSP report-only → enforce transition — deferred until security headers bake period completes
- OIDC RP (client registration, dynamic client) — current flow is validator-only (RP-initiated login not implemented)
- JIT wiring into SAML/OIDC auth flows — JIT config exists but is never consumed by auth paths (separate task)

## Rejected Alternatives

### Keep per-provider independent implementations without a shared interface

Rejected. The current pattern has produced four divergent user provisioning
paths, three config loading gaps, and a hidden SCIM→SAML coupling. Adding a
fifth provider under this pattern would compound the divergence. The protocol
layer adds a single file of interface definitions and makes future providers
pluggable.

### OIDC-only SSO, drop SAML/LDAP

Rejected. The enterprise market segment requires SAML 2.0 and LDAP/AD. These are non-negotiable for Fortune 500 deployments. The decision is not whether to support them but how to support them cleanly.

### Auto-load all providers unconditionally

Rejected. Startup should be config-driven: only providers marked `enabled: true` in `.cogtrix.yaml` are configured. This prevents errors when optional enterprise features are not configured.

### Skip per-org SSO and use only global config

Rejected. Multi-tenant SaaS requires per-org IdP configuration. Different enterprise customers have different IdPs (Okta for one, Azure AD for another, on-prem ADFS for a third). The global config remains as a default for simple deployments.

### Add security headers via reverse proxy / ingress instead of application middleware

Rejected. Defense-in-depth: security headers should be set at the application layer so they apply regardless of deployment topology (Docker, Kubernetes, bare metal). Ingress can add additional headers but should not be the sole enforcer.

## Dependencies

- Task 7 (auth flow) depends on Task 6 (API endpoints) which depends on Task 5 (DB model)
- Task 8 (SLO) depends on Task 2 (auto-loading SAML at startup)
- Task 9 (OIDC persistence) can proceed independently after Task 4 (shared provisioning)
- Task 10 (SCIM decoupling) is independent of all other tasks
- Tasks 1-4 (Phase 1) are independent and can run in parallel
