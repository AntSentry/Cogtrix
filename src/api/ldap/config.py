"""LDAP/AD directory sync configuration (Enterprise Phase 1 — task 1.2.3).

Requires the ``[ldap]`` optional extra::

    pip install cogtrix[ldap]

No system packages required — ``ldap3`` is a pure-Python implementation.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field

log = logging.getLogger("cogtrix.api.ldap")

_lock = threading.Lock()
_ldap_config: LDAPConfig | None = None


@dataclass
class LDAPConfig:
    """Configuration for LDAP/Active Directory user synchronisation.

    Attributes:
        server_url:     LDAP server URL, e.g. ``ldaps://ldap.example.com:636``
                        or ``ldap://192.168.1.10:389``.
        bind_dn:        Bind distinguished name for the service account,
                        e.g. ``cn=svc-cogtrix,ou=service,dc=example,dc=com``.
        bind_password:  Password for the bind account.
        search_base:    Base DN for user searches,
                        e.g. ``ou=users,dc=example,dc=com``.
        search_filter:  LDAP filter for selecting sync targets.
                        Default: ``(objectClass=person)``.
        attribute_map:  Maps LDAP attribute names → Cogtrix field names.
                        Required keys: ``username``, ``email``.
                        Optional: ``display_name``.
        use_ssl:        Enforce TLS/SSL (recommended for production).
        ldap_tls_skip_verify: Disable certificate verification for local/dev
                              LDAP servers only.
        org_id:         Cogtrix org that synced users are assigned to.
        default_role:   Role assigned to provisioned users.
        page_size:      Number of results per LDAP paged-results request.
    """

    server_url: str
    bind_dn: str
    bind_password: str
    search_base: str
    search_filter: str = field(default="(objectClass=person)")
    attribute_map: dict[str, str] = field(
        default_factory=lambda: {
            "username": "sAMAccountName",
            "email": "mail",
            "display_name": "displayName",
        }
    )
    use_ssl: bool = field(default=True)
    ldap_tls_skip_verify: bool = field(default=False)
    org_id: str | None = field(default=None)
    default_role: str = field(default="user")
    page_size: int = field(default=200)
    group_role_map: dict[str, str] = field(default_factory=dict)
    group_role_default: str | None = field(default=None)


def configure_ldap(config: LDAPConfig) -> None:
    """Register the LDAP configuration. Thread-safe; replaces any prior config."""
    global _ldap_config
    with _lock:
        _ldap_config = config
    log.info("LDAP configured: server=%s base=%s", config.server_url, config.search_base)


def get_ldap_config() -> LDAPConfig | None:
    """Return the active LDAP configuration, or ``None`` if not configured."""
    with _lock:
        return _ldap_config


def is_ldap_configured() -> bool:
    """Return True when an LDAP configuration has been registered."""
    with _lock:
        return _ldap_config is not None
