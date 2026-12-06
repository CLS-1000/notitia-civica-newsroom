# [Notitia Civica Newsroom]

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
- **1,300+ automated tests** guard the gates, custody and sign-off.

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

### [Get Involved]

- **Follow along.** Star and watch this repo, and follow
  [CLS-1000](https://github.com/CLS-1000).
- **Spot an error?** Open an issue. Factual corrections are taken seriously and
  published, never made silently.
- **Know a record we should read?** Open an issue with the source. Primary records
  (filings, votes, dockets) are the most useful.
- **Found a security problem?** Use GitHub's private vulnerability reporting, not a
  public issue.
- Please never post credentials, private material or evidence files in issues.

Issues and data corrections are welcome; outside pull requests are not accepted.

---

### [Run the Newsroom]

Setup, everyday commands, publishing and tests are in the
**[Operator Guide](docs/operator-guide.md)**. Quick start:

```bash
uv sync
(cd web_public && npm ci)
cp .env.example .env                           # fill in what you use
export $(grep -v '^#' .env | grep '=' | xargs)  # the desk reads the shell environment
uv run python -m newsroom.penfield_desk.app   # the desk at http://127.0.0.1:8000
```

More: [deploying the site](docs/deploy.md) · [editorial policy](docs/editorial-policy.md)
· [engine inputs](docs/fleet-inputs.md) · [how CLS-1000 repos exchange records](docs/ecosystem-exchange.md)

---

### [Ownership and Rights]

Notitia Civica is published by **Matthew J. Lakamp**, as stated on the site's
[ownership page](https://cls-1000.github.io/notitia-civica-ux/trust/ownership/).
Contact address: TODO.

© Matthew J. Lakamp. All rights reserved. This is not open source.

Suggested topics: `osint` · `public-records` · `civic-tech` · `journalism` ·
`legislative-intelligence` · `human-in-the-loop` · `evidence-integrity` · `audit-trail`
