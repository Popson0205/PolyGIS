"""Layers: importing files, empty layers to draw in, styling and labels, fields, the attribute table, selection,
vector tiles for the map, and export."""
import json
import re
import shutil
import tempfile
from pathlib import Path
from typing import Literal
from uuid import UUID

import anyio
import shapely
from fastapi import APIRouter, Depends, File, Form, Query, Response, UploadFile
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, model_validator

from .. import gisdata
from ..audit import audit
from ..config import settings
from ..db import get_conn
from ..errors import Problem
from ..identity import need
from .projects import project_of

router = APIRouter(tags=["layers"])

PALETTE = ["#2f6db5", "#e07b1f", "#2f8a3b", "#c0392b", "#7d4fb0", "#1f9aa0", "#b58a1b", "#d14f8f", "#55606e", "#6b8e23"]
FIELD_NAME = re.compile(r"^[^\x00-\x1f\"\\]{1,64}$")

# The layer row plus the data layer it draws (a copy in another map shares its source's features). Counts and extents
# are added by with_stats(): a stored value for big layers, otherwise one small indexed query per layer. They are NOT a
# join here: the planner cannot know how few rows a small layer has when its id comes from a join, so it scanned the whole
# features table (tens of seconds once millions of rows share it).
LAYER_SQL = ("SELECT l.*, src.big AS src_big, src.stats AS src_stats FROM layers l "
             "LEFT JOIN layers src ON src.id = coalesce(l.data_id, l.id) ")


async def with_stats(conn, rows: list[dict]) -> list[dict]:
    seen: dict = {}
    for r in rows:
        big, st = r.pop("src_big", False), r.pop("src_stats", None)
        if big and st:
            r["feature_count"] = int(st.get("count") or 0)
            r["bbox"] = st.get("bbox")
            continue
        key = r.get("data_id") or r["id"]
        if key not in seen:
            cur = await conn.execute("SELECT count(*) AS n, ST_Extent(geom) AS e FROM features WHERE layer_id = %s", (key,))
            f = await cur.fetchone()
            e = f["e"]
            seen[key] = (f["n"], None)
            if e is not None:
                cur = await conn.execute("SELECT ARRAY[ST_XMin(%s::box2d), ST_YMin(%s::box2d), ST_XMax(%s::box2d), ST_YMax(%s::box2d)] AS b", (e, e, e, e))
                seen[key] = (f["n"], (await cur.fetchone())["b"])
        r["feature_count"], r["bbox"] = seen[key]
    return rows


def default_style(kind: str, n: int) -> dict:
    color = PALETTE[n % len(PALETTE)]
    return {"type": "single", "color": color, "stroke": "#ffffff" if kind == "Point" else color, "width": 2 if kind == "LineString" else 1,
            "size": 6, "opacity": 0.35 if kind == "Polygon" else 0.9}


async def layers_of(conn, project_id) -> list[dict]:
    cur = await conn.execute(LAYER_SQL + "WHERE l.project_id = %s ORDER BY l.position, l.created_at", (project_id,))
    return [_shape(r) for r in await with_stats(conn, await cur.fetchall())]


def _shape(r: dict) -> dict:
    r["feature_count"] = r.get("feature_count") or 0
    if r.get("geometry_type") == "Raster" and r.get("raster"):
        r["bbox"] = r["raster"]["bbox"]
        from .. import rasters
        if not rasters.stored(r["raster"].get("key")):
            r["raster"] = {**r["raster"], "missing": True}
    r["version"] = int(r["updated_at"].timestamp() * 1000)
    return r


async def layer_of(conn, layer_id, user, lock: bool = False) -> dict:
    cur = await conn.execute(LAYER_SQL + "WHERE l.id = %s AND l.org_id = %s", (layer_id, user["org_id"]))
    r = await cur.fetchone()
    if not r:
        raise Problem(404, "Layer not found.", code="not_found")
    await with_stats(conn, [r])
    if lock:
        await conn.execute("SELECT 1 FROM layers WHERE id = %s FOR UPDATE", (layer_id,))
    return _shape(r)


def not_linked(layer: dict) -> None:
    """A layer that follows another GeoEstate app (Land Registry's parcels, FarmScan's farms, a Geohub form) is changed
    there, not here: refreshing it would undo edits made in PolyGIS."""
    lk = (layer.get("source") or {}).get("linked")
    if lk:
        raise Problem(409, f"{layer['name']} follows {lk.get('app_name') or 'another app'}: change it there, then refresh it here. "
                           "To edit a copy, export it and add it as a new layer.", code="linked_layer")


async def _next_position(conn, project_id) -> int:
    cur = await conn.execute("SELECT COALESCE(max(position), -1) + 1 AS n FROM layers WHERE project_id = %s", (project_id,))
    return (await cur.fetchone())["n"]


async def _touch(conn, layer_id, project_id=None) -> None:
    # every layer showing the same data (in other maps) draws it again too
    await conn.execute("UPDATE layers SET updated_at = clock_timestamp() WHERE coalesce(data_id, id) = layer_data(%s)", (layer_id,))
    if project_id:
        await conn.execute("UPDATE projects SET updated_at = now() WHERE id = %s", (project_id,))


# ---------- adding layers ----------
VECTOR_MAIN = (".shp", ".mif", ".tab", ".gpkg", ".fgb", ".gdb")


async def _save_all(files: list[UploadFile], most_mb: int) -> tuple[Path, Path, str]:
    """Every file chosen, saved side by side (a Shapefile's .shp, .shx, .dbf and .prj; a picture and its world file), and
    which one to open: a zip, then a main data file, then the first."""
    d = Path(tempfile.mkdtemp(prefix="polygis-up-"))
    size, most = 0, most_mb * 1024 * 1024
    saved = []
    for f in files:
        name = Path(f.filename or "upload").name or "upload"
        p = d / name
        with open(p, "wb") as out:
            while chunk := await f.read(4 * 1024 * 1024):
                size += len(chunk)
                if size > most:
                    shutil.rmtree(d, ignore_errors=True)
                    raise Problem(413, f"The files come to more than {most_mb} MB.", code="too_large")
                out.write(chunk)
        saved.append(p)
    if not size:
        shutil.rmtree(d, ignore_errors=True)
        raise Problem(422, "The file is empty.", code="validation")
    from . import rasters as rr
    low = lambda p: p.name.lower()  # noqa: E731
    main = (next((p for p in saved if low(p).endswith(".zip")), None)
            or next((p for p in saved if low(p).endswith(VECTOR_MAIN)), None)
            or next((p for p in saved if rr.is_raster(p.name) and not low(p).endswith(rr.SIDECARS)), None)
            or next((p for p in saved if low(p).endswith(gisdata.EXTENSIONS) and not low(p).endswith((".shx", ".dbf", ".prj", ".cpg"))), None)
            or saved[0])
    return d, main, main.name


@router.post("/projects/{project_id}/layers/import", status_code=201,
             summary="Add the layers in a file, or in several files chosen together (a Shapefile's parts, a picture and its world "
                     "file): any vector or raster format GDAL reads")
async def import_layers(project_id: UUID, file: UploadFile = File(...), extra: list[UploadFile] = File(default=[]), epsg: int | None = Form(None),
                        place: str | None = Form(None, description="west,south,east,north: put a picture without coordinates here, to georeference later"),
                        user=Depends(need("editor", write=True)), conn=Depends(get_conn)):
    await project_of(conn, project_id, user)
    from . import rasters as rasters_router
    if epsg is not None:
        from .projects import _epsg_ok
        _epsg_ok(epsg)
    view = None
    if place:
        try:
            view = tuple(float(x) for x in place.split(","))
            assert len(view) == 4 and view[0] < view[2] and view[1] < view[3]
        except (ValueError, AssertionError):
            raise Problem(422, "place is west,south,east,north.", code="validation") from None
    raster_ish = rasters_router.is_raster(file.filename or "") or any(rasters_router.is_raster(x.filename or "") for x in extra)
    d, path, name = await _save_all([file, *extra], settings.max_raster_mb if raster_ish else settings.max_upload_mb)
    try:
        low = name.lower()
        as_raster = (rasters_router.is_raster(name) and not low.endswith((".kml", ".kmz", ".xml", ".gpkg", ".sqlite", ".vrt")) or
                     low.endswith(".zip") and rasters_router.raster_zip(path))
        if as_raster:
            return [await rasters_router.import_raster(conn, project_id, path, name, epsg, user, view)]
        try:
            read = await anyio.to_thread.run_sync(lambda: gisdata.read_file(path, name, epsg, settings.max_features))
        except gisdata.ReadError as e:
            # a GeoPackage, MBTiles, KMZ or VRT may hold a raster instead of features
            if low.endswith((".gpkg", ".mbtiles", ".vrt", ".sqlite", ".kmz", ".xml")):
                try:
                    return [await rasters_router.import_raster(conn, project_id, path, name, epsg, user)]
                except Problem:
                    pass
            raise Problem(422, str(e), code="unreadable") from None
    finally:
        shutil.rmtree(d, ignore_errors=True)
    pos = await _next_position(conn, project_id)
    made = []
    for i, lay in enumerate(read):
        cur = await conn.execute(
            "INSERT INTO layers (project_id, org_id, name, geometry_type, fields, style, position, source, created_by) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (project_id, user["org_id"], lay.name[:200], lay.geometry_type, Jsonb(lay.fields),
             Jsonb(default_style(lay.geometry_type, pos + i)), pos + i,
             Jsonb({"filename": name, "crs": lay.crs, "dropped": lay.dropped}), user["id"]))
        lid = (await cur.fetchone())["id"]
        await _copy_features(conn, lid, lay.geoms, lay.props, user["id"])
        made.append(lid)
        await audit(conn, user, "layer.import", "layer", lid, name=lay.name, file=name, features=len(lay.geoms))
    await _touch(conn, made[0], project_id)
    return [await layer_of(conn, x, user) for x in made]


async def _copy_features(conn, layer_id, geoms, props, actor) -> None:
    import json
    async with conn.cursor().copy("COPY features (layer_id, geom, props, updated_by) FROM STDIN") as cp:
        for g, p in zip(geoms, props):
            g = shapely.set_srid(g, 4326)
            await cp.write_row((str(layer_id), shapely.to_wkb(g, hex=True, include_srid=True), json.dumps(p), str(actor)))


class FieldIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    type: Literal["string", "integer", "number", "boolean", "date"] = "string"


class NewLayerIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    geometry_type: Literal["Point", "LineString", "Polygon"]
    fields: list[FieldIn] = Field(default_factory=list, max_length=200)


def _fields_ok(fields: list[dict]) -> list[dict]:
    seen = set()
    for f in fields:
        if not FIELD_NAME.match(f["name"]):
            raise Problem(422, f"“{f['name']}” cannot be a field name.", code="validation", fields={"fields": ["name"]})
        if f["name"].lower() in seen:
            raise Problem(422, f"There are two fields called {f['name']}.", code="validation", fields={"fields": ["twice"]})
        seen.add(f["name"].lower())
    return fields


async def _feature_collection(conn, layer_id, limit: int) -> dict:
    """A layer's features as a GeoJSON FeatureCollection (for handing to the notebook as a GeoDataFrame)."""
    cur = await conn.execute(
        "SELECT id, ST_AsGeoJSON(geom) AS g, props FROM features WHERE layer_id = layer_data(%s) ORDER BY id LIMIT %s",
        (layer_id, limit + 1))
    rows = await cur.fetchall()
    truncated = len(rows) > limit
    feats = [{"type": "Feature", "id": r["id"], "geometry": json.loads(r["g"]) if r["g"] else None, "properties": r["props"]}
             for r in rows[:limit]]
    return {"type": "FeatureCollection", "features": feats}, truncated


async def _insert_layer(conn, project_id, org_id, name: str, lay, actor, filename: str) -> UUID:
    """Create one layer from a parsed gisdata layer (geoms + props), as import does."""
    pos = await _next_position(conn, project_id)
    cur = await conn.execute(
        "INSERT INTO layers (project_id, org_id, name, geometry_type, fields, style, position, source, created_by) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (project_id, org_id, name[:200], lay.geometry_type, Jsonb(lay.fields),
         Jsonb(default_style(lay.geometry_type, pos)), pos, Jsonb({"filename": filename, "crs": lay.crs, "dropped": lay.dropped}), actor))
    lid = (await cur.fetchone())["id"]
    await _copy_features(conn, lid, lay.geoms, lay.props, actor)
    return lid


class NotebookIn(BaseModel):
    code: str = Field(min_length=1, max_length=100_000)
    layer_id: UUID | None = Field(None, description="Load this layer as `gdf` (else `gdf` is empty)")
    output_name: str | None = Field(None, max_length=200, description="Name for the layer made from `result`")


@router.post("/projects/{project_id}/notebook/run", summary="Run Python against a layer, server-side")
async def notebook_run(project_id: UUID, body: NotebookIn, user=Depends(need("editor", write=True)), conn=Depends(get_conn)):
    from .. import notebook
    if not notebook.enabled():
        raise Problem(403, "The notebook is turned off on this server.", code="disabled")
    await project_of(conn, project_id, user)
    fc, truncated = ({"type": "FeatureCollection", "features": []}, False)
    if body.layer_id:
        await layer_of(conn, body.layer_id, user)                 # the user may read this layer
        fc, truncated = await _feature_collection(conn, body.layer_id, settings.max_features)
    res = await anyio.to_thread.run_sync(lambda: notebook.run(body.code, fc))
    res["input_truncated"] = truncated
    if res.get("kind") == "layer" and res.get("geojson"):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "result.geojson"
            p.write_text(res.pop("geojson"))
            try:
                read = await anyio.to_thread.run_sync(lambda: gisdata.read_file(p, "result.geojson", None, settings.max_features))
            except gisdata.ReadError as e:
                res["kind"] = "none"; res["error"] = f"The result could not be read back as a layer: {e}"
                return res
            name = (body.output_name or "Notebook result").strip()[:200]
            lid = await _insert_layer(conn, project_id, user["org_id"], name, read[0], user["id"], "notebook")
            await _touch(conn, lid, project_id)
            await audit(conn, user, "notebook.layer", "layer", lid, name=name, features=len(read[0].geoms))
            res["layer"] = await layer_of(conn, lid, user)
    else:
        await audit(conn, user, "notebook.run", "project", project_id, kind=res.get("kind"))
    return res


@router.post("/projects/{project_id}/layers", status_code=201, summary="Add an empty layer to draw in")
async def new_layer(project_id: UUID, body: NewLayerIn, user=Depends(need("editor", write=True)), conn=Depends(get_conn)):
    await project_of(conn, project_id, user)
    fields = _fields_ok([f.model_dump() for f in body.fields])
    pos = await _next_position(conn, project_id)
    cur = await conn.execute(
        "INSERT INTO layers (project_id, org_id, name, geometry_type, fields, style, position, source, created_by) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (project_id, user["org_id"], body.name.strip(), body.geometry_type, Jsonb(fields),
         Jsonb(default_style(body.geometry_type, pos)), pos, Jsonb({"drawn": True}), user["id"]))
    lid = (await cur.fetchone())["id"]
    await audit(conn, user, "layer.create", "layer", lid, name=body.name.strip())
    await _touch(conn, lid, project_id)
    return await layer_of(conn, lid, user)


# ---------- changing a layer ----------
class MilIn(BaseModel):
    """Military symbols (MIL-STD-2525C / APP-6) on a point layer."""
    sidc: str = Field("SFGPU----------", pattern=r"^[A-Za-z0-9*-]{10,30}$", description="The code for all features, or where the field is empty")
    sidc_field: str | None = Field(None, description="The field holding each feature's code")
    designation_field: str | None = Field(None, description="Unique designation, written to the right of the symbol")
    higher_field: str | None = Field(None, description="Higher formation, written below the designation")
    size: float = Field(36, ge=12, le=120)


class StyleIn(BaseModel):
    type: Literal["single", "categorized", "graduated", "milsymbol"] = "single"
    mil: MilIn | None = None
    color: str = Field("#2f6db5", pattern=r"^#[0-9a-fA-F]{6}$")
    stroke: str = Field("#ffffff", pattern=r"^#[0-9a-fA-F]{6}$")
    width: float = Field(1, ge=0, le=20)
    size: float = Field(6, ge=1, le=40)
    opacity: float = Field(0.8, ge=0, le=1)
    field: str | None = None
    categories: list[dict] = Field(default_factory=list, max_length=200, description="[{value, color, label?}]")
    classes: list[dict] = Field(default_factory=list, max_length=20, description="[{min, max, color}] for graduated")
    method: Literal["quantile", "equal", "manual"] = "quantile"
    ramp: str = Field("", max_length=40)
    extrude: "Extrude | None" = Field(None, description="Polygons drawn in 3D: a height from a field (times scale) or a fixed height")


class Extrude(BaseModel):
    field: str | None = None
    height: float = Field(10, ge=0, le=10000, description="Metres, when there is no field")
    scale: float = Field(1, gt=0, le=1000, description="Metres per unit of the field (e.g. 3 for storeys)")
    base: float = Field(0, ge=0, le=10000)


StyleIn.model_rebuild()


HEX = r"^#[0-9a-fA-F]{6}$"
ANCHORS = Literal["auto", "center", "top", "bottom", "left", "right", "top-left", "top-right", "bottom-left", "bottom-right"]


class LabelsIn(BaseModel):
    """A label setting: what the label says (Text), how it looks (Font) and where it goes
    (Position). Everything but the field is optional, so labels saved before keep working."""
    field: str
    # Class
    expression: str = Field("", max_length=500, description="Text with {field} placeholders, e.g. “{name} ({population})”; empty: the field")
    min_zoom: float = Field(0, ge=0, le=24, description="Shown from this zoom in")
    max_zoom: float = Field(24, ge=0, le=24, description="Hidden past this zoom")
    # Symbol
    font: Literal["regular", "bold", "italic"] = "regular"
    size: float = Field(12, ge=6, le=40)
    color: str = Field("#1a2233", pattern=HEX)
    opacity: float = Field(1, ge=0, le=1)
    halo: str = Field("#ffffff", pattern=HEX)
    halo_width: float = Field(1.4, ge=0, le=10, description="Outline (halo) width in pixels; 0 for none")
    halo_blur: float = Field(0, ge=0, le=10)
    case: Literal["normal", "upper", "lower"] = "normal"
    letter_spacing: float = Field(0, ge=-0.5, le=2, description="In ems")
    rotation: float = Field(0, ge=-360, le=360, description="Degrees, clockwise")
    rotation_field: str | None = Field(None, description="Turned by this field's degrees instead")
    # Position
    anchor: ANCHORS = Field("auto", description="Points: where the label sits; auto tries around the point")
    offset: float = Field(4, ge=0, le=60, description="Pixels from the point")
    line_placement: Literal["along", "horizontal"] = "along"
    line_spacing: float = Field(250, ge=20, le=2000, description="Pixels between repeated labels along a line")
    wrap: float = Field(10, ge=0, le=100, description="Wrap after about this many characters; 0 never")
    allow_overlap: bool = Field(False, description="Never remove labels that collide")

    @model_validator(mode="after")
    def _zoom_order(self):
        if self.max_zoom <= self.min_zoom:
            raise ValueError("The largest zoom to show labels at must be above the smallest.")
        return self


class LayerPatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200)
    visible: bool | None = None
    style: StyleIn | None = None
    labels: LabelsIn | None = None
    clear_labels: bool = False


def _has_field(layer: dict, name: str | None) -> None:
    if name and name not in {f["name"] for f in layer["fields"]}:
        raise Problem(422, f"{layer['name']} has no field called {name}.", code="validation", fields={"field": ["unknown"]})


@router.patch("/layers/{layer_id}", summary="Rename, show or hide, style and label a layer")
async def update_layer(layer_id: UUID, body: LayerPatch, user=Depends(need("editor", write=True)), conn=Depends(get_conn)):
    layer = await layer_of(conn, layer_id, user, lock=True)
    sets, vals = [], []
    if body.name is not None:
        sets.append("name = %s"); vals.append(body.name.strip())
    if body.visible is not None:
        sets.append("visible = %s"); vals.append(body.visible)
    if body.style is not None:
        st = body.style.model_dump()
        if st["type"] == "milsymbol":
            if layer["geometry_type"] != "Point":
                raise Problem(422, "Military symbols go on point layers.", code="validation", fields={"style.type": ["points only"]})
            st["mil"] = st.get("mil") or MilIn().model_dump()
            for k in ("sidc_field", "designation_field", "higher_field"):
                _has_field(layer, st["mil"].get(k))
        elif st["type"] != "single":
            if not st["field"]:
                raise Problem(422, "Choose the field to style by.", code="validation", fields={"style.field": ["missing"]})
            _has_field(layer, st["field"])
        if st.get("extrude"):
            if layer["geometry_type"] != "Polygon":
                raise Problem(422, "Only polygons can be drawn in 3D.", code="validation", fields={"style.extrude": ["polygons only"]})
            _has_field(layer, st["extrude"].get("field"))
        for c in st["categories"] + st["classes"]:
            if not re.match(r"^#[0-9a-fA-F]{6}$", str(c.get("color", ""))):
                raise Problem(422, "Every class needs a colour like #2f6db5.", code="validation", fields={"style": ["colour"]})
        sets.append("style = %s"); vals.append(Jsonb(st))
    if body.clear_labels:
        sets.append("labels = NULL")
    elif body.labels is not None:
        _has_field(layer, body.labels.field)
        _has_field(layer, body.labels.rotation_field)
        for name in re.findall(r"\{([^{}]+)\}", body.labels.expression):
            _has_field(layer, name.strip())
        sets.append("labels = %s"); vals.append(Jsonb(body.labels.model_dump()))
    if sets:
        await conn.execute(f"UPDATE layers SET {', '.join(sets)}, updated_at = clock_timestamp() WHERE id = %s", (*vals, layer_id))
    return await layer_of(conn, layer_id, user)


class OrderIn(BaseModel):
    layer_ids: list[UUID] = Field(min_length=1, description="Bottom to top")


@router.put("/projects/{project_id}/layer-order", summary="Set the drawing order, bottom to top")
async def set_order(project_id: UUID, body: OrderIn, user=Depends(need("editor", write=True)), conn=Depends(get_conn)):
    await project_of(conn, project_id, user)
    rows = await (await conn.execute("SELECT id, map_id FROM layers WHERE project_id = %s", (project_id,))).fetchall()
    given = {str(x) for x in body.layer_ids}
    groups = [{str(r["id"]) for r in rows}] + [{str(r["id"]) for r in rows if r["map_id"] == m} for m in {r["map_id"] for r in rows}]
    if given not in groups or len(body.layer_ids) != len(given):     # every layer of the project, or of one of its maps, once
        raise Problem(422, "Give every layer of the map once.", code="validation", fields={"layer_ids": ["mismatch"]})
    for i, lid in enumerate(body.layer_ids):
        await conn.execute("UPDATE layers SET position = %s WHERE id = %s", (i, lid))
    return await layers_of(conn, project_id)


class FieldOp(BaseModel):
    op: Literal["add", "rename", "delete"]
    name: str = Field(min_length=1, max_length=64)
    to: str | None = Field(None, min_length=1, max_length=64)
    type: Literal["string", "integer", "number", "boolean", "date"] = "string"


@router.post("/layers/{layer_id}/fields", summary="Add, rename or delete a field")
async def change_fields(layer_id: UUID, body: FieldOp, user=Depends(need("editor", write=True)), conn=Depends(get_conn)):
    layer = await layer_of(conn, layer_id, user, lock=True)
    not_linked(layer)
    fields = list(layer["fields"])
    names = [f["name"] for f in fields]
    if body.op == "add":
        fields = _fields_ok(fields + [{"name": body.name.strip(), "type": body.type}])
    else:
        if body.name not in names:
            raise Problem(404, f"{layer['name']} has no field called {body.name}.", code="not_found")
        if body.op == "rename":
            if not body.to:
                raise Problem(422, "Give the new name.", code="validation", fields={"to": ["missing"]})
            fields = _fields_ok([{**f, "name": body.to.strip()} if f["name"] == body.name else f for f in fields])
            await conn.execute("UPDATE features SET props = (props - %s) || jsonb_build_object(%s::text, props->%s) "
                               "WHERE layer_id = layer_data(%s) AND props ? %s", (body.name, body.to.strip(), body.name, layer_id, body.name))
        else:
            fields = [f for f in fields if f["name"] != body.name]
            await conn.execute("UPDATE features SET props = props - %s WHERE layer_id = layer_data(%s)", (body.name, layer_id))
        # styles and labels on a field that changed follow it, or fall back: in every map showing this data
        cur = await conn.execute("SELECT id, style, labels FROM layers WHERE coalesce(data_id, id) = layer_data(%s)", (layer_id,))
        for row in await cur.fetchall():
            st, lb = dict(row["style"]), row["labels"]
            if st.get("field") == body.name:
                st = {**st, "field": body.to.strip()} if body.op == "rename" else {**st, "type": "single", "field": None}
            if lb and lb.get("field") == body.name:
                lb = {**lb, "field": body.to.strip()} if body.op == "rename" else None
            await conn.execute("UPDATE layers SET style = %s, labels = %s WHERE id = %s", (Jsonb(st), Jsonb(lb) if lb else None, row["id"]))
    await conn.execute("UPDATE layers SET fields = %s, updated_at = clock_timestamp() WHERE id = %s", (Jsonb(fields), layer_id))
    await audit(conn, user, f"field.{body.op}", "layer", layer_id, field=body.name, to=body.to)
    return await layer_of(conn, layer_id, user)


@router.delete("/layers/{layer_id}", status_code=204, summary="Remove a layer and its features")
async def delete_layer(layer_id: UUID, user=Depends(need("editor", write=True)), conn=Depends(get_conn)):
    layer = await layer_of(conn, layer_id, user)
    async with conn.transaction():
        await hand_on(conn, layer_id)
        await conn.execute("DELETE FROM layers WHERE id = %s", (layer_id,))
    await drop_file(conn, layer)
    await audit(conn, user, "layer.delete", "layer", layer_id, name=layer["name"], features=layer["feature_count"])
    return Response(status_code=204)


async def hand_on(conn, layer_id) -> None:
    """Before a layer goes: when other maps show its data, the first of them keeps the features, and the rest
    share with it instead."""
    cur = await conn.execute("SELECT id FROM layers WHERE data_id = %s ORDER BY created_at, id", (layer_id,))
    rest = [r["id"] for r in await cur.fetchall()]
    if not rest:
        return
    heir = rest[0]
    await conn.execute("UPDATE features SET layer_id = %s WHERE layer_id = %s", (heir, layer_id))
    await conn.execute("UPDATE layers SET data_id = NULL WHERE id = %s", (heir,))
    await conn.execute("UPDATE layers SET data_id = %s WHERE data_id = %s", (heir, layer_id))


async def drop_file(conn, layer: dict) -> None:
    """A deleted raster's file goes too, unless another layer (in another map) still shows it."""
    key = (layer.get("raster") or {}).get("key")
    if not key:
        return
    cur = await conn.execute("SELECT 1 FROM layers WHERE raster->>'key' = %s LIMIT 1", (key,))
    if not await cur.fetchone():
        from .. import rasters
        await anyio.to_thread.run_sync(rasters.remove, key)


# ---------- reading features: tiles, the table, statistics ----------
@router.get("/layers/{layer_id}/tiles/{z}/{x}/{y}.pbf", summary="The layer as a Mapbox vector tile",
            response_class=Response, responses={200: {"content": {"application/vnd.mapbox-vector-tile": {}}}})
async def tile(layer_id: UUID, z: int, x: int, y: int, v: str | None = None, user=Depends(need()), conn=Depends(get_conn)):
    if not (0 <= z <= 24 and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
        raise Problem(404, "No such tile.", code="not_found")
    await layer_of(conn, layer_id, user)
    return Response(await mvt(conn, layer_id, z, x, y), media_type="application/vnd.mapbox-vector-tile",
                    headers={"Cache-Control": "private, max-age=86400" if v else "no-cache"})


HUGE_LAYER = 2_000_000      # features: from here a layer is drawn only when zoomed in (see lib/tiles.ts)
HUGE_MIN_ZOOM = 11
TILE_CAP = 60_000           # most features one tile of such a layer may hold


async def mvt(conn, layer_id, z: int, x: int, y: int) -> bytes:
    """One vector tile of a layer's features (the caller has checked who may see it)."""
    # Drop sub-pixel detail before building the tile: at low zoom a national polygon's full vertex
    # count is wasted work, so simplify to roughly the tile's own resolution (0 at the deepest zoom).
    tol = 40075016.686 / (2 ** z) / 4096.0
    # A layer of millions of features cannot fill one country-scale tile; the map does not ask, and neither do we answer.
    cur = await conn.execute("SELECT coalesce((stats->>'count')::bigint, 0) AS n FROM layers WHERE id = layer_data(%s)", (layer_id,))
    n = (await cur.fetchone() or {"n": 0})["n"]
    if n > HUGE_LAYER and z < HUGE_MIN_ZOOM:
        return b""
    cap = " LIMIT %s" if n > HUGE_LAYER else ""
    cur = await conn.execute(
        "WITH b AS (SELECT ST_TileEnvelope(%s, %s, %s) AS env) "
        "SELECT ST_AsMVT(t, 'features', 4096, 'geom', 'id') AS tile FROM ("
        "  SELECT f.id, ST_AsMVTGeom(ST_Simplify(ST_Transform(f.geom, 3857), %s), b.env, 4096, 64, true) AS geom, f.props "
        "  FROM features f, b WHERE f.layer_id = layer_data(%s) AND f.geom && ST_Transform(b.env, 4326)" + cap + ") t WHERE t.geom IS NOT NULL",
        (z, x, y, tol, layer_id, *([TILE_CAP] if cap else [])))
    return bytes((await cur.fetchone())["tile"] or b"")


class Filter(BaseModel):
    field: str
    op: Literal["=", "!=", "<", "<=", ">", ">=", "contains", "starts", "empty", "not_empty"]
    value: str | float | int | bool | None = None


NUMERIC = "CASE WHEN jsonb_typeof(props->%s) = 'number' THEN (props->>%s)::numeric " \
          "WHEN props->>%s ~ '^\\s*-?[0-9]+(\\.[0-9]+)?([eE][-+]?[0-9]+)?\\s*$' THEN (props->>%s)::numeric END"


def where_of(layer: dict, filters: list[Filter]) -> tuple[str, list]:
    """SQL for the filters, all of which must hold; field names and values are parameters, never text in the SQL."""
    sql, vals = [], []
    types = {f["name"]: f["type"] for f in layer["fields"]}
    for f in filters:
        if f.field not in types:
            raise Problem(422, f"{layer['name']} has no field called {f.field}.", code="validation", fields={"filters": ["field"]})
        if f.op == "empty":
            sql.append("(props->>%s IS NULL OR props->>%s = '')"); vals += [f.field, f.field]
        elif f.op == "not_empty":
            sql.append("(props->>%s IS NOT NULL AND props->>%s <> '')"); vals += [f.field, f.field]
        elif f.op == "contains":
            sql.append("props->>%s ILIKE %s"); vals += [f.field, f"%{_like(str(f.value))}%"]
        elif f.op == "starts":
            sql.append("props->>%s ILIKE %s"); vals += [f.field, f"{_like(str(f.value))}%"]
        elif types[f.field] in ("integer", "number") and f.op in ("<", "<=", ">", ">=", "=", "!="):
            try:
                num = float(f.value)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                raise Problem(422, f"{f.field} is a number: compare it with a number.", code="validation") from None
            sql.append(f"({NUMERIC}) {f.op} %s"); vals += [f.field] * 4 + [num]
        elif f.op in ("=", "!="):
            sql.append(f"COALESCE(props->>%s, '') {'=' if f.op == '=' else '<>'} %s"); vals += [f.field, "" if f.value is None else str(f.value).lower() if isinstance(f.value, bool) else str(f.value)]
        else:
            sql.append(f"props->>%s {f.op} %s"); vals += [f.field, str(f.value)]
    return (" AND ".join(sql) or "true"), vals


def _like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class RowsIn(BaseModel):
    filters: list[Filter] = Field(default_factory=list, max_length=20)
    sort: str | None = None
    desc: bool = False
    offset: int = Field(0, ge=0)
    limit: int = Field(100, ge=1, le=1000)
    ids: list[int] | None = Field(None, max_length=10000, description="Only these features (the selection)")


BIG_BROWSE = 50_000        # rows of a large dataset that the table pages through without a filter


@router.post("/layers/{layer_id}/rows", summary="The attribute table: a page of features, filtered and sorted")
async def rows(layer_id: UUID, body: RowsIn, user=Depends(need()), conn=Depends(get_conn)):
    layer = await layer_of(conn, layer_id, user)
    if layer.get("big") and not body.filters and body.ids is None:
        # A national dataset: show the first rows at once, in file order, and page through the first BIG_BROWSE of them.
        # Sorting or counting millions of rows is what needs a filter.
        full = int(layer.get("feature_count") or 0)
        shown = min(full, BIG_BROWSE)
        cur = await conn.execute("SELECT id, props FROM features WHERE layer_id = layer_data(%s) ORDER BY id OFFSET %s LIMIT %s",
                                 (layer_id, min(body.offset, BIG_BROWSE), max(0, min(body.limit, shown - body.offset))))
        return {"total": shown, "rows": await cur.fetchall(), "full_total": full, "capped": full > shown}
    where, vals = where_of(layer, body.filters)
    if body.ids is not None:
        where += " AND id = ANY(%s)"; vals.append(body.ids)
    order = "id"
    if body.sort:
        _has_field(layer, body.sort)
        order = "props->%s " + ("DESC NULLS LAST" if body.desc else "ASC NULLS FIRST") + ", id"
        sort_vals = [body.sort]
    else:
        sort_vals = []
        order += " DESC" if body.desc else ""
    cur = await conn.execute(f"SELECT count(*) AS n FROM features WHERE layer_id = layer_data(%s) AND {where}", (layer_id, *vals))
    total = (await cur.fetchone())["n"]
    cur = await conn.execute(f"SELECT id, props FROM features WHERE layer_id = layer_data(%s) AND {where} ORDER BY {order} OFFSET %s LIMIT %s",
                             (layer_id, *vals, *sort_vals, body.offset, body.limit))
    return {"total": total, "rows": await cur.fetchall()}


@router.get("/layers/{layer_id}/stats", summary="A field's numbers (for graduated styles) or its values (for categories)")
async def stats(layer_id: UUID, field: str, classes: int = Query(5, ge=2, le=12), user=Depends(need()), conn=Depends(get_conn)):
    layer = await layer_of(conn, layer_id, user)
    _has_field(layer, field)
    kind = next(f["type"] for f in layer["fields"] if f["name"] == field)
    out = {"field": field, "type": kind}
    if kind in ("integer", "number"):
        n = f"({NUMERIC})"
        cur = await conn.execute(
            f"SELECT min({n}) AS min, max({n}) AS max, count({n}) AS count, avg({n}) AS mean, "
            f"percentile_cont(%s::float8[]) WITHIN GROUP (ORDER BY {n}) AS quantiles FROM features WHERE layer_id = layer_data(%s)",
            (*[field] * 16, [i / classes for i in range(classes + 1)], *[field] * 4, layer_id))
        r = await cur.fetchone()
        out |= {k: (float(r[k]) if r[k] is not None else None) for k in ("min", "max", "mean")} | {"count": r["count"],
                "quantiles": [float(x) for x in r["quantiles"]] if r["quantiles"] and r["quantiles"][0] is not None else []}
    cur = await conn.execute("SELECT props->>%s AS value, count(*) AS count FROM features WHERE layer_id = layer_data(%s) "
                             "GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT 100", (field, layer_id))
    out["values"] = await cur.fetchall()
    cur = await conn.execute("SELECT count(DISTINCT props->>%s) AS n FROM features WHERE layer_id = layer_data(%s)", (field, layer_id))
    out["distinct"] = (await cur.fetchone())["n"]
    return out


# ---------- selecting ----------
class SelectIn(BaseModel):
    filters: list[Filter] = Field(default_factory=list, max_length=20)
    geometry: dict | None = Field(None, description="GeoJSON geometry in WGS 84 to select by location")
    relation: Literal["intersects", "within", "contains", "distance"] = "intersects"
    distance_m: float = Field(0, ge=0, le=1_000_000)
    other_layer_id: UUID | None = Field(None, description="Select by location against this layer's features")
    other_ids: list[int] | None = Field(None, max_length=10000, description="…only these of them (its selection)")


@router.post("/layers/{layer_id}/select", summary="Select by attributes, by location, or both")
async def select(layer_id: UUID, body: SelectIn, user=Depends(need()), conn=Depends(get_conn)):
    layer = await layer_of(conn, layer_id, user)
    where, vals = where_of(layer, body.filters)
    spatial, svals = "", []
    rel = {"intersects": "ST_Intersects(f.geom, g.g)", "within": "ST_Within(f.geom, g.g)", "contains": "ST_Contains(f.geom, g.g)",
           "distance": "ST_DWithin(f.geom::geography, g.g::geography, %s)"}[body.relation]
    if body.geometry is not None:
        g = _geom_in(body.geometry)
        spatial = f" AND EXISTS (SELECT 1 FROM (SELECT ST_GeomFromEWKB(%s) AS g) g WHERE {rel})"
        svals = [shapely.to_wkb(shapely.set_srid(g, 4326), include_srid=True)] + ([body.distance_m] if body.relation == "distance" else [])
    elif body.other_layer_id is not None:
        other = await layer_of(conn, body.other_layer_id, user)
        spatial = (f" AND EXISTS (SELECT 1 FROM (SELECT geom AS g FROM features o WHERE o.layer_id = layer_data(%s)"
                   f"{' AND o.id = ANY(%s)' if body.other_ids is not None else ''}) g WHERE {rel})")
        svals = [other["id"]] + ([body.other_ids] if body.other_ids is not None else []) + ([body.distance_m] if body.relation == "distance" else [])
    cur = await conn.execute(
        f"SELECT array_agg(f.id ORDER BY f.id) AS ids, ST_Extent(f.geom) AS ext FROM features f "
        f"WHERE f.layer_id = layer_data(%s) AND {where.replace('props', 'f.props')}{spatial}", (layer_id, *vals, *svals))
    r = await cur.fetchone()
    ids = r["ids"] or []
    bbox = None
    if r["ext"]:
        cur = await conn.execute("SELECT ST_XMin(%s::box2d) AS a, ST_YMin(%s::box2d) AS b, ST_XMax(%s::box2d) AS c, ST_YMax(%s::box2d) AS d",
                                 (r["ext"],) * 4)
        e = await cur.fetchone()
        bbox = [e["a"], e["b"], e["c"], e["d"]]
    return {"ids": ids, "count": len(ids), "bbox": bbox}


def _geom_in(g: dict):
    try:
        geom = shapely.geometry.shape(g)
    except Exception:  # noqa: BLE001
        raise Problem(422, "That is not a GeoJSON geometry.", code="validation", fields={"geometry": ["invalid"]}) from None
    geom = gisdata.clean(shapely.force_2d(geom))
    if geom is None:
        raise Problem(422, "The geometry is empty.", code="validation", fields={"geometry": ["empty"]})
    return geom


# ---------- export ----------
@router.get("/layers/{layer_id}/export", summary="Download the layer (or its selection)", response_class=Response)
async def export(layer_id: UUID, format: Literal["geojson", "gpkg", "shp", "csv", "kml"] = "geojson", epsg: int = 4326,
                 ids: str | None = Query(None, description="Comma-separated feature ids: only these"),
                 user=Depends(need()), conn=Depends(get_conn)):
    layer = await layer_of(conn, layer_id, user)
    if layer.get("big") and not ids:
        raise Problem(409, "This is a large dataset. Select the features you need on the map first, then export the selection.",
                      code="big_layer_filter")
    data, filename, media, n = await export_file(conn, layer, format, epsg, ids)
    await audit(conn, user, "layer.export", "layer", layer_id, format=format, features=n)
    return Response(data, media_type=media, headers={"Content-Disposition": f'attachment; filename="{filename}"'})


async def export_file(conn, layer: dict, format: str, epsg: int = 4326, ids: str | None = None) -> tuple[bytes, str, str, int]:
    """The layer (or some of its features) written as a file: bytes, file name, media type and how many features."""
    layer_id = layer["id"]
    if epsg != 4326:
        from .projects import _epsg_ok
        _epsg_ok(epsg)
    q, vals = "SELECT id, ST_AsBinary(geom) AS g, props FROM features WHERE layer_id = layer_data(%s)", [layer_id]
    if ids:
        try:
            want = [int(x) for x in ids.split(",") if x.strip()]
        except ValueError:
            raise Problem(422, "ids must be numbers.", code="validation") from None
        q += " AND id = ANY(%s)"; vals.append(want)
    cur = await conn.execute(q + " ORDER BY id", vals)
    found = [(r["id"], shapely.from_wkb(bytes(r["g"])), r["props"]) for r in await cur.fetchall()]
    if not found:
        raise Problem(422, "There is nothing to export: the layer (or the selection) has no features.", code="empty")
    data, filename, media = await anyio.to_thread.run_sync(
        lambda: gisdata.write_file(format, layer["name"], layer["fields"], found, epsg))
    return data, filename, media, len(found)
