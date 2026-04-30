"""Shared rate-limit configuration for the Cogtrix API."""

from __future__ import annotations

import ipaddress
import logging
import threading
from collections.abc import Iterable
from typing import Any

from fastapi import Request
from slowapi import Limiter
from slowapi.util import get_remote_address

log = logging.getLogger("cogtrix.api.rate_limit")

_lock = threading.Lock()
_trusted_proxy_networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()


def _parse_trusted_proxy_cidrs(
    raw: str | Iterable[str] | None,
) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    if raw is None:
        return ()

    if isinstance(raw, str):
        values = [value.strip() for value in raw.split(",")]
    else:
        values = [str(value).strip() for value in raw]

    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for value in values:
        if not value:
            continue
        try:
            networks.append(ipaddress.ip_network(value, strict=False))
        except ValueError as exc:
            raise ValueError(f"Invalid trusted proxy CIDR: {value}") from exc
    return tuple(networks)


def configure_trusted_proxy_cidrs(raw: str | Iterable[str] | None) -> None:
    """Configure the CIDR allowlist for trusted reverse proxies."""
    networks = _parse_trusted_proxy_cidrs(raw)
    with _lock:
        global _trusted_proxy_networks
        _trusted_proxy_networks = networks

    if networks:
        log.info("Trusted proxy allowlist configured with %d network(s)", len(networks))
    else:
        log.info("Trusted proxy allowlist disabled")


def _is_trusted_proxy(remote_addr: str, networks: tuple[Any, ...]) -> bool:
    try:
        address = ipaddress.ip_address(remote_addr)
    except ValueError:
        return False
    return any(address in network for network in networks)


def rate_limit_key(request: Request) -> str:
    """Return the client key used by SlowAPI.

    When the request originates from a trusted reverse proxy, the first
    address in ``X-Forwarded-For`` is used. Otherwise we fall back to the
    socket peer address.
    """
    remote_addr = get_remote_address(request)

    with _lock:
        networks = _trusted_proxy_networks

    if networks and _is_trusted_proxy(remote_addr, networks):
        forwarded_for = request.headers.get("x-forwarded-for", "")
        if forwarded_for:
            client_addr = forwarded_for.split(",", 1)[0].strip()
            if client_addr:
                return client_addr

    return remote_addr


limiter = Limiter(key_func=rate_limit_key, default_limits=["120/minute"])
