"""Trust the Windows certificate store in addition to certifi's bundle.

Antivirus HTTPS scanning (Norton, Avast, Kaspersky ...) and corporate proxies re-sign
TLS traffic with a root certificate they add to the Windows store. Browsers accept it,
but Python's HTTP clients (httpx, requests, and curl_cffi under yfinance) use certifi's
bundle instead, so every request fails with "unable to get local issuer certificate".

On Windows, write certifi's bundle plus the store's server-authentication roots to one
PEM file and point SSL_CERT_FILE / REQUESTS_CA_BUNDLE / CURL_CA_BUNDLE at it. This only
adds trust anchors, it never removes one: on a machine without such software the extra
roots are the public CAs Windows already trusts. It does nothing on other systems, when
the user has set any of those variables, or with BORSA_RADAR_SYSTEM_CERTS=0.
"""

from __future__ import annotations

import os
import ssl
import sys
from pathlib import Path

ENV_VARS = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE")
_SERVER_AUTH = "1.3.6.1.5.5.7.3.1"   # extended key usage OID: TLS server authentication


def _windows_roots() -> list[str]:
    """PEM text of the trusted roots in the Windows ROOT store that may sign TLS servers."""
    pems: list[str] = []
    seen: set[bytes] = set()
    try:
        items = ssl.enum_certificates("ROOT")   # Windows only
    except (AttributeError, OSError):
        return pems
    for der, encoding, trust in items:
        if encoding != "x509_asn" or der in seen:
            continue
        if trust is not True and _SERVER_AUTH not in trust:
            continue
        seen.add(der)
        pems.append(ssl.DER_cert_to_PEM_cert(der))
    return pems


def use_system_certs(cache_dir: Path) -> Path | None:
    """Build the combined bundle in cache_dir and export it; return its path, or None if skipped."""
    if sys.platform != "win32":
        return None
    if os.environ.get("BORSA_RADAR_SYSTEM_CERTS", "1").strip().lower() in ("0", "false", "no", "off"):
        return None
    if any(os.environ.get(v) for v in ENV_VARS):   # the user chose a bundle: leave it alone
        return None
    try:
        import certifi
        base = Path(certifi.where()).read_text(encoding="ascii")
    except (ImportError, OSError, UnicodeDecodeError):
        return None
    extra = _windows_roots()
    if not extra:
        return None
    bundle = base.rstrip() + "\n\n# Added from the Windows certificate store (server-authentication roots)\n" + "".join(extra)
    path = cache_dir / "ca-bundle.pem"
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        if not path.exists() or path.read_text(encoding="ascii") != bundle:
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(bundle, encoding="ascii")
            os.replace(tmp, path)
    except (OSError, UnicodeError):
        return None
    for v in ENV_VARS:
        os.environ[v] = str(path)
    return path
