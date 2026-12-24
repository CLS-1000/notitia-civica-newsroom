# [Notitia Civica Newsroom: Operator Guide]

The newsroom is the engine behind **Notitia Civica**, a nonpartisan publication built
on public records.

In plain words: it **collects** tips and records from public sources, **saves an exact
copy** of every source it uses, **checks** every draft with fixed rules, and **publishes
only what a human editor signs.** No computer model gets to decide what is true or
what goes live.

Live site: https://cls-1000.github.io/notitia-civica-ux/

---

## [The Big Picture]

```
  Public sources            The newsroom (this repo)                    Readers
  ──────────────            ─────────────────────────                   ───────
  spec-1                ┐
  pdx-1i                │   1. Intake     sort and score the leads
  proc_track            │   2. Custody    save exact copies (SHA-256)
  gatepost              ├─► 3. Desk       editor reviews and drafts   ─► Public site
  lead_hunter           │   4. Gates      fixed rule checks              (GitHub Pages)
  threat-signal-console │   5. Sign-off   a human signs, or nothing
  11 subject engines    ┘                 is published
```

Every step can stop a story. None of them can push one through on its own.

---

## [The Five Steps]

**1. Intake: sort the leads.**
Tips come in from the other CLS-1000 tools and from the newsroom's own subject
engines. Each one passes four checks in order: *is it a duplicate? is the source
trustworthy? does anything back it up? is it fresh, or odd?* Leads that pass go into
the database's triage queue. A local Ollama model may add notes for the editor, but it
never decides whether a lead passes. Leads backed only by secondary sources go to a
separate research queue marked "needs primary source."

**2. Custody: save the evidence.**
Every source is fetched once and its exact bytes are saved to disk with a SHA-256
fingerprint. If anyone changes the file later, the fingerprint no longer matches and the
desk shows it.

**3. The Penfield Desk: where the editor works.**
A private workstation that runs on the editor's own computer
(`http://127.0.0.1:8000`). Claude can write a first draft from the saved sources. A
draft is only a suggestion. It still has to clear every gate and the sign-off. The desk
has a manual and an automated mode; see [Desk Modes](#desk-modes).

**4. Gates: fixed rule checks.**
Before anything can publish, code checks the headline, quotes against their sources,
citations, loaded language, private personal information, and the mix of sources. No
model is involved, so the same draft always gets the same answer. Any problem blocks
publishing.

**5. Sign-off: a human signs.**
Publishing has exactly one door. The sign-off runs every check again at the moment of
publishing, and the database itself refuses anything that wasn't properly signed.

---

## [Desk Modes]

Switch between them with **[Desk Mode]** on the Triage Queue or Candidates tab. The desk
starts in manual mode and remembers your choice.

| | [Manual] | [Automated] |
|---|---|---|
| **A story arrives** | You start the draft. | **First sign-off:** you sign it in, which says it belongs on the desk. |
| **Draft and form** | You run each step and fill in the form. | The desk writes the draft, fixes what the checks catch, and fills in the blanks: source roles, badge, series, stage, place, topics, and any private person or accused subject. |
| **It leaves the desk** | You sign it. | **Final sign-off:** you read it, tick the checks and sign it, exactly as in manual mode. |

- Nothing starts until you sign a story in, and nothing is published until you sign it out.
- The desk never ticks a check for you, and it only fills in blanks. What you typed stays.
- If the draft fails a check that rewording can fix, such as a quote that isn't word for
  word, the desk has Claude fix it, up to twice, and lists what changed under
  **[First Sign-Off]**. It can't drop an accusation or a cited source to do that.
- In both modes, and for open drafts each time the desk starts, a report built only on
  primary records becomes a FACT BRIEF, the badge that allows it. A quote that differs from
  its source only in punctuation is put right. No word changes.
- **[Fix This Draft]** shows on the Editorial Desk while a check on the draft fails. It
  saves your edits and has Claude fix what it can. It never ticks a box or signs.
- When only your boxes are left, the desk says so. Tick the ones that are true, and
  **Sign & Publish** turns on.
- A right of reply, a private person and the checks beside your name stay yours.
- In both modes, a government source gets its role from its web address. Claude suggests
  roles only for the other sources. You can change any of them.
- Approving a story on [Add Story] or [Add Source] counts as the first sign-off.
- Stories between the two sign-offs are listed under [Desk Mode]. If the desk gets stuck,
  the story shows under **[Needs You]** with the reason.
- The desk works on one story at a time. If you close it halfway, it picks the story up
  the next time it starts.

The desk uses Claude Code (`claude`) on the same computer first, signed in with your Claude
plan, and that counts toward the plan's limits. This is the default for now in every
CLS-1000 repo: Claude writes from your own subscription. Only without Claude Code does it
use an API key, if one is set. With neither, the Claude step waits for you to do by hand.
In manual mode the membership is your choice each time: click **[Run With My Claude
Membership]** on the Claude step, or copy and paste as before. With Claude Code there,
the Draft button never spends the API key on its own.

A ledger that already exists needs one migration first:

```bash
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f migrations/015_desk_modes.sql
```

---

## [Tangibles]

Open **[Tangibles]** from the Triage Queue, or **[Lane Brief]** on any Fleet Control card.
Every page prints, or saves as a PDF, from the browser.

| Document | When | What it holds |
|---|---|---|
| **[Lane Brief]** | Before the desk, one per lane | What the desk took, and [The Excess]: leads still waiting, leads that need a primary source, and leads set aside. |
| **[Story File]** | After the desk, one per signed story | The signed text, both sign-offs, claims and sources, replies and corrections. |

Every lane uses the same layout, in the look of the public site's print template. The
scope, the grouping and [What This Does Not Prove] differ by lane; they are set in
`newsroom/penfield_desk/tangibles.py`.

These stay on the desk. Only signed stories go to the public site. A lane brief starts
where records reach the newsroom, so it doesn't count what a tool such as spec-1
discarded before then. A source kept for Editor Eyes Only is listed without its address.

---

## [What It Produces]

| Output | What it is | Who reads it |
|---|---|---|
| **[World State Brief]** | A wide daily read across all engines: what's moving and why. | The editor. A weekly version can be drafted and signed like an article. |
| **[Field Dossier]** | One subject per day, across six beats (below). Each record gets a code fact check, then a second check by a local Llama model. | Reviewed and signed at the desk. |
| **[Case File]** | One question in depth. The machine fills in what the evidence proves; 12 blanks marked **NEEDS YOU** are written by the editor. | Internal until signed. |
| **[Articles]** | Finished stories that cleared the gates and sign-off. | The public site. |

**The six Field Dossier beats:** Geology, Gold Prospecting & Mines · Ghost Towns,
Historical Hikes & Landmarks · Native American Sacred Sites & Cultural Heritage ·
UFOs, Abductions & Ancient Ruins · Haunted Places, Folklore & Mystical Lore ·
Astrology, Tarot & Human Design.

Beats about stories people tell (folklore, UFO reports, astrology) are labeled as
*telemetry* (a record of what people say), never as proof that something happened.

---

## [How Much to Trust a Record]

Every Field Dossier record carries a trust level, called its **tier**:

| Tier | Meaning | Can it be published as fact? |
|---|---|---|
| `rule_based` | Passed the automatic checks only. | No. It's a lead. |
| `llm_rejected` | The checking model said no. | No. It's a lead. |
| `code_verified` | The claim matched the source word for word in code. | Only as "the source says this," never as proof the event happened. |
| `llm_verified` | The code check and the model agree. | Yes, after the gates and a human signature. |

A record's tier is never relabeled as a different tier.

Articles use `llm_verified` differently: it means only that the article passed the
desk's checks and the editor signed it. No model verdict is needed. Signing is the only
step that sets it. See [`docs/editorial-policy.md`](editorial-policy.md).

---

## [The Rules That Never Bend]

- Nothing obtained by deception or hacking.
- Nothing published unverified.
- No allegation against a private person without a chance to reply (the desk keeps a
  right-of-reply log).
- Only the editor signs and publishes.
- Fixed code checks always win over model output.

---

## [The Odd Names, Explained]

Some parts of the code have nicknames. Here is what each one does:

| Name in code | What it does |
|---|---|
| `penfield_desk` | The editor's workstation (Fleet Control, Triage Queue, Editorial Desk, Evidence Vault, Publish & Deploy). |
| `harlan_eternity` | Custody (saving sources) and sign-off (publishing). |
| `dors_venabili` | The gates (fixed pre-publication checks) and the bias audit. |
| `spec1_bridge` | Intake: the importers and `mycroft_triage`, which runs the four lead checks. |
| `story_builder` | Turns records into story candidates and builds the World State Brief. |
| `field_dossier` | The Field Dossier beats, collectors and checker, plus Case File drafts. |
| `last_night` | **[World News Last Night... Ever]**, the desk-only satire broadcast. |
| `platform_api` | The read API. Runs as `desk` on the editor's machine or `edge` on the public server. |
| `web_public` | The public website (Astro). |

---

## [Add a Story Yourself]

Start from any of these:

- **A lead waiting for a source:** in **Needs primary source**, click **[Add Source]**.
- **A SPEC-1 record:** in the Triage Queue, click **[Add Story]** and enter its record ID.
  The desk looks it up in the store named by `SPEC1_STORE_PATH`.
- **Your own idea:** click **[Add Story]** and fill in the form.

Then:

1. Write the question it answers and why it matters.
2. List up to five sources and say what each one is.
3. Tick the approval box and click **[Add Story]**. The desk saves a copy of every source.

It then drafts, checks and signs like any other story. The record shows what
found it, and that you sourced and approved it.

- **At least one source must be an original record or an institution.** News coverage
  alone is refused, the same as for the engines.
- **Off a government site?** Write a note saying what the source is and why it counts.
  The note stays with the story.
- **Site blocks the desk?** Save the page or PDF yourself and attach it. The record says
  you supplied the file.

---

## [Fleet Control: the Engines]

The desk's Fleet Control tab lists every source of leads. An engine missing its inputs
shows what it needs instead of running.

- **11 subject engines:** Oregon Civic, Federal Civic, Supply Chain, Health and
  Biomed, Finance and Markets, Defense Contracts, UAP Telemetry, Archaeology LiDAR,
  Living Folklore, Prophecy Calendar, Esoteric Philosophy.
- **CT Mapper:** reads a moby-dork harvest and watches certificate records.
- **Importers** (read the other repos' output files as data; they never run that
  code): pdx-1i, proc_track, lead_hunter, threat-signal-console, gatepost (signature
  checked), spec-1.
- **Adapters:** Claim Matcher, Travel, Nature.

Which settings each engine needs is listed in `.env.example`. Input file formats are in
`docs/fleet-inputs.md`.

---

## [Get It Running]

**You need:** Python 3.12+ with [uv](https://docs.astral.sh/uv/), PostgreSQL 18 with
`vector` and `pgcrypto`, and Node 24 (for the website). Optional: a local
[Ollama](https://ollama.com/) server, and an Anthropic API key for drafting.

```bash
# 1. Install Python (locked) and website dependencies; creates .env from .env.example
make setup

# 2. Settings: fill in what you use in .env (blank = that part stays off).
#    The desk's database is DATABASE_URL. make loads .env for every command.

# 3. Create the ledger database and its tables (once; it stops if they exist)
make db

# 4. Open the desk at http://127.0.0.1:8000
make run
```

Running a command by hand instead of through `make`? Load the settings in that
terminal first with `set -a; source .env; set +a`.

No API key? The desk still drafts: it writes the exact request to a file, you give it
to Claude by hand, save the reply next to it, and click Draft again. The reply faces
the same checks.

---

## [Everyday Commands]

```bash
# Sort leads into the triage queue (see all options)
uv run python -m spec1_bridge.mycroft_triage --help

# Story candidates and the weekly World State Brief
uv run python -m newsroom.story_builder wsb --days 7

# Drafting agent: report and editorial drafts from undrafted leads, best first.
# It drafts only; every draft waits on the desk for your review and signature.
make drafts                       # 5 reports
make drafts KIND=both LIMIT=10    # 10 reports and 10 editorials
make drafts ARGS="--candidates"   # also reports from candidates you promoted
make drafts ARGS="--dry-run"      # list what it would draft

# Field Dossiers: one beat, or all six
uv run python scripts/run_field_dossiers.py --beat geology_mining
uv run python scripts/run_field_dossiers.py --all

# Case Files: list leads, make a draft, check what's still blank
uv run python scripts/lead_to_case_file.py list
uv run python scripts/lead_to_case_file.py make <record_id>
uv run python scripts/lead_to_case_file.py check <file>

# Satire broadcast (desk only)
uv run python scripts/run_last_night.py

# Read API on http://127.0.0.1:8001
uv run python -m platform_api

# Publish signed work to the public site (same steps as the desk's Publish & Deploy tab)
# Needs the live site checkout described under "How Publishing Works"
uv run python -m newsroom.penfield_desk.publish_sync
# Checkout somewhere else? Add: --target /path/to/notitia-civica-ux
```

---

## [How Publishing Works]

Before the first publish, clone the live site repo (`CLS-1000/notitia-civica-ux`) to
`~/notitia-civica`, with its `origin` pointing at that repo and the `main` branch checked
out. Use `--target` to point at a checkout elsewhere. Publishing refuses any other
target.

Publishing is one run, and any failed step stops it:

1. **Preflight:** every published article must be `llm_verified`, approved, and signed.
2. **Export:** only signed articles are written out. An article edited after signing
   stops the run.
3. **Build:** the Astro site is built and every internal link is checked.
4. **Copy and push:** files go to the `CLS-1000/notitia-civica-ux` repo (branch
   `main`), which GitHub Pages serves. Only the copied files are committed.

Field Dossier editions sync to the public server (signed, HMAC-checked) but are not
part of the Pages site. Full details: [`docs/deploy.md`](deploy.md).

---

## [Where Things Live]

```
newsroom/          the desk, custody, sign-off, gates, story builder, satire desk
spec1_bridge/      intake: importers, adapters, mycroft_triage
field_dossier/     the six beats, collectors, checker, Case Files
platform_api/      read API (desk or edge), desk-to-edge sync
web_public/        the public Astro website
migrations/        database tables (PostgreSQL)
schemas/           record formats shared across CLS-1000 repos
scripts/           runners for dossiers, case files, intake, publishing
docs/              editorial policy, deploy guide, input formats, intake map
drafts/            Case File and editorial drafts
tests/             the test suite
```

---

## [Tests]

```bash
make check   # ruff, mypy strict, pytest
make test    # pytest only
```

The tests start a temporary PostgreSQL 18 cluster for the run, so they need the
PostgreSQL 18 server binaries (`NOTITIA_PG_BIN` if they aren't in
`/usr/lib/postgresql/18/bin`) and pgvector, and must run as a normal user, not root.
If pgvector isn't installed system-wide, run `scripts/bootstrap_test_pgvector.sh`
once. Or set `NOTITIA_TEST_DSN` to a UTF8 server that has pgvector; the tests create
and drop their own databases there.

CI (`.github/workflows/ci_gates.yml`) runs ruff, mypy and the suite on Python 3.12 and
3.13, a fresh-clone install (`make setup`, `make db`, `make run`), and the website
checks: style lint, type check, color contrast, builds, link check, the 80 KB page
budget, and accessibility (pa11y). CodeQL and a secret scan run alongside.

---

## [Contributing]

Work happens on `claude/*`, `agent/*` or `gemini/*` branches and lands through a pull
request into `develop`. Nothing is pushed straight to `develop` or `main`. Issues and
data corrections are welcome; outside pull requests are not accepted. Details:
[CONTRIBUTING.md](../CONTRIBUTING.md).

---

## [Ownership and Rights]

Notitia Civica is published by Matthew J. Lakamp, as stated on the site's
[ownership page](../web_public/src/pages/trust/ownership.astro). Contact address: TODO.

© Matthew J. Lakamp. All rights reserved. This is not open source.
