# ADR-0055: Per-Organization Role-Based Access Control (RBAC)

**Status:** Proposed
**Date:** 2026-05-07
**Authors:** Turanga Leela
**Related Documents:**
- `ENTERPRISE_PLATFORM_ROADMAP.md` — Phase 2.2 RBAC
- `src/auth/permissions.py` — existing role-permission matrix (ROLE_PERMISSIONS)
- `src/auth/middleware.py` — existing `require(permission)` FastAPI dependency
- `src/api/org_context.py` — existing `assert_same_org()`, `OrgContext`
- `src/api/auth.py` — existing `get_current_user()`, `require_admin()`, `verify_session_owner()`

## Context

Cogtrix has a well-designed permission framework that is largely unused. The situation:

**What exists:**
- `ROLE_PERMISSIONS` dictionary in `src/auth/permissions.py:243-249` — five roles (`superadmin`, `admin`, `member`, `viewer`, `readonly`) mapped to 54 resource×action permissions
- `require(permission)` FastAPI dependency factory in `src/auth/middleware.py:33` — checks `has_permission(current_user.role, permission)` and returns 403
- `assert_same_org(ctx, resource_org_id)` in `src/api/org_context.py:121` — cross-org isolation guard with admin bypass
- `OrgContext` dataclass — user_id, role, org_id, org ORM object

**What's broken:**
1. **No per-org role.** `User.role` is a single global column. A user is `admin` everywhere or nowhere. There is no `OrganizationMembership` table. The roadmap calls for org-scoped roles (`admin`, `member`, `billing_admin`, `auditor`, `agent_operator`).

2. **Five roles defined, only two wired.** `User.role` stores `"admin"` or
`"user"`. The `register` endpoint, SAML ACS, LDAP sync, SCIM provisioning,
and JIT provisioning all assign `"admin"` or `"user"`. The `member`,
`viewer`, `readonly` roles exist in `ROLE_PERMISSIONS` but have no code
path that assigns them to any persisted user.

3. **`require(permission)` used in 2 of 18 route files.** Only
`routes/users.py` (4 CRUD endpoints) and `routes/system.py` (debug toggle)
use permission-based guards. The other 16 route files use `require_admin` —
a binary check that bypasses the entire permission matrix. Writing
`require(Permission.USERS_READ)` would fail for non-admin users because
`"user"` is not a key in `ROLE_PERMISSIONS`.

4. **Universal admin bypass.** `assert_same_org(admin_bypass=True)` is the default. `verify_session_owner()` bypasses admins entirely. `_check_session_access()` in sessions.py bypasses admins. There is no concept of an org-scoped admin — an admin in Org A has admin powers in Org B.

5. **No resource ownership model.** Resources (Workspace, Team, Session, Agent) are linked to an org but have no `owner_id` or `admin_ids`. The creator is not tracked. Any org admin can mutate any org resource.

6. **Membership roles are dead data.** `WorkspaceMembership.role` and `TeamMembership.role` default to `"member"` but are never read for enforcement. They exist only as API response fields.

7. **No RBAC audit trail.** Permission denials, cross-org access attempts, and role escalations are not audited.

8. **No `superadmin` creation path.** The role exists in the matrix but there is no registration code that creates a superadmin — only manual DB intervention or OIDC role mapping.

## Decision

Introduce **per-organization role assignment** via a new `OrganizationMembership` table, migrate authorization checks from binary `require_admin` to permission-based `require(permission)`, and scope admin powers to the admin's own organization. This is done in two phases to avoid a big-bang migration.

### Phase 1 — Organization Membership + Per-Org Role (non-breaking)

**1.1 Add `OrganizationMembership` table.**

```python
# src/api/db/models.py
class OrganizationMembership(Base):
    __tablename__ = "organization_memberships"
    id: str (UUID4 PK)
    org_id: str (FK → organizations.id, CASCADE)
    user_id: str (FK → users.id, CASCADE)
    role: str (VARCHAR(16), default="member")
    joined_at: datetime
    UNIQUE(org_id, user_id)
```

**1.2 Add repository for `OrganizationMembership`.**

`src/api/db/repositories/org_memberships.py`:
- `get_by_user_and_org(user_id, org_id)` → `OrganizationMembership | None`
- `get_user_roles(user_id)` → `dict[str, str]` (org_id → role)
- `create(user_id, org_id, role)`, `update_role(id, role)`, `delete(id)`

**1.3 Populate memberships for existing users and maintain during user provisioning.**

Migration script:
- For every user with `org_id IS NOT NULL`: create `OrganizationMembership(org_id=user.org_id, user_id=user.id, role=user.role)`
- Running in a transaction with `User.org_id` still present (no column drop yet)

Ongoing maintenance:
- SAML ACS, LDAP sync, JIT provisioning, SCIM, and registration all call a shared `assign_org_membership(user_id, org_id, role)` function
- `User.org_id` becomes a **denormalized cache** of the user's primary/default org membership, maintained automatically by DB trigger or application code

**1.4 Extend `OrgContext` with per-org role.**

```python
# src/api/org_context.py
class OrgContext:
    user_id: str
    role: str           # global role (legacy, for superadmin detection)
    org_id: str
    org: Organization
    org_role: str       # NEW: role within this org (from OrganizationMembership)
    is_org_admin: bool  # NEW: org_role == "admin"
```

`get_org_context()` resolves `org_role` from `OrganizationMembership` for the current org. Falls back to `"member"` if no membership exists.

**1.5 Add `is_org_admin` / `is_superadmin` helpers to `TokenData`.**

```python
# src/api/auth.py TokenData
@property
def is_superadmin(self) -> bool:
    return self.role == "superadmin"

# These remain global-level checks
@property
def is_admin(self) -> bool:
    return self.role in ("admin", "superadmin")
```

### Phase 2 — Adopt Permission-Based Enforcement

**2.1 Map the roadmap roles to `ROLE_PERMISSIONS`.**

Add the five roadmap roles to the permission matrix:

```python
ROLE_PERMISSIONS = {
    "superadmin":     _ALL_PERMISSIONS,
    "admin":          _ALL_PERMISSIONS - {Permission.BILLING_DELETE},
    "billing_admin":  _BILLING_READ | _BILLING_WRITE | _ORG_READ,
    "auditor":        _READ_ALL,
    "agent_operator": _AGENT_ALL | _SESSION_ALL | _TOOL_EXECUTE,
    "member":         _MEMBER_READ | _MEMBER_OWNED_CRUD | _MEMBER_EXECUTE,
    "viewer":         _READ_ALL,
    "readonly":       _READ_RESTRICTED,
}
```

**2.2 Replace `require_admin` with `require(permission)` across routes.**

Migration pattern per route file:

| Route file | Current guard | Replacement |
|---|---|---|
| `organizations.py` (mutations) | `require_admin` | `require(Permission.ORGS_MANAGE)` |
| `teams.py` | `require_admin` | `require(Permission.USERS_MANAGE)` |
| `workspaces.py` | `require_admin` | `require(Permission.USERS_MANAGE)` |
| `scim.py` | `require_admin` | `require(Permission.USERS_MANAGE)` |
| `billing.py` | `require_admin` | `require(Permission.BILLING_MANAGE)` |
| `plans.py` (mutations) | `require_admin` | `require(Permission.ORGS_MANAGE)` |
| `admin.py` | `require_admin` / `require_superadmin` | `require(Permission.AUDIT_READ)` / `require(Permission.ORGS_MANAGE)` |
| `config.py` (mutations) | `require_admin` | `require(Permission.CONFIG_MANAGE)` |
| `ldap.py` | `require_admin` | `require(Permission.USERS_MANAGE)` |
| `assistant.py` | `require_admin` | `require(Permission.ASSISTANT_MANAGE)` |
| `workflows.py` (mutations) | `require_admin` | `require(Permission.ASSISTANT_MANAGE)` |
| `metrics.py` | `require_admin` | `require(Permission.AUDIT_READ)` |

This is a purely mechanical change — same endpoints, same behavior for existing `admin` role holders (since `admin` retains all permissions), but now the gate is permission-based rather than role-name-based.

**2.3 Add org-scoping to `require(permission)`.**

`require(permission)` currently returns `TokenData`. Extend it to also validate org scope when an org context is available:

```python
def require(permission: str, org_scoped: bool = True):
    async def checker(
        current_user: TokenData = Depends(get_current_user),
        ctx: OrgContext | None = Depends(get_org_context_optional),
    ) -> TokenData:
        if not has_permission(current_user.role, permission):
            raise HTTPException(403, detail=f"Missing permission: {permission}")
        if org_scoped and ctx and not current_user.is_superadmin:
            # Non-superadmin admins are scoped to their org
            # Permission is granted only for resources in ctx.org_id
            pass  # Enforced at resource access point, not here
        return current_user
    return checker
```

**2.4 Remove universal admin bypass from `assert_same_org` and ownership checks.**

Change `assert_same_org(admin_bypass=True)` default to `admin_bypass=False`. Superadmins still bypass (checked via `is_superadmin`). Org admins are scoped to their org.

Change `verify_session_owner()` to check `is_superadmin` instead of `is_admin` for bypass.

**2.5 Add `PUT /api/v1/orgs/{org_id}/members/{user_id}/role` endpoint (already exists).**

The route at `src/api/routes/organizations.py` already has this endpoint. Wire it to `OrganizationMembership.update_role()`.

**2.6 Add RBAC audit events.**

In `src/audit.py`, add event types:
- `ROLE_ASSIGNED` — when a user's org role is changed (who, target, old_role, new_role, org_id)
- `PERMISSION_DENIED` — when `require(permission)` returns 403 (who, permission, resource, org_id)
- `CROSS_ORG_ACCESS_DENIED` — when `assert_same_org` rejects (who, target_org_id, current_org_id)

## Consequences

### Positive

- Per-org roles enable true multi-tenant isolation: an admin in Org A cannot access Org B
- Permission-based guards make the authorization model auditable and configurable
- `billing_admin` and `auditor` roles enable compliance-grade access separation (SOC 2)
- `agent_operator` role enables operational staff to manage agents without org admin powers
- Existing `require(permission)` dependency pattern extends cleanly to all routes
- No breaking API changes — existing endpoints accept the same parameters, return the same shapes
- RBAC audit events provide the evidence trail for compliance certifications

### Negative

- `OrganizationMembership` adds a new table and migration — existing `User.org_id` becomes denormalized
- Org-scoped admin is a behavior change: admins who currently access cross-org data will be rejected
- `require(permission)` adoption across 12 route files is mechanical but broad — requires regression testing per route
- `superadmin` creation path must be built (currently manual DB intervention only)

### Neutral / Operational

- The `User.role` column is retained as a global role indicator (superadmin detection, legacy compat)
- Team/Workspace membership roles remain informational for now (future ADR for workspace-level RBAC)
- Phase 1 (model + membership) can ship before Phase 2 (permission enforcement) — allows staged rollout

## Implementation Plan

### Task 1: `OrganizationMembership` DB model + migration
**Owner:** TBD
**Files:** `src/api/db/models.py` (add class), Alembic migration file, `src/api/db/repositories/org_memberships.py`
**Acceptance:** Migration applies cleanly. Repository CRUD tests pass. Backfill migration creates memberships for all existing users with `org_id IS NOT NULL`.

### Task 2: Populate memberships in all user provisioning paths
**Owner:** TBD (Philip — org-scoping area)
**Files:** `src/api/routes/saml.py` (`_provision_user()`), `src/api/ldap/sync.py` (`sync_users()`), `src/api/jit/provisioning.py` (`provision_jit_user()`), `src/api/routes/scim.py` (create user), `src/api/routes/auth.py` (registration)
**Acceptance:** Every new user gets an `OrganizationMembership` row with the correct role. Existing SAML/LDAP/JIT/SCIM tests pass.

### Task 3: Extend `OrgContext` with per-org role
**Owner:** TBD
**Files:** `src/api/org_context.py` (add `org_role`, `is_org_admin` fields), `src/api/auth.py` (add `is_superadmin` to TokenData)
**Acceptance:** `get_org_context()` returns `org_role` from `OrganizationMembership`. Test: `tests/api/test_org_context.py`.

### Task 4: Add roadmap roles to `ROLE_PERMISSIONS`
**Owner:** TBD
**Files:** `src/auth/permissions.py` (add `billing_admin`, `auditor`, `agent_operator` roles)
**Acceptance:** `has_permission("billing_admin", Permission.BILLING_READ)` returns True. `get_roles()` includes all new roles.

### Task 5: Replace `require_admin` with `require(permission)` — API routes
**Owner:** TBD (Coder Rocks or Fred — broad API change)
**Files:** All 12 route files listed in the table above. One PR per route file (mechanical, reviewable individually).
**Acceptance:** Each route file passes its existing test suite unchanged. Admin users retain access. Non-admin users get 403 with `FORBIDDEN` + permission name.

### Task 6: Remove admin bypass from org-scoping guards
**Owner:** TBD (Philip — org-scoping area)
**Files:** `src/api/org_context.py` (change `admin_bypass` default to False), `src/api/auth.py` (`verify_session_owner`, use `is_superadmin`), `src/api/routes/sessions.py` (`_check_session_access`)
**Acceptance:** Cross-org test: admin in Org A → Org B resource returns 403. Superadmin still bypasses. Regression: existing tests updated for new behavior.

### Task 7: `PUT /api/v1/orgs/{org_id}/members/{user_id}/role` — wire to memberships
**Owner:** TBD
**Files:** `src/api/routes/organizations.py` (update existing endpoint)
**Acceptance:** Role change persists to `OrganizationMembership`. Audit event emitted. Test: `tests/api/test_org_memberships.py`.

### Task 8: RBAC audit events
**Owner:** TBD
**Files:** `src/audit.py` (add event types, emit in `require()`, `assert_same_org()`, membership changes)
**Acceptance:** `ROLE_ASSIGNED` event written on role change. `PERMISSION_DENIED` on 403. `CROSS_ORG_ACCESS_DENIED` on org mismatch. Test: `tests/api/test_audit_rbac.py`.

### Task 9: Superadmin creation path
**Owner:** TBD
**Files:** `src/api/routes/auth.py` or init script — a `cogtrix.py createsuperuser` CLI command or an env-var-gated registration endpoint.
**Acceptance:** A `superadmin` User record can be created without manual DB access. Test: `tests/cli/test_createsuperuser.py`.

## Out of Scope (separate ADRs/work)

- Custom role definitions by org admins — Phase 2.5 in roadmap
- Team/Workspace-level RBAC enforcement (membership roles used as access gates) — separate ADR
- Resource-level scoping ("can create sessions in workspace X") — separate ADR
- SCIM/OIDC group-to-role mapping for per-org roles — separate work building on Phase 1
- Cascading deactivation when role is revoked — separate work (closes sessions, revokes API keys)

## Rejected Alternatives

### Keep global roles and just add more roles to User.role

Rejected. A user who is `admin` in Org A and `member` in Org B cannot be represented with a single column. Per-org roles are the core requirement of enterprise multi-tenancy.

### Skip the `OrganizationMembership` table, add a `role` column to a junction table

Rejected. The `OrganizationMembership` table is the correct normalized form — it represents the relationship between a user and an org, and `role` is an attribute of that relationship. Denormalizing it elsewhere creates update anomalies.

### Drop `User.org_id` entirely and derive org from memberships

Rejected in Phase 1. Too many code paths read `User.org_id` directly (session ownership, API key validation, auth token generation). The column can be removed in a future cleanup phase after all consumers migrate to `OrganizationMembership`.

### Keep `require_admin` and add a separate org-scoping layer on top

Rejected. Two parallel enforcement systems (`require_admin` + `require(permission)`) would create confusion about which routes are actually protected. The migration to permission-based guards is mechanical but makes the enforcement model consistent and auditable.

## Dependencies

- Tasks 3-6 (Phase 2 enforcement) depend on Task 1 (DB model) and Task 2 (provisioning)
- Tasks 5 (route migration) can be parallelized — one PR per route file
- Task 9 (superadmin creation) is independent
- Task 8 (audit events) can be built incrementally alongside Tasks 5-7
