"""Tests for LDAP/AD user sync — cross-org isolation (Enterprise Phase 1 — task 1.2.3).

Coverage:
  - sync_users provisions a new user and assigns it to LDAPConfig.org_id.
  - sync_users updates the email when an existing username has a different email.
  - sync_users reassigns a user to the configured org when the user is in a
    different org (documents the current cross-org reassignment contract).
  - sync_users with no org_id falls back to the default org.
  - sync_users returns an LDAPSyncResult with correct added/updated counts.
  - _fetch_ldap_users raises ImportError with an actionable message when ldap3
    is not installed.
  - LDAPSyncResult.total_processed and .success properties.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from unittest.mock import AsyncMock, _patch, patch  # type: ignore[attr-defined]

import pytest

os.environ.setdefault("COGTRIX_JWT_SECRET", "testsecret_mustbe32chars_minimum00")
os.environ.setdefault("COGTRIX_DB_URL", "sqlite+aiosqlite:///:memory:")

pytest.importorskip("fastapi")

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from src.api.db.engine import Base  # noqa: E402
from src.api.db.repositories.organization import OrganizationRepository  # noqa: E402
from src.api.db.repositories.users import UserRepository  # noqa: E402
from src.api.ldap.config import LDAPConfig  # noqa: E402
from src.api.ldap.sync import LDAPSyncResult, _fetch_ldap_users, sync_users  # noqa: E402

# ---------------------------------------------------------------------------
# Infrastructure helpers
# ---------------------------------------------------------------------------


def _make_engine():
    return create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )


def _uid() -> str:
    return str(uuid.uuid4())


def _make_ldap_config(org_id: str | None = None) -> LDAPConfig:
    return LDAPConfig(
        server_url="ldap://ldap.example.com:389",
        bind_dn="cn=svc,dc=example,dc=com",
        bind_password="secret",
        search_base="ou=users,dc=example,dc=com",
        org_id=org_id,
        use_ssl=False,
    )


@pytest.fixture()
def engine():
    eng = _make_engine()

    async def _setup():
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    asyncio.run(_setup())
    yield eng
    asyncio.run(eng.dispose())


@pytest.fixture()
def sf(engine):
    return async_sessionmaker(engine, expire_on_commit=False)


# ---------------------------------------------------------------------------
# LDAPSyncResult unit tests (no I/O)
# ---------------------------------------------------------------------------


class TestLDAPSyncResult:
    def test_total_processed_sums_all_buckets(self):
        result = LDAPSyncResult(added=3, updated=2, skipped=1)
        assert result.total_processed == 6

    def test_success_true_when_no_errors(self):
        result = LDAPSyncResult(added=1)
        assert result.success is True

    def test_success_false_when_errors_present(self):
        result = LDAPSyncResult(errors=["something went wrong"])
        assert result.success is False

    def test_empty_result_is_successful(self):
        result = LDAPSyncResult()
        assert result.total_processed == 0
        assert result.success is True


# ---------------------------------------------------------------------------
# _fetch_ldap_users — ImportError path (no ldap3 installed)
# ---------------------------------------------------------------------------


class TestFetchLDAPUsersImportError:
    def test_raises_import_error_with_actionable_message(self, monkeypatch):
        """_fetch_ldap_users must raise ImportError when ldap3 is absent."""
        import builtins

        real_import = builtins.__import__

        def _block_ldap3(name, *args, **kwargs):
            if name == "ldap3" or name.startswith("ldap3."):
                raise ImportError("No module named 'ldap3'")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", _block_ldap3)

        config = _make_ldap_config()
        with pytest.raises(ImportError, match="cogtrix\\[ldap\\]"):
            _fetch_ldap_users(config)


# ---------------------------------------------------------------------------
# sync_users — uses mocked _fetch_ldap_users to avoid network I/O
# ---------------------------------------------------------------------------


def _patch_fetch(entries: list[dict]) -> _patch[AsyncMock]:
    """Return a patch context manager that replaces asyncio.to_thread with
    a coroutine that immediately returns *entries*.

    sync_users imports asyncio inside the function body, so we patch via
    the top-level asyncio module rather than the sync module's attribute.
    """
    mock = AsyncMock(return_value=entries)
    return patch("asyncio.to_thread", mock)


class TestSyncUsersNew:
    """sync_users provisions new users from LDAP entries."""

    def test_new_user_added_to_configured_org(self, sf):
        async def _run():
            async with sf() as session:
                org_repo = OrganizationRepository(session)
                org_id = _uid()
                await org_repo.create(org_id=org_id, name="LDAP Org", slug="ldap-org")
                await session.commit()

                entries = [{"username": "ldapuser1", "email": "ldapuser1@example.com"}]
                config = _make_ldap_config(org_id=org_id)

                with _patch_fetch(entries):
                    result = await sync_users(config, session)

                assert result.added == 1
                assert result.updated == 0
                assert result.success is True

                user_repo = UserRepository(session)
                user = await user_repo.get_by_username("ldapuser1")
                assert user is not None
                assert user.org_id == org_id

        asyncio.run(_run())

    def test_new_user_without_org_uses_default_org(self, sf):
        async def _run():
            async with sf() as session:
                entries = [{"username": "ldapdefault", "email": "ldapdefault@example.com"}]
                config = _make_ldap_config(org_id=None)

                with _patch_fetch(entries):
                    result = await sync_users(config, session)

                assert result.added == 1
                user_repo = UserRepository(session)
                user = await user_repo.get_by_username("ldapdefault")
                assert user is not None
                assert user.org_id is not None

        asyncio.run(_run())

    def test_multiple_entries_all_added(self, sf):
        async def _run():
            async with sf() as session:
                org_repo = OrganizationRepository(session)
                org_id = _uid()
                await org_repo.create(org_id=org_id, name="LDAP Multi", slug="ldap-multi")
                await session.commit()

                entries = [
                    {"username": "multi1", "email": "multi1@example.com"},
                    {"username": "multi2", "email": "multi2@example.com"},
                    {"username": "multi3", "email": "multi3@example.com"},
                ]
                config = _make_ldap_config(org_id=org_id)

                with _patch_fetch(entries):
                    result = await sync_users(config, session)

                assert result.added == 3
                assert result.success is True

        asyncio.run(_run())


class TestSyncUsersExisting:
    """sync_users update behaviour for users that already exist."""

    def test_existing_user_email_updated(self, sf):
        async def _run():
            async with sf() as session:
                org_repo = OrganizationRepository(session)
                user_repo = UserRepository(session)

                org_id = _uid()
                await org_repo.create(org_id=org_id, name="LDAP Update", slug="ldap-update")
                await session.commit()

                from src.api.auth import hash_password

                await user_repo.create(
                    user_id=_uid(),
                    username="ldapupdate",
                    email="old@example.com",
                    password_hash=hash_password("irrelevant"),
                    role="user",
                    org_id=org_id,
                )
                await session.commit()

                entries = [{"username": "ldapupdate", "email": "new@example.com"}]
                config = _make_ldap_config(org_id=org_id)

                with _patch_fetch(entries):
                    result = await sync_users(config, session)

                assert result.updated == 1
                assert result.added == 0

                user = await user_repo.get_by_username("ldapupdate")
                assert user is not None
                assert user.email == "new@example.com"

        asyncio.run(_run())

    def test_existing_user_same_email_counted_as_updated(self, sf):
        """User exists with the same email — still counted as updated (no-op mutation path)."""

        async def _run():
            async with sf() as session:
                org_repo = OrganizationRepository(session)
                user_repo = UserRepository(session)

                org_id = _uid()
                await org_repo.create(org_id=org_id, name="LDAP NoOp", slug="ldap-noop")
                await session.commit()

                from src.api.auth import hash_password

                await user_repo.create(
                    user_id=_uid(),
                    username="ldapnoop",
                    email="same@example.com",
                    password_hash=hash_password("irrelevant"),
                    role="user",
                    org_id=org_id,
                )
                await session.commit()

                entries = [{"username": "ldapnoop", "email": "same@example.com"}]
                config = _make_ldap_config(org_id=org_id)

                with _patch_fetch(entries):
                    result = await sync_users(config, session)

                assert result.updated == 1
                assert result.added == 0
                assert result.success is True

        asyncio.run(_run())

    def test_existing_user_different_org_triggers_reassignment(self, sf):
        """Cross-org reassignment: existing user in org A is re-assigned to org B.

        Documents the current contract.  If future hardening prevents silent
        cross-org reassignment, this test must be updated accordingly.
        """

        async def _run():
            async with sf() as session:
                org_repo = OrganizationRepository(session)
                user_repo = UserRepository(session)

                org_a_id = _uid()
                org_b_id = _uid()
                await org_repo.create(org_id=org_a_id, name="LDAP OrgA", slug="ldap-org-a")
                await org_repo.create(org_id=org_b_id, name="LDAP OrgB", slug="ldap-org-b")
                await session.commit()

                from src.api.auth import hash_password

                await user_repo.create(
                    user_id=_uid(),
                    username="ldapcrossorg",
                    email="ldapcross@example.com",
                    password_hash=hash_password("irrelevant"),
                    role="user",
                    org_id=org_a_id,
                )
                await session.commit()

                entries = [{"username": "ldapcrossorg", "email": "ldapcross@example.com"}]
                config = _make_ldap_config(org_id=org_b_id)

                with _patch_fetch(entries):
                    result = await sync_users(config, session)

                # Entry is processed — counted as updated.
                assert result.updated == 1
                assert result.success is True

                user = await user_repo.get_by_username("ldapcrossorg")
                assert user is not None
                # Contract: current code reassigns the user to org B.
                assert user.org_id == org_b_id

        asyncio.run(_run())


class TestSyncUsersFetchError:
    """sync_users gracefully handles LDAP fetch failures."""

    def test_fetch_exception_recorded_in_errors(self, sf):
        async def _run():
            async with sf() as session:
                config = _make_ldap_config()

                exc = RuntimeError("LDAP connection refused")
                with patch(
                    "asyncio.to_thread",
                    AsyncMock(side_effect=exc),
                ):
                    result = await sync_users(config, session)

                assert result.added == 0
                assert len(result.errors) == 1
                assert "LDAP fetch error" in result.errors[0]
                assert result.success is False

        asyncio.run(_run())
