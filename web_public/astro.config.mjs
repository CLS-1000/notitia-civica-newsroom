import { defineConfig } from "astro/config";

// `base` stays dynamic: the deploy builds with `--base /notitia-civica-ux`, the
// path GitHub Pages serves this site from. `site` is the origin the canonical
// links point at. It defaults to the live Pages host until a custom domain is
// set up; set NC_SITE=https://notitiacivica.com then (see docs/deploy.md).
export default defineConfig({
  site: process.env.NC_SITE ?? "https://ominous-22.github.io",
  output: "static",
  trailingSlash: "always",
  build: { inlineStylesheets: "never" },
  devToolbar: { enabled: false },
  telemetry: false,
});
