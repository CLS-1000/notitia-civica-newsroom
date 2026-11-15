import { defineConfig } from "astro/config";

export default defineConfig({
  site: "https://cls-1000.github.io",
  base: "/notitia-civica-ux",
  output: "static",
  trailingSlash: "always",
  build: { inlineStylesheets: "never" },
  devToolbar: { enabled: false },
  telemetry: false,
});
