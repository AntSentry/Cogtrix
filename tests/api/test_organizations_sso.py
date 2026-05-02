"""Tests for org-level SSO configuration routes."""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest

pytest.importorskip("fastapi")

from src.api.auth import create_access_token, hash_password  # noqa: E402
from src.api.db.repositories.organization import OrganizationRepository  # noqa: E402
from src.api.db.repositories.users import UserRepository  # noqa: E402


def _admin_headers(user_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(user_id=user_id, role='admin')}"}


async def _seed_org_admin(factory, *, org_name: str, slug: str) -> tuple[str, str]:
    org_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    async with factory() as db:
        org_repo = OrganizationRepository(db)
        user_repo = UserRepository(db)
        org = await org_repo.create(org_id=org_id, name=org_name, slug=slug, plan="enterprise")
        await user_repo.create(
            user_id=user_id,
            username=f"{slug}-admin",
            email=f"{slug}-admin@example.com",
            password_hash=hash_password("password123"),
            role="admin",
            org_id=org.id,
        )
        await db.commit()
    return org_id, user_id


def _get_factory(client):
    return client.app.state.test_session_factory


class TestOrgSsoConfigRoutes:
    def test_get_returns_none_when_config_missing(self, client):
        async def _run():
            factory = _get_factory(client)
            org_id, user_id = await _seed_org_admin(factory, org_name="Acme Org", slug="acme-org")

            response = client.get(
                f"/api/v1/orgs/{org_id}/sso",
                headers=_admin_headers(user_id),
            )
            assert response.status_code == 200
            data = response.json()["data"]
            assert data["org_id"] == org_id
            assert data["provider"] == "none"
            assert data["saml"] is None
            assert data["ldap"] is None
            assert data["oidc"] is None

        asyncio.run(_run())

    def test_put_updates_saml_config_in_org_settings(self, client):
        async def _run():
            factory = _get_factory(client)
            org_id, user_id = await _seed_org_admin(factory, org_name="SAML Org", slug="saml-org")

            payload = {
                "provider": "saml",
                "saml": {
                    "sp_entity_id": "https://sp.example.com/metadata",
                    "sp_acs_url": "https://sp.example.com/saml/acs",
                    "idp": {
                        "entity_id": "https://idp.example.com/entity",
                        "sso_url": "https://idp.example.com/sso",
                        "certificate": "CERTDATA",
                    },
                },
            }
            response = client.put(
                f"/api/v1/orgs/{org_id}/sso",
                headers=_admin_headers(user_id),
                json=payload,
            )
            assert response.status_code == 200
            data = response.json()["data"]
            assert data["org_id"] == org_id
            assert data["provider"] == "saml"
            assert data["saml"] == payload["saml"]

            async with factory() as db:
                org_repo = OrganizationRepository(db)
                org = await org_repo.get_by_id(org_id)
                assert org is not None
                assert json.loads(org.settings)["sso"] == payload

        asyncio.run(_run())

    def test_put_clears_existing_config_when_provider_none(self, client):
        async def _run():
            factory = _get_factory(client)
            org_id, user_id = await _seed_org_admin(factory, org_name="Clear Org", slug="clear-org")

            async with factory() as db:
                org_repo = OrganizationRepository(db)
                await org_repo.update(
                    org_id,
                    settings={
                        "sso": {
                            "provider": "ldap",
                            "ldap": {"server_url": "ldaps://ldap.example.com:636"},
                        },
                        "feature_flags": {"beta": True},
                    },
                )
                await db.commit()

            response = client.put(
                f"/api/v1/orgs/{org_id}/sso",
                headers=_admin_headers(user_id),
                json={"provider": "none"},
            )
            assert response.status_code == 200
            data = response.json()["data"]
            assert data["provider"] == "none"
            assert data["saml"] is None
            assert data["ldap"] is None
            assert data["oidc"] is None

            async with factory() as db:
                org_repo = OrganizationRepository(db)
                org = await org_repo.get_by_id(org_id)
                assert org is not None
                settings = json.loads(org.settings)
                assert settings["feature_flags"] == {"beta": True}
                assert "sso" not in settings

        asyncio.run(_run())

    def test_put_rejects_cross_org_access(self, client):
        async def _run():
            factory = _get_factory(client)
            org_a_id, user_id = await _seed_org_admin(factory, org_name="Org A", slug="org-a")
            org_b_id, _ = await _seed_org_admin(factory, org_name="Org B", slug="org-b")

            response = client.put(
                f"/api/v1/orgs/{org_b_id}/sso",
                headers=_admin_headers(user_id),
                json={"provider": "none"},
            )
            assert response.status_code == 404
            assert response.json()["error"]["code"] == "NOT_FOUND"

        asyncio.run(_run())

    def test_put_requires_provider_specific_payload(self, client):
        async def _run():
            factory = _get_factory(client)
            org_id, user_id = await _seed_org_admin(factory, org_name="LDAP Org", slug="ldap-org")

            response = client.put(
                f"/api/v1/orgs/{org_id}/sso",
                headers=_admin_headers(user_id),
                json={"provider": "ldap"},
            )
            assert response.status_code == 422
            assert response.json()["error"]["code"] == "VALIDATION_ERROR"

        asyncio.run(_run())
