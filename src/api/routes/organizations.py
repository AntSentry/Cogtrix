"""Organization-scoped enterprise configuration routes.

Currently exposes org-level SSO provider configuration (Enterprise Phase 1
— task 2.1.6). Configuration is stored inside the existing
``Organization.settings`` JSON blob so the API can land without a schema
migration.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import TokenData, require_admin
from src.api.db.engine import get_db
from src.api.db.repositories.organization import OrganizationRepository
from src.api.org_context import OrgContext, require_org_context
from src.api.schemas.common import APIResponse
from src.api.schemas.organization import OrgSsoConfigOut, OrgSsoConfigUpdate

log = logging.getLogger("cogtrix.api.organizations")

router = APIRouter(prefix="/orgs", tags=["Organizations"])
_VALID_PROVIDERS = frozenset({"none", "saml", "ldap", "oidc"})


def _settings_from_blob(raw: Any) -> dict[str, Any]:
    if raw in (None, ""):
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except Exception:
            log.warning("Ignoring malformed organization settings blob during SSO read.")
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def _sso_payload_from_settings(settings: dict[str, Any], org_id: str) -> OrgSsoConfigOut:
    sso = settings.get("sso")
    if not isinstance(sso, dict):
        sso = {}

    provider = sso.get("provider")
    if provider not in _VALID_PROVIDERS:
        provider = "none"

    def _subconfig(key: str) -> dict[str, Any] | None:
        value = sso.get(key)
        return value if isinstance(value, dict) else None

    return OrgSsoConfigOut(
        org_id=org_id,
        provider=provider,
        saml=_subconfig("saml") if provider == "saml" else None,
        ldap=_subconfig("ldap") if provider == "ldap" else None,
        oidc=_subconfig("oidc") if provider == "oidc" else None,
    )


def _assert_org_access(ctx: OrgContext, org_id: str) -> None:
    if ctx.org_id is not None and ctx.org_id != org_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "NOT_FOUND", "message": "Organization not found."},
        )


async def _get_org_or_404(
    org_id: str,
    ctx: OrgContext,
    repo: OrganizationRepository,
):
    org = await repo.get_by_id(org_id)
    if org is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "NOT_FOUND", "message": "Organization not found."},
        )
    _assert_org_access(ctx, org_id)
    return org


@router.get(
    "/{org_id}/sso",
    response_model=APIResponse[OrgSsoConfigOut],
    summary="Get organization SSO config",
    description=(
        "Return the org-level SSO provider configuration. "
        "This endpoint is admin-only and scoped to the caller's organization."
    ),
    responses={
        200: {"description": "SSO configuration returned."},
        401: {"description": "Not authenticated."},
        403: {"description": "Admin required (FORBIDDEN)."},
        404: {"description": "Organization not found."},
    },
)
async def get_org_sso_config(
    org_id: str,
    ctx: OrgContext = Depends(require_org_context),
    db: AsyncSession = Depends(get_db),
    _: TokenData = Depends(require_admin),
) -> APIResponse[OrgSsoConfigOut]:
    repo = OrganizationRepository(db)
    org = await _get_org_or_404(org_id, ctx, repo)
    settings = _settings_from_blob(getattr(org, "settings", None))
    return APIResponse(data=_sso_payload_from_settings(settings, org.id))


@router.put(
    "/{org_id}/sso",
    response_model=APIResponse[OrgSsoConfigOut],
    summary="Update organization SSO config",
    description=(
        "Replace the org-level SSO provider configuration. "
        "This endpoint is admin-only and scoped to the caller's organization."
    ),
    responses={
        200: {"description": "SSO configuration updated."},
        401: {"description": "Not authenticated."},
        403: {"description": "Admin required (FORBIDDEN)."},
        404: {"description": "Organization not found."},
        422: {"description": "Validation error (VALIDATION_ERROR)."},
    },
)
async def put_org_sso_config(
    org_id: str,
    body: OrgSsoConfigUpdate,
    ctx: OrgContext = Depends(require_org_context),
    db: AsyncSession = Depends(get_db),
    _: TokenData = Depends(require_admin),
) -> APIResponse[OrgSsoConfigOut]:
    repo = OrganizationRepository(db)
    org = await _get_org_or_404(org_id, ctx, repo)

    if body.provider not in _VALID_PROVIDERS:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "VALIDATION_ERROR",
                "message": "provider must be one of: none, saml, ldap, oidc.",
            },
        )

    payload_by_provider = {
        "saml": body.saml,
        "ldap": body.ldap,
        "oidc": body.oidc,
    }
    if body.provider != "none" and not isinstance(payload_by_provider[body.provider], dict):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "VALIDATION_ERROR",
                "message": f"{body.provider} configuration is required when provider is '{body.provider}'.",
            },
        )

    settings = _settings_from_blob(getattr(org, "settings", None))
    if body.provider == "none":
        settings.pop("sso", None)
    else:
        settings["sso"] = {
            "provider": body.provider,
            body.provider: payload_by_provider[body.provider],
        }

    updated = await repo.update(org.id, settings=settings or None)
    if updated is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "NOT_FOUND", "message": "Organization not found."},
        )
    await db.commit()
    return APIResponse(
        data=_sso_payload_from_settings(_settings_from_blob(updated.settings), org.id)
    )
