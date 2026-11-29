# Deploying the public site

## Where it lives

| | |
|---|---|
| Live URL | https://cls-1000.github.io/notitia-civica-ux/ |
| Pages repo | `CLS-1000/notitia-civica-ux` (moved from the `ominous-22` account; the old `ominous-22` Pages URL no longer serves the site) |
| Pages source | branch `main`, folder `/`, HTTPS enforced, no custom domain |
| Local checkout | `~/notitia-civica` (deploy target) |
| Astro `base` | `/notitia-civica-ux` (passed as `--base` by the deploy and `npm run build:pages`) |
| Astro `site` | `NC_SITE`, default `https://cls-1000.github.io` |

The canonical link on every page is `site + base + path`, for example
`https://cls-1000.github.io/notitia-civica-ux/trust/methodology/`.

## What the deploy does

The desk's **Publish & Deploy** tab (`newsroom/penfield_desk/deploy.py`):

1. **Export** signed, `llm_verified`, human-approved articles to `web_public/src/data`.
2. **Build**: rebuild the Oregon tracker index from the signed cards in
   `~/notitia-civica/oregon/2025R1` (`scripts/build_oregon_index.py`, which stops if the
   cards disagree with `summary.json`), `astro build --base /notitia-civica-ux`, then
   `scripts/check_links.mjs`. The link check fails if any internal `href`, `src`, `srcset`
   or CSS `url()` leaves the base, if a canonical link is wrong, or if an internal link
   resolves to nothing in `dist/` or in the Pages checkout.
3. **Copy** `dist/` over the checkout (adds and replaces, never deletes).
4. **Publish**: refuses if any copied path matches the checkout's `.gitignore`; warns
   about files that are tracked but now ignored; commits only the copied paths; pushes.

To run the same checks by hand:

```bash
cd web_public
npm run build:pages
node scripts/check_links.mjs --base /notitia-civica-ux --pages-dir ~/notitia-civica --report link-report.md
npm run budget -- --base /notitia-civica-ux
npm run check:contrast
```

## Manual steps (not automated)

### GitHub Pages settings
Nothing needs to change today. Settings → Pages for `CLS-1000/notitia-civica-ux`
should stay: *Deploy from a branch*, `main`, `/ (root)`, *Enforce HTTPS* on.

### Custom domain `notitiacivica.com` (when you are ready)
`notitiacivica.com` has no DNS records today. Check that the domain is registered to you first.

1. **Verify the domain** for your account: GitHub → your Settings → Pages → *Add a domain*,
   then add the TXT record it shows (`_github-pages-challenge-CLS-1000.notitiacivica.com`).
2. **DNS at your registrar**:
   - apex `notitiacivica.com`: `A` 185.199.108.153, 185.199.109.153, 185.199.110.153, 185.199.111.153
   - apex `notitiacivica.com`: `AAAA` 2606:50c0:8000::153, 2606:50c0:8001::153, 2606:50c0:8002::153, 2606:50c0:8003::153
   - `www`: `CNAME` → `cls-1000.github.io`
3. **Repo**: Settings → Pages → *Custom domain* `notitiacivica.com` (this commits a `CNAME`
   file to `main`). Tick *Enforce HTTPS* once the certificate is issued.
4. **Then change the build, in the same deploy**: a custom domain serves the project at the
   domain root, so the base becomes `/`. Set `DEFAULT_BASE = "/"` in `deploy.py`,
   `build:pages`/`check:links` in `web_public/package.json` to `--base /`, and
   `NC_SITE=https://notitiacivica.com`. The link check will fail any page still pointing
   at `/notitia-civica-ux/`. Old `cls-1000.github.io/notitia-civica-ux/...` URLs redirect
   to the custom domain automatically.

### Contact address
`web_public/src/pages/trust/ownership.astro` has a `TODO(Matthew)` for a public contact
address, and the repository README says "Contact address: TODO".

## Public export hygiene (report only; nothing in the public repo was removed)

Live at https://cls-1000.github.io/notitia-civica-ux/ today (HTTP 200 checked 2026-11-19):

| Path | Why it should be private |
|---|---|
| `owc/` (15 files, incl. `New folder/`, `New folder (2)/`) | Working cache: lead drafts, a received prompt, a SPEC-1 DB schema prompt, `LEAD-2-INTEL.pdf`. Already in `.gitignore`, but committed before the rule, so still published. |
| `spec-1/prompts/`, `spec-1/leads/` | Internal investigation prompts and lead files. |
| `research/` (4 PDFs) | Unreviewed PSYCHE-OPS / threat-profile working papers. |
| `briefs/spec1_brief_*.md`, `briefs/brief_index.jsonl` | Automated SPEC-1 output; the 2026-10-20…25 briefs were withdrawn as unverified. |
| `Notitia Civica.dc.html`, `support.js` | Design-tool export and its script; not part of the site. |
| `templates/` | Internal templates (no secrets, but not reader-facing). |

Suggested clean-up, in the Pages checkout, as its own reviewed commit:

```bash
git rm -r --cached owc spec-1/prompts spec-1/leads research
# then add them to .gitignore (owc/ is already there) and commit
```

`git rm --cached` keeps your local copies. The deploy now refuses to publish any path that
matches `.gitignore` and lists tracked-but-ignored files on every run, so they cannot come
back by accident.

Old publisher wording also remains in already-issued documents (`briefs/NOTITIA_CIVICA_INAUGURAL_ISSUE_001.md`,
`briefs/spec1_brief_2026-06-08.md`, `explainers/01-narrative-seeding.md`,
`published/civic-intelligence-brief_OR-001_2026-10-06.html`). They were left as issued;
editing a published issue would change its SHA-256.

## The platform gateway (`platform_api/`)

The gateway runs in one of two roles, set by `PLATFORM_ROLE` in `.env`:

| Role | Where | Binds | Fleet runs |
|---|---|---|---|
| `desk` | the laptop (WSL2) | `127.0.0.1:8001` | `POST /api/v1/fleet/run`: loopback only, no proxy headers, `X-Desk-Token` |
| `edge` | the Hetzner VM, behind Caddy | `127.0.0.1:8001` | not mounted; no engine, collector or Fleet code is imported |

Penfield Desk stays on `127.0.0.1:8000`, and the pdx-1i API on `127.0.0.1:8002`.

Behind Caddy every request reaches uvicorn from `127.0.0.1`, so the loopback check alone
is not enough. The edge role has no fleet route, the desk role refuses anything
carrying `Forwarded`, `X-Forwarded-*`, `X-Real-IP` or `Via`, and the Caddyfile returns
404 for `/api/v1/fleet/*` as well.

Templates for the VM are in `deploy/hetzner/`: `notitia-platform-api.service` (systemd,
`EnvironmentFile=.env`, `PLATFORM_ROLE=edge`) and `Caddyfile` (automatic TLS for
`api.notitiacivica.com`). Settings are documented in `.env.example`.

`PUBLIC_API_URL` is `http://127.0.0.1:8001` in development and
`https://api.notitiacivica.com` in production. `CORS_ORIGINS` lists the browser origins
allowed to call it, such as the Pages host; it is empty by default, which allows none.

### Laptop → VM sync

Signing happens only on the desk. `scripts/run_publish_sync.py` pushes what was
signed since the last push to `EDGE_SYNC_URL` after a successful deploy
(`--edge-sync-only` to push without deploying, `--no-edge-sync` to skip,
`--dry-run` to see what would be sent). The bundle holds the published `articles`
and `field_dossier_editions` rows, the `triage_records`, `story_candidates` and
`source_registry` rows they rest on, the frozen broadsheets, the editions' ledger
records, and the sealed payloads (up to 8 MB each).

The desk signs the bundle with HMAC-SHA256 under `SYNC_INGEST_TOKEN`. The edge
(`POST /api/v1/internal/sync`, edge role only) checks the signature and a
five-minute timestamp window. It then recomputes every article and edition proof
hash, every broadsheet `html_sha256` and every payload SHA-256, and inserts the rows
in one transaction, so `trg_enforce_publication_gates` and
`trg_enforce_dossier_publication_gates` check them again on the VM. Rows the edge
already has are left alone. What was sent is recorded in `data/edge_sync_state.json`
only after the edge accepts it.

Not synced yet: retractions and corrections made after publication, and the
right-of-reply log.
