"""Admin endpoints (admin role required).

Endpoints:
    GET /api/v1/admin/orgs      — list all organizations (paginated, filterable)
    GET /api/v1/admin/stats     — global system statistics (read-only)
    GET /api/v1/admin/orgs/{id}/usage — org-level usage metrics
    GET /api/v1/admin/orgs/{id}/audit — org-scoped audit log (DB-backed)
"""

from __future__ import annotations

import base64
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import TokenData, require_admin
from src.api.db import get_db
from src.api.db.repositories.audit import AuditRepository
from src.api.db.repositories.organization import OrganizationRepository
from src.api.db.repositories.sessions import SessionRepository
from src.api.db.repositories.usage import UsageRepository
from src.api.db.repositories.users import UserRepository
from src.api.schemas.common import APIResponse, CursorPage
from src.api.schemas.organization import AdminStats, OrgAuditLog, OrgSummary, OrgUsage

log = logging.getLogger("cogtrix.api.admin")

router = APIRouter(prefix="/admin", tags=["Admin"])


def _get_mcp_server_count(request: Request) -> int:
    """Return the number of configured MCP servers from app state config."""
    cfg: Any = getattr(request.app.state, "config", None)
    if cfg is None:
        return 0
    servers: dict[str, Any] = dict(getattr(cfg, "mcp_servers", {}) or {})
    return len(servers)


# ---------------------------------------------------------------------------
# Cursor helpers
# ---------------------------------------------------------------------------


def _encode_cursor(value: str) -> str:
    """Base64-encode an opaque cursor value."""
    return base64.urlsafe_b64encode(value.encode()).decode()


def _decode_cursor(cursor: str) -> str:
    """Decode a base64 cursor; raises HTTPException on malformed input."""
    try:
        return base64.urlsafe_b64decode(cursor.encode()).decode()
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_CURSOR", "message": "The pagination cursor is malformed."},
        ) from exc


# ---------------------------------------------------------------------------
# Organization list
# ---------------------------------------------------------------------------


@router.get(
    "/orgs",
    summary="List all organizations",
    description=(
        "Return all organizations with cursor-based pagination and optional filters. "
        "Superadmin only."
    ),
    response_model=APIResponse[CursorPage[OrgSummary]],
    responses={
        200: {"description": "Organization list returned."},
        401: {"description": "Not authenticated."},
        403: {"description": "Superadmin required (FORBIDDEN)."},
        400: {"description": "Invalid cursor (INVALID_CURSOR)."},
    },
)
async def list_orgs(
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    name: str | None = None,
    status: str | None = None,
    plan: str | None = None,
    created_after: str | None = Query(
        default=None,
        description="ISO 8601 datetime filter (e.g. 2026-01-01T00:00:00). Return orgs created on or after this date.",
    ),
    current_user: TokenData = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
) -> APIResponse[CursorPage[OrgSummary]]:
    """List all organizations (paginated, filterable). Superadmin only.

    Query parameters:
        cursor       — opaque pagination cursor from the previous response.
        limit        — page size (1–100, default 20).
        name         — substring filter on organization name (case-insensitive).
        status       — exact filter on organization status (active/inactive/suspended).
        plan         — exact filter on subscription plan.
        created_after — ISO 8601 datetime; return orgs created on or after this date.

    Auth: superadmin bearer token required.
    Error codes: UNAUTHORIZED, TOKEN_EXPIRED, FORBIDDEN, INVALID_CURSOR.
    """
    after_id = _decode_cursor(cursor) if cursor else None

    created_after_dt: datetime | None = None
    if created_after:
        created_after_dt = datetime.fromisoformat(created_after)

    repo = OrganizationRepository(db)
    rows = await repo.list_orgs(
        after_id=after_id,
        limit=limit,
        name_filter=name,
        status_filter=status,
        plan_filter=plan,
        created_after=created_after_dt,
    )

    has_more = len(rows) > limit
    page_rows = rows[:limit]

    # Bulk-fetch member counts
    org_ids = [r.id for r in page_rows]
    counts = await repo.count_users_per_org(org_ids)

    items: list[OrgSummary] = []
    for r in page_rows:
        items.append(
            OrgSummary(
                id=r.id,
                name=r.name,
                slug=r.slug,
                status=r.status,
                plan=r.plan,
                member_count=counts.get(r.id, 0),
                created_at=r.created_at,
            )
        )

    next_cursor = None
    if has_more and page_rows:
        next_cursor = _encode_cursor(page_rows[-1].id)

    total = await repo.count_orgs(
        name_filter=name,
        status_filter=status,
        plan_filter=plan,
        created_after=created_after_dt,
    )

    page: CursorPage[OrgSummary] = CursorPage(
        items=items,
        next_cursor=next_cursor,
        has_more=has_more,
        total=total,
    )
    return APIResponse(data=page)


# ---------------------------------------------------------------------------
# Global system stats
# ---------------------------------------------------------------------------


@router.get(
    "/stats",
    summary="Global system statistics",
    description=(
        "Return high-level system counters: total organizations, active sessions, "
        "total users, and configured MCP servers. Admin only."
    ),
    response_model=APIResponse[AdminStats],
    responses={
        200: {"description": "Statistics returned."},
        401: {"description": "Not authenticated."},
        403: {"description": "Admin required (FORBIDDEN)."},
    },
)
async def get_stats(
    request: Request,
    current_user: TokenData = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> APIResponse[AdminStats]:
    """Return global system statistics. Admin only.

    Auth: admin bearer token required.
    Error codes: UNAUTHORIZED, TOKEN_EXPIRED, FORBIDDEN.
    """
    org_repo = OrganizationRepository(db)
    session_repo = SessionRepository(db)
    user_repo = UserRepository(db)

    total_orgs = await org_repo.count_orgs()
    active_sessions = await session_repo.count_all_active()
    total_users = await user_repo.count_all()
    mcp_server_count = _get_mcp_server_count(request)

    stats = AdminStats(
        total_orgs=total_orgs,
        active_sessions=active_sessions,
        total_users=total_users,
        mcp_server_count=mcp_server_count,
    )
    return APIResponse(data=stats)


# ---------------------------------------------------------------------------
# Org-level usage
# ---------------------------------------------------------------------------


@router.get(
    "/orgs/{org_id}/usage",
    summary="Organization usage metrics",
    description=(
        "Return aggregated usage metrics for a single organization. "
        "Optionally filter by date range (from, to). Admin only."
    ),
    response_model=APIResponse[OrgUsage],
    responses={
        200: {"description": "Usage metrics returned."},
        401: {"description": "Not authenticated."},
        403: {"description": "Admin required (FORBIDDEN)."},
    },
)
async def get_org_usage(
    org_id: str,
    from_date: str | None = Query(default=None, alias="from"),
    to_date: str | None = Query(default=None, alias="to"),
    current_user: TokenData = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> APIResponse[OrgUsage]:
    """Return aggregated usage metrics for an organization. Admin only.

    Query parameters:
        from — start date (ISO 8601, e.g. 2026-01-01).
        to   — end date (ISO 8601, inclusive).

    Auth: admin bearer token required.
    Error codes: UNAUTHORIZED, TOKEN_EXPIRED, FORBIDDEN.
    """
    from datetime import datetime as _dt

    from_dt = None
    to_dt = None
    if from_date:
        from_dt = _dt.fromisoformat(from_date)
    if to_date:
        to_dt = _dt.fromisoformat(to_date)

    repo = UsageRepository(db)
    totals = await repo.aggregate_by_org(org_id, from_date=from_dt, to_date=to_dt)

    usage = OrgUsage(
        org_id=org_id,
        from_date=from_date,
        to_date=to_date,
        total_api_calls=totals.get("api_call", 0),
        total_sessions=totals.get("session_created", 0),
        total_users_provisioned=totals.get("user_provisioned", 0),
        total_storage_kb=totals.get("storage_write_kb", 0),
        total_workspaces=totals.get("workspace_created", 0),
    )
    return APIResponse(data=usage)


# ---------------------------------------------------------------------------
# Org-level audit log
# ---------------------------------------------------------------------------


@router.get(
    "/orgs/{org_id}/audit",
    summary="Organization audit log",
    description=(
        "Return audit log entries for a single organization. "
        "Admin only. Supports filtering by category, actor, action, and date range."
    ),
    response_model=APIResponse[OrgAuditLog],
    responses={
        200: {"description": "Audit log returned (empty if org has no entries)."},
        401: {"description": "Not authenticated."},
        403: {"description": "Admin required (FORBIDDEN)."},
    },
)
async def get_org_audit(
    org_id: str,
    category: str | None = Query(
        default=None,
        description="Filter by category (tool_call, user_action, config_change, auth, system)",
    ),
    actor: str | None = Query(default=None, description="Filter by actor username"),
    action: str | None = Query(default=None, description="Filter by action name"),
    from_date: str | None = Query(default=None, alias="from", description="Start date (ISO 8601)"),
    to_date: str | None = Query(default=None, alias="to", description="End date (ISO 8601)"),
    limit: int = Query(default=100, ge=1, le=1000, description="Page size"),
    offset: int = Query(default=0, ge=0, description="Pagination offset"),
    current_user: TokenData = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> APIResponse[OrgAuditLog]:
    """Return audit log entries for an organization. Admin only.

    Query parameters:
        category — filter by event category (tool_call, user_action, config_change, auth, system)
        actor    — filter by actor username
        action   — filter by action name
        from     — start date (ISO 8601, inclusive)
        to       — end date (ISO 8601, inclusive)
        limit    — page size (1-1000, default 100)
        offset   — pagination offset (default 0)

    Auth: admin bearer token required.
    Error codes: UNAUTHORIZED, TOKEN_EXPIRED, FORBIDDEN.
    """
    from datetime import datetime as _dt

    from_dt = None
    to_dt = None
    if from_date:
        from_dt = _dt.fromisoformat(from_date.replace("Z", "+00:00"))
    if to_date:
        to_dt = _dt.fromisoformat(to_date.replace("Z", "+00:00"))

    repo = AuditRepository(db)

    entries = await repo.query(
        org_id=org_id,
        category=category,
        actor=actor,
        action=action,
        from_date=from_dt,
        to_date=to_dt,
        limit=limit,
        offset=offset,
    )

    # Convert to dict for JSON serialization
    audit_entries = []
    import json

    for e in entries:
        detail = (
            e.detail_json if isinstance(e.detail_json, dict) else json.loads(e.detail_json or "{}")
        )
        audit_entries.append(
            {
                "event_id": e.id,
                "timestamp": e.created_at.isoformat().replace("+00:00", "Z"),
                "category": e.category,
                "action": e.action,
                "actor": e.actor,
                "status": e.status,
                "detail": detail,
            }
        )

    total = await repo.count(org_id, category=category)

    return APIResponse(
        data=OrgAuditLog(
            entries=audit_entries,
            total=total,
            org_id=org_id,
            from_date=from_date,
            to_date=to_date,
        )
    )
