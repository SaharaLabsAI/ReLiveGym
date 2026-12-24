"""World-leg address policy: the gate's egress reaches public addresses only.

An environment's request names a host; the gate resolves it. A name that
resolves to a loopback, private, link-local (the cloud metadata address
169.254.169.254 included), reserved, multicast or unspecified address is
refused, so pass-through can never be turned into a path to the host's own
network. IP literals never reach this resolver: the egress refuses them.
"""
from __future__ import annotations

import ipaddress
import socket
from typing import Any

from aiohttp.abc import AbstractResolver
from aiohttp.resolver import DefaultResolver


def is_public(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                                 or ip.is_multicast or ip.is_unspecified)


class NonPublicAddress(OSError):
    """Every address of the name is non-public."""


class PublicResolver(AbstractResolver):
    """Wraps a resolver and drops non-public answers; none left -> NonPublicAddress."""

    def __init__(self, inner: AbstractResolver | None = None) -> None:
        self._inner = inner

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[dict[str, Any]]:
        if self._inner is None:
            self._inner = DefaultResolver()
        infos = await self._inner.resolve(host, port, family)
        kept = [i for i in infos if is_public(i["host"])]
        if not kept:
            raise NonPublicAddress(f"{host} resolves only to non-public addresses")
        return kept

    async def close(self) -> None:
        if self._inner is not None:
            await self._inner.close()
