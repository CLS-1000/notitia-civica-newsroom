# Intake & Triage Pipeline Map

This document maps the newsroom intake and triage contracts on `develop` (`aaa5a98`) based on repository code and `/tmp/intake_truth.txt`.

## Merged Baseline on `develop`

- **PR #44 (`ba21973`) — `pdx-1i` origin sidecar and `--dry-run`:** Adds `PDX1_ORIGIN_SIDECAR_PATH` (`--pdx1-origin-sidecar`), filling missing or empty `origin` fields from `pdx1_origin_backfill.jsonl` only when `record.origin` is unset (store `origin` always wins), skipping `origin_conflict` and `origin_run_mismatch` entries with error logs, decoding store and sidecar lines per-line as UTF-8 so non-UTF-8 lines are logged non-fatally, and adding `--dry-run` (`dry_run_pdx1`) with a read-only ledger check (`conn.read_only = True`).
- **PR #45 (`aaa5a98`) — Python CI:** Adds `ruff` and `pytest` (including PostgreSQL 18 with `pgvector`) to CI gates.

## Core Modules & Data Flow

- **`spec1_bridge/contracts.py`:** Shared data contracts across SPEC-1 adapters and triage workers.
- **`spec1_bridge/spec1_importer.py`:** Reads `spec1_intelligence.jsonl` and optional `cls_verdicts` `verdicts.jsonl`, seals usable signal URLs into custody, and emits `Spec1LeadPacket` records.
- **`spec1_bridge/pdx1_importer.py`:** Reads `pdx1_signals.jsonl` (`pdx1.models.IntelligenceRecord` lines) and optional origin sidecar. Screens origins against `PUBLIC_ORIGINS` (`live` and `cache`; `fixture` and unknown/missing origins without a valid sidecar entry are skipped as `not_live`), rejects `INFERRED` records at the evidence bar, skips hollow sources (search/landing pages, empty Socrata `[]` responses, missing pattern identifiers, or OLIS title/session mismatches), assigns `washington_civic` for `pdc.wa.gov` and `oregon_civic` otherwise, and emits packets with `analysis_tier='rule_based'`.
- **`spec1_bridge/mycroft_triage.py`:** Runs triage and dry-run accounting (`dry_run_pdx1`). During live triage, `_register_artifact` reads raw payload bytes, inserts into `sources` (`INSERT_SOURCE`), records `restricted_sources` when `restricted` metadata is set (Editor Eyes Only), and `_write_record` persists triage output. `rule_based` packets are triage outputs, never direct publications.
- **`proc_track` & `gatepost` boundaries:** `proc_track` is imported via its dedicated importer module (`proc_track_importer.py`); `/home/mjlak/gatepost` has no importer in `spec1_bridge`.

## Unverified & Open Items

- **Group-readable (`0640`) export paths vs. `/home/switchboard` (`mode 700`):** Direct non-`sudo` file reads for `PDX1_STORE_PATH` and `PDX1_ORIGIN_SIDECAR_PATH` from `0640` export files have not yet been verified end-to-end without `<(sudo cat ...)`.
- **`ORESTAR` `no_url` records:** Records missing URLs are skipped rather than inferred; whether upstream `pdx-1i` exports should supply URLs or structured identifiers remains open/unverified.
