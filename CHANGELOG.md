# [Changelog]

Notable changes to the newsroom. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
`pyproject.toml`. There are no tagged releases yet.

## [Unreleased]

### [Added]
- Drafts are ready to sign in both modes, not only automated. Every new draft, and every
  open one when the desk starts, has its badge settled (a report on Tier 1 records alone
  becomes a FACT BRIEF) and its quote punctuation put right: a period the source doesn't
  have moves outside the marks, and an apostrophe or dash becomes the one the source
  prints. No word changes. [Fix This Draft] has Claude fix what still fails. The desk now
  shows a missing no-allegations tick as waiting on the editor, not as a failed check.
  The gates and the sign-off boxes are unchanged. No migration.
- Automated mode hands over drafts that are ready to sign. When a draft fails a check that
  rewording can fix (headline, loaded words, citations, quotes, personal details, missing
  disclosures), the desk has Claude fix it, at most twice, and shows what it fixed. A fix
  that drops an adverse term or a cited source is refused, and so is one over the editor's
  own edits. A report built only on primary records becomes a FACT BRIEF. Every reply is
  kept with its Claude step. The gates and both sign-offs are unchanged. No migration.
- The public front page opens with who runs the site and the Oregon veto finding (OR-001),
  above the story stream. The Ownership page says how to get in touch and how AI is used.
- The desk opens a draft with more already filled in. Government sources get their role
  (`government_record`; IMF PortWatch gets `official`), on new drafts and on older ones
  that have none; public testimony and unknown hosts stay for the editor. A World State
  Brief on Tier 1 records starts as a FACT BRIEF. Its drafting request now carries the
  sealed record behind each lead, not only the matched ID, so the draft can name the
  product, firm, status and date. A restricted source's text is never sent.
- [Next Step] no longer says [Draft — Gates Failing] just because a draft leaves one of
  its sources uncited. Sign-off already allowed that. No migration.
- [Tangibles]: a printable [Lane Brief] for every lane, listing what the desk took and
  [The Excess] it didn't, and a [Story File] for every signed story, with both sign-offs,
  claims, sources, replies and corrections. All share one layout, taken from the public
  site's print template; scope, grouping and limits differ by lane. They are read from the
  ledger, stay on the desk, and leave out the address of any restricted source. No
  migration.
- Manual and automated desk modes (migration `015_desk_modes.sql`), switched with
  [Desk Mode] on the Triage Queue and Candidates tabs. The desk starts in manual mode,
  which is unchanged. In automated mode the editor signs a story in, the desk drafts it
  and fills in the blanks on its form (source roles, series, stage, place, topics, private
  person, accused subjects), and the editor signs it out through the same sign-off and
  gates as before. The first sign-off is kept with the editor's name and time and can't
  be changed. The desk never ticks a human check and never overwrites what the editor
  typed. With no API key, automated mode asks Claude through Claude Code (`claude -p`),
  signed in with the editor's own membership, with no tools and no settings. In manual
  mode the Claude step offers the same as a button, [Run With My Claude Membership].
- [Add Story] in the Triage Queue and [Add Source] in the research queue: the editor
  puts a story on the desk by hand by stating the question, listing up to five sources
  and approving it. It can start from a research lead, from a spec-1 record looked up by
  ID in `SPEC1_STORE_PATH`, or from the editor's own idea. The desk seals each source, or a
  copy the editor attaches when a site blocks the desk, and the story becomes a triage
  lead that drafts, checks and signs like any other. The lead keeps the engine that found
  it and names the editor who sourced and approved it. The sources face the engines' authority and corroboration bar, so news
  coverage alone is refused; an original record off a government host, or an
  institution's source, needs a note, which is kept. No migration.
- The Claude step, built into the desk (migration `014_claude_steps.sql`). With no API
  key, [Draft] on a lead or promoted candidate no longer fails with a 502: the record
  moves to [Claude Step — By Hand], with [Copy Packet] (the exact request and the
  record's sources) and a paste-back box. A pasted reply is checked (readable, every
  required field, only the record's sources); a good one creates the draft at once, a bad
  one is kept and shown with what is wrong. With a key the same step runs by itself
  under the same checks, and a failure waits by hand. Every reply is kept with its step
  (`claude_step_replies`, never changed or deleted), and each draft records the step it
  came from (`articles.claude_step_id`), so the ledger shows whether a person or the API
  ran it. `python -m newsroom.penfield_desk.claude_steps import DIR ...` brings the old
  `data/manual_drafts` prompts and replies in (dry run unless `--apply`).
- [Next Step] box on every lead, candidate and draft: [What Happened], [What You Do] and
  [Then] for its state. [Guide] → [What To Do Next] shows the same text, and lists the
  Claude steps waiting on the editor.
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
- Drafting no longer falls back to the local Ollama model when the API key is missing,
  rejected or out of credit; the step goes to the editor instead. The drafting agent
  keeps its waiting work in the ledger's Claude steps, not in prompt files and
  `agent_queue.json`.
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
