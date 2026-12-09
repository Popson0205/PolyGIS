/** Admin panel for ingesting large (gigabyte / national) datasets. The file is placed in the
 *  server's ingest folder; PolyGIS streams it straight into PostGIS. These layers draw from
 *  vector tiles, so a national dataset shows on the map without a browser upload. */
import { ArrowUp, Database, FileText, Folder, Loader2, Plus, RefreshCw } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";

import { api } from "../lib/api";
import type { DiskListing, ImportJob } from "../lib/types";
import { IconButton, useToast } from "./ui";

const size = (b: number) =>
  b >= 1e9 ? `${(b / 1e9).toFixed(1)} GB` : b >= 1e6 ? `${Math.round(b / 1e6)} MB` : `${Math.max(1, Math.round(b / 1e3))} KB`;

const progress = (j: ImportJob) =>
  j.status === "failed" ? (j.message || "failed")
    : j.total ? `${Math.min(100, Math.round((j.features / j.total) * 100))}% · ${j.features.toLocaleString()} / ${j.total.toLocaleString()}`
      : j.status === "queued" ? "queued" : `${j.features.toLocaleString()} loaded`;

export default function LargeDatasets({ projectId, onImported }: { projectId: string; onImported: () => void }) {
  const [files, setFiles] = useState<{ name: string; size: number }[] | null>(null);
  const [jobs, setJobs] = useState<ImportJob[]>([]);
  const [naming, setNaming] = useState<string | null>(null);
  const [name, setName] = useState("");
  const [epsg, setEpsg] = useState("");
  const [layers, setLayers] = useState<{ name: string; geometry_type: string; features: number }[]>([]);
  const [layer, setLayer] = useState("");
  const [err, setErr] = useState("");
  const [disk, setDisk] = useState<DiskListing | null>(null);
  const [diskOn, setDiskOn] = useState<boolean | null>(null);   // null = still checking
  const toast = useToast();
  const doneSeen = useRef(0);

  const loadJobs = useCallback(async () => {
    try { setJobs((await api.projectImports(projectId)).imports); } catch { /* keep last */ }
  }, [projectId]);

  const go = useCallback(async (path: string) => {
    try { setDisk(await api.browseDisk(path)); setDiskOn(true); setErr(""); }
    catch (e) {
      const m = e instanceof Error ? e.message : "";
      if (/not set up/i.test(m)) setDiskOn(false); else { setDiskOn(true); setErr(m || "Could not read that folder."); }
    }
  }, []);

  const loadFiles = useCallback(async () => {
    setErr("");
    if (diskOn !== false) return;          // local-disk browsing replaces the ingest-folder list
    try { setFiles((await api.importSources()).files); }
    catch (e) { setFiles([]); setErr(e instanceof Error ? e.message : "Could not read the server ingest folder."); }
  }, [diskOn]);

  useEffect(() => { void go(""); }, [go]);
  useEffect(() => { void loadFiles(); void loadJobs(); }, [loadFiles, loadJobs]);

  // Poll while anything is in flight; when a new one finishes, refresh the map.
  useEffect(() => {
    const busy = jobs.some((j) => j.status === "running" || j.status === "queued");
    if (!busy) return;
    const t = window.setTimeout(() => void loadJobs(), 2000);
    return () => window.clearTimeout(t);
  }, [jobs, loadJobs]);

  useEffect(() => {
    const done = jobs.filter((j) => j.status === "done").length;
    if (done > doneSeen.current) { doneSeen.current = done; onImported(); }
  }, [jobs, onImported]);

  const start = async (source: string, fallback: string) => {
    const n = name.trim() || fallback;
    setNaming(null); setName(""); setEpsg(""); setLayers([]); setLayer("");
    try { const e = parseInt(epsg, 10); await api.startImport(projectId, { source, name: n, ...(e > 0 ? { epsg: e } : {}), ...(layer ? { layer } : {}) }); toast(`Importing ${n}…`, "info"); window.dispatchEvent(new Event("polygis:import-started")); await loadJobs(); }
    catch (e) { toast(e instanceof Error ? e.message : "Could not start the import.", "error"); }
  };

  const diskFiles = disk?.entries ?? [];
  const up = disk && disk.path ? (disk.parent ?? "") : null;

  const active = jobs.filter((j) => j.status !== "done");

  return (
    <section>
      <div className="cat-head"><Database size={15} aria-hidden="true" /><h3>Add data from disk</h3>
        <span className="ge-spacer" />
        <IconButton label="Refresh" onClick={() => { void go(disk?.path ?? ""); void loadFiles(); void loadJobs(); }}><RefreshCw size={13} /></IconButton>
      </div>

      {diskOn && (
        <ul className="cat-list" aria-label="Files on your disk">
          <li className="ws-muted cat-sub" title={disk?.path}>{disk?.path || "Choose a drive"}</li>
          {up !== null && (
            <li className="cat-sub"><button type="button" className="cat-ds" onClick={() => void go(up)}>
              <ArrowUp size={14} aria-hidden="true" /><span className="cat-name">Up</span></button></li>
          )}
          {diskFiles.map((e) => e.kind === "dir" ? (
            <li key={e.path} className="cat-sub"><button type="button" className="cat-ds" onClick={() => void go(e.path)}>
              <Folder size={14} aria-hidden="true" /><span className="cat-name">{e.name}</span></button></li>
          ) : naming === e.path ? (
            <li key={e.path} className="cat-sub">
              <input className="cat-rename" autoFocus placeholder={e.name.replace(/\.[^.]+$/, "")} value={name} aria-label="Layer name"
                onChange={(ev) => setName(ev.target.value)}
                onKeyDown={(ev) => { if (ev.key === "Enter") void start(e.path, e.name.replace(/\.[^.]+$/, "")); if (ev.key === "Escape") { setNaming(null); setName(""); } }} />
              {layers.length > 1 && (
                <select className="cat-rename" aria-label="Layer in this file" value={layer}
                  onChange={(ev) => { setLayer(ev.target.value); if (!name) setName(ev.target.value); }}>
                  <option value="">Choose a layer…</option>
                  {layers.map((l) => <option key={l.name} value={l.name}>{l.name} · {l.geometry_type} · {l.features.toLocaleString()}</option>)}
                </select>
              )}
              <input className="cat-rename" style={{ width: 70 }} placeholder="EPSG?" inputMode="numeric" value={epsg} aria-label="Source EPSG, only if the file has no coordinate system"
                onChange={(ev) => setEpsg(ev.target.value)} />
              <IconButton label="Start import" onClick={() => void start(e.path, e.name.replace(/\.[^.]+$/, ""))}><Plus size={15} /></IconButton>
            </li>
          ) : (
            <li key={e.path} className="cat-sub"><button type="button" className="cat-ds" onClick={() => { setNaming(e.path); setName(""); setLayers([]); setLayer(""); void api.fileLayers(e.path).then((r) => { setLayers(r.layers); if (r.layers.length === 1) setLayer(r.layers[0].name); }).catch(() => undefined); }} title={`Add ${e.name}`}>
              <FileText size={14} aria-hidden="true" /><span className="cat-name">{e.name}</span><span className="cat-meta">{size(e.size)}</span></button></li>
          ))}
        </ul>
      )}
      <p className="ws-muted cat-empty">{diskOn ? "Pick a file on your disk. It is read in place, with no upload, and drawn from vector tiles." : "Gigabyte / national data placed in the server's ingest folder. Import loads it straight into PolyGIS and draws it from vector tiles."}</p>
      {err && <p className="ws-muted cat-empty" style={{ color: "var(--danger)" }}>{err}</p>}

      <ul className="cat-list">
        {active.map((j) => (
          <li key={j.id} className="cat-sub">
            <span className="cat-ds" aria-label={`${j.name} ${j.status}`}>
              <Loader2 size={14} className={j.status === "running" ? "ge-spin" : ""} aria-hidden="true" />
              <span className="cat-name">{j.name}</span>
              <span className="cat-meta" style={j.status === "failed" ? { color: "var(--danger)" } : undefined}>{progress(j)}</span>
            </span>
          </li>
        ))}
        {diskOn === false && files && !files.length && !err && <li className="ws-muted cat-sub">No files in the ingest folder yet.</li>}
        {diskOn === false && files?.map((f) => {
          const fallback = f.name.replace(/\.[^.]+$/, "");
          return naming === f.name ? (
            <li key={f.name} className="cat-sub">
              <input className="cat-rename" autoFocus placeholder={fallback} value={name} aria-label="Layer name"
                onChange={(e) => setName(e.target.value)}
                onKeyDown={(e) => { if (e.key === "Enter") void start(f.name, fallback); if (e.key === "Escape") { setNaming(null); setName(""); } }} />
              <IconButton label="Start import" onClick={() => void start(f.name, fallback)}><Plus size={15} /></IconButton>
            </li>
          ) : (
            <li key={f.name} className="cat-sub">
              <button type="button" className="cat-ds" onClick={() => { setNaming(f.name); setName(""); }} title={`Import ${f.name}`}>
                <FileText size={14} aria-hidden="true" /><span className="cat-name">{f.name}</span><span className="cat-meta">{size(f.size)}</span>
              </button>
            </li>
          );
        })}
      </ul>
    </section>
  );
}
