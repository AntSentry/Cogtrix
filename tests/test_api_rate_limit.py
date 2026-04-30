"""Rate-limit helper tests for the Cogtrix API."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.api.rate_limit import configure_trusted_proxy_cidrs, rate_limit_key


@pytest.fixture(autouse=True)
def reset_trusted_proxy_allowlist() -> None:
    configure_trusted_proxy_cidrs(None)
    yield
    configure_trusted_proxy_cidrs(None)


def _request(remote_addr: str, forwarded_for: str | None = None) -> SimpleNamespace:
    headers: dict[str, str] = {}
    if forwarded_for is not None:
        headers["x-forwarded-for"] = forwarded_for
    return SimpleNamespace(client=SimpleNamespace(host=remote_addr), headers=headers)


def test_trusted_proxy_uses_forwarded_for_first_ip() -> None:
    configure_trusted_proxy_cidrs("10.0.0.0/8, 192.168.0.0/16")

    request = _request("10.1.2.3", "203.0.113.9, 10.1.2.3")

    assert rate_limit_key(request) == "203.0.113.9"


def test_untrusted_peer_ignores_forwarded_for_header() -> None:
    configure_trusted_proxy_cidrs("10.0.0.0/8")

    request = _request("198.51.100.7", "203.0.113.9, 10.1.2.3")

    assert rate_limit_key(request) == "198.51.100.7"


def test_invalid_trusted_proxy_cidr_is_rejected() -> None:
    with pytest.raises(ValueError, match="Invalid trusted proxy CIDR"):
        configure_trusted_proxy_cidrs("not-a-cidr")
