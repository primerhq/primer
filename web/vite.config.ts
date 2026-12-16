import path from "node:path";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

export default defineConfig({
  base: "/console-next/",
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "src"),
    },
  },
  server: {
    proxy: {
      "/v1": { target: "http://127.0.0.1:9000", changeOrigin: false, ws: true },
      "/canvas": { target: "http://127.0.0.1:9000", changeOrigin: false },
      "/console-next/config.json": { target: "http://127.0.0.1:9000", changeOrigin: false },
    },
  },
  build: {
    target: "es2022",
    outDir: "dist",
    sourcemap: false,
    rollupOptions: {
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