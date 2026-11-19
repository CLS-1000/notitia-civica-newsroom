---
series: cib            # Civic Intelligence
stage: reference       # Living Reference
jurisdiction: or
topics: [oregon-legislature]
headline: "Oregon's 2025 session in numbers"
deck: "Of 3,466 measures introduced in the 2025 regular session, 633 became law and 7 were vetoed. Each figure links to the signed record behind it."
status: DRAFT — not for publication until signed off on the desk
sources:
  - id: summary
    what: "Oregon 2025R1 summary, built 2026-10-20T09:33:51Z"
    url: https://ominous-22.github.io/notitia-civica-ux/oregon/2025R1/summary.json
    sha256: "sha256:16764190530424c0e698cd88fb6758365408f0dffd49d52f12f83fc070841607"
  - id: cards
    what: "3,466 signed measure cards, chain civica.publish, anchor seq 10399, key f7b1282a4a9ccf50"
    url: https://ominous-22.github.io/notitia-civica-ux/oregon/2025R1/
  - id: olis
    what: "Oregon Legislature OData service, MeasureHistoryActions, session 2025R1 (the cards' upstream)"
    url: https://api.oregonlegislature.gov/odata/odataservice.svc/
---

# Oregon's 2025 session in numbers

*Living Reference · Civic Intelligence · Oregon · kept current as the record changes*

## The record

Oregon's Legislature took up **3,466 measures** in its 2025 regular session, and
every one of them has a published, signed record card. None was withheld. [summary]

Of those 3,466:

| Outcome | Measures | Share |
|---|---:|---:|
| [Became law](https://ominous-22.github.io/notitia-civica-ux/oregon-civic-tracker/?outcome=law#measures) | 633 | 18.3% |
| [Adopted](https://ominous-22.github.io/notitia-civica-ux/oregon-civic-tracker/?outcome=adopted#measures) (resolutions and memorials that do not go to the Governor) | 66 | 1.9% |
| [Vetoed](https://ominous-22.github.io/notitia-civica-ux/oregon-civic-tracker/?outcome=vetoed#measures) | 7 | 0.2% |
| [Voted down](https://ominous-22.github.io/notitia-civica-ux/oregon-civic-tracker/?outcome=failed#measures) | 1 | <0.1% |
| [Did not pass](https://ominous-22.github.io/notitia-civica-ux/oregon-civic-tracker/?outcome=stopped#measures) (still in committee or a chamber when the session ended) | 2,759 | 79.6% |

Counts are from `summary.json` [summary]; shares are each count divided by 3,466,
rounded to one decimal place. The five outcomes add to 3,466.

**The seven vetoes.** The Governor vetoed seven measures from the session:
[HB 2596](https://ominous-22.github.io/notitia-civica-ux/oregon/2025R1/#HB2596),
[HB 3795](https://ominous-22.github.io/notitia-civica-ux/oregon/2025R1/#HB3795),
[SB 302](https://ominous-22.github.io/notitia-civica-ux/oregon/2025R1/#SB302),
[SB 736](https://ominous-22.github.io/notitia-civica-ux/oregon/2025R1/#SB736),
[SB 875](https://ominous-22.github.io/notitia-civica-ux/oregon/2025R1/#SB875),
[SB 976](https://ominous-22.github.io/notitia-civica-ux/oregon/2025R1/#SB976) and
[SB 1047](https://ominous-22.github.io/notitia-civica-ux/oregon/2025R1/#SB1047). [summary] [cards]

**The one measure voted down.** [SB 233](https://ominous-22.github.io/notitia-civica-ux/oregon/2025R1/#SB233)
was voted down on June 11, 2025. It is the only 2025 measure whose recorded
outcome is a failed floor vote. [cards]

**Constitutional amendments.** Lawmakers proposed **56** joint resolutions to amend
the Oregon Constitution. [summary]

> **EDITOR CHECK — do not publish this line until resolved:** `summary.json` lists
> none of the 56 under `constitutional_amendments.passed`, and every HJR/SJR card
> reads "did not pass". Joint resolutions go to voters, not the Governor, so a
> resolution referred to the ballot may not register as "passed" under the card
> rules. Check each HJR/SJR that cleared both chambers on OLIS before stating how
> many, if any, were referred.

**How much record sits behind this.** The cards were built from **27,488** rows of
the Legislature's own action history. [summary]

## What these numbers do not say

- "Did not pass" is not a judgement on a bill. It means the measure was still in
  committee or in a chamber when the session ended; this page counts outcomes, not merit.
- The counts describe the 2025 regular session (2025R1) only, not special sessions.
- A card records what the Legislature's data service recorded. Where that service
  has been wrong, as its `Vetoed` field was until September 2026, the cards follow
  the action history, not the summary field. See
  [the veto-field correction](./or-veto-field-correction.md).

## Confidence

**High confidence** in the counts: each one is reproduced by the 3,466 signed cards,
the cards were cross-checked against the summary when this page's data was built,
and the chain verifies (`OK: 10,400 records, 1 seals, head 10399`, checked
2026-11-19).

## Check it yourself

Download `PUBLIC_KEY.txt`, `anchor.json`, `chain.zip`, `verify.py` and
`civica_publish_card_policy.py` from
<https://ominous-22.github.io/notitia-civica-ux/oregon/2025R1/verify/>, then:

```bash
unzip chain.zip
python3 verify.py chain --pubkey c7dbbf86b2e014fad70190276f4e20969743d2fa2bc7c13e48c95fdd91a7d0ad \
  --anchor anchor.json --policy civica.publish_card=civica_publish_card_policy.py
```
