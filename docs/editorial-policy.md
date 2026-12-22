# Editorial policy: records and analysis

Notitia Civica publishes two different kinds of thing, and never presents one as the other.

## The rule

**Records may be published by the chain. Analysis is published only through the desk, with the editor's sign-off.**

### Records

A record is compiled from a public source by a fixed procedure and signed into a hash chain. An example is the Oregon Civic Tracker's card for each 2025R1 measure, built from OLIS measure-history rows.

- No editor writes or signs a record. The procedure and the chain are what vouch for it.
- Every record surface carries the label **"Record: compiled from OLIS by a fixed procedure, chain-verified"**, or the same wording with its own source named.
- Records never appear in the article stream, the RSS feed or `feed.json`. They live on their own record surfaces.
- A record states what the source states. It does not rank, compare, explain or interpret.

### Analysis

Analysis is anything that goes beyond a single record: a count across records, a ranking, a comparison with a previous period, a pattern, or any sentence that says what the records mean. All of it is published only as an article.

Every article passes through the Penfield Desk:

1. **Candidate.** The story builder (`newsroom/story_builder/`) proposes a story from two or more records when one of three things happens:
   - **change:** a value moves past a threshold against its baseline;
   - **pattern:** N or more records share a cause or an actor;
   - **comparison:** a ranking or share across a complete dataset.

   A candidate is *unverified input*. Each number in it lists the record IDs it was computed from, and each record names its sealed source, tier and provenance. A single record is never a candidate. It stays in the record feed or the triage queue.
2. **Editor decision.** On the Candidates tab, the editor promotes, holds or kills each candidate. Nothing is drafted without a promotion.
3. **Draft.** `claude_drafter` writes a first draft from the candidate's numbers and records only. It can cite only the candidate's sealed sources.
4. **Checks.** The gates run on every edit: grounding and quotes, the epistemic and paragraph checks, headline and loaded-language checks, PII and defamation, source diversity, uncertainty disclosures and right of reply. Any issue blocks sign-off.
5. **Sign-off.** The editor ticks every human check and signs. Signing is the only step that sets an article to `llm_verified`, and it computes the proof hash.
6. **Publish.** The deploy's sign-off preflight refuses to export or build if any published article is unsigned, has no proof hash, is not `llm_verified` or `human_approved`, or has a desk check left unticked. The export then recomputes every proof hash.

Nothing auto-publishes. No rule-based output is published as reporting.

## What tiers mean

- `triage_records.analysis_tier` is `rule_based` for every row by design. It records how the row came in, not whether anyone checked it. Candidates are not filtered on it.
- An upstream engine's own tier, such as spec-1's `llm_verified`, travels with each record as provenance in `decomposition_receipt`. It is context for the editor, not the newsroom's verification.
- `articles.analysis_tier = 'llm_verified'` means one thing only: the article passed the desk's checks and the editor signed it.

## Writing analysis from records

- **Describe measurements.** Report what the records count. Make no claim of wrongdoing, motive or cause that the records do not themselves state.
- **No number without a record ID.** Every figure in a draft must be one the candidate computed, and the candidate keeps the IDs of the records behind it. The ledger refuses a candidate whose numbers cite no records.
- **Name people as the public record names them.** Campaign-finance stories keep individual contributor names as filed. They never include home addresses; the PDC query the builder seals has no address columns.
- **Disclose the method.** Each candidate's method notes and caveats (definitions, exclusions, the baseline used, known gaps) go into the article's uncertainty disclosures, where the editor keeps or rewrites them.
- **Stay nonpartisan.** Rankings and comparisons cover the whole dataset, with the same rule applied to every party, committee and race.

## [Editorials]

An editorial is the paper's own argued view on a public question. It is analysis with a position, so it follows every rule above, goes through the same desk and gates, and runs only with the editor's sign-off. It carries the **EDITORIAL** badge, and four more rules apply. The editorial gate checks the first three, so any of them blocks sign-off:

- **Labeled as opinion.** The headline starts with "Editorial:", so readers know it is opinion wherever the headline appears.
- **Argued from records.** Every paragraph cites a source, arguments included, and every cited source is Tier 1 or Tier 2. An editorial whose every source is a Tier 1 record needs a role for each source, but no single role is limited to 60%, because its records are all government records and its balance comes from the next rule.
- **The other side's best case.** One paragraph starts with "Steelman:" and makes the strongest case against the editorial's view, with citations.
- **No new accusations, no endorsements.** An editorial argues about policy, process and the use of public money and power. It makes no claim of crime, wrongdoing or motive that the records do not state, and it endorses or opposes no candidate or party. Adverse terms in the body still require a logged right-of-reply request, as for any article.

## [Automated Mode]

The desk runs in manual or automated mode. Automated mode changes who starts the work, not who decides. The editor signs a story in, and that first sign-off is kept with the editor's name and the time (`desk_admissions`, migration 015) and can't be changed. The desk then drafts the story and fills the blanks on its form. The editor's final sign-off is the same one as in manual mode, with the same gates and the same five checks. The desk ticks none of them, and it marks a private person or an accused subject but never clears one.

## [The Drafting Agent]

`newsroom/penfield_desk/drafting_agent.py` (`make drafts`) drafts reports and editorials in batches from leads that have none yet, highest anomaly score first, and reports from story candidates the editor promoted. It uses the desk's own drafter and insert, so its drafts are ordinary `drafting`, `rule_based` articles. It never signs, approves, exports or publishes, and it never drafts from research leads, which have no primary source. Every draft, from the agent or the desk's [Draft] button, starts with one Claude step that is kept in the ledger (`claude_steps`, migration 014) with every reply to it. With an API key the step runs by itself. Without one it waits on the desk's [Claude Step — By Hand] page: the editor copies the packet (the exact request and the record's sources) to Claude and pastes the reply back. Either way the reply gets the same checks: it must be one readable JSON object, not the request itself, with every required field, citing only the record's sources. A reply that passes becomes the draft at once; one that fails is kept, shown with what is wrong, and the step stays put. A pasted reply records the editor's name, so the ledger shows a person ran that step. There is no local-model fallback for drafting.

