"""Background runs for POST /api/v1/fleet/run. Harvest only: nothing here publishes.

Fleet engines go through penfield_desk.fleet.Fleet, the same runner the Desk
uses, so runs land in the same data/fleet_runs.jsonl. Field Dossier beats run
one at a time (a single lock), so at most one local-model verification pass is
in memory at once.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

from newsroom.penfield_desk.fleet import ENGINE_BY_KEY, Fleet

POLL_SECONDS: Final = 0.5


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass(slots=True)
class BeatRun:
    beat: str
    events: list[dict[str, Any]] = field(default_factory=list)
    done: bool = False


BeatWork = Callable[[str, Callable[[dict[str, Any]], None]], None]


class BeatRunner:
    """Runs one Field Dossier beat at a time on a background thread."""

    def __init__(
        self, work: BeatWork, spawn: Callable[[Callable[[], None]], None] | None = None
    ) -> None:
        self._work = work
        self._spawn = spawn or (
            lambda job: threading.Thread(target=job, daemon=True).start()
        )
        self._lock = threading.Lock()
        self._current: BeatRun | None = None

    def start(self, beat: str) -> BeatRun | None:
        with self._lock:
            if self._current is not None and not self._current.done:
                return None
            run = BeatRun(beat)
            self._current = run

        def job() -> None:
            try:
                self._work(beat, run.events.append)
            except Exception as error:  # noqa: BLE001 - reported to the stream
                run.events.append({"event": "error", "beat": beat, "error": str(error)})
            finally:
                run.events.append({"event": "finished", "beat": beat, "at": _now()})
                run.done = True

        self._spawn(job)
        return run


def stream_beat(run: BeatRun, timeout: float) -> Iterator[dict[str, Any]]:
    yield {"event": "started", "beat": run.beat, "at": _now()}
    sent = 0
    deadline = time.monotonic() + timeout
    while True:
        while sent < len(run.events):
            yield run.events[sent]
            sent += 1
        if run.done or time.monotonic() > deadline:
            break
        time.sleep(POLL_SECONDS)
    if not run.done:
        yield {"event": "still_running", "beat": run.beat, "at": _now()}


def start_engines(fleet: Fleet, keys: list[str]) -> list[dict[str, Any]]:
    events = []
    for key in keys:
        engine = ENGINE_BY_KEY[key]
        blocker = fleet.blocker(engine)
        if blocker is not None:
            events.append({"event": "blocked", "engine": key, "reason": blocker})
        elif fleet.start(engine):
            events.append({"event": "started", "engine": key, "at": _now()})
        else:
            events.append(
                {"event": "not_started", "engine": key, "reason": "already running"}
            )
    return events


def stream_engines(
    fleet: Fleet, started: list[dict[str, Any]], timeout: float
) -> Iterator[dict[str, Any]]:
    yield from started
    waiting = {item["engine"] for item in started if item["event"] == "started"}
    deadline = time.monotonic() + timeout
    while waiting and time.monotonic() <= deadline:
        for key in sorted(waiting):
            if not fleet.is_active(key):
                waiting.discard(key)
                record = fleet.last_runs().get(key)
                yield {
                    "event": "finished",
                    "engine": key,
                    "status": record.status if record else "unknown",
                    "written": record.written if record else 0,
                    "rejected": record.rejected if record else 0,
                    "errors": list(record.errors) if record else [],
                }
        if waiting:
            time.sleep(POLL_SECONDS)
    for key in sorted(waiting):
        yield {"event": "still_running", "engine": key, "at": _now()}


def runnable_engines(fleet: Fleet) -> list[str]:
    """Engines that can run now; blocker() is None only when one has a runner."""
    return [
        key for key, engine in ENGINE_BY_KEY.items() if fleet.blocker(engine) is None
    ]


def field_dossier_work(env: Mapping[str, str]) -> BeatWork:
    """The real beat run: collect, verify, ledger, render. Never publishes."""

    def work(beat_slug: str, emit: Callable[[dict[str, Any]], None]) -> None:
        from field_dossier.beats import BEAT_BY_SLUG
        from field_dossier.pipeline import RunOptions, run_beat
        from field_dossier.store import DossierStore
        from field_dossier.verifier import OllamaVerifier, VerifierConfigError

        verifier: OllamaVerifier | None
        try:
            verifier = OllamaVerifier(env)
            if not verifier.available():
                verifier.close()
                verifier = None
        except VerifierConfigError:
            verifier = None
        emit({"event": "verifier", "model": verifier.model if verifier else None})
        try:
            outcome = run_beat(
                BEAT_BY_SLUG[beat_slug],
                DossierStore(),
                RunOptions(
                    env=env, as_of=datetime.now(UTC).replace(second=0, microsecond=0)
                ),
                verifier,
            )
        finally:
            if verifier is not None:
                verifier.close()
        for source in outcome.dossier.sources:
            emit(
                {
                    "event": "source",
                    "producer": source.producer,
                    "state": source.state,
                    "records": source.records,
                }
            )
        emit(
            {
                "event": "rendered",
                "dossier_id": outcome.dossier.dossier_id,
                "records": len(outcome.dossier.records),
                "verified": len(outcome.dossier.verified),
                "html": outcome.html_path.name,
            }
        )

    return work
