"""Server-side ingest of large (gigabyte / national) vector datasets.

An admin places a file in the server's ingest directory (POLYGIS_INGEST_DIR); PolyGIS streams it
straight into PostGIS in a background job, far past the ordinary upload/feature caps, and marks the
layer `big` so the map draws it from vector tiles while bulk table/export stay guarded.

The file never travels through the browser, so size is bounded only by the server's disk and the
database — not by an HTTP upload.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from uuid import UUID

import anyio
import psycopg
from fastapi import APIRouter, Depends
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from .. import gisdata
from ..audit import audit
from ..config import settings
from ..db import OPTIONS, get_conn
from ..errors import Problem
from ..identity import need
from . import layers as L

router = APIRouter(tags=["imports"])
log = logging.getLogger("imports")


def _browse_roots() -> list[Path]:
    return [Path(x.strip()).resolve() for x in settings.browse_roots.split(",") if x.strip() and Path(x.strip()).is_dir()]


def _within(p: Path, roots: list[Path]) -> bool:
    return any(p == r or r in p.parents for r in roots)


def _browse_ok(user) -> None:
    from ..identity import RANK
    need_rank = RANK["editor"] if _browse_roots() else RANK["admin"]
    if RANK[user["role"]] < need_rank:
        raise Problem(403, "Only admins can do this." if not _browse_roots() else "Only editors and admins can do this.",
                      code="forbidden")
    if not user.get("can_write"):
        raise Problem(403, "This organization is read-only.", code="licence_expired")


def _root() -> Path:
    if not settings.ingest_dir:
        raise Problem(409, "Server-side import is not set up. Set POLYGIS_INGEST_DIR to a folder on the server.",
                      code="ingest_disabled")
    return Path(settings.ingest_dir)


def _source_path(name: str) -> Path:
    """Resolve a source file: an absolute path under a browse root, or a file name in the ingest directory."""
    if name.startswith("/") or (len(name) > 2 and name[1] == ":"):
        p = Path(name).resolve()
        if not _within(p, _browse_roots()) or not (p.is_file() or (p.is_dir() and p.name.lower().endswith(".gdb"))):
            raise Problem(404, "That file is not in a folder PolyGIS may read.", code="not_found")
        return p
    root = _root().resolve()
    p = (root / name).resolve()
    if root != p.parent or not p.is_file():
        raise Problem(404, "That file is not in the server ingest folder.", code="not_found")
    return p


class StartIn(BaseModel):
    source: str = Field(min_length=1, max_length=400, description="File name inside the server ingest folder")
    name: str = Field(min_length=1, max_length=200, description="Name for the new layer")
    layer: str | None = Field(None, max_length=200, description="Layer inside a geodatabase / GeoPackage")
    epsg: int | None = Field(None, description="Source EPSG, when the file has no usable .prj / CRS")


@router.get("/imports/browse", summary="Browse the local disk folders PolyGIS may read")
async def browse(path: str = "", user=Depends(need("viewer"))):
    roots = _browse_roots()
    if not roots:
        raise Problem(409, "Local-disk browsing is not set up. Set POLYGIS_BROWSE_ROOTS to the folders PolyGIS may read.",
                      code="browse_disabled")
    _browse_ok(user)
    if not path:
        return {"path": "", "parent": None, "roots": [str(r) for r in roots],
                "entries": [{"name": str(r), "path": str(r), "kind": "dir", "size": 0} for r in roots]}
    p = Path(path).resolve()
    if not _within(p, roots) or not p.is_dir():
        raise Problem(404, "That folder is not available.", code="not_found")
    entries = []
    try:
        def _isdir(x: Path) -> bool:
            try:
                return x.is_dir()
            except OSError:
                return False
        for c in sorted(p.iterdir(), key=lambda x: (not _isdir(x), x.name.lower())):
            if c.name.startswith(".") or c.name.startswith("$"):
                continue
            try:
                if c.is_dir() and c.name.lower().endswith(".gdb"):       # an Esri file geodatabase is a folder, but one dataset
                    entries.append({"name": c.name, "path": str(c), "kind": "file", "size": 0})
                elif c.is_dir():
                    entries.append({"name": c.name, "path": str(c), "kind": "dir", "size": 0})
                elif c.suffix.lower() in gisdata.EXTENSIONS:
                    entries.append({"name": c.name, "path": str(c), "kind": "file", "size": c.stat().st_size})
            except OSError:
                continue
    except PermissionError:
        raise Problem(403, "PolyGIS cannot read that folder.", code="forbidden") from None
    parent = str(p.parent) if p not in roots and _within(p.parent, roots) else ""
    return {"path": str(p), "parent": parent if p not in roots else "", "entries": entries[:2000]}


@router.get("/imports/layers", summary="The layers inside a file or geodatabase")
async def file_layers(path: str, user=Depends(need("viewer"))):
    _browse_ok(user)
    p = _source_path(path)

    def look():
        import pyogrio
        out = []
        for name, gt in pyogrio.list_layers(str(p)):
            if gt is None:
                continue
            try:
                n = int(pyogrio.read_info(str(p), layer=str(name)).get("features") or 0)
            except Exception:  # noqa: BLE001
                n = 0
            out.append({"name": str(name), "geometry_type": str(gt), "features": n})
        return out
    try:
        return {"layers": await anyio.to_thread.run_sync(look)}
    except Exception as e:  # noqa: BLE001
        raise Problem(422, f"PolyGIS cannot read that file: {e}"[:300], code="unreadable") from None


@router.get("/imports/sources", summary="Files waiting in the server ingest folder (admin)")
async def sources(user=Depends(need("admin"))):
    root = _root()
    out = []
    if root.is_dir():
        for p in sorted(root.iterdir()):
            if p.is_file() and not p.name.startswith("."):
                out.append({"name": p.name, "size": p.stat().st_size})
    return {"dir": str(root), "files": out}


@router.get("/projects/{project_id}/imports", summary="Large-dataset imports for a project")
async def list_imports(project_id: UUID, user=Depends(need()), conn=Depends(get_conn)):
    await _project_org(conn, project_id, user)
    cur = await conn.execute(
        "SELECT id, layer_id, source, name, status, features, total, message, created_by_name, created_at, updated_at "
        "FROM imports WHERE project_id = %s AND org_id = %s ORDER BY created_at DESC LIMIT 50",
        (project_id, user["org_id"]))
    return {"imports": await cur.fetchall()}


@router.get("/imports/{import_id}", summary="How a large-dataset import is going")
async def get_import(import_id: UUID, user=Depends(need()), conn=Depends(get_conn)):
    cur = await conn.execute(
        "SELECT id, project_id, layer_id, source, name, status, features, total, message, created_at, updated_at "
        "FROM imports WHERE id = %s AND org_id = %s", (import_id, user["org_id"]))
    r = await cur.fetchone()
    if not r:
        raise Problem(404, "Import not found.", code="not_found")
    return r


@router.post("/projects/{project_id}/imports", summary="Start a large-dataset import from the server (admin)")
async def start(project_id: UUID, body: StartIn, user=Depends(need("viewer")), conn=Depends(get_conn)):
    _browse_ok(user)
    await _project_org(conn, project_id, user)
    path = _source_path(body.source)
    # Read just the header (fast) to shape the layer and catch CRS/geometry problems before we start.
    try:
        meta = await anyio.to_thread.run_sync(lambda: gisdata.large_meta(path, body.layer, body.epsg))
    except gisdata.ReadError as e:
        raise Problem(422, str(e), code="unreadable") from None

    pos = await L._next_position(conn, project_id)
    cur = await conn.execute(
        "INSERT INTO layers (project_id, org_id, name, geometry_type, fields, style, position, source, created_by, big) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, true) RETURNING id",
        (project_id, user["org_id"], body.name[:200], meta["geometry_type"], Jsonb(meta["fields"]),
         Jsonb(L.default_style(meta["geometry_type"], pos)), pos,
         Jsonb({"filename": Path(body.source).name, "crs": meta["crs"], "big": True}), user["id"]))
    layer_id = (await cur.fetchone())["id"]
    cur = await conn.execute(
        "INSERT INTO imports (org_id, project_id, layer_id, source, name, status, total, created_by, created_by_name) "
        "VALUES (%s, %s, %s, %s, %s, 'queued', %s, %s, %s) RETURNING id, status, features, total, name, layer_id",
        (user["org_id"], project_id, layer_id, body.source, body.name[:200], meta["total"] or None, user["id"], user["name"]))
    imp = await cur.fetchone()
    await audit(conn, user, "import.start", "layer", layer_id, source=body.source, features=meta["total"])

    asyncio.create_task(anyio.to_thread.run_sync(
        _ingest_sync, imp["id"], layer_id, str(path), int(meta["srid"]), int(settings.ingest_batch), body.layer))
    return imp


async def _project_org(conn, project_id, user) -> None:
    cur = await conn.execute("SELECT 1 FROM projects WHERE id = %s AND org_id = %s", (project_id, user["org_id"]))
    if not await cur.fetchone():
        raise Problem(404, "Project not found.", code="not_found")


def _stage_local(path: Path):
    """Copy a source onto the server's own fast disk in one sequential pass, and return (path to read, folder to delete).
    Reading in scattered pieces straight from a mounted Windows drive (or out of a zip, which must decompress from the
    start for every batch) is many times slower than a single copy then reading locally. Small files are read in place."""
    import shutil
    import tempfile
    import zipfile
    name = path.name.lower()
    try:
        if path.is_dir():
            size = sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
        elif name.endswith((".shp", ".tab", ".mif")):          # count its companion files too
            size = sum(f.stat().st_size for f in path.parent.iterdir() if f.is_file() and f.stem.lower() == path.stem.lower())
        else:
            size = path.stat().st_size
        if size < 8 * 1024 * 1024:
            return path, None
        tmp = Path(tempfile.mkdtemp(prefix="polygis-stage-"))
        if shutil.disk_usage(tmp).free < size * 4:           # not enough room: read in place instead
            shutil.rmtree(tmp, ignore_errors=True)
            return path, None
        if path.is_dir():                                      # an Esri file geodatabase folder
            dest = tmp / path.name
            shutil.copytree(path, dest)
            return dest, tmp
        if name.endswith(".zip"):
            with zipfile.ZipFile(path) as z:
                z.extractall(tmp)
            for ext in gisdata.IN_ZIP:
                hit = next((f for f in sorted(tmp.rglob("*")) if f.is_file() and f.name.lower().endswith(ext)), None)
                if hit:
                    return hit, tmp
            gdb = next((f for f in tmp.rglob("*.gdb") if f.is_dir()), None)
            if gdb:
                return gdb, tmp
            shutil.rmtree(tmp, ignore_errors=True)
            return path, None
        stem = path.stem.lower()
        for sib in path.parent.iterdir():                      # a Shapefile's .shx .dbf .prj .cpg sit beside it
            if sib.is_file() and (sib == path or (sib.stem.lower() == stem and name.endswith((".shp", ".tab", ".mif")))):
                shutil.copy2(sib, tmp / sib.name)
        return tmp / path.name, tmp
    except Exception:  # noqa: BLE001
        log.exception("staging %s failed; reading in place", path)
        return path, None


# ---- the background worker (its own synchronous connection, run in a thread) -------------------
def _ingest_sync(import_id, layer_id, path: str, srid: int, chunk: int, layer: str | None = None) -> None:
    tmp = f"ing_{import_id.hex}"
    conn = psycopg.connect(settings.database_url, autocommit=True, options=OPTIONS)
    count = 0
    t0 = time.perf_counter()
    stage_dir = None
    try:
        path_p, stage_dir = _stage_local(Path(path))
        t_stage = time.perf_counter() - t0
        conn.execute("SET statement_timeout = 0")        # the app's 30 s per-statement limit is for web requests, not a national load
        conn.execute("SET synchronous_commit = off")     # the layer is deleted if the import fails, so no need to fsync every step
        conn.execute("UPDATE imports SET status = 'running', updated_at = now() WHERE id = %s", (import_id,))
        conn.execute(f'CREATE UNLOGGED TABLE "{tmp}" (wkb text, props text)')
        buf: list[tuple[bytes, dict]] = []

        def flush():
            nonlocal count
            if not buf:
                return
            with conn.cursor() as cur, cur.copy(f'COPY "{tmp}" (wkb, props) FROM STDIN') as cp:
                for g, p in buf:
                    cp.write_row((g.hex(), json.dumps(p, default=str, ensure_ascii=False)))
            count += len(buf)
            buf.clear()
            conn.execute("UPDATE imports SET features = %s, updated_at = now() WHERE id = %s", (count, import_id))

        for g, p in gisdata.stream_batches(path_p, layer, batch=chunk):
            buf.append((g, p))
            if len(buf) >= chunk:
                flush()
        flush()

        t_read = time.perf_counter() - t0 - t_stage
        # One bulk reprojection into the real features table (PostGIS does it in C).
        conn.execute(
            'INSERT INTO features (layer_id, geom, props) '
            'SELECT %s, ST_Transform(ST_SetSRID(ST_Force2D(ST_GeomFromWKB(decode(wkb, \'hex\'))), %s), 4326), props::jsonb '
            f'FROM "{tmp}"',
            (layer_id, srid))
        conn.execute(f'DROP TABLE IF EXISTS "{tmp}"')
        # Count and extent once, here, so opening the project never has to scan millions of rows again.
        conn.execute("UPDATE layers SET stats = (SELECT jsonb_build_object('count', count(*), "
                     "'bbox', CASE WHEN ST_Extent(geom) IS NULL THEN NULL ELSE jsonb_build_array(ST_XMin(ST_Extent(geom)), "
                     "ST_YMin(ST_Extent(geom)), ST_XMax(ST_Extent(geom)), ST_YMax(ST_Extent(geom))) END) "
                     "FROM features WHERE layer_id = %s) WHERE id = %s", (layer_id, layer_id))
        t_all = time.perf_counter() - t0
        note = f"copy {t_stage:.1f}s, read {t_read:.1f}s, load {t_all - t_stage - t_read:.1f}s"
        conn.execute("UPDATE imports SET status = 'done', features = %s, message = %s, updated_at = now() WHERE id = %s",
                     (count, note, import_id))
        log.info("large import %s done: %s features (%s)", import_id, count, note)
    except Exception as e:  # noqa: BLE001
        log.exception("large import %s failed", import_id)
        try:
            conn.execute(f'DROP TABLE IF EXISTS "{tmp}"')
            conn.execute("DELETE FROM layers WHERE id = %s", (layer_id,))   # remove the empty layer
        except Exception:  # noqa: BLE001
            pass
        try:
            conn.execute("UPDATE imports SET status = 'failed', layer_id = NULL, message = %s, updated_at = now() WHERE id = %s",
                         (str(e)[:500], import_id))
        except Exception:  # noqa: BLE001
            pass
    finally:
        conn.close()
        if stage_dir:
            import shutil
            shutil.rmtree(stage_dir, ignore_errors=True)


def backfill_stats() -> None:
    """Compute the stored count and extent for big layers loaded before stats existed (once, in the background)."""
    try:
        conn = psycopg.connect(settings.database_url, autocommit=True, options=OPTIONS)
    except Exception:  # noqa: BLE001
        return
    try:
        conn.execute("SET statement_timeout = 0")
        ids = [r[0] for r in conn.execute("SELECT id FROM layers WHERE big AND stats IS NULL AND data_id IS NULL").fetchall()]
        for lid in ids:
            conn.execute("UPDATE layers SET stats = (SELECT jsonb_build_object('count', count(*), "
                         "'bbox', CASE WHEN ST_Extent(geom) IS NULL THEN NULL ELSE jsonb_build_array(ST_XMin(ST_Extent(geom)), "
                         "ST_YMin(ST_Extent(geom)), ST_XMax(ST_Extent(geom)), ST_YMax(ST_Extent(geom))) END) "
                         "FROM features WHERE layer_id = %s) WHERE id = %s", (lid, lid))
            log.info("stored stats for big layer %s", lid)
    except Exception:  # noqa: BLE001
        log.exception("stats backfill failed")
    finally:
        conn.close()
