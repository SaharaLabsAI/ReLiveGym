"""TLS server contexts: one default context whose SNI callback swaps in a per-host context.

Every name ``RouteTable.match`` resolves is accepted, so an
unclaimed name reaches the default environment; only IP literals and single labels are refused."""
from __future__ import annotations

import hashlib
import os
import ssl
from collections import OrderedDict
from pathlib import Path
from typing import Callable

from .ca import CA, key_pem, new_leaf_key, write_atomic
from .routes import RouteTable, norm

MAX_CONTEXTS = 1024
OnRefused = Callable[[str | None, str], None]       # (host, reason)


def _server_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.set_alpn_protocols(["http/1.1"])
    ctx.options |= ssl.OP_NO_TICKET
    ctx.num_tickets = 0             # resumption must never depend on a ticket age from a jumped client clock
    return ctx


def install_alert_flush() -> bool:
    """Make asyncio send the pending TLS alert when one of our server handshakes fails.

    asyncio's ``SSLProtocol`` (3.12) force-closes the socket on a failed handshake without
    writing what OpenSSL left in the outgoing BIO, so the alert chosen by the SNI callback
    never reaches the client. The wrapper flushes that BIO first; it acts only on contexts
    marked ``rgym_flush_alert`` (the gate's listener), never on upstream connections.
    Returns False (and changes nothing) if asyncio's internals do not look as expected.
    """
    from asyncio import sslproto
    cls = sslproto.SSLProtocol
    if getattr(cls, "_rgym_alert_flush", False):
        return True
    orig = getattr(cls, "_on_handshake_complete", None)
    if orig is None or not hasattr(cls, "_process_outgoing"):
        return False

    def _on_handshake_complete(self, handshake_exc):
        if handshake_exc is not None and getattr(getattr(self, "_sslcontext", None), "rgym_flush_alert", False):
            try:
                self._process_outgoing()
            except Exception:
                pass
        return orig(self, handshake_exc)

    cls._on_handshake_complete = _on_handshake_complete
    cls._rgym_alert_flush = True
    return True


class SniContexts:
    """Mints leaves lazily inside the (synchronous) SNI callback and caches the contexts."""

    def __init__(self, ca: CA, leaf_dir: str | os.PathLike, table: RouteTable, on_refused: OnRefused) -> None:
        self._ca = ca
        self._table = table
        self._on_refused = on_refused
        self._dir = Path(leaf_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self._dir, 0o700)
        self._leaf_key = new_leaf_key()               # one shared leaf key per gate start; never the CA key
        self._key_path = self._dir / "leaf.key"
        write_atomic(self._key_path, key_pem(self._leaf_key), 0o600)
        self._cache: OrderedDict[str, ssl.SSLContext] = OrderedDict()
        self.default = _server_context()
        self.default.sni_callback = self._on_sni
        self.default.rgym_flush_alert = install_alert_flush()

    def context_for(self, host: str) -> ssl.SSLContext:
        ctx = self._cache.get(host)
        if ctx is not None:
            self._cache.move_to_end(host)
            return ctx
        chain = self._dir / (hashlib.sha256(host.encode()).hexdigest()[:32] + ".pem")
        write_atomic(chain, self._ca.mint_leaf(host, self._leaf_key), 0o600)
        ctx = _server_context()
        ctx.load_cert_chain(str(chain), str(self._key_path))
        ctx.rgym_host = host                            # read back by the HTTP handler (Host vs SNI)
        self._cache[host] = ctx
        if len(self._cache) > MAX_CONTEXTS:
            old, _ = self._cache.popitem(last=False)
            try:
                os.unlink(self._dir / (hashlib.sha256(old.encode()).hexdigest()[:32] + ".pem"))
            except OSError:
                pass
        return ctx

    def _on_sni(self, sslobj, server_name, _ctx):
        if server_name is None:
            self._on_refused(None, "no_sni")
            return ssl.ALERT_DESCRIPTION_HANDSHAKE_FAILURE
        host = norm(server_name)
        if self._table.match(host) is None:
            self._on_refused(host, "unroutable")
            return ssl.ALERT_DESCRIPTION_UNRECOGNIZED_NAME
        try:
            sslobj.context = self.context_for(host)
        except Exception:                             # a name no certificate can carry
            self._on_refused(host, "unroutable")
            return ssl.ALERT_DESCRIPTION_UNRECOGNIZED_NAME
        return None


def sni_of(transport) -> tuple[bool, str | None]:
    """``(is_tls, normalised SNI)`` of an agent-facing connection."""
    obj = transport.get_extra_info("ssl_object") if transport is not None else None
    if obj is None:
        return False, None
    return True, getattr(obj.context, "rgym_host", None)
