"""Signing in and out, through GeoEstate ID (Geohub).

In the desktop app, sign-in runs in the person's own browser (Google refuses embedded windows). When it finishes, the
tokens wait here under a one-time code for 60 seconds, and the app swaps that code for its session. It proves it
started the sign-in by showing the secret whose hash it gave at the start."""
import base64
import hashlib
import hmac
import re
import secrets
import threading
import time
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from .. import identity
from ..config import settings
from ..geoestate_id import GeoEstateIDError
from ..identity import current_user

router = APIRouter(tags=["signing in"])

PREFIX = "gis"
SCHEME = "polygis"
APP_NAME = "PolyGIS"
_CHALLENGE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_handoffs: dict[str, dict] = {}
_lock = threading.Lock()


def _safe(path: str | None) -> str:
    return path if path and path.startswith("/") and not path.startswith("//") else "/"


def _stash(tokens: dict, challenge: str, nxt: str) -> str:
    code = secrets.token_urlsafe(32)
    now = time.monotonic()
    with _lock:
        for k in [k for k, v in _handoffs.items() if v["exp"] < now]:
            _handoffs.pop(k, None)
        if len(_handoffs) > 1000:
            _handoffs.clear()
        _handoffs[code] = {"tokens": tokens, "challenge": challenge, "next": nxt, "exp": now + 60}
    return code


def _handoff_page(code: str) -> str:
    link = f"{SCHEME}://auth?h={code}"
    return f"""<!doctype html><html lang="en"><meta charset="utf-8"><title>{APP_NAME}</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<body style="font-family:system-ui,sans-serif;max-width:32rem;margin:15vh auto;padding:0 1rem;text-align:center">
<h1 style="font-size:1.25rem;font-weight:500">You're signed in</h1>
<p>Return to the {APP_NAME} app to continue. If it doesn't open by itself, use the button.</p>
<p><a href="{link}" style="display:inline-block;padding:.6rem 1.2rem;border:1px solid #888;border-radius:8px;text-decoration:none;color:inherit">Open {APP_NAME}</a></p>
<p style="color:#666;font-size:.9rem">You can close this tab afterwards.</p>
<script>setTimeout(function(){{location.href={link!r}}},300)</script></body></html>"""


@router.get("/auth/sign-in", summary="Off to Geohub to sign in; back to `next` afterwards")
async def sign_in(next: str | None = None, desktop: str | None = None):
    if desktop is not None and not _CHALLENGE.match(desktop):
        raise HTTPException(400, "That desktop sign-in request is not valid.")
    verifier, state = identity.new_state()
    r = RedirectResponse(identity.client().authorize_url(identity.callback_url(), state, verifier), status_code=303)
    opts = {"httponly": True, "secure": settings.cookie_secure, "samesite": "lax", "max_age": 600, "path": "/"}
    r.set_cookie(f"{PREFIX}_pkce", verifier, **opts)
    r.set_cookie(f"{PREFIX}_state", state, **opts)
    r.set_cookie(f"{PREFIX}_next", _safe(next), **opts)
    if desktop:
        r.set_cookie(f"{PREFIX}_desk", desktop, **opts)
    else:
        r.delete_cookie(f"{PREFIX}_desk", path="/")
    return r


@router.get("/auth/callback", summary="Back from Geohub with a one-time code")
async def callback(request: Request, code: str = "", state: str = ""):
    if not code or not state or state != request.cookies.get(f"{PREFIX}_state"):
        return RedirectResponse(f"{settings.app_url}/signed-out?reason={quote('This sign-in did not start here. Sign in again.')}", 303)
    try:
        tokens = identity.client().exchange(code, identity.callback_url(), request.cookies.get(f"{PREFIX}_pkce", ""))
    except GeoEstateIDError as e:
        return RedirectResponse(f"{settings.app_url}/signed-out?reason={quote(str(e))}", 303)
    nxt = _safe(request.cookies.get(f"{PREFIX}_next"))
    desk = request.cookies.get(f"{PREFIX}_desk")
    if desk and _CHALLENGE.match(desk):
        r = HTMLResponse(_handoff_page(_stash(tokens, desk, nxt)), headers={"Cache-Control": "no-store"})
    else:
        r = RedirectResponse(f"{settings.app_url}{nxt}", 303)
        identity.keep(r, tokens)
    for k in ("pkce", "state", "next", "desk"):
        r.delete_cookie(f"{PREFIX}_{k}", path="/")
    return r


class DesktopHandoff(BaseModel):
    h: str
    v: str


@router.post("/auth/desktop", summary="Desktop app: swap a one-time hand-off code for a session")
async def desktop_session(body: DesktopHandoff):
    with _lock:
        item = _handoffs.pop(body.h, None)          # single use, whatever happens next
    ok = bool(item) and item["exp"] >= time.monotonic() and 32 <= len(body.v) <= 128
    if ok:
        digest = base64.urlsafe_b64encode(hashlib.sha256(body.v.encode()).digest()).rstrip(b"=").decode()
        ok = hmac.compare_digest(digest, item["challenge"])
    if not ok:
        raise HTTPException(400, "This sign-in link has expired. Sign in again.")
    r = JSONResponse({"next": item["next"]}, headers={"Cache-Control": "no-store"})
    identity.keep(r, item["tokens"])
    return r


@router.post("/auth/sign-out", status_code=204, summary="Sign out of PolyGIS (Geohub stays signed in)")
async def sign_out(request: Request):
    from fastapi import Response
    r = Response(status_code=204)
    if settings.local_mode:                       # forget the lease on this computer
        from pathlib import Path
        Path(settings.lease_file).unlink(missing_ok=True)
        return r
    rt = request.cookies.get(identity.RT)
    if rt:
        try:
            identity.client().sign_out(rt)
        except GeoEstateIDError:
            pass
    identity.forget(r)
    return r


@router.post("/auth/lease", summary="Desktop app: a signed lease so it can work offline for a while")
async def issue_lease(user=Depends(current_user)):
    """Hosted server only. Needs a normal sign-in; the answer is the person's claims, signed (see app/lease.py)."""
    from .. import lease
    if settings.local_mode or not settings.lease_private_key:
        raise HTTPException(404, "Offline use is not enabled on this server.")
    token, exp = lease.issue(user["claims"], settings.lease_private_key, settings.lease_days)
    return JSONResponse({"lease": token, "expires_at": exp}, headers={"Cache-Control": "no-store"})


@router.get("/me", summary="Who is signed in, their role, and the licence")
async def me(user=Depends(current_user)):
    return {k: v for k, v in user.items() if k != "claims"} | {"geohub_url": settings.geohub_url}


@router.get("/apps", summary="The GeoEstate apps the organization has, for the app switcher")
async def apps(request: Request, user=Depends(current_user)):
    token = request.state.at or request.cookies.get(identity.AT)
    try:
        return identity.client().apps(token) if token else []
    except GeoEstateIDError:
        return []
