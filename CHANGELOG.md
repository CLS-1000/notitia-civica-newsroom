# [Changelog]

Notable changes to the newsroom. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
`pyproject.toml`. There are no tagged releases yet.

## [Unreleased]

### [Added]
- Deploy log (migration `012_deploy_log.sql`): every Publish & Deploy run, from the desk
  or either publish-sync runner, adds one row with its times, result (`ok`, `failed`,
  `skipped`), the signed article IDs it set out to publish and a short error. The
  [Guide] reads it, read-only, to mark "sync failed", so the mark survives a desk
  restart: a story is stuck that way when a logged deploy that included it failed, or a
  successful deploy finished after it was signed and it still isn't live. Until the
  migration is applied, deploys run as before and the guide says the history isn't set up.
- Penfield Desk drafting agent (`make drafts`, `python -m newsroom.penfield_desk.drafting_agent`):
  drafts reports and editorials in batches from triage leads that have none, highest
  anomaly score first, and reports from promoted story candidates (`--candidates`).
  It uses the desk's own drafter and insert, so every draft is an unsigned `drafting`
  article; it never signs or publishes. With no API key it writes hand-mode prompts
  and drafts each once its reply is saved; `--limit` caps how many prompts wait at once.
- [Editorial] story type (badge `EDITORIAL`) with its own gate: the headline starts with
  "Editorial:", one paragraph starts with "Steelman:", and only Tier 1 and Tier 2 sources
  may be cited. A records-only editorial needs a role for each source but has no 60%
  role limit. The drafter has an editorial prompt; hand-mode editorial prompts are named
  `editorial-<id>.prompt.md`.
- `Makefile` with `setup`, `db`, `run`, `api`, `test`, `lint`, `typecheck`, `check`,
  `site`, `demo`, `format` and `secrets`.
- `scripts/setup_db.py`: creates the ledger from `DATABASE_URL` and applies the
  migrations once.
- CI: mypy strict, Python 3.12 and 3.13, a fresh-clone install job, runs on `develop`.
- CodeQL, a detect-secrets scan with `.secrets.baseline`, and Dependabot for Python.
- `SECURITY.md`, `CONTRIBUTING.md`, `LICENSE` (all rights reserved), issue and pull
  request templates, `CODEOWNERS`, `.editorconfig` and pre-commit hooks (ruff, secret
  scan, whitespace, YAML/TOML/JSON, private keys). CI checks `ruff format`.

### [Changed]
- `.env.example` names `DATABASE_URL`, which the desk reads; `RADIANT_DSN` is an
  optional override for `platform_api`. `run_publish_sync.py` reads `DATABASE_URL`
  first.
- `run_pdx1_intake.sh` finds the repository from its own location (`NC_REPO_DIR`
  overrides) instead of a fixed home-directory path.
- GitHub Actions pinned to commit SHAs. Dependabot skips TypeScript major versions
  until `@astrojs/check` supports 7.
- README rewritten from the code.
- Source diversity gate: a [Fact Brief] whose every citation is a Tier 1 primary
  record no longer has to keep any one source role under 60%. Each source still needs
  a role. Before this, a story built from several official records could never be
  signed, because their honest roles are all the same. A one-record [Fact Brief] still
  passes as before; [Analysis], [Deep Explainer] and [Investigation] keep the limit,
  and so does a [Fact Brief] that cites anything below Tier 1.

### [Fixed]
- Penfield Desk Triage Queue: the Domain filter now offers Investigations (lead_hunter)
  and Cyber (threat-signal-console), so their leads can be filtered.
- Penfield Desk Fleet Control: a run's leads that went to the research queue are
  recorded in the run log and counted in the triage pass rate as screened but not
  passed; the card names them separately ("1 to research").
- The CT subdomain mapper crashed (`AttributeError: kind`) whenever look-alike media
  sites formed a cluster.
- mypy strict errors in `finance_markets`, `gatepost_importer` and `case_file`.
- Test setup now says why it failed when `initdb` refuses to run as root or the test
  server isn't UTF8.

### [Security]
- `npm audit fix` in `web_public` (non-breaking): 1 high and 10 moderate advisories
  reduced to 9 moderate.

## [0.1.0]

The newsroom as built through pull request #96 (2026-12-17): intake and triage,
custody, publication gates, human sign-off, the Penfield Desk, Field Dossier,
`platform_api` and the public site.
