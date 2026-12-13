import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// In development the backend is reached through this proxy, so the browser only talks to Vite.
// Inside Docker Compose the backend's hostname is `backend`.
export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    port: 5173,
    proxy: {
      "/api": "http://backend:8000",
    },
  },
});
