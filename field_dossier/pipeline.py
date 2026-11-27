"""Run one beat end to end: collect, lock, dedupe, verify, ledger, render.

Order matters. Everything up to and including selection is deterministic
rule-based code. The verifier runs after it, the JSONL ledger is fsynced
before SQLite is written, and the broadsheet is rendered last from exactly
what the ledger recorded.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from field_dossier import renderer
from field_dossier.beats import Beat
from field_dossier.collectors import (
    CollectContext,
    CollectResult,
    NotConfigured,
    Producer,
)
from field_dossier.records import FieldDossier, SourceStatus, TangibleRecord
from field_dossier.replay import (
    FIXTURE_DIR,
    Fixture,
    RecordingTransport,
    ReplayTransport,
)
from field_dossier.store import DossierStore, dedupe
from field_dossier.verifier import OllamaVerifier, verify_all

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RunOptions:
    env: Mapping[str, str]
    as_of: datetime
    offline: bool = False
    capture_fixtures: bool = False
    fixture_dir: Path = FIXTURE_DIR


@dataclass(frozen=True, slots=True)
class BeatOutcome:
    beat: Beat
    dossier: FieldDossier
    html_path: Path
    ledger_lines: int


def fixture_file(options: RunOptions, beat: Beat, producer: Producer) -> Path:
    return options.fixture_dir / f"{beat.slug}__{producer.key}.json.gz"


def _context(store: DossierStore, beat: Beat, options: RunOptions) -> CollectContext:
    return CollectContext(
        env=options.env,
        archive_dir=store.archive_dir,
        spool_path=store.root / "spool.db",
        computed_dir=store.root / "computed",
        allocate_source_id=store.allocate_source_id,
        as_of=options.as_of,
        beat=beat.slug,
        quarantine=beat.banner,
        redact=beat.redact_sensitive_coords,
    )


def _attempt(producer: Producer, ctx: CollectContext) -> CollectResult:
    try:
        return producer.collect(ctx)
    except NotConfigured:
        raise
    except Exception as error:  # noqa: BLE001 - one failing source must not stop the beat
        logger.warning("%s failed: %s", producer.key, error)
        return CollectResult(errors=[f"{type(error).__name__}: {error}"])


def _replay(
    producer: Producer, ctx: CollectContext, path: Path
) -> tuple[CollectResult, str]:
    fixture = Fixture.load(path)
    replay_spool = ctx.spool_path.with_name("replay_spool.db")
    replay_ctx = replace(
        ctx,
        transport=ReplayTransport(fixture),
        fixture=True,
        spool_path=replay_spool,
        # The capture's own clock, so date-dependent queries match what was saved.
        as_of=datetime.fromisoformat(fixture.captured_at),
    )
    try:
        return _attempt(producer, replay_ctx), fixture.captured_at
    finally:
        for suffix in ("", "-wal", "-shm"):
            Path(f"{replay_spool}{suffix}").unlink(missing_ok=True)


def collect_producer(
    producer: Producer, beat: Beat, store: DossierStore, options: RunOptions
) -> tuple[list[TangibleRecord], SourceStatus, list[str]]:
    ctx = _context(store, beat, options)
    path = fixture_file(options, beat, producer)
    can_replay = producer.replayable and path.is_file()

    if options.offline:
        if not producer.replayable:
            pass  # computed or local-file producers need no network
        elif can_replay:
            result, captured = _replay(producer, ctx, path)
            return _finish(producer, result, "fixture", f"captured {captured}")
        else:
            return (
                [],
                SourceStatus(
                    producer.key, producer.label, "offline", 0, "no fixture captured"
                ),
                [],
            )

    recorder = (
        RecordingTransport()
        if options.capture_fixtures and producer.replayable
        else None
    )
    live_ctx = replace(ctx, transport=recorder) if recorder is not None else ctx
    try:
        result = _attempt(producer, live_ctx)
    except NotConfigured as reason:
        return (
            [],
            SourceStatus(
                producer.key, producer.label, "not_configured", 0, str(reason)
            ),
            [],
        )

    if recorder is not None and result.records:
        saved = recorder.save(path)
        result.notes.append(f"fixture captured ({saved} responses)")

    if result.unreachable and can_replay:
        logger.warning("%s unreachable; replaying %s", producer.key, path.name)
        fallback, captured = _replay(producer, ctx, path)
        fallback.errors[:0] = [f"live: {item}" for item in result.errors]
        return _finish(
            producer, fallback, "fixture", f"live failed; fixture captured {captured}"
        )
    return _finish(producer, result, "live", "")


def _finish(
    producer: Producer, result: CollectResult, state: str, note: str
) -> tuple[list[TangibleRecord], SourceStatus, list[str]]:
    if not result.records:
        state = "failed" if result.errors else "empty"
    notes = "; ".join(part for part in [note, *result.notes] if part)
    if result.errors:
        notes = "; ".join(
            part for part in [notes, f"{len(result.errors)} errors"] if part
        )
    status = SourceStatus(
        producer.key, producer.label, state, len(result.records), notes
    )
    errors = [f"{producer.key}: {item}" for item in result.errors]
    return result.records, status, errors


def run_beat(
    beat: Beat,
    store: DossierStore,
    options: RunOptions,
    verifier: OllamaVerifier | None,
) -> BeatOutcome:
    collected: list[TangibleRecord] = []
    statuses: list[SourceStatus] = []
    errors: list[str] = []
    for producer in beat.producers:
        records, status, problems = collect_producer(producer, beat, store, options)
        collected.extend(records)
        statuses.append(status)
        errors.extend(problems)

    selected = dedupe(collected)  # deterministic: score, then record_id
    verified = verify_all(selected, verifier)
    dossier = FieldDossier(
        beat=beat.slug,
        edition_date=options.as_of.date().isoformat(),
        as_of=options.as_of.strftime("%Y-%m-%dT%H:%MZ"),
        records=tuple(dedupe(verified)),
        sources=tuple(statuses),
        errors=tuple(errors),
    )
    lines = store.commit(dossier)
    html_path = renderer.write(store.root, beat, dossier)
    return BeatOutcome(beat, dossier, html_path, lines)
