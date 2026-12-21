import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Derlenen arayüz Python paketinin içine konur; FastAPI (es2arc web) oradan sunar.
export default defineConfig({
  plugins: [react()],
  build: { outDir: "../es2arc/web/static", emptyOutDir: true, chunkSizeWarningLimit: 1500 },
  server: { port: 5173, proxy: { "/api": "http://127.0.0.1:8080" } },
});
