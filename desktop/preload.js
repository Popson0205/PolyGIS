// The only bridge between the native shell and the page it shows (the hosted PolyGIS app, or the built-in connection
// screen). It exposes a tiny, safe API: the web app can learn it's running in the desktop shell and receive a
// .polygis file opened from the OS; the built-in error page can read connection info, change the server address, and
// retry. Everything else about the page is unchanged from the browser.
const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("polygisDesktop", {
  isDesktop: true,
  info: () => ipcRenderer.invoke("polygis:info"),
  retry: () => ipcRenderer.invoke("polygis:retry"),
  setServer: (url) => ipcRenderer.invoke("polygis:set-url", url),
  // Register a handler for a project file opened from the OS. Returns an unsubscribe function.
  onOpenProject: (cb) => {
    const h = (_e, payload) => { try { cb(payload); } catch { /* ignore */ } };
    ipcRenderer.on("polygis:open-project", h);
    return () => ipcRenderer.removeListener("polygis:open-project", h);
  },
});
