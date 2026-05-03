"""Regression tests for SCIM cross-organization isolation (ISSUE #578).

Tests ensure SCIM operations cannot affect users in other organizations.
"""
import uuid

import pytest
from fastapi.testclient import TestClient

from src.api.auth import hash_password
from src.api.db.models import Org, User
from src.main import app

client = TestClient(app)


def _create_user(db_session, username: str, org_id: str, email: str | None = None) -> User:
    """Helper to create a user in a specific org for testing."""
    from src.api.db.repositories.users import UserRepository

    repo = UserRepository(db_session)
    return repo.create(
        user_id=str(uuid.uuid4()),
        username=username,
        email=email or f"{username}@test.com",
        password_hash=hash_password("dummy"),
        role="user",
        org_id=org_id,
    )


class TestScimCrossOrgIsolation:
    """Regression tests for cross-org isolation in SCIM endpoints."""

    @pytest.fixture(autouse=True)
    def setup(self, db_session, token_data_factory, org_factory):
        """Create two separate organizations for testing."""
        self.org1 = org_factory(name="Org 1", org_id="org_1")
        self.org2 = org_factory(name="Org 2", org_id="org_2")

        # Create users in both orgs
        self.user1 = _create_user(db_session, "user1", self.org1.org_id, "user1@org1.test")
        self.user2 = _create_user(db_session, "user2", self.org2.org_id, "user2@org2.test")

        # Admin token for org1
        self.admin_token = token_data_factory(org_id=self.org1.org_id, admin=True)

    def test_scim_list_users_only_returns_org_users(self, auth_headers_factory):
        """Regression: SCIM list users must only return users from the caller's org."""
        headers = auth_headers_factory(token=self.admin_token)

        resp = client.get("/scim/v2/Users", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        resources = data.get("Resources", [])

        # Should only see user1 from org1
        assert len(resources) == 1
        assert resources[0]["userName"] == "user1"

    def test_scim_create_user_cannot_create_duplicate_username_in_other_org(self, auth_headers_factory, db_session):
        """Regression: SCIM create must not allow duplicate username across orgs (422 opaque error)."""
        headers = auth_headers_factory(token=self.admin_token)

        # Try to create a user with username that exists in org2
        payload = {
            "userName": "user2",
            "emails": [{"value": "different@org1.test"}],
            "active": True,
        }

        resp = client.post("/scim/v2/Users", json=payload, headers=headers)
        assert resp.status_code == 422, f"Expected 422, got {resp.status_code}: {resp.text}"
        # Error body should be opaque (same as same-org conflict)
        data = resp.json()
        assert data["detail"] == "User already exists."

    def test_scim_create_user_cannot_create_duplicate_email_in_other_org(self, auth_headers_factory):
        """Regression: SCIM create must not allow duplicate email across orgs (422 opaque error)."""
        headers = auth_headers_factory(token=self.admin_token)

        # Try to create a user with email that exists in org2
        payload = {
            "userName": "newuser1",
            "emails": [{"value": "user2@org2.test"}],
            "active": True,
        }

        resp = client.post("/scim/v2/Users", json=payload, headers=headers)
        assert resp.status_code == 422, f"Expected 422, got {resp.status_code}: {resp.text}"
        data = resp.json()
        assert data["detail"] == "User already exists."

    def test_scim_get_user_only_returns_org_user(self, auth_headers_factory):
        """Regression: SCIM get user must only return users from the caller's org."""
        headers = auth_headers_factory(token=self.admin_token)

        # Try to get user from org2 (should return 404, not expose existence)
        resp = client.get(f"/scim/v2/Users/{self.user2.id}", headers=headers)
        assert resp.status_code == 404, f"Expected 404, got {resp.status_code}: {resp.text}"

    def test_scim_get_user_returns_org_user(self, auth_headers_factory):
        """Regression: SCIM get user should work for valid user in caller's org."""
        headers = auth_headers_factory(token=self.admin_token)

        resp = client.get(f"/scim/v2/Users/{self.user1.id}", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["userName"] == "user1"

    def test_scim_put_user_only_modifies_org_user(self, auth_headers_factory):
        """Regression: SCIM put must only modify users from the caller's org."""
        headers = auth_headers_factory(token=self.admin_token)

        # Try to modify user from org2 (should return 404, not expose existence)
        payload = {
            "userName": "user2_modified",
            "emails": [{"value": "modified@org2.test"}],
            "active": False,
        }
        resp = client.put(f"/scim/v2/Users/{self.user2.id}", json=payload, headers=headers)
        assert resp.status_code == 404, f"Expected 404, got {resp.status_code}: {resp.text}"

    def test_scim_patch_user_only_modifies_org_user(self, auth_headers_factory):
        """Regression: SCIM patch must only modify users from the caller's org."""
        headers = auth_headers_factory(token=self.admin_token)

        # Try to modify user from org2 (should return 404, not expose existence)
        payload = {
            "Operations": [{"op": "replace", "path": "userName", "value": "user2_modified"}],
        }
        resp = client.patch(f"/scim/v2/Users/{self.user2.id}", json=payload, headers=headers)
        assert resp.status_code == 404, f"Expected 404, got {resp.status_code}: {resp.text}"

    def test_scim_delete_user_only_deletes_org_user(self, auth_headers_factory):
        """Regression: SCIM delete must only delete users from the caller's org."""
        headers = auth_headers_factory(token=self.admin_token)

        # Try to delete user from org2 (should return 404, not expose existence)
        resp = client.delete(f"/scim/v2/Users/{self.user2.id}", headers=headers)
        assert resp.status_code == 404, f"Expected 404, got {resp.status_code}: {resp.text}"
        assert resp.status_code != 204, "Should not succeed in deleting other org's user"

    def test_scim_create_user_can_create_in_own_org(self, auth_headers_factory):
        """Regression: SCIM create should work normally for org-local operations."""
        headers = auth_headers_factory(token=self.admin_token)

        payload = {
            "userName": "newuser",
            "emails": [{"value": "newuser@org1.test"}],
            "active": True,
        }

        resp = client.post("/scim/v2/Users", json=payload, headers=headers)
        assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
        data = resp.json()
        assert data["userName"] == "newuser"

    def test_scim_create_user_fails_on_same_org_duplicate(self, auth_headers_factory):
        """Regression: SCIM create should fail on same-org duplicate with 409."""
        headers = auth_headers_factory(token=self.admin_token)

        # Try to create user with existing username in same org
        payload = {
            "userName": "user1",
            "emails": [{"value": "different@org1.test"}],
            "active": True,
        }

        resp = client.post("/scim/v2/Users", json=payload, headers=headers)
        assert resp.status_code == 409, f"Expected 409, got {resp.status_code}: {resp.text}"
        data = resp.json()
        assert data["detail"] == "User already exists."
