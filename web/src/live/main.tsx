// The entry of the sealed frame's page (`vite.live.config.ts`).
import "./frame.css";
import { listen } from "./run";

listen(document.getElementById("root") as HTMLElement);
