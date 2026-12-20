---
series: cib            # Civic Intelligence
stage: developing      # Developing Context
jurisdiction: or
topics: [oregon-legislature, public-data]
thread: oregon-veto-field
headline: "Oregon corrected its legislative data on vetoes. Here is what changed, and what the Legislature confirmed."
deck: "As of September 2026, a public data field marked only one of Oregon's 24 standing vetoes since 2007. All 27 vetoed measures were corrected in one update the next day after Notitia Civica reported it; the Legislature confirmed the update in writing but not what prompted it."
status: DRAFT — not for publication until signed off on the desk
# Citations below use draft numbers (S1, S2...). Each source gets its ledger
# ID ([S-nnnn]) when it is sealed on the Penfield Desk; the gate accepts only those.
sources:
  - id: S1
    what: "Oregon Legislature OData service, Measures and MeasureHistoryActions, retrieved 2026-09-27 13:04 UTC"
    url: "https://api.oregonlegislature.gov/odata/odataservice.svc/Measures?$filter=Vetoed eq true"
  - id: S2
    what: "Same service, retrieved 2026-09-29 03:28 UTC, 2026-09-30 01:25 UTC and 2026-10-06 08:16 UTC"
    url: "https://api.oregonlegislature.gov/odata/odataservice.svc/Measures?$filter=Vetoed eq true"
  - id: S3
    what: "Written reply from the Oregon Legislative Help Desk, 2026-09-30 17:14 UTC, forwarding its development team's response (held by Notitia Civica)"
    url: null
  - id: S4
    what: "Evidence pack or_veto_pack_2026-10-01: 56 sealed records, Ed25519 key f7b1282a4a9ccf50; verify.py exits 0 (checked 2026-11-19)"
    url: https://cls-1000.github.io/notitia-civica-ux/evidence/or_veto_pack_2026-10-01/README.txt
    # EDITOR CHECK: the verify command below passes --pubkey c7dbbf86…; confirm
    # f7b1282a4a9ccf50 is that key's fingerprint and say so here, or fix whichever is wrong.
  - id: S5
    what: "Civic Intelligence Brief OR-001, 2026-10-06"
    url: https://cls-1000.github.io/notitia-civica-ux/published/civic-intelligence-brief_OR-001_2026-10-06.html
  - id: S6
    what: "Notitia Civica's email reporting the finding to Leg.Helpdesk@oregonlegislature.gov, sent 2026-09-27 15:37 UTC (08:37 PT), and its follow-up of 2026-09-29 03:43 UTC (held by Notitia Civica)"
    url: null
  - id: S7
    what: "Same service, Measures with ModifiedDate, retrieved 2026-12-17: all 27 vetoed measures carry ModifiedDate 2026-09-28T12:08:57 (no time zone given)"
    url: "https://api.oregonlegislature.gov/odata/odataservice.svc/Measures?$filter=Vetoed eq true&$select=SessionKey,MeasurePrefix,MeasureNumber,Vetoed,ModifiedDate"
related:
  - title: "Civic Intelligence Brief OR-001 (6 October 2026)"
    url: https://cls-1000.github.io/notitia-civica-ux/published/civic-intelligence-brief_OR-001_2026-10-06.html
  - title: "Oregon Civic Tracker: every 2025 measure, including the seven vetoes"
    url: https://cls-1000.github.io/notitia-civica-ux/oregon-civic-tracker/
  - title: "Corrections"
    url: https://cls-1000.github.io/notitia-civica-ux/trust/corrections/
---

# Oregon corrected its legislative data on vetoes. Here is what changed, and what the Legislature confirmed.

*Why we covered this:* Oregon's legislative data service is a public record that newsrooms, researchers and app builders rely on, and one of its fields gave the wrong answer to a basic question: which bills did a governor veto? [S1]

## What happened

Oregon's public legislative data service gives every bill a yes-or-no field called
`Vetoed`. On 27 September 2026, that field disagreed with the bills' own recorded
histories on **26 of the 27** measures that record a governor's veto since 2007. [S1]

Of those 26, 23 were vetoes that stood. The other three, SB 545, SB 897 and SB 5520,
all from 2009, became law when the Legislature overrode the veto. Only one measure,
SB 215 from 2013, was marked as vetoed. [S1]

The gap included all seven vetoes of the 2025 regular session. [S1]

Notitia Civica sent the finding to the Legislature's help desk on 27 September,
with a query anyone could run to reproduce it. [S6]

All 27 vetoed measures now carry the same last-modified time, 28 September 2026 at
12:08:57, which shows they were changed in a single update. The feed does not say
which time zone that timestamp uses. [S7]

By 03:28 UTC on 29 September, the same query returned `Vetoed = true` for all 27
measures, including the three overrides. It returned the same 27 on 30 September
and again on 6 October. [S2]

On 30 September, the Legislative Help Desk replied in writing, forwarding its
development team's response to our report. The team restated the 27 measures, the
three overrides and the 24 vetoes that stood, and wrote: "The data has now been
updated to ensure that all measures with a gubernatorial veto are accurately
reflected." [S3]

## What it means (analysis)

Anyone who asked Oregon's data service which bills a governor had vetoed would,
until late September, have received one bill instead of 24 vetoes that stood. The
bills' action histories recorded every veto correctly the whole time; it was the
summary field that was wrong. [S1] [S5]

The correction is settled: the field now matches the record, and the Legislature
has confirmed the update in writing. **High confidence.** [S2] [S3]

The meaning of the field changed along the way. With the three overrides now marked
`true`, `Vetoed = true` no longer means "did not become law"; the development team
wrote that an overridden measure "will continue to display Vetoed = true". Anyone
using the field to count laws should read the action history instead. [S2] [S3]

## What we do not know

- **Why the field was wrong, and what it was meant to represent.** The development
  team's reply says the field "correctly displays false" for the 24 vetoes that
  stood, and also that the data "has now been updated". It does not explain the
  difference. [S3]
- **How long the field read false.** The 28 September update replaced each record's
  earlier last-modified time, so the feed itself no longer shows when the false
  values were set. [S7] <!-- EDITOR CHECK: if the Sept 27 snapshot (S1) holds the earlier ModifiedDate values, state them here. If the follow-up email to the help desk has gone out, say that we have asked. -->
- **What prompted the correction.** The update came the next day after our report,
  and the help desk forwarded our report to the developers who made it, but the reply
  does not say whether the change was made because of the report, and timing alone
  does not show cause. **Watch item / unconfirmed signal.** [S3] [S6] [S7]
- **Whether anyone relied on the field to their harm.** We have found no evidence
  either way. [S1]

## How to check this

The 27 September retrieval was sealed into a hash chain the day it was made and,
with the corrected records, signed on 1 October under the publisher's key. The pack
shows our records have not been edited since; it cannot show, independently of us,
what the service returned. The independent checks are the Legislature's written
confirmation of the update and the service itself, which anyone can query today. [S4] [S3] [S7]

To verify the pack, download it and run `python3 verify.py chain --pubkey
c7dbbf86b2e014fad70190276f4e20969743d2fa2bc7c13e48c95fdd91a7d0ad --anchor anchor.json`,
which should print `OK: 56 records, 1 seals, head 55`. Pin the public key from
<https://cls-1000.github.io/notitia-civica-ux/evidence/OPERATOR_KEY.md>, not from
the copy inside the pack. [S4]

## How we reported this

This piece is built from public records, listed above with retrieval dates. Every
quoted passage was checked word for word against its source. We sent the Legislature's
help desk the specific finding on 27 September; it replied in writing on 30 September,
and that reply is quoted above. Confidence labels use the house's fixed phrases.
Spotted an error? Corrections appear at the top of this piece. [S6] [S3]
