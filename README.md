# [Notitia Civica Newsroom]

[![CI gates](https://github.com/CLS-1000/notitia-civica-newsroom/actions/workflows/ci_gates.yml/badge.svg?branch=develop)](https://github.com/CLS-1000/notitia-civica-newsroom/actions/workflows/ci_gates.yml)
[![License: all rights reserved](https://img.shields.io/badge/license-all%20rights%20reserved-lightgrey)](LICENSE)
[![Version 0.1.0](https://img.shields.io/badge/version-0.1.0-blue)](CHANGELOG.md)
[![Python 3.12 | 3.13](https://img.shields.io/badge/python-3.12%20%7C%203.13-blue)](pyproject.toml)

## [Public Records, With the Evidence Attached]

**Notitia Civica** is a nonpartisan publication built on what public records actually
say. This repository is its newsroom: the system that gathers primary sources, keeps an
unaltered copy of each one, checks every draft with the same fixed rules, and publishes
only what a person has reviewed and signed.

Most news asks you to trust it. Notitia Civica shows its work, so you can check it
yourself.

**[Read the live site](https://cls-1000.github.io/notitia-civica-ux/)** ·
**[See the Oregon Civic Tracker](https://cls-1000.github.io/notitia-civica-ux/oregon-civic-tracker/)** ·
**[How we verify](https://cls-1000.github.io/notitia-civica-ux/trust/methodology/)**

> ⭐ **Star and watch this repo** to follow the newsroom as it grows: new engines, new
> series, and every change to how we verify. Follow
> **[CLS-1000](https://github.com/CLS-1000)** for the rest of the system.

---

### [Why It Matters]

- **Trust you can check.** Every published claim traces back to its original source,
  sealed with a fingerprint. You don't have to take our word for it.
- **Facts, not guesses.** A claim that can't be matched to a source stays a lead. It is
  never presented as a finding.
- **People stay in charge.** Automation gathers and checks. A human decides what is
  published, and signs it.
- **Honest about limits.** Public records can be incomplete or disputed. We say how
  confident we are, track corrections, and never silently rewrite.

---

### [Best Features]

- **Sealed evidence.** Each source is saved byte for byte with a SHA-256 fingerprint.
  If anyone changes it later, the desk shows it.
- **Four intake gates.** Every lead is checked the same way: duplicate? trustworthy
  source? backed up? fresh, or odd?
- **Publication gates with no AI in them.** Citations, quotes, source mix, loaded
  language and private personal information are checked by code. The same draft always
  gets the same answer, and any problem blocks publishing.
- **One door to publish.** Sign-off re-runs every check at the moment of publishing, and
  the database refuses anything that wasn't signed.
- **Advisory-only AI.** A local model may write notes and Claude may write a first
  draft. Neither decides what is true or what goes live.
- **Signed evidence packets.** Findings can be exported as canonical JSON (RFC 8785)
  signed with Ed25519, so anyone can verify them offline.
- **Right of reply.** No allegation against a private person runs without a chance to
  respond, and the desk logs every request and answer.
- **2,000+ automated tests** guard the gates, custody and sign-off.

---

### [What You Can Read]

Notitia Civica publishes in six series, each with the same evidence-first rules:

| Series | What it covers |
|---|---|
| **[World State Brief]** | What moved in the world and why it matters here, with confidence stated plainly. |
| **[Civic Intelligence]** | Legislatures, agencies, budgets and the data governments publish about themselves. |
| **[Congressional Intelligence]** | Congress from its own record: bills, votes, hearings, cost estimates. |
| **[Financial]** | Public money: campaign finance, contracts, grants and disclosures, exactly as filed. |
| **[Narrative Operations]** | Influence campaigns and coordinated messaging, whoever runs them, documented from public records. |
| **[INT]** | Open-source intelligence with the method shown. |

Behind the series, the desk also produces the **[Field Dossier]**, a daily beat on
subjects like geology and mining, ghost towns, sacred heritage sites, UFO reports,
folklore and astrology. Stories people tell are labeled as a record of what people say,
never as proof that something happened.

---

### [How It Works]

```mermaid
flowchart LR
    subgraph SRC["Public sources"]
        S1["Legislature and courts"]
        S2["Campaign finance and filings"]
        S3["News and open feeds"]
        S4["Subject engines<br/>(11 beats)"]
    end

    subgraph DESK["The newsroom (this repo)"]
        D1["Intake<br/>4 gates"]
        D2["Seal<br/>exact bytes + SHA-256"]
        D3["Draft<br/>brief · dossier · case file"]
        D4["Publication gates<br/>citations · quotes ·<br/>sources · PII"]
        D5(["Human sign-off"])
    end

    subgraph PUB["Public"]
        P1["Notitia Civica<br/>reports + Oregon tracker"]
    end

    S1 --> D1
    S2 --> D1
    S3 --> D1
    S4 --> D1
    D1 --> D2 --> D3 --> D4 --> D5
    D5 -->|signed only| P1
    M["Local model<br/>(advisory notes only)"] -.-> D1
    M -.-> D3

    classDef human fill:#EA580C,stroke:#EA580C,color:#fff
    classDef advisory stroke-dasharray:4 3
    class D5 human
    class M advisory
```

Solid arrows carry records. The dashed lines are advisory: the model writes notes but
never decides what passes. Nothing reaches the public site without the human sign-off.

The newsroom reads from the rest of the CLS-1000 system:
[`spec-1`](https://github.com/CLS-1000/spec-1),
[`proc_track`](https://github.com/CLS-1000/proc_track),
[`gatepost`](https://github.com/CLS-1000/gatepost) and
[`threat-signal-console`](https://github.com/CLS-1000/threat-signal-console), plus
Oregon and Washington public-records harvesters. It reads their output as data and never
runs their code.

---

### [Architecture]

| Path | What it is |
|---|---|
| `spec1_bridge/` | Intake. Importers for the other CLS-1000 tools, the subject-engine adapters in `adapters/`, the Exchange v1 envelope (`exchange.py`), and Mycroft triage (`mycroft_triage.py`), which runs leads through the four gates and into the ledger. |
| `newsroom/harlan_eternity/` | Custody and sign-off. `custody.py` fetches a source once and seals its exact bytes. `signoff.py` is the only code path that publishes an article or a Field Dossier edition. |
| `newsroom/dors_venabili/` | The deterministic publication gates (`gatekeeper.py`) and the monthly bias and sourcing scorecard (`bias_audit.py`). |
| `newsroom/penfield_desk/` | The Penfield Desk: the editor's local workstation (FastAPI, `127.0.0.1:8000`) with Fleet Control, story candidates, drafting, right of reply and publish sync. |
| `newsroom/story_builder/` | Turns groups of records into story candidates (Oregon sessions, Washington PDC, World State Brief). |
| `field_dossier/` | Subject-beat broadsheets and case files from the Field Research Desk. |
| `platform_api/` | One read API over the stores (`127.0.0.1:8001`). `desk` role on the laptop; `edge` role on the VM behind Caddy (`deploy/hetzner/`). |
| `web_public/` | The public site (Astro), built only from signed records. |
| `migrations/` | The PostgreSQL 18 ledger schema, applied in order by `make db`. |
| `schemas/` | JSON Schemas for Exchange v1 and signed evidence packets. |

More: [Operator Guide](docs/operator-guide.md) ·
[editorial policy](docs/editorial-policy.md) ·
[engine inputs](docs/fleet-inputs.md) ·
[how CLS-1000 repos exchange records](docs/ecosystem-exchange.md) ·
[deploying the site](docs/deploy.md)

---

### [Quick Start]

**You need:** Python 3.12+ with [uv](https://docs.astral.sh/uv/), PostgreSQL 18 with
the `vector` and `pgcrypto` extensions (`postgresql-18-pgvector`), Node 24 for the
website, and `make`.

```bash
git clone https://github.com/CLS-1000/notitia-civica-newsroom.git
cd notitia-civica-newsroom
make setup   # uv sync --locked, npm ci, and .env from .env.example
make db      # create the ledger in DATABASE_URL and apply migrations/
make run     # the Penfield Desk at http://127.0.0.1:8000
```

`make help` lists every command. A sample public site with mock data:
`make site`.

---

### [Configuration]

Settings live in `.env` (gitignored), copied from [`.env.example`](.env.example), which
documents every key. `make` loads it for you; it is parsed as `KEY=VALUE` and never
executed. A blank value turns that part off.

| Group | Keys | Needed for |
|---|---|---|
| Ledger | `DATABASE_URL` (`RADIANT_DSN` optional for `platform_api`) | Everything |
| Desk | `PENFIELD_PORT` | Moving the desk off port 8000 |
| Gateway | `PLATFORM_ROLE`, `PLATFORM_DESK_TOKEN`, `PUBLIC_API_URL`, `CORS_ORIGINS` | `make api` |
| Edge sync | `SYNC_INGEST_TOKEN`, `EDGE_SYNC_URL` | Pushing signed items to the VM |
| Drafting | `ANTHROPIC_API_KEY` (optional) | Claude first drafts; without it you do the Claude step by hand, or in automated mode the desk uses Claude Code signed in with your plan |
| Engines and importers | `OLIS_SESSION_KEY`, `PDX1_*`, `PROC_TRACK_*`, `SPEC1_*`, `GATEPOST_*`, … | Each Fleet Control engine; see [engine inputs](docs/fleet-inputs.md) |

---

### [Running Tests]

```bash
make check   # ruff, mypy strict, pytest
make test    # pytest only
```

The tests need PostgreSQL 18 with pgvector. By default they start a private cluster
for the run (as a normal user, not root). To use a server you already have, point
`NOTITIA_TEST_DSN` at it; it must be UTF8. If pgvector isn't installed system-wide, run
`scripts/bootstrap_test_pgvector.sh` once.

CI runs the same checks on Python 3.12 and 3.13, a fresh-clone install, the public
site checks (lint, types, contrast, links, page budget, accessibility), CodeQL and a
secret scan.

---

### [Verification Tiers]

| Tier | Meaning | Can it publish? |
|---|---|---|
| `rule_based` | Passed the code gates; not confirmed | No, it's a lead |
| `llm_rejected` | The model would not confirm it | No, it's a lead |
| `code_verified` | The whole claim matched the sealed source word for word | Only as what the source says, never as proof an event happened |
| `llm_verified` | Code check and model agree | Yes, after human sign-off |

For articles, `llm_verified` means the article passed the desk checks and the editor
signed it. See [`docs/editorial-policy.md`](docs/editorial-policy.md).

---

### [Roadmap]

Open work that the code itself points to:

- **Reader tiers and billing.** `platform_api/billing` defines the tiers; Stripe
  Checkout and webhooks are Phase 5 (test mode only).
- **More primary sources.** The Field Dossier lists a loc.gov collection search as a
  producer still to add.
- **A public contact address** for the ownership page and this README.
- **Security results on the Security tab** if the repository goes public (CodeQL
  already runs; see [SECURITY.md](SECURITY.md)).

Changes are recorded in [CHANGELOG.md](CHANGELOG.md).

---

### [Get Involved]

- **Follow along.** Star and watch this repo, and follow
  [CLS-1000](https://github.com/CLS-1000).
- **Spot an error?** Open an issue. Factual corrections are taken seriously and
  published, never made silently.
- **Know a record we should read?** Open an issue with the source. Primary records
  (filings, votes, dockets) are the most useful.
- **Found a security problem?** Follow [SECURITY.md](SECURITY.md), not a public issue.
- Please never post credentials, private material or evidence files in issues.

Issues and data corrections are welcome; outside pull requests are not accepted. See
[CONTRIBUTING.md](CONTRIBUTING.md).

---

### [License and Ownership]

Notitia Civica is published by **Matthew J. Lakamp**, as stated on the site's
[ownership page](https://cls-1000.github.io/notitia-civica-ux/trust/ownership/).
Contact address: TODO.

© Matthew J. Lakamp. All rights reserved. This is not open source; see
[LICENSE](LICENSE).
