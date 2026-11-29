// PolyGIS desktop — a thin native shell around the hosted PolyGIS web app. It loads the live site (so sign-in and the
// whole backend work exactly as in a browser), adds a real app window, a menu, and a Windows file association so a
// .polygis project opens in the app. No app data lives here; this is the "software" wrapper, step one off the web.
const { app, BrowserWindow, Menu, shell, ipcMain, dialog } = require("electron");
const fs = require("fs");
const path = require("path");

// Where the hosted app lives. Override order: POLYGIS_URL env → <userData>/config.json {"url": "..."} → default.
const DEFAULT_URL = "https://polygis-production-636a.up.railway.app";
function configPath() { return path.join(app.getPath("userData"), "config.json"); }
function savedUrl() {
  if (process.env.POLYGIS_URL) return process.env.POLYGIS_URL.replace(/\/$/, "");
  try {
    const cfg = JSON.parse(fs.readFileSync(configPath(), "utf8"));
    if (cfg && typeof cfg.url === "string" && cfg.url) return cfg.url.replace(/\/$/, "");
  } catch { /* no config yet */ }
  return DEFAULT_URL;
}
function originOf(u) { try { return new URL(u).origin; } catch { return null; } }

let win = null;
let currentUrl = DEFAULT_URL;     // real value set in app.whenReady (needs app paths)
let lastError = null;             // { code, desc, url } when the page failed to load
let pendingFile = null;           // a .polygis chosen before the window/renderer was ready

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

/** Load the hosted app. */
function loadApp() {
  if (!win) return;
  lastError = null;
  win.loadURL(currentUrl);
}

/** Show the built-in "couldn't connect / set server address" page. */
function showErrorPage(code, desc, url) {
  if (!win) return;
  lastError = { code, desc: desc || "", url: url || currentUrl };
  win.loadFile(path.join(__dirname, "error.html")).catch(() => { /* ignore */ });
  if (!win.isVisible()) win.show();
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
  loadApp();

  // When the hosted page has loaded, flush any file that was waiting.
  win.webContents.on("did-finish-load", () => {
    if (pendingFile && pendingFile.base64) { win.webContents.send("polygis:open-project", pendingFile); pendingFile = null; }
  });

  // If the hosted site can't be reached (no connection, wrong address, server down), show the built-in page instead
  // of a blank window. -3 is ERR_ABORTED (e.g. a redirect replacing the load) — not a real failure.
  win.webContents.on("did-fail-load", (_e, errorCode, errorDesc, validatedURL, isMainFrame) => {
    if (!isMainFrame || errorCode === -3) return;
    if (validatedURL && validatedURL.startsWith("file:")) return;   // don't loop on the error page itself
    showErrorPage(errorCode, errorDesc, validatedURL || currentUrl);
  });

  // Keep navigation inside the app; open everything else (docs, external links) in the real browser.
  win.webContents.setWindowOpenHandler(({ url }) => { shell.openExternal(url); return { action: "deny" }; });
  win.webContents.on("will-navigate", (e, url) => {
    const origin = originOf(currentUrl);
    if (origin && !url.startsWith("file:") && new URL(url).origin !== origin) { e.preventDefault(); shell.openExternal(url); }
  });

  win.webContents.on("render-process-gone", () => win && loadApp());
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
        { label: "Reload", accelerator: "CmdOrCtrl+R", click: () => loadApp() },
        { label: "Server address…", click: () => showErrorPage(0, "", currentUrl) },
        { type: "separator" },
        { role: "resetZoom" }, { role: "zoomIn" }, { role: "zoomOut" }, { type: "separator" }, { role: "togglefullscreen" },
      ] },
    { label: "Help", submenu: [
        { label: "PolyGIS on the web", click: () => shell.openExternal(currentUrl) },
        { label: "About PolyGIS", click: () => dialog.showMessageBox(win, { type: "info", title: "About PolyGIS",
            message: `PolyGIS ${app.getVersion()}`, detail: `GeoEstate · Web GIS as desktop software\nConnected to: ${currentUrl}` }) },
      ] },
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

// Single instance: a second launch (e.g. double-clicking a .polygis) focuses the window and opens the file.
if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on("second-instance", (_e, argv) => {
    if (win) { if (win.isMinimized()) win.restore(); win.focus(); }
    openProjectFile(fileFromArgv(argv));
  });
  app.on("open-file", (e, p) => { e.preventDefault(); if (app.isReady()) openProjectFile(p); else pendingFile = { path: p }; });

  app.whenReady().then(() => {
    currentUrl = savedUrl();
    buildMenu();
    createWindow();
    // macOS may have queued a path object; Windows/Linux pass it on argv.
    if (pendingFile && pendingFile.path) { const p = pendingFile.path; pendingFile = null; openProjectFile(p); }
    else openProjectFile(fileFromArgv(process.argv));
    app.on("activate", () => { if (BrowserWindow.getAllWindows().length === 0) createWindow(); });
  });
  app.on("window-all-closed", () => { if (process.platform !== "darwin") app.quit(); });
}

// The renderer (hosted page or the built-in error page) can read connection info, change the server, and retry.
ipcMain.handle("polygis:info", () => ({ version: app.getVersion(), url: currentUrl, defaultUrl: DEFAULT_URL, platform: process.platform, lastError }));
ipcMain.handle("polygis:retry", () => { loadApp(); return { ok: true }; });
ipcMain.handle("polygis:set-url", (_e, url) => {
  if (typeof url !== "string" || !url.trim()) return { ok: false, error: "Enter a web address." };
  let u = url.trim();
  if (!/^https?:\/\//i.test(u)) u = "https://" + u;
  u = u.replace(/\/$/, "");
  try { new URL(u); } catch { return { ok: false, error: "That doesn't look like a valid web address." }; }
  try {
    fs.mkdirSync(app.getPath("userData"), { recursive: true });
    fs.writeFileSync(configPath(), JSON.stringify({ url: u }, null, 2));
  } catch (e) { return { ok: false, error: "Couldn't save the address: " + e.message }; }
  currentUrl = u;
  loadApp();
  return { ok: true };
});
