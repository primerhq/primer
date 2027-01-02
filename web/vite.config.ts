import path from "node:path";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defaultClientConditions, defineConfig } from "vite";

export default defineConfig({
  base: "/console/",
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "src"),
    },
    // The markdown parser has a build that works in a worker, where there is no
    // document. It takes that one on the page too.
    conditions: ["worker", ...defaultClientConditions],
  },
  server: {
    proxy: {
      "/v1": { target: "http://127.0.0.1:9000", changeOrigin: false, ws: true },
      "/live-answer": { target: "http://127.0.0.1:9000", changeOrigin: false },
      "^/a/": { target: "http://127.0.0.1:9000", changeOrigin: false },
      "^/files/": { target: "http://127.0.0.1:9000", changeOrigin: false },
      "/console/config.json": { target: "http://127.0.0.1:9000", changeOrigin: false },
    },
  },
  build: {
    target: "es2022",
    outDir: "dist",
    sourcemap: false,
    rollupOptions: {
      // Two pages: the console, and the shell around an artifact (served by the server at /a/, with a policy of its own).
      input: {
        index: path.resolve(__dirname, "index.html"),
        artifact: path.resolve(__dirname, "artifact.html"),
      },
      output: {
        manualChunks(id) {
          if (!id.includes("node_modules")) return;
          if (
            id.includes("node_modules/react/") ||
            id.includes("node_modules/react-dom/") ||
            id.includes("node_modules/react-router")
          ) {
            return "vendor-react";
          }
          if (
            id.includes("node_modules/@tanstack/react-query") ||
            id.includes("node_modules/zustand/")
          ) {
            return "vendor-query";
          }
          // Radix packages split naturally per importer: the shell's
          // primitives stay initial, while dialog/select/checkbox code
          // used only by lazy screens rides those screens' chunks.
        },
      },
    },
  },
});