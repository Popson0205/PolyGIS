"""An offline sign-in lease: lets the desktop app work for a while without reaching GeoEstate ID.

Signing in still needs the internet, once. The hosted PolyGIS, which has just checked the person with Geohub, signs a
small statement of who they are, their organization and plan, with a private key only GeoEstate holds. The desktop app
keeps it and its local server verifies it with the matching public key: no network, nothing to forge without the key.

    GEOESTATE-LEASE-1.<payload>.<signature>        (payload: JSON, base64url; signature: Ed25519 over the payload)

A lease is good for LEASE_DAYS (14). When it runs out the person signs in again, online. It carries entitlements only,
never prices, and an expired or altered lease simply means "sign in again", it never opens anything."""
from __future__ import annotations

import base64
import json
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

FORMAT = "GEOESTATE-LEASE-1"
KEEP = ("sub", "email", "name", "org", "product", "staff_role")      # the only claims a lease carries


class LeaseError(Exception):
    def __init__(self, message: str, code: str = "lease_invalid"):
        super().__init__(message)
        self.code = code


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def new_keypair() -> tuple[str, str]:
    """(private seed, public key), both base64url: set the first on the hosted server, ship the second in the app."""
    k = Ed25519PrivateKey.generate()
    seed = k.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    pub = k.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return _b64(seed), _b64(pub)


def issue(claims: dict, private_seed: str, days: float = 14, now: float | None = None) -> tuple[str, int]:
    """A signed lease for these claims and the moment it ends (epoch seconds)."""
    now = int(time.time() if now is None else now)
    exp = now + int(days * 86400)
    payload = json.dumps({"v": 1, "iat": now, "exp": exp, "claims": {k: claims[k] for k in KEEP if k in claims}},
                         separators=(",", ":"), sort_keys=True).encode()
    sig = Ed25519PrivateKey.from_private_bytes(_unb64(private_seed)).sign(payload)
    return f"{FORMAT}.{_b64(payload)}.{_b64(sig)}", exp


def verify(token: str, public_keys: list[str], now: float | None = None) -> dict:
    """The lease's claims, or LeaseError (code lease_invalid / lease_expired)."""
    try:
        fmt, payload_b, sig_b = token.strip().split(".")
        if fmt != FORMAT:
            raise ValueError
        payload, sig = _unb64(payload_b), _unb64(sig_b)
    except (ValueError, AttributeError):
        raise LeaseError("That is not a PolyGIS lease.") from None
    for key in public_keys:
        try:
            Ed25519PublicKey.from_public_bytes(_unb64(key)).verify(sig, payload)
            break
        except (InvalidSignature, ValueError):
            continue
    else:
        raise LeaseError("That lease was not issued by GeoEstate.")
    data = json.loads(payload)
    if (time.time() if now is None else now) >= data["exp"]:
        raise LeaseError("Your offline sign-in has ended. Connect to the internet and sign in again.", "lease_expired")
    return data["claims"] | {"_lease_exp": data["exp"]}
