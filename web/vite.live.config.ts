import path from "node:path";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// The sealed frame of a live block: one script and one stylesheet, which the
// server puts into one page (GET /live-answer/frame).
export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "src"),
    },
  },
  // Library mode leaves this to whoever uses the library; this is the program.
  define: { "process.env.NODE_ENV": JSON.stringify("production") },
  publicDir: false,
  build: {
    target: "es2022",
    outDir: "dist/live",
    lib: {
      entry: path.resolve(__dirname, "src/live/main.tsx"),
      formats: ["iife"],
      name: "PrimerLive",
      fileName: () => "frame.js",
      cssFileName: "frame",
    },
  },
});
