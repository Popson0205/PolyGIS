import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import App from "./App";
import { ToastProvider } from "./components/ui";
import "./geoestate.css";
import "./styles.css";


// The navy and teal dark style is the default everywhere; Light stays one click away (the sun in the workspace)
try { if ((JSON.parse(localStorage.getItem("polygis:theme") ?? '"ops"') as string) !== "light") document.documentElement.dataset.theme = "ops"; }
catch { document.documentElement.dataset.theme = "ops"; }

createRoot(document.getElementById("root")!).render(
  <StrictMode><BrowserRouter><ToastProvider><App /></ToastProvider></BrowserRouter></StrictMode>,
);
