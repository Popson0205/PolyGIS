import { signInUrl } from "../lib/api";

const FEATS: [string, string][] = [["Map", "Layers, styles and layouts in one workspace"], ["Analyse", "Buffers, overlays and 100+ tools"],
  ["Imagery", "Rasters, satellite and drone data"], ["Share", "Publish maps with one link"]];

/** After signing out, or when sign-in could not finish (no PolyGIS for the organization, a stale link…). */
export default function SignedOutPage({ reason }: { reason?: string }) {
  const p = new URLSearchParams(window.location.search);
  const why = reason ?? p.get("reason");
  const bye = p.get("bye");
  return (
    <main className="po-split">
      <section className="po-hero">
        <div className="po-brand"><img src="/logo.png" alt="" /><strong>PolyGIS</strong></div>
        <h2>The GIS workspace for GeoEstate teams.</h2>
        <p>Open, edit and analyse spatial data from the browser, with your projects kept in one place.</p>
        <ul className="po-feats">{FEATS.map(([t, d]) => <li key={t}><i aria-hidden="true" /><strong>{t}</strong><small>{d}</small></li>)}</ul>
      </section>
      <section className="po-signin"><div>
        <h1>{bye ? "You have signed out" : "Sign in"}</h1>
        {why ? <p role="alert">{why}</p> : <p className="ge-muted">{bye ? "Your Geohub account stays signed in." : "Use the account you use for Geohub."}</p>}
        <a className="ge-btn ge-btn-primary" href={signInUrl("/")}>Sign in with GeoEstate ID</a>
      </div></section>
    </main>
  );
}
