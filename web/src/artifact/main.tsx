import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { Shell } from "@/artifact/Shell";
import "@/styles/index.css";

const container = document.getElementById("root");
if (!container) throw new Error("main: #root container missing");

createRoot(container).render(
  <StrictMode>
    <Shell path={window.location.pathname} />
  </StrictMode>,
);
