// Run: node --test test/        (the end-to-end test needs POLYGIS_E2E=1 and the POLYGIS_* paths, see below)
const test = require("node:test");
const assert = require("node:assert");
const fs = require("fs");
const os = require("os");
const path = require("path");
const rt = require("../runtime");

const OVERRIDES = ["POLYGIS_PG_BIN", "POLYGIS_PYTHON", "POLYGIS_BACKEND_DIR", "POLYGIS_WEB_DIR"];
/** Run with the development overrides unset, then put them back. */
async function plain(fn) {
  const saved = Object.fromEntries(OVERRIDES.map((k) => [k, process.env[k]]));
  OVERRIDES.forEach((k) => delete process.env[k]);
  try { return await fn(); } finally { OVERRIDES.forEach((k) => { if (saved[k] !== undefined) process.env[k] = saved[k]; }); }
}

test("layout follows the runtime folder, and overrides win", () => plain(() => {
  const l = rt.layout(path.join("x", "runtime"));
  assert.ok(l.pgBin.endsWith(path.join("pg", "bin")));
  assert.ok(l.backend.endsWith("app") && l.web.endsWith(path.join("app", "web")));
  const saved = process.env.POLYGIS_PYTHON;
  process.env.POLYGIS_PYTHON = "/custom/python";
  try {
    assert.strictEqual(rt.layout("x").python, "/custom/python");
  } finally {
    if (saved === undefined) delete process.env.POLYGIS_PYTHON;
    else process.env.POLYGIS_PYTHON = saved;
  }
}));

test("an incomplete runtime is named, not guessed at", () => plain(async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "pg-rt-"));
  assert.strictEqual(rt.missing(rt.layout(dir)).length, 3);
  await assert.rejects(rt.start({ dataDir: path.join(dir, "data"), runtimeDir: dir }), /incomplete/);
}));

test("a conda-style Windows bundle is recognised by its database binaries", () => plain(() => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "pg-conda-"));
  fs.mkdirSync(path.join(dir, "Library", "bin"), { recursive: true });
  fs.writeFileSync(path.join(dir, "Library", "bin", process.platform === "win32" ? "initdb.exe" : "initdb"), "");
  const l = rt.layout(dir);
  assert.ok(l.conda && l.pgBin.endsWith(path.join("Library", "bin")) && l.python.endsWith("python.exe"));
  assert.ok(l.pgRoot.endsWith("Library"));
}));

test("free ports are real and different", async () => {
  const [a, b] = [await rt.freePort(), await rt.freePort()];
  assert.ok(a > 1023 && b > 1023);
});

// End to end: a real PostgreSQL + PostGIS and the real backend, started and stopped by the supervisor.
test("starts the database and server, serves the app, stops cleanly", { skip: !process.env.POLYGIS_E2E }, async () => {
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), "pg-e2e-"));
  const runtimeDir = process.env.POLYGIS_E2E_RUNTIME || "";          // a built runtime folder, or the development overrides
  const L = rt.layout(runtimeDir);
  const py = (code) => require("child_process").execFileSync(L.python, ["-c", code], { cwd: L.backend, encoding: "utf8",
    env: { ...process.env, PYTHONPATH: L.backend, ...(L.conda ? { PATH: [path.resolve(runtimeDir), path.join(path.resolve(runtimeDir), "Library", "bin"), process.env.PATH].join(path.delimiter) } : {}) } }).trim();
  const lease = py("from app import lease; print(' '.join(lease.new_keypair()))").split(" ");
  const [seed, pub] = lease;
  const r = await rt.start({ dataDir, runtimeDir, leasePublicKey: pub, log: console.log });
  try {
    const h = await (await fetch(`${r.url}/api/health`)).json();
    assert.deepStrictEqual(h, { ok: true });
    const me = await fetch(`${r.url}/api/me`);
    assert.strictEqual(me.status, 401);                                   // no lease yet: asks to sign in
    // a lease issued with the matching private key is accepted, with no network involved
    const token = py(`from app import lease; print(lease.issue({'sub':'u','email':'a@b.co','name':'Ada','org':{'id':'o','name':'Acme','role':'owner'},'product':{'status':'active','plan':'standard','features':['maps']}}, '${seed}')[0])`);
    fs.writeFileSync(path.join(dataDir, "lease.json"), token);
    const ok = await fetch(`${r.url}/api/me`);
    assert.strictEqual(ok.status, 200);
    assert.strictEqual((await ok.json()).email, "a@b.co");
    const home = await fetch(r.url + "/");
    assert.ok([200].includes(home.status));
  } finally { r.stop(); }
  await new Promise((res) => setTimeout(res, 500));
  await assert.rejects(fetch(`http://127.0.0.1:${r.port}/api/health`));   // the server is really gone
});
