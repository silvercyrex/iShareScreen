# Modified by the HPG fork (https://github.com/silvercyrex/iShareScreen), 2026-11.
# See FORK.md for the list of changes.
"""Self-signed certificate generation for WebTransport.

WebTransport requires HTTPS / HTTP/3, which means TLS. For a LAN tool
the user can't reasonably obtain a real CA-signed cert, so we generate
an ephemeral self-signed cert at startup and pass its SHA-256
fingerprint to the browser via the URL query string. The browser then
uses `serverCertificateHashes` in the WebTransport constructor to
short-circuit normal CA validation — Chrome/Edge/Firefox all support
this for non-root EC certs ≤ 14 days old.
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import hashlib
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


log = logging.getLogger(__name__)

# Spec cap: serverCertificateHashes accepts certs only if NotAfter is
# within 14 days. We set 13 days for safety. Tools that re-launch every
# session generate a fresh cert each time, so this is never visible to
# users.
_CERT_LIFETIME_DAYS = 13


def make_self_signed(common_name: str = "localhost") -> tuple[bytes, bytes, str]:
    """Generate a fresh ECDSA-P256 self-signed cert valid for 13 days.

    Returns ``(cert_pem, key_pem, sha256_hex)`` — the PEMs to feed
    aioquic's `load_cert_chain`, plus the cert's DER SHA-256 hex digest
    for the browser-side `serverCertificateHashes` array."""
    import ipaddress
    key = ec.generate_private_key(ec.SECP256R1())
    now = _dt.datetime.now(_dt.timezone.utc)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _dt.timedelta(minutes=1))
        .not_valid_after(now + _dt.timedelta(days=_CERT_LIFETIME_DAYS))
        .add_extension(
            x509.SubjectAlternativeName([
                x509.DNSName("localhost"),
                x509.DNSName("iss-bridge"),
                x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
                x509.IPAddress(ipaddress.IPv6Address("::1")),
            ]),
            critical=False,
        )
        # Chrome's `serverCertificateHashes` rejects certs without
        # these extensions — silently, with no handshake attempt
        # reaching the server. KeyUsage + EKU are both load-bearing.
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_der = cert.public_bytes(serialization.Encoding.DER)
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    sha256_hex = hashlib.sha256(cert_der).hexdigest()
    log.info("generated self-signed cert (sha256 %s…)", sha256_hex[:16])
    return cert_pem, key_pem, sha256_hex


def _write_private(path: Path, data: bytes) -> None:
    """HPG fork: the TLS private key is readable by its owner only (0600);
    upstream wrote it with the default umask (usually 0644)."""
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.chmod(str(path), 0o600)


@contextlib.contextmanager
def _locked(cache_dir: Path):
    """HPG fork: one process at a time looks at or renews the shared pair.
    Without fcntl (Windows) or a lockable folder it goes on unlocked."""
    f = None
    try:
        import fcntl
        f = open(cache_dir / "wt.lock", "w")
        fcntl.flock(f, fcntl.LOCK_EX)
    except (ImportError, OSError) as e:
        log.debug("certificate folder not locked: %s", e)
    try:
        yield
    finally:
        if f is not None:
            f.close()


def write_cert(
    cache_dir: Optional[Path] = None,
    *, common_name: str = "iss-bridge",
) -> tuple[Path, Path, str]:
    """Generate (or reuse) cert + key files on disk. HPG fork: several bridges
    share the folder; two that started together when the pair was due wrote
    over each other, so one announced a certificate it didn't have, or
    certificate and key no longer fitted and no session could start."""
    if cache_dir is None:
        return _write_cert(None, common_name=common_name)
    cache_dir = Path(cache_dir).expanduser()
    cache_dir.mkdir(parents=True, exist_ok=True)
    with _locked(cache_dir):
        return _write_cert(cache_dir, common_name=common_name)


def _write_cert(
    cache_dir: Optional[Path] = None,
    *, common_name: str = "iss-bridge",
) -> tuple[Path, Path, str]:
    """Generate (or reuse) cert + key files on disk. Returns paths +
    sha256 hex. If `cache_dir` is given and contains a still-valid
    pair, reuse it; otherwise mint fresh."""
    if cache_dir is not None:
        cert_p = cache_dir / "wt.crt"
        key_p = cache_dir / "wt.key"
        if cert_p.exists() and key_p.exists():
            try:
                cert_pem = cert_p.read_bytes()
                cert = x509.load_pem_x509_certificate(cert_pem)
                key = serialization.load_pem_private_key(key_p.read_bytes(), None)
                if key.public_key() != cert.public_key():
                    raise ValueError("the key doesn't belong to the certificate")
                if cert.not_valid_after_utc > _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(hours=1):
                    cert_der = cert.public_bytes(serialization.Encoding.DER)
                    sha256_hex = hashlib.sha256(cert_der).hexdigest()
                    try:
                        os.chmod(str(key_p), 0o600)   # tighten an older 0644 key
                    except OSError:
                        pass
                    return cert_p, key_p, sha256_hex
            except Exception as e:
                log.debug("cached cert unusable, regenerating: %s", e)
    cert_pem, key_pem, sha256_hex = make_self_signed(common_name)
    if cache_dir is not None:
        cert_p.write_bytes(cert_pem)
        _write_private(key_p, key_pem)
        return cert_p, key_p, sha256_hex
    # No cache requested — write to a temp location.
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="iss-wt-"))
    cert_p = tmp / "wt.crt"
    key_p = tmp / "wt.key"
    cert_p.write_bytes(cert_pem)
    _write_private(key_p, key_pem)
    return cert_p, key_p, sha256_hex


def _login_keychain() -> str:
    """Path to the current user's login keychain (modern macOS uses the
    ``-db`` suffix; fall back to the legacy name)."""
    new = os.path.expanduser("~/Library/Keychains/login.keychain-db")
    if os.path.exists(new):
        return new
    return os.path.expanduser("~/Library/Keychains/login.keychain")


def is_cert_trusted(cert_path: Path) -> bool:
    """True if `security` already trusts this cert for the SSL policy —
    i.e. Safari would accept it without `serverCertificateHashes`. Used
    to skip the (auth-prompting) install when nothing changed."""
    if sys.platform != "darwin":
        return False
    try:
        r = subprocess.run(
            ["security", "verify-cert", "-c", str(cert_path), "-p", "ssl"],
            capture_output=True, text=True, timeout=10,
        )
        return r.returncode == 0
    except Exception as e:  # noqa: BLE001 — diagnostic only
        log.debug("verify-cert failed: %s", e)
        return False


def trust_cert_in_keychain(cert_path: Path) -> tuple[bool, str]:
    """Install `cert_path` into the user's login keychain, trusted for
    SSL, so Safari accepts it for WebTransport.

    WebKit deliberately does not implement `serverCertificateHashes`
    (the self-signed escape hatch Chrome/Edge/Firefox use), so Safari
    can only do WebTransport against a cert that chains to a trusted
    root — well-known *or* locally installed. Trusting our cert in the
    login keychain satisfies that without admin/sudo (it uses a one-time
    GUI auth prompt, not the System keychain).

    Returns ``(trusted, message)``. Idempotent: if the cert is already
    trusted it returns immediately without prompting."""
    if sys.platform != "darwin":
        return False, "keychain trust is only available on macOS (Safari is macOS-only)"
    if is_cert_trusted(cert_path):
        return True, "already trusted"
    keychain = _login_keychain()
    try:
        r = subprocess.run(
            ["security", "add-trusted-cert", "-r", "trustRoot",
             "-p", "ssl", "-k", keychain, str(cert_path)],
            capture_output=True, text=True, timeout=120,
        )
    except Exception as e:  # noqa: BLE001
        return False, f"add-trusted-cert could not run: {e}"
    if r.returncode == 0:
        return True, "installed into login keychain"
    err = (r.stderr or r.stdout or "").strip()
    return False, err or f"add-trusted-cert exited {r.returncode}"


__all__ = [
    "make_self_signed", "write_cert",
    "is_cert_trusted", "trust_cert_in_keychain",
]
