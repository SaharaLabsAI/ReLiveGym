"""The gate's CA and leaf certificates.

Validity is a fixed window in both modes: clients under the shim validate on
the virtual clock, static ones on the wall clock, and the gate cannot tell
which kind connects.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

NOT_BEFORE = datetime(2000, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
NOT_AFTER = datetime(2049, 12, 31, 23, 59, 59, tzinfo=timezone.utc)   # below 2050: stays UTCTime in DER
CA_SUBJECT = "Local Root CA"


def write_atomic(path: Path, data: bytes, mode: int) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        os.write(fd, data)
        os.fchmod(fd, mode)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _key_usage(**on: bool) -> x509.KeyUsage:
    names = ("digital_signature", "content_commitment", "key_encipherment", "data_encipherment", "key_agreement",
             "key_cert_sign", "crl_sign", "encipher_only", "decipher_only")
    return x509.KeyUsage(**{n: bool(on.get(n, False)) for n in names})


@dataclass
class CA:
    key: ec.EllipticCurvePrivateKey
    cert: x509.Certificate

    @property
    def cert_pem(self) -> bytes:
        return self.cert.public_bytes(serialization.Encoding.PEM)

    def mint_leaf(self, host: str, leaf_key: ec.EllipticCurvePrivateKey) -> bytes:
        """PEM chain (leaf + CA) for one normalised host name, signed for ``leaf_key``."""
        attrs = [x509.NameAttribute(NameOID.COMMON_NAME, host)] if len(host) <= 64 else []
        ski = self.cert.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value
        cert = (
            x509.CertificateBuilder()
            .subject_name(x509.Name(attrs))
            .issuer_name(self.cert.subject)
            .public_key(leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(NOT_BEFORE)
            .not_valid_after(NOT_AFTER)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(_key_usage(digital_signature=True), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=not attrs)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ski), critical=False)
            .sign(self.key, hashes.SHA256())
        )
        return cert.public_bytes(serialization.Encoding.PEM) + self.cert_pem


def new_leaf_key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def key_pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def _create() -> CA:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, CA_SUBJECT)])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(NOT_BEFORE)
        .not_valid_after(NOT_AFTER)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(_key_usage(key_cert_sign=True, crl_sign=True), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    return CA(key, cert)


def ensure(ca_dir: str | os.PathLike) -> CA:
    """Load the CA under ``ca_dir``, creating it first when ``ca.key`` is absent."""
    d = Path(ca_dir)
    d.mkdir(parents=True, exist_ok=True)
    key_path, crt_path = d / "ca.key", d / "ca.crt"
    if not key_path.exists():
        ca = _create()
        write_atomic(crt_path, ca.cert_pem, 0o644)      # the key goes last: its presence means "complete"
        write_atomic(key_path, key_pem(ca.key), 0o600)
        return ca
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    cert = x509.load_pem_x509_certificate(crt_path.read_bytes())
    if not isinstance(key, ec.EllipticCurvePrivateKey) or key.public_key() != cert.public_key():
        raise ValueError(f"{d}: ca.key and ca.crt do not belong together")
    return CA(key, cert)


def write_trust(trust_dir: str | os.PathLike, ca: CA, agent_ip: str) -> None:
    """The boot inputs of the agent container: ``ca.crt`` and ``nameserver`` (temp file plus rename)."""
    d = Path(trust_dir)
    d.mkdir(parents=True, exist_ok=True)
    write_atomic(d / "ca.crt", ca.cert_pem, 0o644)
    write_atomic(d / "nameserver", f"{agent_ip}\n".encode(), 0o644)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2 or argv[0] != "init":
        print("usage: python -m rgym.gate.ca init <dir>", file=sys.stderr)
        return 2
    ensure(argv[1])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
