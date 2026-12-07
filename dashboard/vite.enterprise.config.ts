import path from "node:path";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Django renders the authenticated transcript. Only this entry's CSS modules
// use predictable names so the server-rendered rows share the dashboard styles.
export default defineConfig({
  base: "./",
  publicDir: false,
  plugins: [react()],
  resolve: { alias: { "@": path.resolve(__dirname, "src") } },
  define: { BASE_URL: '""', MOBILE: false },
  css: {
    modules: {
      generateScopedName(local, filename) {
        return filename.endsWith("/Chat/index.module.less")
          ? `mw-chat-${local}`
          : `mw-${path.basename(path.dirname(filename))}-${local}`;
      },
    },
  },
  build: {
    outDir: "../services/enterprise/enterprise/static/run-chat",
    emptyOutDir: true,
    cssCodeSplit: false,
    rollupOptions: {
      input: {
        chat: "src/enterpriseRunChat.tsx",
        bindings: "src/enterpriseBindings.tsx",
        resources: "src/enterpriseResourceCards.tsx",
        skills: "src/enterpriseSkills.tsx",
      },
      output: {
        entryFileNames: "[name].js",
        assetFileNames: (item) =>
          item.names.includes("style.css")
            ? "common.css"
            : "assets/[name]-[hash][extname]",
      },
    },
  },
});
