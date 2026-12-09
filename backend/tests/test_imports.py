"""Large-dataset server-side ingest: streaming helpers, path safety, and an end-to-end import."""
import json
import time
from pathlib import Path

import pytest

from app import gisdata
from app.config import settings
from app.errors import Problem
from app.routers import imports as I


def _tiny(path: Path, n: int = 2):
    fc = {"type": "FeatureCollection", "features": [
        {"type": "Feature",
         "geometry": {"type": "Polygon", "coordinates": [[[3.4 + i * 0.2, 6.5], [3.5 + i * 0.2, 6.5],
                                                          [3.5 + i * 0.2, 6.6], [3.4 + i * 0.2, 6.6], [3.4 + i * 0.2, 6.5]]]},
         "properties": {"name": chr(65 + i), "pop": (i + 1) * 10}} for i in range(n)]}
    path.write_text(json.dumps(fc))


# ---- streaming helpers (no DB) -----------------------------------------------------
def test_large_meta(tmp_path):
    f = tmp_path / "d.geojson"; _tiny(f)
    m = gisdata.large_meta(f)
    assert m["geometry_type"] == "Polygon" and m["srid"] == 4326 and m["total"] == 2
    assert {x["name"] for x in m["fields"]} == {"name", "pop"}


def test_stream_batches_covers_all_features(tmp_path):
    f = tmp_path / "d.geojson"; _tiny(f, n=5)
    rows = list(gisdata.stream_batches(f, batch=2))     # batch smaller than total -> exercises paging
    assert len(rows) == 5
    assert isinstance(rows[0][0], (bytes, bytearray)) and rows[0][1]["name"] == "A"
    assert {r[1]["name"] for r in rows} == set("ABCDE")


# ---- path safety (no DB) -----------------------------------------------------------
def test_source_path_rejects_traversal(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ingest_dir", str(tmp_path))
    (tmp_path / "ok.geojson").write_text("{}")
    assert I._source_path("ok.geojson").name == "ok.geojson"
    for bad in ("../x", "../../etc/passwd", "sub/x", "nope.geojson"):
        with pytest.raises(Problem):
            I._source_path(bad)


def test_sources_needs_ingest_dir(monkeypatch):
    monkeypatch.setattr(settings, "ingest_dir", "")
    with pytest.raises(Problem):
        I._root()


# ---- end to end --------------------------------------------------------------------
def test_ingest_small_file_end_to_end(person, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ingest_dir", str(tmp_path))
    _tiny(tmp_path / "national.geojson", n=3)
    admin = person(role="owner", name="Admin")
    pid = admin.post("/projects", json={"name": "Big data"}).json()["id"]

    r = admin.post(f"/projects/{pid}/imports", json={"source": "national.geojson", "name": "National"})
    assert r.status_code == 200, r.text
    imp = r.json(); lid = imp["layer_id"]
    assert imp["status"] in ("queued", "running")

    s = {}
    for _ in range(150):
        s = admin.get(f"/imports/{imp['id']}").json()
        if s["status"] in ("done", "failed"):
            break
        time.sleep(0.1)
    assert s["status"] == "done", s
    assert s["features"] == 3

    # the layer is marked big, and renders as a tile
    proj = admin.get(f"/projects/{pid}").json()
    mine = next(x for x in proj["layers"] if x["id"] == lid)
    assert mine["big"] is True and mine["feature_count"] == 3
    assert admin.get(f"/layers/{lid}/tiles/0/0/0.pbf").status_code == 200

    # table is guarded without a filter, allowed with one
    first = admin.post(f"/layers/{lid}/rows", json={"filters": []})     # no filter: the first rows, not an error
    assert first.status_code == 200 and len(first.json()["rows"]) == 3
    got = admin.post(f"/layers/{lid}/rows", json={"filters": [{"field": "name", "op": "=", "value": "A"}]})
    assert got.status_code == 200 and got.json()["total"] == 1
    fid = got.json()["rows"][0]["id"]

    # export is guarded without a selection, allowed with one
    assert admin.get(f"/layers/{lid}/export").status_code == 409
    assert admin.get(f"/layers/{lid}/export", params={"ids": str(fid)}).status_code == 200


def test_start_rejects_missing_source(person, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ingest_dir", str(tmp_path))
    admin = person(role="owner")
    pid = admin.post("/projects", json={"name": "P"}).json()["id"]
    assert admin.post(f"/projects/{pid}/imports", json={"source": "ghost.geojson", "name": "X"}).status_code == 404


def test_start_needs_admin(person, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ingest_dir", str(tmp_path))
    _tiny(tmp_path / "x.geojson")
    member = person(role="member")
    pid = member.post("/projects", json={"name": "P"}).json()["id"]
    assert member.post(f"/projects/{pid}/imports", json={"source": "x.geojson", "name": "X"}).status_code == 403


# ---- local-disk browsing ------------------------------------------------------------
def test_browse_roots_and_source_path(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir(); f = tmp_path / "data" / "a.geojson"; _tiny(f)
    monkeypatch.setattr(settings, "browse_roots", str(tmp_path))
    assert I._source_path(str(f)).name == "a.geojson"
    for bad in (str(tmp_path / ".." / "etc" / "passwd"), "/etc/passwd", str(tmp_path / "data")):
        with pytest.raises(Problem):
            I._source_path(bad)


def test_browse_endpoint(person, tmp_path, monkeypatch):
    (tmp_path / "sub").mkdir(); _tiny(tmp_path / "a.geojson"); (tmp_path / "notes.docx").write_text("x")
    monkeypatch.setattr(settings, "browse_roots", str(tmp_path))
    ed = person(role="member", name="Ed")
    r = ed.get("/imports/browse").json()
    assert r["entries"][0]["path"] == str(tmp_path.resolve())
    r = ed.get("/imports/browse", params={"path": str(tmp_path)}).json()
    assert [e["name"] for e in r["entries"]] == ["sub", "a.geojson"]
    assert ed.get("/imports/browse", params={"path": "/etc"}).status_code == 404
    monkeypatch.setattr(settings, "browse_roots", "")
    assert ed.get("/imports/browse").status_code == 409


def test_layers_of_a_multilayer_file_and_import_one(person, tmp_path, monkeypatch):
    import geopandas as gpd
    from shapely.geometry import Point, box
    monkeypatch.setattr(settings, "browse_roots", str(tmp_path))
    f = tmp_path / "multi.gpkg"
    gpd.GeoDataFrame({"n": [1, 2]}, geometry=[Point(3, 6), Point(4, 7)], crs=4326).to_file(f, layer="pts", driver="GPKG")
    gpd.GeoDataFrame({"n": [1]}, geometry=[box(3, 6, 4, 7)], crs=4326).to_file(f, layer="polys", driver="GPKG")
    ed = person(role="owner", name="Ed")
    ls = ed.get("/imports/layers", params={"path": str(f)}).json()["layers"]
    assert {x["name"] for x in ls} == {"pts", "polys"}
    pid = ed.post("/projects", json={"name": "P"}).json()["id"]
    r = ed.post(f"/projects/{pid}/imports", json={"source": str(f), "name": "Polys", "layer": "polys"})
    assert r.status_code == 200, r.text
    for _ in range(50):
        j = ed.get(f"/imports/{r.json()['id']}").json()
        if j["status"] in ("done", "failed"):
            break
        time.sleep(0.2)
    assert j["status"] == "done" and j["features"] == 1


def test_gdb_folder_is_selectable(person, tmp_path, monkeypatch):
    (tmp_path / "x.gdb").mkdir()
    monkeypatch.setattr(settings, "browse_roots", str(tmp_path))
    es = person(role="owner", name="Ed").get("/imports/browse", params={"path": str(tmp_path)}).json()["entries"]
    assert es == [{"name": "x.gdb", "path": str((tmp_path / "x.gdb").resolve()), "kind": "file", "size": 0}]


def test_browse_survives_unreadable_entry(person, tmp_path, monkeypatch):
    (tmp_path / "ok").mkdir(); _tiny(tmp_path / "a.geojson")
    monkeypatch.setattr(settings, "browse_roots", str(tmp_path))
    real = Path.is_dir
    def flaky(self, *a, **k):
        if self.name == "ok":
            raise PermissionError("denied")
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "is_dir", flaky)
    r = person(role="owner", name="Ed").get("/imports/browse", params={"path": str(tmp_path)})
    assert r.status_code == 200 and "a.geojson" in {e["name"] for e in r.json()["entries"]}


def test_stage_local_zip_and_shapefile(tmp_path, monkeypatch):
    import zipfile
    import geopandas as gpd
    from shapely.geometry import Point
    big = gpd.GeoDataFrame({"n": range(40000), "t": ["x" * 250] * 40000}, geometry=[Point(3, 6)] * 40000, crs=4326)
    shp = tmp_path / "a.shp"; big.to_file(shp)
    z = tmp_path / "a.zip"
    with zipfile.ZipFile(z, "w") as zf:
        for f in tmp_path.glob("a.*"):
            if f.suffix != ".zip":
                zf.write(f, f.name)
    for src in (shp, z):
        p, d = I._stage_local(src)
        assert d is not None and p.exists() and not str(p).startswith(str(tmp_path))
        assert len(list(gisdata.stream_batches(p))) == 40000
        import shutil; shutil.rmtree(d)
    small = tmp_path / "s.geojson"; _tiny(small)
    assert I._stage_local(small) == (small, None)


def test_ingest_connection_has_no_statement_timeout(person, tmp_path, monkeypatch):
    """A long load must not be cancelled by the web requests' 30 s statement limit."""
    import psycopg
    from app.db import OPTIONS
    seen = {}
    real = psycopg.connect
    def spy(*a, **k):
        c = real(*a, **k)
        seen["conn"] = c
        return c
    monkeypatch.setattr(settings, "ingest_dir", str(tmp_path)); _tiny(tmp_path / "t.geojson", n=2)
    monkeypatch.setattr(psycopg, "connect", spy)
    ed = person(role="owner", name="Ed")
    pid = ed.post("/projects", json={"name": "T"}).json()["id"]
    r = ed.post(f"/projects/{pid}/imports", json={"source": "t.geojson", "name": "t"})
    for _ in range(50):
        if ed.get(f"/imports/{r.json()['id']}").json()["status"] in ("done", "failed"):
            break
        time.sleep(0.2)
    monkeypatch.setattr(psycopg, "connect", real)
    src = (Path(I.__file__)).read_text()
    assert "SET statement_timeout = 0" in src and "statement_timeout=30000" in OPTIONS


def test_big_layer_count_and_extent_are_stored_not_rescanned(person, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ingest_dir", str(tmp_path)); _tiny(tmp_path / "n.geojson", n=3)
    ed = person(role="owner", name="Ed")
    pid = ed.post("/projects", json={"name": "Stats"}).json()["id"]
    r = ed.post(f"/projects/{pid}/imports", json={"source": "n.geojson", "name": "n"})
    for _ in range(50):
        if ed.get(f"/imports/{r.json()['id']}").json()["status"] in ("done", "failed"):
            break
        time.sleep(0.2)
    lay = ed.get(f"/projects/{pid}").json()["layers"][0]
    assert lay["feature_count"] == 3 and lay["bbox"] and abs(lay["bbox"][0] - 3.4) < 1e-6
    lay2 = ed.get(f"/projects/{pid}").json()["layers"][0]
    assert lay2["feature_count"] == 3


def test_backfill_fills_missing_stats(person, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ingest_dir", str(tmp_path)); _tiny(tmp_path / "b.geojson", n=2)
    ed = person(role="owner", name="Ed")
    pid = ed.post("/projects", json={"name": "Backfill"}).json()["id"]
    r = ed.post(f"/projects/{pid}/imports", json={"source": "b.geojson", "name": "b"})
    for _ in range(50):
        if ed.get(f"/imports/{r.json()['id']}").json()["status"] in ("done", "failed"):
            break
        time.sleep(0.2)
    import psycopg
    from app.db import OPTIONS
    with psycopg.connect(settings.database_url, autocommit=True, options=OPTIONS) as c:
        c.execute("UPDATE layers SET stats = NULL WHERE big")
        I.backfill_stats()
        n = c.execute("SELECT count(*) FROM layers WHERE big AND stats IS NULL").fetchone()[0]
    assert n == 0


def test_big_layer_table_pages_without_a_filter(person, tmp_path, monkeypatch):
    from app.routers import layers as L
    monkeypatch.setattr(settings, "ingest_dir", str(tmp_path)); _tiny(tmp_path / "t.geojson", n=5)
    monkeypatch.setattr(L, "BIG_BROWSE", 3)
    ed = person(role="owner", name="Ed")
    pid = ed.post("/projects", json={"name": "Table"}).json()["id"]
    r = ed.post(f"/projects/{pid}/imports", json={"source": "t.geojson", "name": "t"})
    for _ in range(50):
        if ed.get(f"/imports/{r.json()['id']}").json()["status"] in ("done", "failed"):
            break
        time.sleep(0.2)
    lid = ed.get(f"/projects/{pid}").json()["layers"][0]["id"]
    a = ed.post(f"/layers/{lid}/rows", json={"limit": 2}).json()
    assert a["total"] == 3 and a["full_total"] == 5 and a["capped"] and len(a["rows"]) == 2
    b = ed.post(f"/layers/{lid}/rows", json={"limit": 2, "offset": 2, "sort": "name"}).json()   # sort is ignored, not an error
    assert len(b["rows"]) == 1
    c = ed.post(f"/layers/{lid}/rows", json={"limit": 5, "offset": 3}).json()
    assert c["rows"] == []
    f = ed.post(f"/layers/{lid}/rows", json={"filters": [{"field": "name", "op": "=", "value": "E"}]}).json()
    assert f["total"] == 1 and "capped" not in f


def test_huge_layer_tiles_wait_for_zoom_and_are_capped(person, tmp_path, monkeypatch):
    import math
    import mapbox_vector_tile as mvt_lib
    from app.routers import layers as L
    monkeypatch.setattr(settings, "ingest_dir", str(tmp_path)); _tiny(tmp_path / "h.geojson", n=5)
    monkeypatch.setattr(L, "HUGE_LAYER", 3); monkeypatch.setattr(L, "HUGE_MIN_ZOOM", 8); monkeypatch.setattr(L, "TILE_CAP", 2)
    ed = person(role="owner", name="Ed")
    pid = ed.post("/projects", json={"name": "Huge"}).json()["id"]
    r = ed.post(f"/projects/{pid}/imports", json={"source": "h.geojson", "name": "h"})
    for _ in range(50):
        if ed.get(f"/imports/{r.json()['id']}").json()["status"] in ("done", "failed"):
            break
        time.sleep(0.2)
    lid = ed.get(f"/projects/{pid}").json()["layers"][0]["id"]
    def tile(z):
        n = 2 ** z; x = int((3.45 + 180) / 360 * n); lat = math.radians(6.55)
        y = int((1 - math.asinh(math.tan(lat)) / math.pi) / 2 * n)
        return ed.get(f"/layers/{lid}/tiles/{z}/{x}/{y}.pbf").content
    assert tile(5) == b""                                              # too far out for a huge layer: nothing is built
    feats = mvt_lib.decode(tile(12)).get("features", {}).get("features", [])
    assert 0 < len(feats) <= 2                                         # capped
