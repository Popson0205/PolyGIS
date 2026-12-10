// PolyGIS local runtime: the database and the server that run on the person's own computer, so the desktop app needs
// no Docker and no internet to open, import, edit or analyse. Plain Node (no Electron) so it can be tested alone.
//
// Layout of a runtime folder (what the installer carries, under resources/runtime):
//   pg/bin/{initdb,pg_ctl,createdb,psql}  PostgreSQL + PostGIS        python/python(.exe)  with the backend's libraries
//   app/{app,migrations,web}              the PolyGIS backend and the built web app
// Anything can be overridden for development: POLYGIS_PG_BIN, POLYGIS_PYTHON, POLYGIS_BACKEND_DIR, POLYGIS_WEB_DIR.
const { spawn, spawnSync } = require("child_process");
const crypto = require("crypto");
const fs = require("fs");
const net = require("net");
const path = require("path");

const WIN = process.platform === "win32";
const exe = (n) => (WIN ? `${n}.exe` : n);

function layout(runtimeDir) {
  const r = runtimeDir || "";
  // The Windows bundle is one conda-forge environment (python.exe at its root, PostgreSQL + PostGIS in Library/bin) so
  // the database, GDAL, PROJ and GEOS all match; the plain layout (pg/, python/) is for other builds and development.
  const conda = fs.existsSync(path.join(r, "Library", "bin", exe("initdb")));
  const pgBin = process.env.POLYGIS_PG_BIN || (conda ? path.join(r, "Library", "bin") : path.join(r, "pg", "bin"));
  const backend = process.env.POLYGIS_BACKEND_DIR || path.join(r, "app");
  return {
    pgBin,
    pgRoot: path.dirname(pgBin),
    conda,
    python: process.env.POLYGIS_PYTHON || (conda ? path.join(r, "python.exe") : path.join(r, "python", WIN ? "python.exe" : path.join("bin", "python"))),
    backend,
    web: process.env.POLYGIS_WEB_DIR || path.join(backend, "web"),
  };
}

function missing(l) {
  return [[path.join(l.pgBin, exe("initdb")), "PostgreSQL"], [l.python, "Python"], [path.join(l.backend, "app", "main.py"), "the PolyGIS server"]]
    .filter(([p]) => !fs.existsSync(p)).map(([p, what]) => `${what} (${p})`);
}

function freePort() {
  return new Promise((resolve, reject) => {
    const s = net.createServer();
    s.once("error", reject);
    s.listen(0, "127.0.0.1", () => { const { port } = s.address(); s.close(() => resolve(port)); });
  });
}

// Starts uvicorn on a SelectorEventLoop on Windows: psycopg's async pool cannot run on the default ProactorEventLoop.
const SERVE = "import asyncio,sys,uvicorn;" +
  "c=uvicorn.Config('app.main:app',host='127.0.0.1',port=int(sys.argv[1]),access_log=False);" +
  "asyncio.run(uvicorn.Server(c).serve(),loop_factory=asyncio.SelectorEventLoop if sys.platform=='win32' else None)";

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function run(cmd, args, opts = {}) {
  const r = spawnSync(cmd, args, { encoding: "utf8", windowsHide: true, ...opts });
  if (r.error) throw r.error;
  return r;
}

/** Folders the person may import from in place: every drive on Windows, their home folder elsewhere. */
function browseRoots() {
  if (process.env.POLYGIS_BROWSE_ROOTS) return process.env.POLYGIS_BROWSE_ROOTS;
  if (WIN) return "ABCDEFGHIJKLMNOPQRSTUVWXYZ".split("").map((d) => `${d}:\\`).filter((d) => fs.existsSync(d)).join(",");
  return require("os").homedir();
}

/**
 * Start PostgreSQL and the PolyGIS server. Resolves { url, port, pgPort, stop() }.
 *   dataDir  where the person's databases, rasters and lease live (survives updates)
 *   runtimeDir  the folder described above
 *   leasePublicKey  what leases are checked with
 */
async function start({ dataDir, runtimeDir, leasePublicKey, log = () => {}, env = {} }) {
  const l = layout(runtimeDir);
  const gone = missing(l);
  if (gone.length) throw new Error(`The PolyGIS runtime is incomplete: ${gone.join(", ")}`);

  fs.mkdirSync(dataDir, { recursive: true });
  const pgData = path.join(dataDir, "pg");
  const secretFile = path.join(dataDir, "pg.secret");
  const pgEnv = { ...process.env, PATH: [l.pgBin, path.join(l.pgRoot, "lib"), process.env.PATH].join(path.delimiter), ...env };
  // The bundled PostGIS finds its projection and GDAL data beside it (a system PostGIS knows its own, so only if present)
  const proj = path.join(l.pgRoot, "share", "proj"), gdal = path.join(l.pgRoot, "share", "gdal");
  if (fs.existsSync(proj)) { pgEnv.PROJ_LIB = proj; pgEnv.PROJ_DATA = proj; }
  if (fs.existsSync(gdal)) pgEnv.GDAL_DATA = gdal;

  // First run: a private cluster that only this computer can reach, with a password nobody else knows.
  let password;
  if (!fs.existsSync(path.join(pgData, "PG_VERSION"))) {
    password = crypto.randomBytes(24).toString("base64url");
    fs.writeFileSync(secretFile, password, { mode: 0o600 });
    const pwfile = path.join(dataDir, "pg.pwfile");
    fs.writeFileSync(pwfile, password, { mode: 0o600 });
    log("creating the local database…");
    const r = run(path.join(l.pgBin, exe("initdb")), ["-D", pgData, "-U", "polygis", "-E", "UTF8", "--locale=C", "-A", "scram-sha-256", `--pwfile=${pwfile}`], { env: pgEnv });
    fs.rmSync(pwfile, { force: true });
    if (r.status !== 0) { fs.rmSync(secretFile, { force: true }); throw new Error(`initdb failed: ${r.stderr || r.stdout}`); }
  } else {
    password = fs.readFileSync(secretFile, "utf8").trim();
  }

  const pgPort = await freePort();
  const pgLog = path.join(dataDir, "postgres.log");
  const tune = ["-c", "listen_addresses=127.0.0.1", "-c", `port=${pgPort}`, "-c", "shared_buffers=256MB", "-c", "work_mem=32MB",
    "-c", "maintenance_work_mem=256MB", "-c", "max_wal_size=2GB", "-c", "checkpoint_timeout=15min", "-c", "synchronous_commit=off",
    "-c", "max_connections=40", "-c", "log_min_messages=warning"];
  log("starting the database…");
  // stdio "ignore": pg_ctl leaves postgres running in the background, and on Windows that child inherits any pipe we
  // give pg_ctl, so spawnSync would wait for it forever. Its output goes to pgLog (-l) anyway.
  const s = run(path.join(l.pgBin, exe("pg_ctl")), ["-D", pgData, "-l", pgLog, "-w", "-t", "60", "-o", tune.join(" "), "start"],
    { env: pgEnv, stdio: "ignore", timeout: 120000 });
  if (s.status !== 0) {
    let tail = "";
    try { tail = fs.readFileSync(pgLog, "utf8").trim().split(/\r?\n/).slice(-15).join("\n"); } catch { /* no log yet */ }
    throw new Error(`The database would not start (see ${pgLog}): ${tail}`);
  }
  const stopPg = () => run(path.join(l.pgBin, exe("pg_ctl")), ["-D", pgData, "-m", "fast", "-w", "-t", "30", "stop"], { env: pgEnv });

  let api = null;
  const stop = () => {
    if (api && api.exitCode === null) {
      if (WIN) run("taskkill", ["/pid", String(api.pid), "/T", "/F"]); else api.kill("SIGTERM");
    }
    try { stopPg(); } catch { /* already down */ }
  };

  try {
    const cli = { ...pgEnv, PGPASSWORD: password, PGHOST: "127.0.0.1", PGPORT: String(pgPort), PGUSER: "polygis" };
    const have = run(path.join(l.pgBin, exe("psql")), ["-d", "postgres", "-tAc", "SELECT 1 FROM pg_database WHERE datname='polygis'"], { env: cli });
    if (!/1/.test(have.stdout || "")) {
      const c = run(path.join(l.pgBin, exe("createdb")), ["polygis"], { env: cli });
      if (c.status !== 0) throw new Error(`Could not create the database: ${c.stderr}`);
    }
    const x = run(path.join(l.pgBin, exe("psql")), ["-d", "polygis", "-v", "ON_ERROR_STOP=1", "-c", "CREATE EXTENSION IF NOT EXISTS postgis"], { env: cli });
    if (x.status !== 0) throw new Error(`PostGIS is missing from the bundled database: ${x.stderr}`);

    const port = await freePort();
    const rasters = path.join(dataDir, "rasters"); fs.mkdirSync(rasters, { recursive: true });
    const apiEnv = { ...process.env, PYTHONUNBUFFERED: "1", PYTHONUTF8: "1",
      DATABASE_URL: `postgresql://polygis:${encodeURIComponent(password)}@127.0.0.1:${pgPort}/polygis`, DB_SCHEMA: "gis",
      LOCAL_MODE: "1", LEASE_FILE: path.join(dataDir, "lease.json"), LEASE_PUBLIC_KEY: leasePublicKey || "",
      APP_URL: `http://127.0.0.1:${port}`, API_PREFIX: "/api", WEB_DIR: l.web, RASTER_DIR: rasters,
      BROWSE_ROOTS: browseRoots(), COOKIE_SECURE: "false", MAX_UPLOAD_MB: "2000", MAX_FEATURES: "5000000",
      DB_POOL_MAX: "8", ...env };
    for (const k of ["PROJ_LIB", "PROJ_DATA", "GDAL_DATA"]) delete apiEnv[k];   // the Python libraries carry their own copies
    if (l.conda) {                                                       // a conda Python finds its DLLs through PATH
      const root = path.resolve(runtimeDir);
      apiEnv.PATH = [root, path.join(root, "Library", "bin"), path.join(root, "Library", "usr", "bin"), path.join(root, "Library", "mingw-w64", "bin"),
        path.join(root, "Scripts"), process.env.PATH].join(path.delimiter);
    }
    const apiLog = fs.createWriteStream(path.join(dataDir, "server.log"), { flags: "a" });
    log("starting PolyGIS…");
    api = spawn(l.python, ["-c", SERVE, String(port)],
      { cwd: l.backend, env: apiEnv, windowsHide: true });
    api.stdout.pipe(apiLog); api.stderr.pipe(apiLog);
    let exited = null; api.once("exit", (code) => { exited = code; });

    const url = `http://127.0.0.1:${port}`;
    for (let i = 0; i < 180; i++) {                                     // up to 90 s: the first start applies the migrations
      if (exited !== null) throw new Error(`The PolyGIS server stopped (code ${exited}); see ${path.join(dataDir, "server.log")}`);
      try { const r = await fetch(`${url}/api/health`); if (r.ok) return { url, port, pgPort, dataDir, stop }; } catch { /* not up yet */ }
      await sleep(500);
    }
    throw new Error("The PolyGIS server did not become ready in time.");
  } catch (e) { stop(); throw e; }
}

module.exports = { start, layout, missing, freePort, browseRoots };
