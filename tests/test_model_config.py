"""Tests for shared model_config, licensing notes, and newsroom truncation guards."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from newsroom.penfield_desk.claude_drafter import ClaudeDrafter, DraftError, DraftSource
from spec1_bridge import model_config
from spec1_bridge.contracts import SourceArtifact, Spec1LeadPacket
from spec1_bridge.mycroft_triage import OllamaEnricher


def test_mirrored_model_config_sha256_parity() -> None:
    """newsroom and spec-1 copies of model_config.py must stay byte-identical."""
    newsroom_copy = Path(__file__).resolve().parents[1] / "spec1_bridge/model_config.py"
    candidates = [
        Path.home()
        / "spec-1/.claude/worktrees/model-config/src/spec1_core/llm/model_config.py",
        Path.home() / "spec-1/src/spec1_core/llm/model_config.py",
    ]
    spec1_copy = next((p for p in candidates if p.is_file()), None)
    if spec1_copy is None:
        pytest.skip("Sibling spec-1 checkout not present in this CI environment")
    assert (
        hashlib.sha256(newsroom_copy.read_bytes()).hexdigest()
        == hashlib.sha256(spec1_copy.read_bytes()).hexdigest()
    )


def test_dotenv_precedence_and_licensing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OLLAMA_MODEL", "mistral")
    (tmp_path / ".env").write_text(
        "OLLAMA_MODEL=llama3.2:triage\n"
        "OLLAMA_CHAT_URL=http://localhost:11434/api/chat\n",
        encoding="utf-8",
    )
    cfg = model_config.load(tmp_path)
    assert cfg.ollama_model == "llama3.2:triage"
    assert cfg.ollama_model_source == "dotenv"
    assert cfg.ollama_url == "http://localhost:11434"
    assert cfg.call_timeout == 180.0
    assert cfg.chat_timeout == 600.0
    assert not model_config.is_model_allowed("Qwen3.5-9B-Uncensored")


def test_claude_drafter_refuses_oversized_ollama_prompt_without_sending(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("SPEC1_OLLAMA_MAX_CTX", "4096")

    drafter = ClaudeDrafter()
    huge_sources = [
        DraftSource(source_id="S-1", tier="tier_1_primary", url=None, text="A" * 30_000)
    ]
    with (
        patch("httpx.Client.post") as mock_post,
        caplog.at_level(logging.ERROR),
        pytest.raises(DraftError, match="exceeds context limit"),
    ):
        drafter.draft("Investigate oversized source", huge_sources)

    mock_post.assert_not_called()
    assert any(
        "Refusing oversized Ollama draft prompt" in rec.message
        for rec in caplog.records
    )


def test_mycroft_enricher_sets_num_ctx_and_rejects_server_truncation() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert body["options"]["num_ctx"] >= 4096
        return httpx.Response(
            200,
            json={
                "response": "partial",
                "prompt_eval_count": body["options"]["num_ctx"],
            },
        )

    enricher = OllamaEnricher(
        url="http://localhost:11434",
        model="llama3.2:triage",
        transport=httpx.MockTransport(handler),
    )
    captured_at = datetime(2026, 11, 25, 0, 0, tzinfo=UTC)
    artifact = SourceArtifact(
        source_id="S-0001",
        tier="tier_1_primary",
        origin_url="https://example.invalid/filing",
        sha256_hash="0" * 64,
        raw_payload_path="/tmp/filing.json",
        captured_at=captured_at,
    )
    packet = Spec1LeadPacket(
        lead_id="00000000-0000-0000-0000-000000000001",
        timestamp=captured_at,
        adapter_name="test_adapter",
        anomaly_score=75.0,
        evidence_bar_passed=True,
        source_artifacts=[artifact],
        verbatim_excerpts={"S-0001": "Check filing excerpt"},
        paste_ready_prompt="Check filing",
    )
    result = enricher.enrich(packet)
    assert result.status == "unavailable"
    assert result.error is not None and "truncated" in result.error
