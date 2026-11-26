"""Tests for spec1_bridge/gatepost_importer.py.

Every pack here is a FIXTURE: invented findings in gatepost's gp-canon/1 layout,
signed with a throwaway Ed25519 key made for the test. None of it is a real
record, and the key is not the operator's.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import stat
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from spec1_bridge import mycroft_triage
from spec1_bridge.adapters.base_adapter import excerpt_is_verbatim, read_artifact_text
from spec1_bridge.exchange import ExchangeEnvelope
from spec1_bridge.gatepost_importer import (
    ADAPTER_NAME,
    GENESIS,
    SEAL_DOMAIN,
    UNVERIFIED,
    VERIFIED,
    GatepostError,
    canon,
    import_gatepost,
    key_id_for,
    pinned_keys,
)

CHAIN_ID = "fixture.findings"
QUERY = "https://api.oregonlegislature.gov/odata/odataservice.svc/Measures?fixture=1"


def _stamp(days_ago: float) -> str:
    moment = datetime.now(UTC) - timedelta(days=days_ago)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class Pack:
    """Builds a fixture pack the way gatepost's writer lays one out."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.chain = root / "chain"
        (self.chain / "evidence").mkdir(parents=True)
        self.key = Ed25519PrivateKey.generate()
        self.public = self.key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        self.lines: list[dict[str, Any]] = []
        self.prev = GENESIS

    @property
    def public_hex(self) -> str:
        return self.public.hex()

    def _append(self, sealed: dict[str, Any], sig: str | None = None) -> None:
        line: dict[str, Any] = {
            "h": hashlib.sha256(canon(sealed)).hexdigest(),
            "s": sealed,
        }
        if sig is not None:
            line["sig"] = sig
        self.lines.append(line)
        self.prev = line["h"]

    def finding(self, finding_type: str, measure: str, action: str) -> None:
        evidence = {
            "after": {
                "history_action": action,
                "measure": measure,
                "measure_query": QUERY,
                "retrieved_at": _stamp(3),
            },
            "fixture": True,
        }
        data = canon(evidence)
        digest = hashlib.sha256(data).hexdigest()
        (self.chain / "evidence" / f"{digest}.json").write_bytes(data)
        self._append(
            {
                "actor": "fixture",
                "canon_version": "gp-canon/1",
                "chain_id": CHAIN_ID,
                "claim": f"FIXTURE: {measure} changed.",
                "detail": None,
                "evidence_digest": f"sha256:{digest}",
                "finding_type": finding_type,
                "kind": "finding",
                "occurred_at": _stamp(3),
                "prev_hash": self.prev,
                "recorded_at": _stamp(3),
                "seq": len(self.lines),
                "subject": f"fixture/{measure}",
            }
        )

    def seal(self) -> None:
        sealed = {
            "canon_version": "gp-canon/1",
            "chain_id": CHAIN_ID,
            "key_id": key_id_for(self.public),
            "kind": "seal",
            "occurred_at": _stamp(2),
            "prev_hash": self.prev,
            "recorded_at": _stamp(2),
            "seq": len(self.lines),
        }
        self._append(sealed, self.key.sign(SEAL_DOMAIN + canon(sealed)).hex())

    def write(self, anchor: bool = True) -> Path:
        body = b"".join(canon(line) + b"\n" for line in self.lines)
        (self.chain / "seg-000000000000.jsonl").write_bytes(body)
        if anchor:
            last = self.lines[-1]
            (self.root / "anchor.json").write_text(
                json.dumps(
                    {"chain_id": CHAIN_ID, "seq": last["s"]["seq"], "h": last["h"]}
                )
            )
        return self.root


def _standard(tmp_path: Path) -> Pack:
    pack = Pack(tmp_path / "pack")
    pack.finding("proc_track.consistent", "SB 1", "Governor vetoed.")
    pack.finding("proc_track.field_changed", "SB 2", "Governor vetoed.")
    pack.finding("proc_track.field_change_summary", "all", "summary")
    pack.seal()
    return pack


def _allocator() -> Callable[[], str]:
    counter = itertools.count(1)
    return lambda: f"S-{next(counter)}"


def _run(pack: Pack, tmp_path: Path, keys: str | None = None) -> Any:
    return import_gatepost(
        pack.root,
        pinned_keys(pack.public_hex if keys is None else keys),
        _allocator(),
        archive_dir=tmp_path / "archive",
    )


def _statuses(result: Any) -> dict[str, str]:
    return {
        item.payload["sealed"]["finding_type"]: item.payload["verification"]["status"]
        for item in result.records
    }


def test_verified_pack_keeps_every_finding_and_leads_only_on_changes(
    tmp_path: Path,
) -> None:
    pack = _standard(tmp_path)
    pack.write()
    result = _run(pack, tmp_path)

    assert len(result.records) == 3
    assert set(_statuses(result).values()) == {VERIFIED}
    assert all(isinstance(item, ExchangeEnvelope) for item in result.records)
    assert {item.producer for item in result.records} == {"gatepost"}
    assert {item.record_type for item in result.records} == {"decision_record"}
    assert [item.record_id for item in result.records] == [
        f"{CHAIN_ID}/0",
        f"{CHAIN_ID}/1",
        f"{CHAIN_ID}/2",
    ]

    assert len(result.packets) == 1
    lead = result.packets[0]
    assert lead.adapter_name == ADAPTER_NAME
    assert lead.analysis_tier == "rule_based"
    assert lead.source_artifacts[0].metadata["finding_type"].endswith(".field_changed")
    assert lead.source_artifacts[0].origin_url == QUERY
    assert list(lead.verbatim_excerpts.values()) == ["Governor vetoed."]


def test_sealed_blob_is_the_evidence_file_and_holds_the_excerpt(
    tmp_path: Path,
) -> None:
    pack = _standard(tmp_path)
    pack.write()
    lead = _run(pack, tmp_path).packets[0]
    artifact = lead.source_artifacts[0]
    blob = Path(artifact.raw_payload_path)
    raw = blob.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == artifact.sha256_hash
    assert (
        pack.chain / "evidence" / f"{artifact.sha256_hash}.json"
    ).read_bytes() == raw
    assert not blob.stat().st_mode & stat.S_IWUSR
    text = read_artifact_text(raw, artifact.metadata["content_type"])
    assert text is not None
    for excerpt in lead.verbatim_excerpts.values():
        assert excerpt_is_verbatim(excerpt, text)


def test_no_pinned_key_means_unverified_and_no_leads(tmp_path: Path) -> None:
    pack = _standard(tmp_path)
    pack.write()
    result = _run(pack, tmp_path, keys="")
    assert set(_statuses(result).values()) == {UNVERIFIED}
    assert result.packets == []
    assert len(result.records) == 3
    problems = result.records[0].payload["verification"]["problems"]
    assert "no gatepost key pinned" in problems[0]


def test_a_key_shipped_in_the_pack_is_not_trusted(tmp_path: Path) -> None:
    pack = _standard(tmp_path)
    pack.write()
    (pack.root / "keyring.json").write_text(
        json.dumps({"keys": [{"public_key_hex": pack.public_hex}]})
    )
    other = Ed25519PrivateKey.generate().public_key()
    result = _run(
        pack, tmp_path, keys=other.public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    )
    assert result.packets == []
    problems = result.records[0].payload["verification"]["problems"]
    assert any("not pinned" in problem for problem in problems)


def test_an_altered_record_flags_the_whole_chain(tmp_path: Path) -> None:
    pack = _standard(tmp_path)
    pack.lines[1]["s"]["claim"] = "FIXTURE: edited after it was written."
    pack.write()
    result = _run(pack, tmp_path)
    assert result.packets == []
    altered = result.records[1].payload["verification"]
    assert altered["status"] == UNVERIFIED
    assert "hash does not match: record altered" in altered["problems"]
    assert set(_statuses(result).values()) == {UNVERIFIED}


def test_a_forged_seal_is_caught(tmp_path: Path) -> None:
    pack = _standard(tmp_path)
    pack.lines[-1]["sig"] = "00" * 64
    pack.write()
    result = _run(pack, tmp_path)
    assert result.packets == []
    problems = result.records[0].payload["verification"]["problems"]
    assert any("signature does not verify" in problem for problem in problems)


def test_a_deleted_record_breaks_the_chain(tmp_path: Path) -> None:
    pack = _standard(tmp_path)
    pack.write()
    lines = (pack.chain / "seg-000000000000.jsonl").read_bytes().split(b"\n")
    del lines[1]
    (pack.chain / "seg-000000000000.jsonl").write_bytes(b"\n".join(lines))
    result = _run(pack, tmp_path)
    assert result.packets == []
    problems = result.records[0].payload["verification"]["problems"]
    assert any("prev_hash does not match" in problem for problem in problems)


def test_a_cut_off_tail_is_caught_by_the_anchor(tmp_path: Path) -> None:
    pack = _standard(tmp_path)
    pack.write()
    anchor = json.loads((pack.root / "anchor.json").read_text())
    anchor["seq"] = 9
    (pack.root / "anchor.json").write_text(json.dumps(anchor))
    result = _run(pack, tmp_path)
    assert result.packets == []
    problems = result.records[0].payload["verification"]["problems"]
    assert any("cut off before the anchor" in problem for problem in problems)


def test_findings_after_the_last_seal_are_unverified(tmp_path: Path) -> None:
    pack = _standard(tmp_path)
    pack.finding("proc_track.field_changed", "SB 3", "Governor vetoed.")
    pack.write()
    result = _run(pack, tmp_path)
    statuses = [item.payload["verification"]["status"] for item in result.records]
    assert statuses == [VERIFIED, VERIFIED, VERIFIED, UNVERIFIED]
    assert len(result.packets) == 1


def test_mismatched_evidence_is_flagged(tmp_path: Path) -> None:
    pack = _standard(tmp_path)
    pack.write()
    digest = pack.lines[1]["s"]["evidence_digest"].removeprefix("sha256:")
    (pack.chain / "evidence" / f"{digest}.json").write_bytes(b'{"fixture":false}')
    result = _run(pack, tmp_path)
    changed = result.records[1].payload["verification"]
    assert changed["status"] == UNVERIFIED
    assert "evidence file does not match its digest" in changed["problems"]
    assert result.packets == []


def test_reimport_is_stable_and_skips_known_leads(tmp_path: Path) -> None:
    pack = _standard(tmp_path)
    pack.write()
    first = _run(pack, tmp_path)
    second = _run(pack, tmp_path)
    assert [p.lead_id for p in first.packets] == [p.lead_id for p in second.packets]
    known = {p.lead_id for p in first.packets}
    third = import_gatepost(
        pack.root,
        pinned_keys(pack.public_hex),
        _allocator(),
        is_known=known.__contains__,
        archive_dir=tmp_path / "c",
    )
    assert third.packets == [] and third.skipped_known == 1
    assert not (tmp_path / "c").exists()


def test_missing_pack_and_bad_keys_raise(tmp_path: Path) -> None:
    with pytest.raises(GatepostError, match="no chain/"):
        import_gatepost(tmp_path, {}, _allocator())
    with pytest.raises(GatepostError, match="not hex"):
        pinned_keys("zz")
    with pytest.raises(GatepostError, match="32 bytes"):
        pinned_keys("ab")


def test_canon_matches_the_gp_canon_rules() -> None:
    assert (
        canon({"b": 1, "a": [True, None, "x\n"]}) == b'{"a":[true,null,"x\\n"],"b":1}'
    )
    assert canon({"é": "ü"}) == '{"é":"ü"}'.encode()


def test_run_gatepost_writes_every_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack = _standard(tmp_path)
    pack.write()
    monkeypatch.setattr(mycroft_triage, "allocate_source_id", lambda _conn: "S-1")
    monkeypatch.setattr(mycroft_triage, "_known_lead", lambda _conn: lambda _id: True)
    report = mycroft_triage.run_gatepost(
        str(pack.root),
        pack.public_hex,
        conn=None,  # type: ignore[arg-type]
        enricher=None,  # type: ignore[arg-type]
        records_dir=tmp_path / "records",
    )
    assert report.written == []
    out = tmp_path / "records" / f"{CHAIN_ID}.decision_records.jsonl"
    lines = out.read_text().splitlines()
    assert len(lines) == 3
    assert {ExchangeEnvelope.from_json(line).producer for line in lines} == {"gatepost"}
