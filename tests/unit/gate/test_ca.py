import os
import stat
from datetime import datetime, timezone

from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from cryptography.x509.verification import PolicyBuilder, Store

from rgym.gate import ca as ca_mod


def test_ca_structure_and_reuse(tmp_path):
    d = tmp_path / "ca"
    assert ca_mod.main(["init", str(d)]) == 0
    ca = ca_mod.ensure(d)
    c = ca.cert
    assert c.subject.rfc4514_string() == "CN=Local Root CA" and c.issuer == c.subject
    assert isinstance(c.public_key(), ec.EllipticCurvePublicKey) and c.public_key().curve.name == "secp256r1"
    bc = c.extensions.get_extension_for_class(x509.BasicConstraints)
    assert bc.critical and bc.value.ca and bc.value.path_length == 0
    ku = c.extensions.get_extension_for_class(x509.KeyUsage)
    assert ku.critical and ku.value.key_cert_sign and ku.value.crl_sign and not ku.value.digital_signature
    c.extensions.get_extension_for_class(x509.SubjectKeyIdentifier)
    assert (c.not_valid_before_utc, c.not_valid_after_utc) == (ca_mod.NOT_BEFORE, ca_mod.NOT_AFTER)
    assert stat.S_IMODE(os.stat(d / "ca.key").st_mode) == 0o600
    assert stat.S_IMODE(os.stat(d / "ca.crt").st_mode) == 0o644
    assert ca_mod.ensure(d).cert == c                 # a restarted gate keeps the same CA

    ca_mod.write_trust(tmp_path / "trust", ca, "10.88.0.2")
    assert (tmp_path / "trust" / "nameserver").read_text() == "10.88.0.2\n"
    assert (tmp_path / "trust" / "ca.crt").read_bytes() == (d / "ca.crt").read_bytes()
    assert sorted(p.name for p in (tmp_path / "trust").iterdir()) == ["ca.crt", "nameserver"]


def test_leaf_structure_and_validity_under_both_clocks(tmp_path):
    ca = ca_mod.ensure(tmp_path)
    key = ca_mod.new_leaf_key()
    host = "x.echo.example"
    leaf, issuer = x509.load_pem_x509_certificates(ca.mint_leaf(host, key))
    assert issuer == ca.cert and leaf.public_key() == key.public_key() != ca.cert.public_key()
    assert leaf.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == host
    san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.DNSName) == [host] and len(san) == 1
    bc = leaf.extensions.get_extension_for_class(x509.BasicConstraints)
    assert bc.critical and not bc.value.ca
    ku = leaf.extensions.get_extension_for_class(x509.KeyUsage)
    assert ku.critical and ku.value.digital_signature and not ku.value.key_cert_sign
    assert list(leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) == [
        ExtendedKeyUsageOID.SERVER_AUTH]
    aki = leaf.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier).value.key_identifier
    assert aki == ca.cert.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value.digest
    assert leaf.serial_number != x509.load_pem_x509_certificates(ca.mint_leaf(host, key))[0].serial_number

    store = Store([ca.cert])
    for when in (datetime(2026, 4, 1, tzinfo=timezone.utc), datetime.now(timezone.utc),
                 datetime(2040, 1, 1, tzinfo=timezone.utc)):   # virtual clock, wall clock, far future
        PolicyBuilder().store(store).time(when).build_server_verifier(x509.DNSName(host)).verify(leaf, [])

    long_host = "a" * 60 + ".echo.example"            # no CN above 64 characters; the SAN still names it
    leaf = x509.load_pem_x509_certificates(ca.mint_leaf(long_host, key))[0]
    assert not leaf.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    assert leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(
        x509.DNSName) == [long_host]
