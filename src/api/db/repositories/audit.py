"""Audit repository — record and query audit log entries."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.db.models import AuditLogEntry

# ---------------------------------------------------------------------------
# Supported categories (matching src/audit.py)
# ---------------------------------------------------------------------------

CATEGORY_TOOL_CALL = "tool_call"
CATEGORY_USER_ACTION = "user_action"
CATEGORY_CONFIG_CHANGE = "config_change"
CATEGORY_AUTH = "auth"
CATEGORY_SYSTEM = "system"


class AuditRepository:
    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def record(
        self,
        *,
        org_id: str,
        category: str,
        action: str,
        actor: str,
        status: str = "ok",
        detail: dict[str, Any] | None = None,
    ) -> AuditLogEntry:
        """Insert an audit event and return it."""
        import json

        entry = AuditLogEntry(
            org_id=org_id,
            category=category,
            action=action,
            actor=actor,
            status=status,
            detail_json=json.dumps(detail or {}),
        )
        self._db.add(entry)
        await self._db.flush()
        return entry

    async def query(
        self,
        org_id: str,
        *,
        category: str | None = None,
        actor: str | None = None,
        action: str | None = None,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[AuditLogEntry]:
        """Return audit log entries for the given org, filtered by criteria."""
        stmt = select(AuditLogEntry).where(AuditLogEntry.org_id == org_id)

        if category is not None:
            stmt = stmt.where(AuditLogEntry.category == category)
        if actor is not None:
            stmt = stmt.where(AuditLogEntry.actor == actor)
        if action is not None:
            stmt = stmt.where(AuditLogEntry.action == action)
        if from_date is not None:
            stmt = stmt.where(AuditLogEntry.created_at >= from_date)
        if to_date is not None:
            stmt = stmt.where(AuditLogEntry.created_at <= to_date)

        stmt = stmt.order_by(AuditLogEntry.created_at.desc()).offset(offset).limit(limit)

        result = await self._db.execute(stmt)
        return list(result.scalars().all())

    async def count(self, org_id: str, *, category: str | None = None) -> int:
        """Return total count of audit entries for the org."""
        from sqlalchemy import func

        stmt = select(func.count(AuditLogEntry.id)).where(AuditLogEntry.org_id == org_id)
        if category is not None:
            stmt = stmt.where(AuditLogEntry.category == category)

        result = await self._db.execute(stmt)
        return result.scalar_one()
