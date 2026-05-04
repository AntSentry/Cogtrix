"""Tests for admin endpoints.

Coverage:
  - GET /api/v1/admin/orgs returns paginated org list for admin users.
  - GET /api/v1/admin/orgs rejects non-admin users with 403.
  - Filter by name (substring), status, and plan.
  - Cursor pagination works correctly.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker  # noqa: E402

from src.api.app import app  # noqa: E402
from src.api.db.models import Organization  # noqa: E402
from src.api.db.repositories.organization import OrganizationRepository  # noqa: E402
from src.api.db.repositories.sessions import SessionRepository  # noqa: E402
from src.api.db.repositories.usage import UsageRepository  # noqa: E402
from src.api.db.repositories.users import UserRepository  # noqa: E402

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def client(engine):
    """Yield a TestClient with the async engine attached to app state."""
    # Override get_db dependency to use our test engine
    from src.api.db import get_db

    async def _override_get_db():
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------


def _admin_token() -> str:
    """Return a valid admin JWT for test requests."""
    from src.api.auth import create_access_token

    return create_access_token(
        user_id=str(uuid.uuid4()),
        role="admin",
    )


def _superadmin_token() -> str:
    """Return a valid superadmin JWT for test requests."""
    from src.api.auth import create_access_token

    return create_access_token(
        user_id=str(uuid.uuid4()),
        role="superadmin",
    )


def _user_token() -> str:
    """Return a valid non-admin JWT for test requests."""
    from src.api.auth import create_access_token

    return create_access_token(
        user_id=str(uuid.uuid4()),
        role="user",
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestAdminOrgListAuth:
    def test_non_admin_gets_403(self, client):
        response = client.get(
            "/api/v1/admin/orgs",
            headers={"Authorization": f"Bearer {_user_token()}"},
        )
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "FORBIDDEN"

    def test_admin_without_superadmin_gets_403(self, client):
        """Admin role alone (without superadmin) is denied."""
        response = client.get(
            "/api/v1/admin/orgs",
            headers={"Authorization": f"Bearer {_admin_token()}"},
        )
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "FORBIDDEN"

    def test_superadmin_gets_200(self, client):
        response = client.get(
            "/api/v1/admin/orgs",
            headers={"Authorization": f"Bearer {_superadmin_token()}"},
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert "items" in data
        assert "next_cursor" in data
        assert "has_more" in data
        assert "total" in data


class TestAdminOrgListPagination:
    def test_pagination_limits(self, client):
        response = client.get(
            "/api/v1/admin/orgs?limit=5",
            headers={"Authorization": f"Bearer {_superadmin_token()}"},
        )
        assert response.status_code == 200

    def test_pagination_limit_too_high(self, client):
        response = client.get(
            "/api/v1/admin/orgs?limit=101",
            headers={"Authorization": f"Bearer {_superadmin_token()}"},
        )
        assert response.status_code == 422

    def test_cursor_pagination(self, client, sf):
        async def _seed():
            async with sf() as session:
                repo = OrganizationRepository(session)
                for i in range(5):
                    await repo.create(
                        org_id=str(uuid.uuid4()),
                        name=f"Org {i}",
                        slug=f"org-{i}",
                        plan="free",
                    )
                await session.commit()

        asyncio.run(_seed())

        # First page with limit=2
        r1 = client.get(
            "/api/v1/admin/orgs?limit=2",
            headers={"Authorization": f"Bearer {_superadmin_token()}"},
        )
        assert r1.status_code == 200
        data1 = r1.json()["data"]
        assert len(data1["items"]) == 2
        assert data1["has_more"] is True
        assert data1["next_cursor"] is not None

        # Second page
        r2 = client.get(
            f"/api/v1/admin/orgs?limit=2&cursor={data1['next_cursor']}",
            headers={"Authorization": f"Bearer {_superadmin_token()}"},
        )
        assert r2.status_code == 200
        data2 = r2.json()["data"]
        assert len(data2["items"]) == 2
        assert data2["has_more"] is True

        # Third page
        r3 = client.get(
            f"/api/v1/admin/orgs?limit=2&cursor={data2['next_cursor']}",
            headers={"Authorization": f"Bearer {_superadmin_token()}"},
        )
        assert r3.status_code == 200
        data3 = r3.json()["data"]
        assert len(data3["items"]) == 1
        assert data3["has_more"] is False
        assert data3["next_cursor"] is None

    def test_invalid_cursor_returns_400(self, client):
        response = client.get(
            "/api/v1/admin/orgs?cursor=not-valid-base64!!!",
            headers={"Authorization": f"Bearer {_superadmin_token()}"},
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "INVALID_CURSOR"


class TestAdminOrgListFilters:
    def test_filter_by_name(self, client, sf):
        async def _seed():
            async with sf() as session:
                repo = OrganizationRepository(session)
                await repo.create(
                    org_id=str(uuid.uuid4()), name="Alpha Corp", slug="alpha", plan="free"
                )
                await repo.create(
                    org_id=str(uuid.uuid4()), name="Beta Inc", slug="beta", plan="pro"
                )
                await session.commit()

        asyncio.run(_seed())

        response = client.get(
            "/api/v1/admin/orgs?name=Alpha",
            headers={"Authorization": f"Bearer {_superadmin_token()}"},
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert len(data["items"]) == 1
        assert data["items"][0]["name"] == "Alpha Corp"

    def test_filter_by_status(self, client, sf):
        async def _seed():
            async with sf() as session:
                repo = OrganizationRepository(session)
                o1 = await repo.create(
                    org_id=str(uuid.uuid4()), name="Active Org", slug="active-org", plan="free"
                )
                o1.status = "active"
                o2 = await repo.create(
                    org_id=str(uuid.uuid4()), name="Inactive Org", slug="inactive-org", plan="free"
                )
                o2.status = "inactive"
                await session.commit()

        asyncio.run(_seed())

        response = client.get(
            "/api/v1/admin/orgs?status=inactive",
            headers={"Authorization": f"Bearer {_superadmin_token()}"},
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert len(data["items"]) == 1
        assert data["items"][0]["name"] == "Inactive Org"

    def test_filter_by_plan(self, client, sf):
        async def _seed():
            async with sf() as session:
                repo = OrganizationRepository(session)
                await repo.create(
                    org_id=str(uuid.uuid4()), name="Free Org", slug="free-org", plan="free"
                )
                await repo.create(
                    org_id=str(uuid.uuid4()), name="Pro Org", slug="pro-org", plan="pro"
                )
                await session.commit()

        asyncio.run(_seed())

        response = client.get(
            "/api/v1/admin/orgs?plan=pro",
            headers={"Authorization": f"Bearer {_superadmin_token()}"},
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert len(data["items"]) == 1
        assert data["items"][0]["name"] == "Pro Org"

    def test_filter_combined(self, client, sf):
        """Multiple filters applied together use AND logic."""

        async def _seed():
            async with sf() as session:
                repo = OrganizationRepository(session)
                o1 = await repo.create(
                    org_id=str(uuid.uuid4()),
                    name="Alpha Corp",
                    slug="alpha",
                    plan="free",
                )
                o1.status = "active"
                o2 = await repo.create(
                    org_id=str(uuid.uuid4()),
                    name="Alpha Pro",
                    slug="alpha-pro",
                    plan="pro",
                )
                o2.status = "active"
                o3 = await repo.create(
                    org_id=str(uuid.uuid4()),
                    name="Beta Corp",
                    slug="beta",
                    plan="free",
                )
                o3.status = "inactive"
                await session.commit()

        asyncio.run(_seed())

        response = client.get(
            "/api/v1/admin/orgs?name=Alpha&status=active&plan=free",
            headers={"Authorization": f"Bearer {_superadmin_token()}"},
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert len(data["items"]) == 1
        assert data["items"][0]["name"] == "Alpha Corp"

    def test_filter_created_after(self, client, sf):
        from datetime import UTC, datetime, timedelta

        async def _seed():
            async with sf() as session:
                # Create two orgs directly (bypassing default created_at)
                old = Organization(
                    id=str(uuid.uuid4()),
                    name="Old Org",
                    slug="old-org",
                    plan="free",
                    created_at=datetime.now(UTC) - timedelta(days=30),
                )
                new = Organization(
                    id=str(uuid.uuid4()),
                    name="New Org",
                    slug="new-org",
                    plan="free",
                )
                session.add_all([old, new])
                await session.commit()

        asyncio.run(_seed())

        cutoff = (datetime.now(UTC) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S")

        response = client.get(
            f"/api/v1/admin/orgs?created_after={cutoff}",
            headers={"Authorization": f"Bearer {_superadmin_token()}"},
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert len(data["items"]) >= 1
        names = [item["name"] for item in data["items"]]
        assert "New Org" in names
        assert "Old Org" not in names

    def test_member_count_computed(self, client, sf):
        async def _seed():
            async with sf() as session:
                from src.api.auth import hash_password

                org_repo = OrganizationRepository(session)
                user_repo = UserRepository(session)
                org = await org_repo.create(
                    org_id=str(uuid.uuid4()),
                    name="Member Test Org",
                    slug="member-test",
                    plan="free",
                )
                await session.commit()

                for i in range(3):
                    await user_repo.create(
                        user_id=str(uuid.uuid4()),
                        username=f"user{i}",
                        email=f"user{i}@example.com",
                        password_hash=hash_password("secret"),
                        role="user",
                        org_id=org.id,
                    )
                await session.commit()

        asyncio.run(_seed())

        response = client.get(
            "/api/v1/admin/orgs?name=Member Test",
            headers={"Authorization": f"Bearer {_superadmin_token()}"},
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert len(data["items"]) == 1
        assert data["items"][0]["member_count"] == 3


class TestAdminStatsAuth:
    def test_non_admin_gets_403(self, client):
        response = client.get(
            "/api/v1/admin/stats",
            headers={"Authorization": f"Bearer {_user_token()}"},
        )
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "FORBIDDEN"

    def test_admin_gets_200(self, client):
        response = client.get(
            "/api/v1/admin/stats",
            headers={"Authorization": f"Bearer {_admin_token()}"},
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert "total_orgs" in data
        assert "active_sessions" in data
        assert "total_users" in data
        assert "mcp_server_count" in data


class TestAdminStatsCounts:
    def test_stats_match_seeded_data(self, client, sf):
        from src.api.auth import hash_password

        async def _seed():
            async with sf() as session:
                org_repo = OrganizationRepository(session)
                user_repo = UserRepository(session)
                session_repo = SessionRepository(session)

                # Seed 2 orgs
                org1 = await org_repo.create(
                    org_id=str(uuid.uuid4()),
                    name="Stats Org 1",
                    slug="stats-org-1",
                    plan="free",
                )
                org2 = await org_repo.create(
                    org_id=str(uuid.uuid4()),
                    name="Stats Org 2",
                    slug="stats-org-2",
                    plan="pro",
                )
                await session.commit()

                # Seed 4 users (2 per org)
                for i in range(2):
                    await user_repo.create(
                        user_id=str(uuid.uuid4()),
                        username=f"user{i}",
                        email=f"user{i}@example.com",
                        password_hash=hash_password("secret"),
                        role="user",
                        org_id=org1.id,
                    )
                for i in range(2, 4):
                    await user_repo.create(
                        user_id=str(uuid.uuid4()),
                        username=f"user{i}",
                        email=f"user{i}@example.com",
                        password_hash=hash_password("secret"),
                        role="user",
                        org_id=org2.id,
                    )
                await session.commit()

                # Seed 3 active sessions for the first user
                first_user = await user_repo.get_by_username("user0")
                assert first_user is not None
                for i in range(3):
                    await session_repo.create(
                        user_id=first_user.id,
                        name=f"Session {i}",
                    )
                await session.commit()

        asyncio.run(_seed())

        response = client.get(
            "/api/v1/admin/stats",
            headers={"Authorization": f"Bearer {_admin_token()}"},
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["total_orgs"] == 2
        assert data["total_users"] == 4
        assert data["active_sessions"] == 3


class TestAdminOrgUsageAuth:
    def test_non_admin_gets_403(self, client):
        org_id = str(uuid.uuid4())
        response = client.get(
            f"/api/v1/admin/orgs/{org_id}/usage",
            headers={"Authorization": f"Bearer {_user_token()}"},
        )
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "FORBIDDEN"


class TestAdminOrgUsage:
    def test_usage_empty_org(self, client):
        org_id = str(uuid.uuid4())
        response = client.get(
            f"/api/v1/admin/orgs/{org_id}/usage",
            headers={"Authorization": f"Bearer {_admin_token()}"},
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["org_id"] == org_id
        assert data["total_api_calls"] == 0
        assert data["total_sessions"] == 0

    def test_usage_with_records(self, client, sf):
        async def _seed():
            async with sf() as session:
                org_repo = OrganizationRepository(session)
                usage_repo = UsageRepository(session)
                org = await org_repo.create(
                    org_id=str(uuid.uuid4()),
                    name="Usage Test Org",
                    slug="usage-test",
                    plan="free",
                )
                await session.commit()

                # Seed usage records
                await usage_repo.record(
                    org_id=org.id,
                    event_type="api_call",
                    quantity=5,
                )
                await usage_repo.record(
                    org_id=org.id,
                    event_type="session_created",
                    quantity=2,
                )
                await session.commit()

        asyncio.run(_seed())

        async def _fetch_org_id():
            async with sf() as session:
                repo = OrganizationRepository(session)
                org = await repo.get_by_slug("usage-test")
                return org.id

        org_id = asyncio.run(_fetch_org_id())

        response = client.get(
            f"/api/v1/admin/orgs/{org_id}/usage",
            headers={"Authorization": f"Bearer {_admin_token()}"},
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["org_id"] == org_id
        assert data["total_api_calls"] == 5
        assert data["total_sessions"] == 2
        assert data["total_users_provisioned"] == 0

    def test_usage_date_filter(self, client, sf):
        from datetime import UTC, datetime, timedelta

        async def _seed():
            async with sf() as session:
                org_repo = OrganizationRepository(session)
                usage_repo = UsageRepository(session)
                org = await org_repo.create(
                    org_id=str(uuid.uuid4()),
                    name="Date Filter Org",
                    slug="date-filter",
                    plan="free",
                )
                await session.commit()

                # Old record
                await usage_repo.record(
                    org_id=org.id,
                    event_type="api_call",
                    quantity=1,
                    at=datetime.now(UTC) - timedelta(days=10),
                )
                # Recent record
                await usage_repo.record(
                    org_id=org.id,
                    event_type="api_call",
                    quantity=7,
                    at=datetime.now(UTC) - timedelta(days=1),
                )
                await session.commit()
                return org.id

        org_id = asyncio.run(_seed())

        from_param = (datetime.now(UTC) - timedelta(days=5)).strftime("%Y-%m-%d")
        to_param = datetime.now(UTC).strftime("%Y-%m-%d")

        response = client.get(
            f"/api/v1/admin/orgs/{org_id}/usage?from={from_param}&to={to_param}",
            headers={"Authorization": f"Bearer {_admin_token()}"},
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["total_api_calls"] == 7


class TestAdminOrgAudit:
    def test_non_admin_gets_403(self, client):
        org_id = str(uuid.uuid4())
        response = client.get(
            f"/api/v1/admin/orgs/{org_id}/audit",
            headers={"Authorization": f"Bearer {_user_token()}"},
        )
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "FORBIDDEN"

    def test_audit_empty_org(self, client):
        """Test audit endpoint returns empty list for org with no audit entries."""
        org_id = str(uuid.uuid4())
        response = client.get(
            f"/api/v1/admin/orgs/{org_id}/audit",
            headers={"Authorization": f"Bearer {_admin_token()}"},
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["entries"] == []
        assert data["total"] == 0
        assert data["org_id"] == org_id
        assert data["from_date"] is None
        assert data["to_date"] is None

    def test_audit_with_filter(self, client):
        """Test audit endpoint with filter parameters."""
        org_id = str(uuid.uuid4())
        response = client.get(
            f"/api/v1/admin/orgs/{org_id}/audit",
            params={"category": "tool_call", "limit": 10, "offset": 0},
            headers={"Authorization": f"Bearer {_admin_token()}"},
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["entries"] == []
        assert data["total"] == 0
        assert data["org_id"] == org_id
