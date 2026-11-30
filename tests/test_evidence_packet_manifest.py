"""evidence_packet.v1: schema, RFC 8785 canonical form, detached Ed25519 signature.

Every manifest here is made up for the test, and every key is a throwaway
generated at run time. None of it is a real tenant, record or key.
"""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest
import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from newsroom.export_manifest import (
    SIGNATURE_ALGORITHM,
    SIGNATURE_PAYLOAD_VERSION,
    ManifestValidationError,
    canonicalize_manifest,
    compute_manifest_sha256,
    sign_manifest_ed25519,
    validate_manifest_v1,
    verify_manifest_ed25519,
)

UUIDV7 = "01936b2e-8f3a-7c4d-9e5f-0123456789ab"
UUIDV7_PRIOR = "01936b2e-0000-7000-8000-000000000001"
UUIDV4 = "1b4e28ba-2fa1-41d2-883f-0016d3cca427"
HASH_A = "a" * 64
HASH_B = "b" * 64
HASH_C = "c" * 64
KEY_ID = "test-key-2026-11"


def manifest() -> dict[str, Any]:
    return {
        "schema_version": "evidence_packet.v1",
        "packet_id": UUIDV7,
        "supersedes_packet_id": None,
        "tenant_id": "tenant-test-001",
        "created_at_utc": "2026-11-30T18:04:05Z",
        "custody": {
            "source_system": "test_source",
            "record_locator": "records/2026/0001",
            "canonical_url": "https://records.example.test/item/0001",
            "raw_bytes_sha256": HASH_A,
            "byte_length": 18342,
            "mime_type": "text/html; charset=utf-8",
            "archive_ref": "archive/test/aaaa.bin",
            "source_custody_proof_hash": HASH_A,
            "editorial_article_proof_hash": None,
        },
        "observation": {
            "first_detected_at_utc": "2026-11-30T18:00:00Z",
            "observed_at_utc": "2026-11-30T18:00:00.250Z",
            "last_verified_prior_state_utc": "2026-11-30T12:00:00Z",
            "polling_interval_sec": 21600,
            "http_status": 200,
            "upstream_timestamp_utc": None,
            "upstream_timestamp_trust": "none",
        },
        "delta": {
            "change_type": "content_modified",
            "previous_raw_bytes_sha256": HASH_B,
            "detection_method": "exact_byte_diff",
            "summary": "Meeting date changed — Café room 😀",
            "changed_fields": [
                {
                    "path": "/body/meeting_date",
                    "before_excerpt": "December 3",
                    "after_excerpt": "December 10",
                    "redacted": False,
                }
            ],
            "fields_truncated": False,
            "known_limitations": ["Byte diff only; layout changes are not separated."],
        },
        "verification": {
            "record_tier": "code_verified",
            "deterministic_gates_passed": ["sha256_matches_archive", "http_200"],
            "llm_annotation_present": False,
            "llm_model_id": None,
        },
        "handling": {
            "visibility": "customer_tenant_private",
            "restricted_source": False,
            "redaction_policy": "none",
        },
    }


def reversed_keys(value: Any) -> Any:
    """The same JSON value with every object's key insertion order reversed."""
    if isinstance(value, dict):
        return {k: reversed_keys(value[k]) for k in reversed(list(value))}
    if isinstance(value, list):
        return [reversed_keys(item) for item in value]
    return value


def rejected(doc: dict[str, Any]) -> list[str]:
    with pytest.raises(ManifestValidationError) as caught:
        validate_manifest_v1(doc)
    return caught.value.issues


# --- valid manifests and determinism ---------------------------------------


def test_valid_manifest_passes() -> None:
    validate_manifest_v1(manifest())


def test_supersedes_packet_id_is_optional() -> None:
    doc = manifest()
    del doc["supersedes_packet_id"]
    validate_manifest_v1(doc)
    doc["supersedes_packet_id"] = UUIDV7_PRIOR
    validate_manifest_v1(doc)


def test_manifest_sha256_ignores_key_insertion_order() -> None:
    doc = manifest()
    flipped = reversed_keys(doc)
    assert list(flipped) != list(doc)
    assert list(flipped["custody"]) != list(doc["custody"])

    first = canonicalize_manifest(doc)
    second = canonicalize_manifest(flipped)

    assert first == second
    digest = compute_manifest_sha256(first)
    assert digest == compute_manifest_sha256(second)
    assert len(digest) == 64
    assert digest == digest.lower()
    assert int(digest, 16) >= 0


def test_canonical_bytes_are_compact_utf8_with_sorted_keys() -> None:
    canonical = canonicalize_manifest(manifest())
    assert json.loads(canonical) == manifest()
    assert b" :" not in canonical and b", " not in canonical
    assert canonical.startswith(b'{"created_at_utc":')
    # Non-ASCII stays raw UTF-8, as JCS requires; it is never \\u-escaped.
    assert "Café room 😀".encode() in canonical
    assert b"\\u" not in canonical


def test_canonicalize_refuses_an_invalid_manifest() -> None:
    doc = manifest()
    doc["verification"]["record_tier"] = "rule_based"
    with pytest.raises(ManifestValidationError):
        canonicalize_manifest(doc)


# --- RFC 8785 key ordering --------------------------------------------------


REPLACEMENT_CHAR = chr(0xFFFD)  # one UTF-16 code unit: FFFD
GRINNING_FACE = chr(0x1F600)  # two UTF-16 code units: D83D DE00


def test_keys_sort_by_utf16_code_units_like_javascript() -> None:
    # U+1F600 is the surrogate pair D83D DE00 in UTF-16, which sorts before
    # U+FFFD. Code-point order (Python's sort_keys) puts U+FFFD first instead.
    # The expected bytes are what a JavaScript JCS implementation emits, since
    # Array.prototype.sort compares UTF-16 code units.
    value = {REPLACEMENT_CHAR: 1, GRINNING_FACE: 2}
    expected = b'{"' + GRINNING_FACE.encode() + b'":2,"'
    expected += REPLACEMENT_CHAR.encode() + b'":1}'
    assert expected == b'{"\xf0\x9f\x98\x80":2,"\xef\xbf\xbd":1}'

    assert rfc8785.dumps(value) == expected
    assert rfc8785.dumps(dict(reversed(list(value.items())))) == expected
    python_order = list(json.loads(json.dumps(value, sort_keys=True)))
    assert python_order == [REPLACEMENT_CHAR, GRINNING_FACE]


def test_rfc8785_mixed_key_example() -> None:
    # The sorting example from RFC 8785 section 3.2.3.
    euro, dalet, control, o_umlaut = chr(0x20AC), chr(0xFB33), chr(0x80), chr(0xF6)
    value = {
        euro: "Euro Sign",
        "\r": "Carriage Return",
        dalet: "Hebrew Letter Dalet With Dagesh",
        "1": "One",
        GRINNING_FACE: "Emoji: Grinning Face",
        control: "Control",
        o_umlaut: "Latin Small Letter O With Diaeresis",
    }
    order = list(json.loads(rfc8785.dumps(value)))
    assert order == ["\r", "1", control, o_umlaut, euro, GRINNING_FACE, dalet]


# --- schema rejections ------------------------------------------------------


def test_rejects_uuidv4_packet_id() -> None:
    doc = manifest()
    doc["packet_id"] = UUIDV4
    assert any(issue.startswith("packet_id:") for issue in rejected(doc))


def test_rejects_uuidv4_supersedes_packet_id() -> None:
    doc = manifest()
    doc["supersedes_packet_id"] = UUIDV4
    assert any(issue.startswith("supersedes_packet_id:") for issue in rejected(doc))


@pytest.mark.parametrize("tier", ["rule_based", "llm_rejected"])
def test_rejects_disallowed_record_tier(tier: str) -> None:
    doc = manifest()
    doc["verification"]["record_tier"] = tier
    assert any("record_tier" in issue for issue in rejected(doc))


def test_rejects_llm_annotation_without_model_id() -> None:
    doc = manifest()
    doc["verification"]["llm_annotation_present"] = True
    doc["verification"]["llm_model_id"] = None
    assert any("llm_model_id" in issue for issue in rejected(doc))


def test_rejects_llm_annotation_with_empty_model_id() -> None:
    doc = manifest()
    doc["verification"]["llm_annotation_present"] = True
    doc["verification"]["llm_model_id"] = ""
    rejected(doc)


def test_accepts_llm_annotation_with_model_id() -> None:
    doc = manifest()
    doc["verification"].update(
        record_tier="llm_verified",
        llm_annotation_present=True,
        llm_model_id="test-model-1",
    )
    validate_manifest_v1(doc)


def test_rejects_model_id_without_llm_annotation() -> None:
    doc = manifest()
    doc["verification"]["llm_model_id"] = "test-model-1"
    rejected(doc)


@pytest.mark.parametrize("side", ["before_excerpt", "after_excerpt"])
def test_rejects_excerpt_over_512_chars(side: str) -> None:
    doc = manifest()
    doc["delta"]["changed_fields"][0][side] = "x" * 513
    assert any(side in issue for issue in rejected(doc))


def test_accepts_excerpt_of_512_non_ascii_chars() -> None:
    doc = manifest()
    doc["delta"]["changed_fields"][0]["after_excerpt"] = "é" * 512
    validate_manifest_v1(doc)


def test_rejects_more_than_50_changed_fields() -> None:
    doc = manifest()
    item = doc["delta"]["changed_fields"][0]
    doc["delta"]["changed_fields"] = [dict(item) for _ in range(50)]
    validate_manifest_v1(doc)
    doc["delta"]["changed_fields"].append(dict(item))
    assert any("changed_fields" in issue for issue in rejected(doc))


def test_rejects_summary_over_1000_chars() -> None:
    doc = manifest()
    doc["delta"]["summary"] = "s" * 1001
    rejected(doc)


@pytest.mark.parametrize("status", [404, 410])
def test_rejects_gone_status_without_last_successful_capture(status: int) -> None:
    doc = manifest()
    doc["observation"]["http_status"] = status
    assert any("last_successful_capture" in issue for issue in rejected(doc))
    doc["observation"]["last_successful_capture"] = None
    rejected(doc)


@pytest.mark.parametrize("status", [404, 410])
def test_accepts_empty_gone_response_with_last_successful_capture(status: int) -> None:
    doc = manifest()
    doc["custody"]["raw_bytes_sha256"] = None
    doc["custody"]["byte_length"] = 0
    doc["observation"]["http_status"] = status
    doc["observation"]["last_successful_capture"] = {
        "observed_at_utc": "2026-11-30T12:00:00Z",
        "raw_bytes_sha256": HASH_C,
        "archive_ref": "archive/test/cccc.bin",
    }
    doc["delta"].update(
        change_type="removed_or_404",
        previous_raw_bytes_sha256=HASH_C,
        detection_method="http_status_transition",
        changed_fields=[],
    )
    validate_manifest_v1(doc)


def test_rejects_null_raw_bytes_hash_on_200() -> None:
    doc = manifest()
    doc["custody"]["raw_bytes_sha256"] = None
    rejected(doc)


def test_rejects_null_raw_bytes_hash_on_non_empty_404() -> None:
    doc = manifest()
    doc["custody"]["raw_bytes_sha256"] = None
    doc["observation"]["http_status"] = 404
    doc["observation"]["last_successful_capture"] = {
        "observed_at_utc": "2026-11-30T12:00:00Z",
        "raw_bytes_sha256": HASH_C,
        "archive_ref": "archive/test/cccc.bin",
    }
    rejected(doc)


@pytest.mark.parametrize(
    "where",
    [
        (),
        ("custody",),
        ("observation",),
        ("delta",),
        ("delta", "changed_fields", 0),
        ("verification",),
        ("handling",),
    ],
)
def test_rejects_unknown_property(where: tuple[str | int, ...]) -> None:
    doc = manifest()
    target: Any = doc
    for step in where:
        target = target[step]
    target["approved_by"] = "someone"
    assert any("approved_by" in issue for issue in rejected(doc))


def test_rejects_bad_date_time_format() -> None:
    doc = manifest()
    doc["created_at_utc"] = "2026-13-45T25:00:00Z"
    assert any(issue.startswith("created_at_utc:") for issue in rejected(doc))


def test_rejects_non_utc_offset() -> None:
    doc = manifest()
    doc["created_at_utc"] = "2026-11-30T10:04:05-08:00"
    rejected(doc)


def test_rejects_other_visibility() -> None:
    doc = manifest()
    doc["handling"]["visibility"] = "public"
    rejected(doc)


def test_rejects_empty_deterministic_gates() -> None:
    doc = manifest()
    doc["verification"]["deterministic_gates_passed"] = []
    rejected(doc)


UPSTREAM_TIMESTAMP = "2026-12-10T18:09:41Z"


@pytest.mark.parametrize(
    ("upstream", "trust", "valid"),
    [
        (None, "unverified_header", False),
        (None, "signed_source", False),
        (None, "none", True),
        (UPSTREAM_TIMESTAMP, "none", False),
        (UPSTREAM_TIMESTAMP, "unverified_header", True),
        (UPSTREAM_TIMESTAMP, "signed_source", True),
    ],
)
def test_upstream_timestamp_trust_matches_timestamp(
    upstream: str | None, trust: str, valid: bool
) -> None:
    doc = manifest()
    doc["observation"]["upstream_timestamp_utc"] = upstream
    doc["observation"]["upstream_timestamp_trust"] = trust
    if valid:
        validate_manifest_v1(doc)
    else:
        assert any("upstream_timestamp_trust" in issue for issue in rejected(doc))


def initial_capture() -> dict[str, Any]:
    doc = manifest()
    doc["delta"].update(
        change_type="initial_capture",
        previous_raw_bytes_sha256=None,
        changed_fields=[],
    )
    doc["observation"]["last_verified_prior_state_utc"] = None
    return doc


def test_accepts_initial_capture_without_previous_hash() -> None:
    validate_manifest_v1(initial_capture())


def test_rejects_initial_capture_with_previous_hash() -> None:
    doc = initial_capture()
    doc["delta"]["previous_raw_bytes_sha256"] = HASH_B
    assert any("previous_raw_bytes_sha256" in issue for issue in rejected(doc))


@pytest.mark.parametrize("change_type", ["content_modified", "metadata_only"])
def test_rejects_change_without_previous_hash(change_type: str) -> None:
    doc = manifest()
    doc["delta"]["change_type"] = change_type
    doc["delta"]["previous_raw_bytes_sha256"] = None
    assert any("previous_raw_bytes_sha256" in issue for issue in rejected(doc))


def test_accepts_metadata_only_with_previous_hash() -> None:
    doc = manifest()
    doc["delta"]["change_type"] = "metadata_only"
    validate_manifest_v1(doc)


def test_issues_list_every_problem() -> None:
    doc = manifest()
    doc["packet_id"] = UUIDV4
    doc["verification"]["record_tier"] = "rule_based"
    assert len(rejected(doc)) >= 2


# --- Ed25519 detached signature ---------------------------------------------


@pytest.fixture
def key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


def test_sign_verify_round_trip(key: Ed25519PrivateKey) -> None:
    doc = manifest()
    envelope = sign_manifest_ed25519(doc, key, KEY_ID)

    assert envelope["signature_payload_version"] == SIGNATURE_PAYLOAD_VERSION
    assert envelope["signature_algorithm"] == SIGNATURE_ALGORITHM
    assert envelope["signing_key_id"] == KEY_ID
    assert envelope["signed_payload_sha256"] == compute_manifest_sha256(
        canonicalize_manifest(doc)
    )
    assert verify_manifest_ed25519(doc, envelope, key.public_key())
    # Key order of the manifest the verifier holds does not matter.
    assert verify_manifest_ed25519(reversed_keys(doc), envelope, key.public_key())


def test_signature_is_detached_and_manifest_unchanged(key: Ed25519PrivateKey) -> None:
    doc = manifest()
    before = copy.deepcopy(doc)
    sign_manifest_ed25519(doc, key, KEY_ID)
    assert doc == before


def test_wrong_public_key_fails(key: Ed25519PrivateKey) -> None:
    doc = manifest()
    envelope = sign_manifest_ed25519(doc, key, KEY_ID)
    other = Ed25519PrivateKey.generate().public_key()
    assert not verify_manifest_ed25519(doc, envelope, other)


def flip_char(text: str, index: int = -1) -> str:
    chars = list(text)
    original = chars[index]
    chars[index] = "0" if original != "0" else "1"
    return "".join(chars)


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(
            lambda d: d.update(tenant_id=flip_char(d["tenant_id"])), id="tenant_id"
        ),
        pytest.param(
            lambda d: d.update(packet_id=flip_char(d["packet_id"])), id="packet_id"
        ),
        pytest.param(
            lambda d: d["custody"].update(
                raw_bytes_sha256=flip_char(d["custody"]["raw_bytes_sha256"])
            ),
            id="raw_bytes_sha256",
        ),
        pytest.param(
            lambda d: d["delta"].update(summary=flip_char(d["delta"]["summary"], 0)),
            id="summary",
        ),
        pytest.param(
            lambda d: d["delta"]["changed_fields"][0].update(
                after_excerpt=flip_char(
                    d["delta"]["changed_fields"][0]["after_excerpt"]
                )
            ),
            id="after_excerpt",
        ),
        pytest.param(
            lambda d: d["observation"].update(
                observed_at_utc="2026-11-30T18:00:00.251Z"
            ),
            id="observed_at_utc",
        ),
    ],
)
def test_any_manifest_mutation_fails(key: Ed25519PrivateKey, mutate: Any) -> None:
    doc = manifest()
    envelope = sign_manifest_ed25519(doc, key, KEY_ID)
    mutate(doc)
    assert doc != manifest()
    assert not verify_manifest_ed25519(doc, envelope, key.public_key())


@pytest.mark.parametrize(
    "field", ["signing_key_id", "signed_payload_sha256", "signature"]
)
@pytest.mark.parametrize("index", [0, -1])
def test_any_envelope_mutation_fails(
    key: Ed25519PrivateKey, field: str, index: int
) -> None:
    doc = manifest()
    envelope: dict[str, Any] = dict(sign_manifest_ed25519(doc, key, KEY_ID))
    tampered = dict(envelope)
    tampered[field] = flip_char(tampered[field], index)
    assert tampered[field] != envelope[field]
    assert not verify_manifest_ed25519(doc, tampered, key.public_key())


@pytest.mark.parametrize(
    "change",
    [
        {"signature_payload_version": "jcs-manifest-v2"},
        {"signature_algorithm": "ed25519"},
        {"extra": "field"},
    ],
)
def test_envelope_header_changes_fail(
    key: Ed25519PrivateKey, change: dict[str, str]
) -> None:
    doc = manifest()
    tampered: dict[str, Any] = {**sign_manifest_ed25519(doc, key, KEY_ID), **change}
    assert not verify_manifest_ed25519(doc, tampered, key.public_key())


def test_signing_key_id_outside_pattern_is_refused(key: Ed25519PrivateKey) -> None:
    with pytest.raises(ValueError):
        sign_manifest_ed25519(manifest(), key, "bad key\nid")


def test_signing_refuses_invalid_manifest(key: Ed25519PrivateKey) -> None:
    doc = manifest()
    doc["approved_by"] = "someone"
    with pytest.raises(ManifestValidationError):
        sign_manifest_ed25519(doc, key, KEY_ID)
