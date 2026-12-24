import { defineConfig } from "vite";

const localWorkbench = "http://127.0.0.1:8765";

export default defineConfig({
  base: "/app/",
  server: {
    proxy: {
      "/api": localWorkbench,
      "/generation": localWorkbench,
    },
  },
});
