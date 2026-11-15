import { defineConfig } from "astro/config";

export default defineConfig({
  site: "https://notitiacivica.com",
  output: "static",
  trailingSlash: "always",
  build: { inlineStylesheets: "never" },
  devToolbar: { enabled: false },
  telemetry: false,
});
