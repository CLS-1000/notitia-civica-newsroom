"""Notitia Civica platform gateway: one read API over the engines' existing stores.

Binds 127.0.0.1:8001. Penfield Desk keeps 127.0.0.1:8000.

What it reads:
- radiant_ledger (PostgreSQL): published articles (World State Brief editions
  via story_candidates.series), published Field Dossier editions,
  source_registry receipts, subscriber accounts, API keys and watches.
- field_dossiers.jsonl (Field Dossier ledger) for dossier receipts.
- pdx-1i: the /graph API and, read-only, its SQLite store.

What it never does: publish, sign, or set human_approved. Every read runs in a
READ ONLY transaction, so even a bug in a read route cannot change an article.
The only writes are subscriber state (watches), each one appended to an
fsynced JSONL ledger before the database is touched.
"""
