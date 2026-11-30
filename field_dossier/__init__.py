"""FIELD DOSSIER: subject-beat broadsheets from the Field Research Desk.

A separate series from the World State Brief (newsroom.story_builder wsb), with
its own output folder (generated/field_dossiers/), runner
(scripts/run_field_dossiers.py), and ledger (field_dossiers.jsonl and the
field_dossier_records SQLite table).

Each beat follows Capture -> Lock -> Score:

- Capture: producers poll their sources and seal what they fetch, each payload
  receiving a SHA-256 content hash (EvidencePackage).
- Lock: every lead is frozen into a TangibleRecord with its own content hash.
- Score: records are ranked by rule, then each one is checked by the local
  Ollama verifier. llm_verified records, and code_verified records (a claim
  about what a source says, checked word for word in code), are promoted into
  the dossier's TANGIBLE DATA; the rest stay leads.

No LLM is called during collection, deduplication, scoring, tiering, or
selection. The verifier runs after selection and only reads what was sealed.
"""
