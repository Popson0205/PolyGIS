"""Who is signed in, through GeoEstate ID (Geohub). PolyGIS has no accounts of its own.

The access token (15 minutes) and refresh token (30 days) are kept in http-only cookies; when the access token runs
out, the next request refreshes both, which also checks with Geohub that the person still has PolyGIS.

Roles come from the person's role in their Geohub organization:
  admin  = owner or admin: everything, including deleting other people's projects
  editor = member: makes projects, imports data, edits features
  viewer = collector or viewer, and GeoEstate staff: opens and exports only
An expired licence is read-only and a suspended one closed, as in Geohub."""
import hashlib
import secrets
import threading
import time

from fastapi import Depends, Request, Response

from . import lease, licensing
from .config import settings
from .errors import Problem
from .geoestate_id import GeoEstateID, GeoEstateIDError

AT, RT = "gis_at", "gis_rt"
ROLE_OF = {"owner": "admin", "admin": "admin", "member": "editor", "collector": "viewer", "viewer": "viewer"}
RANK = {"viewer": 0, "editor": 1, "admin": 2}
# Tests swap this for one that talks to a stand-in Geohub.
gid: GeoEstateID | None = None


def client() -> GeoEstateID:
    global gid
    if gid is None:
        gid = GeoEstateID(geohub=settings.geohub_url, api=settings.geohub_api, client_id=settings.id_client,
                          client_secret=settings.id_secret or None)
    return gid


def callback_url() -> str:
    return f"{settings.app_url}{settings.api_prefix}/auth/callback"


def keep(response: Response, tokens: dict) -> None:
    opts = {"httponly": True, "secure": settings.cookie_secure, "samesite": "lax", "path": "/"}
    response.set_cookie(AT, tokens["access_token"], max_age=tokens["expires_in"], **opts)
    response.set_cookie(RT, tokens["refresh_token"], max_age=30 * 86400, **opts)


def forget(response: Response) -> None:
    for k in (AT, RT):
        response.delete_cookie(k, path="/")


def new_state() -> tuple[str, str]:
    return secrets.token_urlsafe(48), secrets.token_urlsafe(24)


_renewed: dict[str, tuple[float, dict]] = {}
_renew_lock = threading.Lock()


def renew(g: GeoEstateID, rt: str) -> dict:
    """Refresh once for many requests. When the access token runs out, the page sends several requests at once (map tiles,
    a save), all with the same refresh token; Geohub swaps that token on first use, so the others would fail and sign the
    person out. The first refresh's new tokens are handed to the rest for two minutes instead."""
    k = hashlib.sha256(rt.encode()).hexdigest()
    with _renew_lock:
        now = time.monotonic()
        for old in [x for x, (t, _) in _renewed.items() if now - t > 120]:
            _renewed.pop(old, None)
        hit = _renewed.get(k)
        if hit:
            return hit[1]
        tokens = g.refresh(rt)
        _renewed[k] = (now, tokens)
        return tokens


def person(claims: dict) -> dict:
    p = claims.get("product") or {}
    org = claims.get("org") or {}
    if claims.get("staff_role") and not p:
        role = "viewer"                                     # GeoEstate staff helping a customer: read only
    else:
        role = ROLE_OF.get(org.get("role", ""), "viewer")
    # An offline signed licence (on-prem / air-gapped) is canonical: when present and valid it
    # replaces the Geohub product claim for entitlements. Absent/invalid -> use the claim.
    off = licensing.offline_entitlement()
    if off is not None:
        p = off
    status = p.get("status")
    features = list(p.get("features", []) or [])
    # Basic / Advanced. Advanced unlocks Poly Earth and Defence; everything else is Basic.
    edition = licensing.edition_of(features, p.get("plan"))
    return {"id": claims["sub"], "name": claims["name"], "email": claims["email"], "org_id": org.get("id"),
            "org_name": org.get("name"), "org_slug": org.get("slug"), "org_role": org.get("role"), "role": role, "staff_role": claims.get("staff_role"),
            # The organization's white-label identity (name, colour, logo, seal), set by GeoEstate at org setup and
            # carried in the GeoEstate ID token; applied at runtime so one build serves every client.
            "org_brand": org.get("brand"),
            "product": p or None, "licence": status, "edition": edition,
            "features": features, "limits": p.get("limits", {}) or {},
            "can_write": status in ("demo", "active", "grace"), "claims": claims}


_lease_cache: dict = {"mtime": None, "claims": None, "path": None}


def local_claims() -> dict:
    """Claims from the desktop app's lease file (local mode): nothing leaves the machine, so this works offline."""
    from pathlib import Path
    f = Path(settings.lease_file) if settings.lease_file else None
    if not f or not f.is_file():
        raise Problem(401, "Sign in to continue.", code="unauthenticated")
    keys = [k.strip() for k in settings.lease_public_key.split(",") if k.strip()]
    mtime = f.stat().st_mtime
    if _lease_cache["path"] == str(f) and _lease_cache["mtime"] == mtime and _lease_cache["claims"] \
            and time.time() < _lease_cache["claims"]["_lease_exp"]:
        return _lease_cache["claims"]
    try:
        claims = lease.verify(f.read_text("utf-8"), keys)
    except lease.LeaseError as e:
        raise Problem(401, str(e), code="lease_expired" if e.code == "lease_expired" else "unauthenticated") from None
    _lease_cache.update(mtime=mtime, claims=claims, path=str(f))
    return claims


async def current_user(request: Request, response: Response) -> dict:
    if settings.local_mode:
        claims = local_claims()
        request.state.at = ""
        u = person(claims)
        if u["licence"] == "suspended":
            raise Problem(403, f"{u['org_name']}'s PolyGIS access is suspended. Contact GeoEstate NIG Limited to restore it.",
                          code="licence_suspended")
        return u
    at, rt = request.cookies.get(AT), request.cookies.get(RT)
    g = client()
    claims = None
    if at:
        try:
            claims = g.verify(at)
        except GeoEstateIDError:
            claims = None
    if claims is None and rt:
        try:
            tokens = renew(g, rt)
        except GeoEstateIDError as e:
            forget(response)
            raise Problem(401, str(e) if e.code == "no_product" else "Your sign-in has ended. Sign in again.",
                          code=e.code if e.code == "no_product" else "unauthenticated")
        keep(response, tokens)
        at = tokens["access_token"]
        claims = g.verify(at)
    if claims is None:
        raise Problem(401, "Sign in to continue.", code="unauthenticated")
    u = person(claims)
    if not u["org_id"] and not u["staff_role"]:
        raise Problem(403, "PolyGIS is for organizations.", code="no_org")
    if u["licence"] == "suspended":
        raise Problem(403, f"{u['org_name']}'s PolyGIS access is suspended. Contact GeoEstate NIG Limited to restore it.",
                      code="licence_suspended")
    request.state.at = at
    return u


FEATURE_WORDS = {"geoprocessing": "Geoprocessing tools", "raster": "Raster analysis", "layouts": "Print layouts",
                 "poly_earth": "Poly Earth", "defence": "Defence tools"}


def need(role: str = "viewer", write: bool = False, feature: str | None = None):
    """A signed-in person with at least this role; `write` also needs a licence that allows changes; `feature`, a
    plan that includes it."""
    async def dep(user=Depends(current_user)) -> dict:
        if feature and feature not in (user.get("features") or []):
            raise Problem(403, f"{FEATURE_WORDS.get(feature, feature)} are in PolyGIS Advanced. Ask GeoEstate NIG Limited to "
                               "move your organization to Advanced.", code="not_in_plan")
        if RANK[user["role"]] < RANK[role]:
            words = {"editor": "Only editors and admins can do this.", "admin": "Only admins can do this."}
            raise Problem(403, words.get(role, "You cannot do this."), code="forbidden")
        if write and not user["can_write"]:
            raise Problem(403, f"{user['org_name']}'s PolyGIS subscription has ended, so it is read-only: you can view and "
                               "export but not add or change anything. Renew with GeoEstate NIG Limited.", code="licence_expired")
        if not user["org_id"]:
            raise Problem(403, "Open PolyGIS from your organization's account.", code="no_org")
        return user
    return dep
