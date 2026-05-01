"""Admin endpoints (admin role required).

Endpoints:
    GET /api/v1/admin/orgs  — list all organizations (paginated, filterable)
    GET /api/v1/admin/stats — global system statistics (read-only)
"""

from __future__ import annotations

import base64
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import TokenData, require_admin
from src.api.db import get_db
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
        "Return all organizations with cursor-based pagination and optional filters. " "Admin only."
    ),
    response_model=APIResponse[CursorPage[OrgSummary]],
    responses={
        200: {"description": "Organization list returned."},
        401: {"description": "Not authenticated."},
        403: {"description": "Admin required (FORBIDDEN)."},
        400: {"description": "Invalid cursor (INVALID_CURSOR)."},
    },
)
async def list_orgs(
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    name: str | None = None,
    status: str | None = None,
    plan: str | None = None,
    current_user: TokenData = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> APIResponse[CursorPage[OrgSummary]]:
    """List all organizations (paginated, filterable). Admin only.

    Query parameters:
        cursor — opaque pagination cursor from the previous response.
        limit  — page size (1–100, default 20).
        name   — substring filter on organization name (case-insensitive).
        status — exact filter on organization status (active/inactive/suspended).
        plan   — exact filter on subscription plan.

    Auth: admin bearer token required.
    Error codes: UNAUTHORIZED, TOKEN_EXPIRED, FORBIDDEN, INVALID_CURSOR.
    """
    after_id = _decode_cursor(cursor) if cursor else None

    repo = OrganizationRepository(db)
    rows = await repo.list_orgs(
        after_id=after_id,
        limit=limit,
        name_filter=name,
        status_filter=status,
        plan_filter=plan,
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
        "Stub — audit is file-based NDJSON, DB endpoint not yet implemented. Admin only."
    ),
    response_model=APIResponse[OrgAuditLog],
    responses={
        200: {"description": "Audit log returned (stub)."},
        401: {"description": "Not authenticated."},
        403: {"description": "Admin required (FORBIDDEN)."},
    },
)
async def get_org_audit(
    org_id: str,
    current_user: TokenData = Depends(require_admin),
) -> APIResponse[OrgAuditLog]:
    """Return audit log entries for an organization. Admin only.

    # TODO(phase-2.6.4): wire to audit.py reader when DB audit table is added.

    Auth: admin bearer token required.
    Error codes: UNAUTHORIZED, TOKEN_EXPIRED, FORBIDDEN.
    """
    return APIResponse(
        data=OrgAuditLog(
            entries=[],
            note="audit log backed by file; DB endpoint not yet implemented",
        )
    )
