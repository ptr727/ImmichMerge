/// <reference types="vitest/config" />
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig, type Plugin } from "vite";

// The Dockerfile gives the version, and a build without one names none.
const pageVersion: Plugin = {
  name: "page-version",
  apply: "build",
  transformIndexHtml: () => {
    const version = process.env.IMMICHMERGE_VERSION?.trim();
    return version ? [{ tag: "meta", attrs: { name: "immichmerge-version", content: version }, injectTo: "head" }] : [];
  },
};

export default defineConfig({
  plugins: [react(), tailwindcss(), pageVersion],
  server: {
    proxy: { "/api": "http://localhost:8080", "/img": "http://localhost:8080" },
  },
  test: {
    environment: "jsdom",
    globals: false,
  },
});
