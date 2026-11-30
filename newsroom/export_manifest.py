"""Customer evidence-packet export manifest, schema evidence_packet.v1.

A manifest is an export envelope around custody records the newsroom already
keeps. It never changes them: SourceArtifact, the ingestion custody hashes, the
canonical article proof hash and the article sign-off tables stay as they are.
The manifest only points at them (custody.source_custody_proof_hash and
custody.editorial_article_proof_hash).

Approvals are not fields of the manifest. They belong in a separate,
append-only envelope that signs the complete canonical manifest, which is what
sign_manifest_ed25519() produces.

Canonical form is RFC 8785 (JSON Canonicalization Scheme), so a JavaScript or
TypeScript verifier that canonicalizes the same manifest gets the same bytes:
keys sorted by UTF-16 code units, numbers in ECMAScript (IEEE-754) form, no
whitespace, UTF-8.

The Ed25519 signature covers

    b"evidence_packet.v1/jcs-manifest-v1\\n" + signing_key_id + b"\\n" + canonical

where canonical is the complete canonical manifest. The key ID is inside the
signed bytes, so it cannot be swapped after signing. The envelope also carries
signed_payload_sha256, the SHA-256 of canonical, which a verifier recomputes.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from functools import cache
from pathlib import Path
from typing import Any, Final, TypedDict

import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from jsonschema import Draft202012Validator

SCHEMA_VERSION: Final = "evidence_packet.v1"
SCHEMA_PATH: Final = (
    Path(__file__).resolve().parent.parent / "schemas" / "evidence_packet.v1.json"
)
SIGNATURE_PAYLOAD_VERSION: Final = "jcs-manifest-v1"
SIGNATURE_ALGORITHM: Final = "Ed25519"
SIGNATURE_DOMAIN: Final = b"evidence_packet.v1/jcs-manifest-v1\n"
SIGNING_KEY_ID_PATTERN: Final = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

_SHA256_HEX: Final = re.compile(r"^[0-9a-f]{64}$")
_SIGNATURE_HEX: Final = re.compile(r"^[0-9a-f]{128}$")


class ManifestValidationError(ValueError):
    """The manifest does not match evidence_packet.v1. issues lists every reason."""

    def __init__(self, issues: list[str]) -> None:
        super().__init__("; ".join(issues))
        self.issues = issues


class ManifestSignatureEnvelope(TypedDict):
    """Detached signature over one canonical manifest."""

    signature_payload_version: str
    signature_algorithm: str
    signing_key_id: str
    signed_payload_sha256: str
    signature: str


_ENVELOPE_KEYS: Final = frozenset(ManifestSignatureEnvelope.__annotations__)


@cache
def _validator() -> Draft202012Validator:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(
        schema, format_checker=Draft202012Validator.FORMAT_CHECKER
    )


def validate_manifest_v1(manifest: dict[str, Any]) -> None:
    """Raise ManifestValidationError unless manifest matches evidence_packet.v1.

    Formats (date-time, uri) are checked, not just annotated.
    """
    errors = sorted(
        _validator().iter_errors(manifest),
        key=lambda error: (list(map(str, error.absolute_path)), error.message),
    )
    if errors:
        raise ManifestValidationError(
            [
                f"{'/'.join(map(str, error.absolute_path)) or '<root>'}: {error.message}"
                for error in errors
            ]
        )


def canonicalize_manifest(manifest: dict[str, Any]) -> bytes:
    """Validate manifest, then return its RFC 8785 (JCS) canonical bytes."""
    validate_manifest_v1(manifest)
    return rfc8785.dumps(manifest)


def compute_manifest_sha256(canonical_bytes: bytes) -> str:
    """Return the lowercase 64-character hex SHA-256 of canonical_bytes."""
    return hashlib.sha256(canonical_bytes).hexdigest()


def _signed_message(signing_key_id: str, canonical_bytes: bytes) -> bytes:
    return SIGNATURE_DOMAIN + signing_key_id.encode("ascii") + b"\n" + canonical_bytes


def sign_manifest_ed25519(
    manifest: dict[str, Any],
    private_key: Ed25519PrivateKey,
    signing_key_id: str,
) -> ManifestSignatureEnvelope:
    """Sign the complete canonical manifest and return a detached envelope.

    Raises ManifestValidationError for an invalid manifest and ValueError for a
    signing_key_id outside [A-Za-z0-9._:-]{1,128}.
    """
    if not SIGNING_KEY_ID_PATTERN.fullmatch(signing_key_id):
        raise ValueError("signing_key_id must match [A-Za-z0-9._:-]{1,128}")
    canonical = canonicalize_manifest(manifest)
    signature = private_key.sign(_signed_message(signing_key_id, canonical))
    return {
        "signature_payload_version": SIGNATURE_PAYLOAD_VERSION,
        "signature_algorithm": SIGNATURE_ALGORITHM,
        "signing_key_id": signing_key_id,
        "signed_payload_sha256": compute_manifest_sha256(canonical),
        "signature": signature.hex(),
    }


def verify_manifest_ed25519(
    manifest: dict[str, Any],
    envelope: ManifestSignatureEnvelope | dict[str, Any],
    public_key: Ed25519PublicKey,
) -> bool:
    """Return True only if envelope is a valid signature over manifest.

    Returns False, never raises, for an invalid manifest, a malformed envelope,
    a payload hash that does not match, or a signature that does not verify.
    The caller pins public_key; nothing in the envelope chooses it.
    """
    if not isinstance(envelope, dict) or set(envelope) != _ENVELOPE_KEYS:
        return False
    key_id = envelope["signing_key_id"]
    payload_sha256 = envelope["signed_payload_sha256"]
    signature = envelope["signature"]
    if (
        envelope["signature_payload_version"] != SIGNATURE_PAYLOAD_VERSION
        or envelope["signature_algorithm"] != SIGNATURE_ALGORITHM
        or not isinstance(key_id, str)
        or not SIGNING_KEY_ID_PATTERN.fullmatch(key_id)
        or not isinstance(payload_sha256, str)
        or not _SHA256_HEX.fullmatch(payload_sha256)
        or not isinstance(signature, str)
        or not _SIGNATURE_HEX.fullmatch(signature)
    ):
        return False
    try:
        canonical = canonicalize_manifest(manifest)
    except (ManifestValidationError, rfc8785.CanonicalizationError):
        return False
    if not hmac.compare_digest(compute_manifest_sha256(canonical), payload_sha256):
        return False
    try:
        public_key.verify(bytes.fromhex(signature), _signed_message(key_id, canonical))
    except InvalidSignature:
        return False
    return True
