// Post-build link check. Fails if any internal href, src, srcset or CSS url()
// leaves the configured base, if the canonical link is not site + base + path, or
// if an internal link resolves to nothing.
//
// A link resolves when the file is in dist/, or, with --pages-dir, when it is a
// file the Pages checkout already serves (oregon/2025R1/, published/, evidence/):
// the deploy copies dist over that checkout and never deletes, so those paths stay.
//
//   node scripts/check_links.mjs --base /notitia-civica-ux [--site https://ominous-22.github.io]
//        [--pages-dir ~/notitia-civica] [--report link-report.md]
import { existsSync, readdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { join, relative } from "node:path";

const args = Object.fromEntries(
  process.argv.slice(2).reduce((pairs, arg, i, all) => {
    if (arg.startsWith("--")) pairs.push([arg.slice(2), all[i + 1]]);
    return pairs;
  }, []),
);
const DIST = "dist";
const base = (args.base ?? process.env.NC_BASE ?? "/").replace(/\/+$/, "");
const basePrefix = `${base}/`;
const site = new URL(args.site ?? process.env.NC_SITE ?? "https://ominous-22.github.io");
const pagesDir = args["pages-dir"] ?? process.env.NC_PAGES_DIR;
// Without a Pages checkout (CI), links under these prefixes are reported as
// "served by the checkout, not verified" instead of broken.
const checkoutPrefixes = (args["checkout-prefixes"] ?? "oregon/2025R1/,published/,evidence/")
  .split(",")
  .filter(Boolean);
const unverifiedCheckout = new Set();

const ATTR = /\s(href|src|srcset|action|poster)\s*=\s*"([^"]*)"/g;
const CANONICAL = /<link\s+rel="canonical"\s+href="([^"]+)"/;
const CSS_URL = /url\(\s*['"]?([^'")]+)['"]?\s*\)/g;

function walk(directory) {
  return readdirSync(directory).flatMap((name) => {
    const path = join(directory, name);
    return statSync(path).isDirectory() ? walk(path) : [path];
  });
}

const files = walk(DIST);
const pages = files.filter((f) => f.endsWith(".html"));
const styles = files.filter((f) => f.endsWith(".css"));

const escapes = [];
const broken = [];
const canonicalErrors = [];
const external = new Map();
const checkoutHosted = new Set();
let internalCount = 0;

function pageUrl(file) {
  const rel = relative(DIST, file).split("\\").join("/");
  const path = rel.endsWith("index.html") ? rel.slice(0, -"index.html".length) : rel;
  return new URL(`${basePrefix}${path}`, site);
}

function resolveTarget(pathname) {
  const inside = decodeURIComponent(pathname.slice(basePrefix.length));
  const candidates = inside === "" || inside.endsWith("/") ? [`${inside}index.html`] : [inside, `${inside}/index.html`];
  for (const candidate of candidates) {
    if (existsSync(join(DIST, candidate)) && statSync(join(DIST, candidate)).isFile()) return "dist";
  }
  if (pagesDir) {
    for (const candidate of candidates) {
      const full = join(pagesDir, candidate);
      if (existsSync(full) && statSync(full).isFile()) {
        checkoutHosted.add(candidate);
        return "checkout";
      }
    }
  }
  if (!pagesDir && checkoutPrefixes.some((prefix) => inside.startsWith(prefix))) {
    unverifiedCheckout.add(inside);
    return "unverified";
  }
  return null;
}

function check(from, raw, kind) {
  const value = raw.trim();
  if (value === "" || value.startsWith("#") || /^(mailto|tel|data):/i.test(value)) return;
  if (/^javascript:/i.test(value)) {
    escapes.push(`${from}: ${kind} uses a javascript: URL`);
    return;
  }
  const url = new URL(value, pageUrl(from));
  if (url.origin !== site.origin) {
    external.set(url.href, (external.get(url.href) ?? 0) + 1);
    return;
  }
  internalCount += 1;
  if (url.pathname !== base && !url.pathname.startsWith(basePrefix)) {
    escapes.push(`${from}: ${kind} "${value}" resolves to ${url.pathname}, outside base ${basePrefix}`);
    return;
  }
  if (resolveTarget(url.pathname) === null) {
    broken.push(`${from}: ${kind} "${value}" → ${url.pathname} not found`);
  }
}

for (const page of pages) {
  const html = readFileSync(page, "utf8");
  for (const [, attr, value] of html.matchAll(ATTR)) {
    if (attr === "srcset") {
      for (const part of value.split(",")) check(page, part.trim().split(/\s+/)[0] ?? "", attr);
    } else {
      check(page, value, attr);
    }
  }
  const canonical = html.match(CANONICAL)?.[1];
  const expected = pageUrl(page).href;
  if (canonical !== undefined && canonical !== expected) {
    canonicalErrors.push(`${page}: canonical ${canonical} != ${expected}`);
  }
}

for (const sheet of styles) {
  const css = readFileSync(sheet, "utf8");
  const sheetUrl = new URL(`${basePrefix}${relative(DIST, sheet).split("\\").join("/")}`, site);
  for (const [, value] of css.matchAll(CSS_URL)) {
    if (/^(data:|#)/.test(value)) continue;
    const url = new URL(value, sheetUrl);
    if (url.origin !== site.origin) {
      escapes.push(`${sheet}: url(${value}) loads a third-party asset`);
    } else if (!url.pathname.startsWith(basePrefix)) {
      escapes.push(`${sheet}: url(${value}) resolves outside base ${basePrefix}`);
    } else if (resolveTarget(url.pathname) === null) {
      broken.push(`${sheet}: url(${value}) not found`);
    }
  }
}

const failures = [...escapes, ...canonicalErrors, ...broken];
const lines = [
  "# Link check",
  "",
  `- Site: ${site.origin}`,
  `- Base: ${basePrefix}`,
  `- Pages checked: ${pages.length}, stylesheets: ${styles.length}`,
  `- Internal links checked: ${internalCount}`,
  `- Served by the Pages checkout, not the build: ${checkoutHosted.size}${pagesDir ? ` (from ${pagesDir})` : ""}`,
  `- Checkout paths not verified (no --pages-dir): ${unverifiedCheckout.size}`,
  `- External links (not fetched): ${external.size}`,
  `- Base escapes: ${escapes.length}`,
  `- Canonical mismatches: ${canonicalErrors.length}`,
  `- Broken internal links: ${broken.length}`,
  "",
  ...(failures.length ? ["## Failures", "", ...failures.map((f) => `- ${f}`), ""] : ["All internal links stay inside the base and resolve.", ""]),
  ...(checkoutHosted.size ? ["## Served by the Pages checkout", "", ...[...checkoutHosted].sort().map((p) => `- ${basePrefix}${p}`), ""] : []),
  "## External links",
  "",
  ...[...external.entries()].sort().map(([href, n]) => `- ${href} (${n})`),
  "",
];
const report = lines.join("\n");
if (args.report) writeFileSync(args.report, report);
console.log(report);
if (failures.length) process.exit(1);
