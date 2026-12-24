"""Point certifi at the system trust store.

Some Python clients pass ``certifi.where()`` explicitly or turn off
``requests``' environment settings (CCXT: ``session.trust_env = False``), so
``SSL_CERT_FILE`` and ``REQUESTS_CA_BUNDLE`` never reach them and they trust
only certifi's bundled roots. This module, imported by the system
interpreter's ``sitecustomize``, makes every later ``import certifi`` return the
system bundle instead. Virtual environments built from the system interpreter
inherit it, because the system standard library stays on their ``sys.path``.

It is the arrangement any host behind a TLS-inspecting proxy needs, present
in both modes.
"""
import importlib.abc
import importlib.util
import sys

BUNDLE = "/etc/ssl/certs/ca-certificates.crt"


class _CertifiFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name != "certifi":
            return None
        sys.meta_path.remove(self)                  # find the real module without recursing into ourselves
        try:
            spec = importlib.util.find_spec(name)
        finally:
            sys.meta_path.insert(0, self)
        if spec is None or spec.loader is None or not hasattr(spec.loader, "exec_module"):
            return spec
        real = spec.loader.exec_module

        def exec_module(module, _real=real):
            _real(module)
            module.where = lambda: BUNDLE
            module.contents = lambda: open(BUNDLE, encoding="ascii").read()

        spec.loader.exec_module = exec_module
        return spec


if not any(isinstance(f, _CertifiFinder) for f in sys.meta_path):
    sys.meta_path.insert(0, _CertifiFinder())
