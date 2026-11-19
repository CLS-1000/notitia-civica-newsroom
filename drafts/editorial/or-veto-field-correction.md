---
series: cib            # Civic Intelligence
stage: developing      # Developing Context
jurisdiction: or
topics: [oregon-legislature, public-data]
thread: oregon-veto-field
headline: "Oregon corrected its legislative data on vetoes. Here is what changed, and what the Legislature confirmed."
deck: "For years, a public data field said almost no Oregon bills had been vetoed. It was fixed in September 2026; the Legislature confirmed the update in writing but not what prompted it."
status: DRAFT — not for publication until signed off on the desk
sources:
  - id: S1
    what: "Oregon Legislature OData service, Measures and MeasureHistoryActions, retrieved 2026-09-27 13:04 UTC"
    url: "https://api.oregonlegislature.gov/odata/odataservice.svc/Measures?$filter=Vetoed eq true"
  - id: S2
    what: "Same service, retrieved 2026-09-29 03:28 UTC, 2026-09-30 01:25 UTC and 2026-10-06 08:16 UTC"
    url: "https://api.oregonlegislature.gov/odata/odataservice.svc/Measures?$filter=Vetoed eq true"
  - id: S3
    what: "Written reply from the Oregon Legislative Help Desk, 2026-09-30, forwarding its development team's response (held by Notitia Civica)"
    url: null
  - id: S4
    what: "Evidence pack or_veto_pack_2026-10-01: 56 sealed records, Ed25519 key f7b1282a4a9ccf50; verify.py exits 0 (checked 2026-11-19)"
    url: https://ominous-22.github.io/notitia-civica-ux/evidence/or_veto_pack_2026-10-01/README.txt
  - id: S5
    what: "Civic Intelligence Brief OR-001, 2026-10-06"
    url: https://ominous-22.github.io/notitia-civica-ux/published/civic-intelligence-brief_OR-001_2026-10-06.html
---

# Oregon corrected its legislative data on vetoes. Here is what changed, and what the Legislature confirmed.

*Developing Context · Civic Intelligence · Oregon*

## What happened

Oregon's public legislative data service gives every bill a yes-or-no field called
`Vetoed`. On 27 September 2026, that field disagreed with the bills' own recorded
histories on **26 of the 27** measures that record a governor's veto since 2007. [S1]

Of those 26, 23 were vetoes that stood. The other three, SB 545, SB 897 and SB 5520,
all from 2009, became law when the Legislature overrode the veto. Only one measure,
SB 215 from 2013, was marked as vetoed. [S1]

The gap included all seven vetoes of the 2025 regular session. [S1]

Notitia Civica sent the finding to the Legislature's help desk on 28 September,
with a query anyone could run to reproduce it. [S5]

By 03:28 UTC on 29 September, the same query returned `Vetoed = true` for all 27
measures, including the three overrides. It returned the same 27 on 30 September
and again on 6 October. [S2]

On 30 September, the Legislative Help Desk replied in writing, forwarding its
development team's response. The team reproduced the 27 measures, the three
overrides and the 24 vetoes that stood, and wrote: "The data has now been updated
to ensure that all measures with a gubernatorial veto are accurately reflected." [S3]

## What it means

*Analysis.*

Anyone who asked Oregon's data service which bills a governor had vetoed would,
until late September, have received one bill instead of 24 vetoes that stood. The
bills' action histories recorded every veto correctly the whole time; it was the
summary field that was wrong. [S1] [S5]

The correction is settled: the field now matches the record, and the Legislature
has confirmed the update in writing. **High confidence.** [S2] [S3]

Two things changed meaning along the way. With the three overrides now marked
`true`, `Vetoed = true` no longer means "did not become law". Anyone using the field
to count laws should read the action history instead. [S2] [S5]

## What we do not know

- **Why the field was wrong for so long, and what it was meant to represent.** The
  Legislature's reply does not say. [S3]
- **What prompted the correction.** The update followed our report within a day, but
  the reply does not say whether it was made because of the report, and timing alone
  does not show cause. **Watch item / unconfirmed signal.** [S3]
- **Whether anyone relied on the field to their harm.** We have found no evidence
  either way.

## How to check this

The 27 September retrieval was sealed into a hash chain the day it was made and,
with the corrected records, signed on 1 October under the publisher's key. The pack
shows our records have not been edited since; it cannot show, independently of us,
what the service returned. The Legislature's own reproduction of the 27 measures is
the independent check. [S4] [S3]

```bash
python3 verify.py chain \
  --pubkey c7dbbf86b2e014fad70190276f4e20969743d2fa2bc7c13e48c95fdd91a7d0ad \
  --anchor anchor.json
# OK: 56 records, 1 seals, head 55
```

Pin the public key from
<https://ominous-22.github.io/notitia-civica-ux/evidence/OPERATOR_KEY.md>, not from
the copy inside the pack.

## Related

- [Civic Intelligence Brief OR-001](https://ominous-22.github.io/notitia-civica-ux/published/civic-intelligence-brief_OR-001_2026-10-06.html) (6 October 2026)
- [Oregon Civic Tracker](https://ominous-22.github.io/notitia-civica-ux/oregon-civic-tracker/): every 2025 measure, including the seven vetoes
- [Corrections](https://ominous-22.github.io/notitia-civica-ux/trust/corrections/)
