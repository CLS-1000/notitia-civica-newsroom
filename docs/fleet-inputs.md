# Fleet Control inputs

Some engines need a file from the editor before Fleet Control will run them.
Each file is set by a path in `.env` (every name is listed in `.env.example`).
Until it is set, the engine's card says what is missing instead of running.

Most files are **JSON Lines**: one JSON object per line, and blank lines are
skipped. A bad line stops the load and names the line number. The one exception
is dockets, where the bad line is skipped and the reason is logged.

The example lines below are format examples, not real records. Each one is
loaded by the engine's own loader in `tests/test_fleet_inputs.py`, so if a
format changes, that test fails until this page is updated.

## Engine 7 · UAP Telemetry

**`UAP_REPORTS_PATH`**: NUFORC witness reports. `id` is required. A time with
no UTC offset is kept, but it is left out of the sky checks. `azimuth` and
`elevation` are optional.

<!-- loader: aerospace_uap.load_reports_jsonl -->
```jsonl
{"id": "NUFORC-000001", "occurred": "2026-08-14T21:40:00-07:00", "latitude": 45.52, "longitude": -122.68, "summary": "Three steady white lights moving north in a line.", "azimuth": 340, "elevation": 35}
```

**`UAP_TLE_PATH`**: orbital elements, either a TLE/3LE text file or CelesTrak
OMM JSON (a `.json` list). CelesTrak's "active" group is the usual source.

<!-- loader: aerospace_uap.load_satellites -->
```tle
ISS (ZARYA)
1 25544U 98067A   14020.93268519  .00009878  00000-0  18200-3 0  5082
2 25544  51.6498 109.4756 0003572  55.9686 274.8005 15.49815350868473
```

**`UAP_NOTAMS_PATH`** (optional): active FAA NOTAMs. Both times need a UTC offset.

<!-- loader: aerospace_uap.load_notams_jsonl -->
```jsonl
{"notam_id": "FDC 6/0001", "lat": 45.59, "lon": -122.60, "radius_nm": 3, "starts_at": "2026-08-14T18:00:00-07:00", "ends_at": "2026-08-14T23:59:00-07:00", "text": "Temporary flight restriction, example."}
```

## Engine 8 · Archaeology LiDAR

**`ARCHAEOLOGY_SURVEY_AREAS`**: the places to read. All five fields are
required. These locations stay Editor Eyes Only and are never published.

<!-- loader: archaeology_lidar.load_survey_areas_jsonl -->
```jsonl
{"name": "Example survey area", "latitude": 44.05, "longitude": -121.31, "county": "Deschutes", "state": "OR"}
```

## Engine 9 · Living Folklore

**`UBIK_SPECTRAL_REPORTS`**: accounts of a place. A site needs at least two
accounts close together before it becomes a lead. Accounts that sell a tour or
ticket are set aside. A time with no offset is read as UTC. `locality` and
`source_url` are optional, and the engine never records who gave an account.

<!-- loader: living_folklore.load_reports_jsonl -->
```jsonl
{"report_id": "lore-0001", "text": "Footsteps on the upper floor after closing.", "site": "Example Hotel", "locality": "Example City", "state": "Oregon", "latitude": 45.0, "longitude": -123.0, "reported_at": "2026-10-31T22:00:00-07:00", "source_url": "https://example.org/account/1"}
```

## Engine 11 · Esoteric Philosophy

**`ESOTERIC_MOVEMENTS_PATH`**: movements, each with its own public
self-description. `state` is two letters, and `description_url` must be http(s).

<!-- loader: esoteric_philosophy.load_movements_jsonl -->
```jsonl
{"name": "Example Fellowship", "region": "Portland", "state": "OR", "description_url": "https://example.org/about"}
```

## Engine 5 · Finance and Markets (optional)

**`FINANCE_WATCHLIST_PATH`**: companies to follow on SEC EDGAR. `cik` and `name`
are required; the CIK is zero-padded for you.

<!-- loader: finance_markets.load_watchlist_jsonl -->
```jsonl
{"cik": "1234567", "name": "Example Corp", "why_watched": "Largest employer in the county."}
```

## Engine 6 · Defense Contracts (optional)

**`DEFENSE_DOCKETS_PATH`**: GAO protest decisions or DoD IG reports you linked
to a USAspending award.

- **GAO protests:** the docket must be a B-number, the URL must be on gao.gov,
  and the record needs `outcome` (sustained, denied or dismissed) and
  `awardee_as_named`.
- **DoD IG reports:** the docket must look like `DODIG-YYYY-NNN`, and the URL
  must be on dodig.mil or media.defense.gov.
- **Every docket:** `finding` is checked word for word against the sealed
  document.

<!-- loader: defense_contracts.load_dockets_jsonl -->
```jsonl
{"kind": "gao_protest", "docket": "B-423456.2", "url": "https://www.gao.gov/products/b-423456.2", "award_id": "CONT_AWD_EXAMPLE", "issued": "2026-05-01", "finding": "We deny the protest.", "outcome": "denied", "awardee_as_named": "Example Systems, Inc."}
```

## CT Mapper

**`MOBY_MANIFEST_PATH`**: the manifest moby-dork writes after a harvest batch.
**`CT_WATCHED_DOMAINS`**: apex domains, as a comma list or the path to a file
with one per line (`#` lines are comments).

<!-- loader: ct_subdomain_mapper.load_watched_domains -->
```text
example.org
example.com
```

## Importers

These read another repo's output. Each setting is a path on the desk's machine:

- `PDX1_STORE_PATH`: a readable copy of pdx-1i's SQLite store.
  - `PDX1_ORIGIN_SIDECAR_PATH` (optional) is its origin backfill.
  - `PDX1_MIN_PRIORITY` (default `ELEVATED`) sets the lowest priority imported.
- `PROC_TRACK_PATH`: the proc_track checkout. `PROC_TRACK_SESSION` is the
  session to replay, and falls back to `OLIS_SESSION_KEY`.
- `LEAD_HUNTER_LEDGER_PATH`: lead_hunter's ledger.
- `TSC_DATA_DIR`: threat-signal-console's data directory.
- `GATEPOST_PACK_PATH` and `GATEPOST_PUBKEYS`: a signed gatepost pack and the
  keys that verify it.
- `SPEC1_STORE_PATH`: spec-1's intelligence store. `SPEC1_VERDICTS_PATH` is
  optional.
