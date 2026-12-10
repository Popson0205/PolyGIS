"""The offline lease: issued by the hosted server, trusted by the desktop app's local server."""
import time

import pytest

from app import lease
from app.config import settings


def claims():
    return {"sub": "u1", "email": "a@b.co", "name": "Ada", "org": {"id": "o1", "name": "Acme", "role": "owner"},
            "product": {"status": "active", "plan": "standard", "features": ["maps"]}, "aud": "gis", "iss": "x", "secret": "no"}


def test_roundtrip_carries_only_the_listed_claims():
    seed, pub = lease.new_keypair()
    token, exp = lease.issue(claims(), seed, days=14, now=1_000_000)
    got = lease.verify(token, [pub], now=1_000_100)
    assert got["email"] == "a@b.co" and got["org"]["role"] == "owner" and got["_lease_exp"] == exp == 1_000_000 + 14 * 86400
    assert "secret" not in got and "aud" not in got


def test_expired_wrong_key_and_tampered_are_refused():
    seed, pub = lease.new_keypair()
    _, other = lease.new_keypair()
    token, exp = lease.issue(claims(), seed, days=1, now=1_000_000)
    with pytest.raises(lease.LeaseError) as e:
        lease.verify(token, [pub], now=exp + 1)
    assert e.value.code == "lease_expired"
    with pytest.raises(lease.LeaseError):
        lease.verify(token, [other], now=1_000_001)
    head, payload, sig = token.split(".")
    forged = lease._b64(lease._unb64(payload).replace(b"owner", b"admin"))
    with pytest.raises(lease.LeaseError):
        lease.verify(f"{head}.{forged}.{sig}", [pub], now=1_000_001)
    for junk in ("", "nope", "a.b", "GEOESTATE-LEASE-1.x.y"):
        with pytest.raises(lease.LeaseError):
            lease.verify(junk, [pub])


def test_key_rotation_accepts_either_public_key():
    seed, pub = lease.new_keypair()
    _, old = lease.new_keypair()
    token, _ = lease.issue(claims(), seed, now=1_000_000)
    assert lease.verify(token, [old, pub], now=1_000_001)["sub"] == "u1"


def test_hosted_server_issues_a_lease_only_when_configured(person, monkeypatch):
    p = person(role="owner", name="Ada")
    monkeypatch.setattr(settings, "lease_private_key", "")
    assert p.post("/auth/lease").status_code == 404
    seed, pub = lease.new_keypair()
    monkeypatch.setattr(settings, "lease_private_key", seed)
    r = p.post("/auth/lease")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert lease.verify(r.json()["lease"], [pub])["email"] == p.claims["email"]


def test_local_mode_signs_in_from_the_lease_alone(client, person, tmp_path, monkeypatch):
    seed, pub = lease.new_keypair()
    monkeypatch.setattr(settings, "lease_private_key", seed)
    p = person(role="owner", name="Ada")
    token = p.post("/auth/lease").json()["lease"]
    f = tmp_path / "lease.json"
    monkeypatch.setattr(settings, "local_mode", True)
    monkeypatch.setattr(settings, "lease_file", str(f))
    monkeypatch.setattr(settings, "lease_public_key", pub)
    client.cookies.clear()
    h = {"X-GeoEstate": "1"}
    assert client.get("/me", headers=h).status_code == 401                    # no lease yet
    f.write_text(token)
    me = client.get("/me", headers=h)
    assert me.status_code == 200 and me.json()["email"] == p.claims["email"] and me.json()["role"] == "admin"
    assert me.json()["can_write"] is True
    assert client.post("/auth/lease", headers=h).status_code == 404            # a local server never issues leases
    f.write_text(token[:-4] + "AAAA")                                           # altered
    time.sleep(0.01)
    assert client.get("/me", headers=h).status_code == 401
    expired, _ = lease.issue(p.claims, seed, days=-1)
    f.write_text(expired)
    r = client.get("/me", headers=h)
    assert r.status_code == 401 and r.json()["code"] == "lease_expired"
    assert client.post("/auth/sign-out", headers=h).status_code == 204 and not f.exists()
