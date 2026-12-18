"""
src/auth.py
Akamai EdgeAuth URL Token Generator for ESPNcricinfo internal consumer API.
"""
import hashlib
import hmac
import os
import time

SAFE_CHARS = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_!().\x27")

def _signing_key() -> bytes:
    raw = os.environ.get("AKAMAI_KEY", "").strip()
    if not raw:
        raise RuntimeError("AKAMAI_KEY is not set; it comes from the repository secret.")
    return bytes.fromhex(raw)


def js_escape_early(s: str) -> str:
    """Exact JavaScript encodeURIComponent and replace logic for Akamai HMAC."""
    return "".join(chr(b) if chr(b) in SAFE_CHARS else f"%{b:02x}" for b in s.encode("utf-8"))

def generate_url_token(path: str, window_seconds: int = 90) -> str:
    """
    Generate an Akamai HMAC-SHA256 signature (x-hsci-auth-token) for a target URL path.
    """
    exp = int(time.time()) + window_seconds
    o = [f"exp={exp}"]
    a = list(o)
    a.append(f"url={js_escape_early(path)}")
    data_to_sign = "~".join(a).encode("utf-8")
    sig = hmac.new(_signing_key(), data_to_sign, hashlib.sha256).hexdigest()
    o.append(f"hmac={sig}")
    return "~".join(o)
