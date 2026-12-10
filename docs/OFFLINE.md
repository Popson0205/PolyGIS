# PolyGIS Local: working on the computer, online only to sign in

PolyGIS Local is the Windows app that carries its own database and server. Data stays on the person's disk, import and
analysis never touch the network, and the internet is needed to **sign in** and for online services.

## How it works

```
 PolyGIS Local (Electron window)
   ├─ runtime.js starts, on this computer only (127.0.0.1, random ports):
   │     PostgreSQL + PostGIS   (data in %APPDATA%\PolyGIS\local\pg)
   │     the PolyGIS server     (LOCAL_MODE=1; serves the web app and the API)
   └─ sign-in: your browser -> GeoEstate ID -> hosted PolyGIS -> a signed 14-day LEASE -> kept in lease.json
```

* **Lease** (`backend/app/lease.py`): Ed25519-signed statement of who the person is, their organization, role and plan.
  The hosted server issues it (`POST /api/auth/lease`, needs a normal sign-in and `LEASE_PRIVATE_KEY`); the local server
  verifies it with `LEASE_PUBLIC_KEY`. Nothing is checked over the network. Expired or altered lease = "sign in again".
* **Files**: *Add data from disk* reads any drive in place (no upload), large files are staged to fast local disk first.
* **Mode switch**: `POLYGIS_LOCAL=0` gives the old all-online app; `POLYGIS_LOCAL=1` forces local (development).

## Needs the internet / works without

| Needs the internet | Works offline once signed in (14 days) |
|---|---|
| Signing in (and again when the lease ends) | Import, tables, selection, editing of local data |
| Online basemaps and their label fonts | Geoprocessing, raster tools, CRS and reprojection |
| Global terrain / 3D | Map Studio layouts and PDF export, symbology |
| Satellite imagery search, Earth Engine, flight tracking, e-mail / WhatsApp alerts | Workspace database, GeoPackage export, `.polygis` files |
| Linked layers from other GeoEstate apps; publishing to the cloud | Your own layers on a blank map |

Not in this first build: offline basemaps, automatic lease renewal while online (sign in again to renew), updates that
send only the changed parts, publishing local projects to the cloud.

## Size (estimates; the workflow prints the real numbers)

Runtime about 2 GB installed, installer roughly 0.7 to 1.2 GB. Measured Docker images today: PolyGIS 1.39 GB,
PostGIS 853 MB. The web app is 4 MB and the backend code 3 MB, which is all an update needs to ship once updates are split.

## One-off setup

1. **Make the key pair** (once, on the hosted server; the private half never leaves it):
   `docker exec polygis-polygis-1 python -c "from app import lease; s,p=lease.new_keypair(); print('LEASE_PRIVATE_KEY='+s); print('LEASE_PUBLIC_KEY='+p)"`
2. Put `LEASE_PRIVATE_KEY=...` in the hosted server's environment (`infra/env/polygis.env`) and restart it.
3. In GitHub: Settings > Secrets and variables > Actions > **Variables**: `POLYGIS_LEASE_PUBLIC_KEY` = the public key.
4. Actions > **Desktop local (offline-capable Windows installer)** > Run workflow. The artifact is the installer.

## What is checked where

* Linux, in CI and by hand: the lease (`backend/tests/test_lease.py`) and the runtime end to end against a real
  PostgreSQL + PostGIS (`desktop/test/runtime.test.js` with `POLYGIS_E2E=1`).
* Windows, in the workflow before it packages: the same end-to-end test against the bundled runtime.
* By a person: the installer on a clean Windows PC (install, sign in, import a file, go offline, reopen).
