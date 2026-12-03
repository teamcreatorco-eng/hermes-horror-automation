"""Shared TLS CA bundle lookup for Windows CLI and background HTTP requests."""
import os
from pathlib import Path
import ssl


def ca_bundle_path() -> str | None:
    """Return the first existing CA PEM bundle path (env, cached Windows store, or certifi)."""
    candidates = [
        os.environ.get("SSL_CERT_FILE"),
        os.environ.get("REQUESTS_CA_BUNDLE"),
        str(Path(__file__).resolve().parents[1] / ".local/hermes-home/cache/windows-ca.pem"),
    ]
    for path_str in candidates:
        if path_str and Path(path_str).is_file():
            return path_str
    try:
        import certifi

        where = certifi.where()
        if where and Path(where).is_file():
            return where
    except Exception:
        pass
    return None


def tls_verify_context():
    """Return a strict SSLContext using ca_bundle_path(), or True for system defaults."""
    bundle = ca_bundle_path()
    return ssl.create_default_context(cafile=bundle) if bundle else True
