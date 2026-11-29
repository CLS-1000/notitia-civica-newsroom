#!/usr/bin/env python3
"""Build FIELD DOSSIER broadsheets: one beat (--beat <slug>) or all six (--all).

Output: generated/field_dossiers/field-dossier_<beat>.html, the append-only
ledger field_dossiers.jsonl, and the field_dossier_records SQLite table.
This series is separate from the World State Brief (newsroom.story_builder wsb).

Engine inputs come from the environment (or --env-file, read as plain
KEY=VALUE lines, never executed): UBIK_SPECTRAL_REPORTS, UAP_REPORTS_PATH,
UAP_TLE_PATH, UAP_NOTAMS_PATH, ARCHAEOLOGY_SURVEY_AREAS,
ESOTERIC_MOVEMENTS_PATH, NARA_API_KEY, FIELD_DOSSIER_OLLAMA_MODEL.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
VENV_PYTHON = REPO_ROOT / ".venv" / "bin" / "python"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

try:
    import httpx  # noqa: F401
    import swisseph  # noqa: F401
except ModuleNotFoundError:
    # Run with the repo's virtualenv when launched by a bare system python3.
    if (
        VENV_PYTHON.is_file()
        and Path(sys.executable).resolve() != VENV_PYTHON.resolve()
    ):
        os.execv(str(VENV_PYTHON), [str(VENV_PYTHON), __file__, *sys.argv[1:]])
    raise

import argparse
import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from field_dossier.beats import BEAT_BY_SLUG, BEATS
from field_dossier.pipeline import BeatOutcome, RunOptions, run_beat
from field_dossier.store import OUTPUT_DIR, DossierStore
from field_dossier.verifier import OllamaVerifier, VerifierConfigError


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE lines; comments and blank lines skipped; nothing is executed."""
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.removeprefix("export ").partition("=")
        values[key.strip()] = value.strip().strip("'\"")
    return values


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--beat", choices=sorted(BEAT_BY_SLUG), help="one beat")
    which.add_argument("--all", action="store_true", help="all six beats")
    parser.add_argument("--offline", action="store_true", help="replay fixtures only")
    parser.add_argument(
        "--capture-fixtures",
        action="store_true",
        help="save live responses as the offline fallback fixtures",
    )
    parser.add_argument("--no-verify", action="store_true", help="skip the Ollama gate")
    parser.add_argument("--env-file", type=Path, help="KEY=VALUE file of engine inputs")
    parser.add_argument("--output", type=Path, default=OUTPUT_DIR)
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser.parse_args(argv)


def make_verifier(
    env: Mapping[str, str], skip: bool
) -> tuple[OllamaVerifier | None, str]:
    if skip:
        return None, "skipped (--no-verify)"
    try:
        verifier = OllamaVerifier(env)
    except VerifierConfigError as error:
        return None, f"refused: {error}"
    if not verifier.available():
        verifier.close()
        return None, f"{verifier.model} not reachable at {verifier.url}"
    return verifier, f"{verifier.model} at {verifier.url}"


def report(outcome: BeatOutcome) -> None:
    dossier = outcome.dossier
    print(
        f"{outcome.beat.slug:<20} records={len(dossier.records):<3} "
        f"verified={len(dossier.verified):<3} leads={len(dossier.leads):<3} "
        f"code_verified={len(dossier.code_verified):<3} "
        f"ledger+={outcome.ledger_lines:<3} run-{dossier.run_id}"
    )
    for source in dossier.sources:
        note = f" ({source.note})" if source.note else ""
        print(f"    {source.state:<15} {source.records:>3}  {source.label}{note}")
    print(f"    -> {outcome.html_path}")


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.ERROR,
        format="%(levelname)s %(name)s: %(message)s",
    )
    env: dict[str, str] = dict(read_env_file(args.env_file)) if args.env_file else {}
    env.update(os.environ)
    options = RunOptions(
        env=env,
        as_of=datetime.now(UTC).replace(second=0, microsecond=0),
        offline=args.offline,
        capture_fixtures=args.capture_fixtures,
    )
    store = DossierStore(args.output)
    verifier, verifier_note = make_verifier(env, args.no_verify)
    print(f"verifier: {verifier_note}")
    beats = BEATS if args.all else (BEAT_BY_SLUG[args.beat],)
    try:
        for beat in beats:
            report(run_beat(beat, store, options, verifier))
    finally:
        if verifier is not None:
            verifier.close()
    print(f"ledger: {store.ledger_path}  table rows: {store.count()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
