// Screenshot key pages at 1280px and 390px in both themes.
//   node scripts/screenshots.mjs <origin+base> <out-dir> [label]
// e.g. node scripts/screenshots.mjs http://127.0.0.1:4321/notitia-civica-ux shots after
// Uses puppeteer (already installed for pa11y) with the system Chromium when present.
import { existsSync, mkdirSync } from "node:fs";
import { join } from "node:path";
import puppeteer from "puppeteer";

const [root, out, label = "shot"] = process.argv.slice(2);
if (!root || !out) {
  console.error("usage: screenshots.mjs <origin+base> <out-dir> [label]");
  process.exit(2);
}
const PAGES = (process.env.NC_SHOT_PAGES ?? "home=/,series=/series/civic-intelligence/,tracker=/oregon-civic-tracker/,article=ARTICLE")
  .split(",")
  .map((pair) => pair.split("="));
const ARTICLE = process.env.NC_SHOT_ARTICLE ?? "/citizens-cognisance/snohomish-county-democratic-party-committee-reports-300-cash-c9a2dc65/";
const WIDTHS = [1280, 390];
const THEMES = ["public", "executive"];

mkdirSync(out, { recursive: true });
const executablePath = ["/usr/bin/chromium", "/usr/bin/google-chrome"].find((p) => existsSync(p));
const browser = await puppeteer.launch({ executablePath, args: ["--no-sandbox"] });
try {
  for (const [name, path] of PAGES) {
    const url = `${root.replace(/\/$/, "")}${path === "ARTICLE" ? ARTICLE : path}`;
    for (const theme of THEMES) {
      for (const width of WIDTHS) {
        const page = await browser.newPage();
        await page.setViewport({ width, height: 900, deviceScaleFactor: 1 });
        await page.evaluateOnNewDocument((mode) => {
          try { localStorage.setItem("nc-theme", mode); } catch {}
        }, theme);
        const response = await page.goto(url, { waitUntil: "networkidle0", timeout: 30000 });
        const file = join(out, `${label}-${name}-${theme}-${width}.png`);
        await page.screenshot({ path: file, fullPage: true, captureBeyondViewport: true });
        console.log(`${response?.status() ?? "???"} ${file}`);
        await page.close();
      }
    }
  }
} finally {
  await browser.close();
}
