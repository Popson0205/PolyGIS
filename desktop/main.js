// PolyGIS desktop — a thin native shell around the hosted PolyGIS web app. It loads the live site (so sign-in and the
// whole backend work exactly as in a browser), adds a real app window, a menu, and a Windows file association so a
// .polygis project opens in the app. No app data lives here; this is the "software" wrapper, step one off the web.
const { app, BrowserWindow, Menu, shell, ipcMain, dialog } = require("electron");
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");

// Where the hosted app lives. Override order: POLYGIS_URL env → <userData>/config.json {"url": "..."} → default.
const DEFAULT_URL = "https://polygis.geoestate.com.ng";
const HOSTED_URL = (process.env.POLYGIS_HOSTED_URL || DEFAULT_URL).replace(/\/$/, "");   // where people sign in, and the old all-online mode
function appUrl() {
  if (process.env.POLYGIS_URL) return process.env.POLYGIS_URL.replace(/\/$/, "");
  try {
    const cfg = JSON.parse(fs.readFileSync(path.join(app.getPath("userData"), "config.json"), "utf8"));
    if (cfg && typeof cfg.url === "string" && cfg.url) return cfg.url.replace(/\/$/, "");
  } catch { /* no config yet */ }
  return DEFAULT_URL;
}
let APP_URL = appUrl();          // the app window's address: the hosted site, or the bundled local server once it is up
let APP_ORIGIN = (() => { try { return new URL(APP_URL).origin; } catch { return null; } })();
function setAppUrl(u) { APP_URL = u; APP_ORIGIN = new URL(u).origin; }

// ---- Local mode: the installer carries its own database and server (see runtime.js), so nothing needs the internet
// except signing in. It is on when the runtime folder is there (installed build) or POLYGIS_LOCAL=1 (development), and
// off with POLYGIS_LOCAL=0, which gives the plain hosted app.
const runtime = require("./runtime");
const RUNTIME_DIR = process.env.POLYGIS_RUNTIME_DIR || path.join(process.resourcesPath || __dirname, "runtime");
const LOCAL = process.env.POLYGIS_LOCAL === "1" || (process.env.POLYGIS_LOCAL !== "0" && fs.existsSync(path.join(RUNTIME_DIR, "app")));
function leasePublicKey() {
  if (process.env.POLYGIS_LEASE_PUBLIC_KEY) return process.env.POLYGIS_LEASE_PUBLIC_KEY.trim();
  try { return fs.readFileSync(path.join(__dirname, "lease-public-key.txt"), "utf8").trim(); } catch { return ""; }
}
let local = null;                // { url, stop() } while the bundled server runs
const dataDir = () => process.env.POLYGIS_DATA_DIR || path.join(app.getPath("userData"), "local");

let win = null;
let pendingFile = null;   // a .polygis chosen before the window/renderer was ready

/** A .polygis path from the command line (Windows/Linux file association), if any. */
function fileFromArgv(argv) {
  return (argv || []).slice(1).find((a) => a && a.toLowerCase().endsWith(".polygis") && fs.existsSync(a)) || null;
}

/** Read a .polygis file and hand it to the renderer (the hosted app picks it up via the preload bridge). */
function openProjectFile(filePath) {
  if (!filePath) return;
  try {
    const data = fs.readFileSync(filePath);
    const payload = { name: path.basename(filePath), base64: data.toString("base64") };
    if (win && !win.webContents.isLoading()) win.webContents.send("polygis:open-project", payload);
    else pendingFile = payload;   // deliver once the page has loaded
  } catch (e) {
    dialog.showErrorBox("PolyGIS", `Could not read the project file:\n${e.message}`);
  }
}

// ---- Sign-in through the person's own browser (Google refuses to sign in inside embedded windows) ----
const SCHEME = "polygis";
let signIn = null;   // { v, next, at } while a browser sign-in is in progress

function startBrowserSignIn(pathname, next) {
  const v = crypto.randomBytes(32).toString("base64url");
  const challenge = crypto.createHash("sha256").update(v).digest("base64url");
  const nxt = next && next.startsWith("/") && !next.startsWith("//") ? next : "/";
  signIn = { v, next: nxt, at: Date.now() };
  const u = new URL(HOSTED_URL + pathname);
  u.searchParams.set("desktop", challenge);
  u.searchParams.set("next", nxt);
  shell.openExternal(u.toString());
}

function linkFromArgv(argv) {
  return (argv || []).find((a) => typeof a === "string" && a.toLowerCase().startsWith(SCHEME + "://")) || null;
}

async function handleDeepLink(link) {
  if (!link || !win) return;
  let u; try { u = new URL(link); } catch { return; }
  if (u.protocol !== SCHEME + ":" || u.hostname !== "auth") return;
  const h = u.searchParams.get("h") || "";
  // Only a sign-in this app started, in the last 10 minutes, and a well-formed code
  if (!signIn || Date.now() - signIn.at > 10 * 60 * 1000 || !/^[A-Za-z0-9_-]{20,128}$/.test(h)) return;
  const { v, next } = signIn;
  signIn = null;
  try {
    let to = next;
    if (LOCAL) {
      await fetchLease(h, v);                                  // sign in at the hosted site, keep a signed lease here
    } else {
      const r = await win.webContents.session.fetch(APP_URL + "/api/auth/desktop", {
        method: "POST", credentials: "include", headers: { "content-type": "application/json", "x-geoestate": "1" }, body: JSON.stringify({ h, v }),
      });
      if (!r.ok) throw new Error("The server answered " + r.status);
      const body = await r.json();
      if (typeof body.next === "string" && body.next.startsWith("/") && !body.next.startsWith("//")) to = body.next;
    }
    if (win.isMinimized()) win.restore();
    win.show(); win.focus();
    win.loadURL(APP_URL + to);
  } catch (e) {
    dialog.showErrorBox("Sign-in", `Could not finish signing in. Try again.\n${e.message}`);
  }
}

/** Local mode: trade the one-time code for a hosted session, then for a signed lease, and keep the lease on disk. */
async function fetchLease(h, v) {
  const json = { "content-type": "application/json", "x-geoestate": "1" };
  const a = await fetch(HOSTED_URL + "/api/auth/desktop", { method: "POST", headers: json, body: JSON.stringify({ h, v }) });
  if (!a.ok) throw new Error("GeoEstate answered " + a.status + " (the sign-in link may have expired)");
  const cookie = (a.headers.getSetCookie ? a.headers.getSetCookie() : []).map((c) => c.split(";")[0]).join("; ");
  const b = await fetch(HOSTED_URL + "/api/auth/lease", { method: "POST", headers: { ...json, cookie } });
  if (b.status === 404) throw new Error("Offline use is not switched on at the GeoEstate server yet.");
  if (!b.ok) throw new Error("GeoEstate answered " + b.status + " when asked for an offline sign-in");
  const { lease } = await b.json();
  fs.mkdirSync(dataDir(), { recursive: true });
  const f = path.join(dataDir(), "lease.json");
  fs.writeFileSync(f + ".tmp", lease, { mode: 0o600 });
  fs.renameSync(f + ".tmp", f);                                // the server watches this file, so never half-written
}

function createWindow() {
  win = new BrowserWindow({
    width: 1360, height: 900, minWidth: 900, minHeight: 600,
    backgroundColor: "#0a1830", show: false, autoHideMenuBar: false,
    title: "PolyGIS",
    icon: path.join(__dirname, "assets", process.platform === "win32" ? "icon.ico" : "icon.png"),
    webPreferences: { preload: path.join(__dirname, "preload.js"), contextIsolation: true, nodeIntegration: false, spellcheck: false },
  });

  win.once("ready-to-show", () => win.show());
  if (LOCAL && !local) {
    win.loadURL("data:text/html;charset=utf-8," + encodeURIComponent(
      "<body style='margin:0;display:grid;place-items:center;height:100vh;background:#0a1830;color:#dfe8f5;font:16px system-ui'>" +
      "<div style='text-align:center'><div style='font-size:28px;font-weight:600'>PolyGIS</div><p id=m>Starting…</p></div></body>"));
    runtime.start({ dataDir: dataDir(), runtimeDir: RUNTIME_DIR, leasePublicKey: leasePublicKey(),
      log: (m) => { if (win) win.webContents.executeJavaScript(`document.getElementById("m")&&(document.getElementById("m").textContent=${JSON.stringify(m)})`).catch(() => {}); } })
      .then((r) => { local = r; setAppUrl(r.url); if (win) win.loadURL(APP_URL); })
      .catch((e) => { dialog.showErrorBox("PolyGIS could not start", `${e.message}\n\nLogs: ${dataDir()}`); app.quit(); });
  } else {
    win.loadURL(APP_URL);
  }

  // When the hosted page has loaded, flush any file that was waiting.
  win.webContents.on("did-finish-load", () => {
    if (pendingFile) { win.webContents.send("polygis:open-project", pendingFile); pendingFile = null; }
  });

  // Keep navigation inside the app; open everything else (docs, external links) in the real browser.
  const GEOHUB_ORIGIN = (process.env.GEOHUB_URL || "https://geohub.geoestate.com.ng").replace(/\/$/, "");
  const inApp = (u) => u.origin === APP_ORIGIN || u.origin === GEOHUB_ORIGIN || u.hostname.endsWith(".cloudflareaccess.com");
  const external = (url) => { try { const u = new URL(url); if (inApp(u)) return false; if (u.protocol === "https:" || u.protocol === "http:") shell.openExternal(url); return true; } catch { return true; } };
  win.webContents.setWindowOpenHandler(({ url }) => { shell.openExternal(url); return { action: "deny" }; });
  win.webContents.on("will-navigate", (e, url) => {
    try {
      const u = new URL(url);
      if (u.origin === APP_ORIGIN && u.pathname.endsWith("/auth/sign-in") && !u.searchParams.has("desktop")) {
        e.preventDefault(); startBrowserSignIn(u.pathname, u.searchParams.get("next")); return;
      }
    } catch { /* fall through */ }
    if (external(url)) e.preventDefault();
  });

  win.webContents.on("render-process-gone", () => win && win.reload());
  win.on("closed", () => { win = null; });
}

function buildMenu() {
  const isMac = process.platform === "darwin";
  const template = [
    ...(isMac ? [{ role: "appMenu" }] : []),
    {
      label: "File",
      submenu: [
        { label: "Open project file…", accelerator: "CmdOrCtrl+O", click: async () => {
            const r = await dialog.showOpenDialog(win, { title: "Open PolyGIS project", filters: [{ name: "PolyGIS project", extensions: ["polygis"] }], properties: ["openFile"] });
            if (!r.canceled && r.filePaths[0]) openProjectFile(r.filePaths[0]);
          } },
        { label: "New window", accelerator: "CmdOrCtrl+N", click: () => { if (!win) createWindow(); else win.focus(); } },
        { type: "separator" },
        isMac ? { role: "close" } : { role: "quit" },
      ],
    },
    { label: "Edit", submenu: [{ role: "undo" }, { role: "redo" }, { type: "separator" }, { role: "cut" }, { role: "copy" }, { role: "paste" }, { role: "selectAll" }] },
    { label: "View", submenu: [
        { label: "Reload", accelerator: "CmdOrCtrl+R", click: () => win && win.reload() },
        { role: "resetZoom" }, { role: "zoomIn" }, { role: "zoomOut" }, { type: "separator" }, { role: "togglefullscreen" },
      ] },
    { label: "Help", submenu: [
        { label: "PolyGIS on the web", click: () => shell.openExternal(HOSTED_URL) },
        { label: "About PolyGIS", click: () => dialog.showMessageBox(win, { type: "info", title: "About PolyGIS",
            message: `PolyGIS ${app.getVersion()}`, detail: `GeoEstate · Web GIS as desktop software\n${LOCAL ? "Running on this computer" : "Connected to: " + APP_URL}` }) },
      ] },
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

// Single instance: a second launch (e.g. double-clicking a .polygis) focuses the window and opens the file.
if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on("second-instance", (_e, argv) => {
    handleDeepLink(linkFromArgv(argv));
    if (win) { if (win.isMinimized()) win.restore(); win.focus(); }
    openProjectFile(fileFromArgv(argv));
  });
  app.on("open-file", (e, p) => { e.preventDefault(); if (app.isReady()) openProjectFile(p); else pendingFile = { path: p }; });

  app.whenReady().then(() => {
    if (app.isPackaged) app.setAsDefaultProtocolClient(SCHEME);
    buildMenu();
    createWindow();
    handleDeepLink(linkFromArgv(process.argv));
    // macOS may have queued a path object; Windows/Linux pass it on argv.
    if (pendingFile && pendingFile.path) { const p = pendingFile.path; pendingFile = null; openProjectFile(p); }
    else openProjectFile(fileFromArgv(process.argv));
    app.on("activate", () => { if (BrowserWindow.getAllWindows().length === 0) createWindow(); });
  });
  app.on("window-all-closed", () => { if (process.platform !== "darwin") app.quit(); });
  app.on("will-quit", () => { if (local) { try { local.stop(); } catch { /* already down */ } local = null; } });
}

// The renderer asks for the connected URL (for a small "connected to" note) and confirms the bridge is present.
ipcMain.handle("polygis:info", () => ({ version: app.getVersion(), url: APP_URL, platform: process.platform, local: LOCAL }));
