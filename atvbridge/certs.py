"""Self-signed multi-SAN certificate generation for ATVBridge.

One certificate covers every hijacked domain plus the PC's IP, so a single
profile installed on the Apple TV trusts the whole hijack set. Regenerated
automatically when the domain list or IP changes.
"""

import datetime
import ipaddress
import json
import os

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


def ensure_cert(cfg):
    """Return (cert_path, key_path), generating them if missing or stale."""
    os.makedirs(cfg.data_dir, exist_ok=True)
    cert_path = os.path.join(cfg.data_dir, "cert.pem")
    key_path = os.path.join(cfg.data_dir, "key.pem")
    meta_path = os.path.join(cfg.data_dir, "cert_meta.json")

    all_domains = sorted(set(cfg.hijack_domains) | set(getattr(cfg, "proxy_domains", [])))
    expected = {"domains": all_domains, "ip": cfg.host_ip}
    try:
        with open(meta_path) as f:
            meta = json.load(f)
        # only domain changes invalidate the cert: an IP change (DHCP,
        # hotspot, network move) must NOT rotate it, or the profile
        # already installed on the ATV would stop trusting us
        stale = meta.get("domains") != all_domains
        # also regenerate if the cert expires within 30 days
        with open(cert_path, "rb") as f:
            cert = x509.load_pem_x509_certificate(f.read())
        expires = cert.not_valid_after.replace(tzinfo=datetime.timezone.utc)
        days_left = (expires - datetime.datetime.now(datetime.timezone.utc)).days
        if not stale and days_left > 30 and os.path.exists(key_path):
            return cert_path, key_path
    except (OSError, ValueError, KeyError):
        pass

    _generate(cert_path, key_path, all_domains, cfg.host_ip)
    with open(meta_path, "w") as f:
        json.dump(expected, f, indent=2)
    return cert_path, key_path


def _generate(cert_path, key_path, domains, ip):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, domains[0] if domains else "atvbridge"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "ATVBridge"),
    ])
    now = datetime.datetime.now(datetime.timezone.utc)
    san = [x509.DNSName(d) for d in domains]
    try:
        san.append(x509.IPAddress(ipaddress.ip_address(ip)))
    except ValueError:
        pass

    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, key_cert_sign=True, crl_sign=True,
                content_commitment=False, key_encipherment=False,
                data_encipherment=False, key_agreement=False,
                encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectAlternativeName(san), critical=False)
        .sign(key, hashes.SHA256())
    )

    with open(cert_path, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(key_path, "wb") as f:
        f.write(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            )
        )
    os.chmod(key_path, 0o600)


def cert_der_bytes(cfg):
    """DER encoding of the current cert, served at /cert for the ATV profile install."""
    with open(os.path.join(cfg.data_dir, "cert.pem"), "rb") as f:
        return x509.load_pem_x509_certificate(f.read()).public_bytes(serialization.Encoding.DER)
