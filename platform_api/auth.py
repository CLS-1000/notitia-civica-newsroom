"""API keys to principals. The tier comes from the account row, never the request."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from typing import Final

from fastapi import HTTPException, Request, status

from platform_api.billing.tiers import Tier, tier_for
from platform_api.db import Connection
from platform_api.ledger import GatewayLedger

KEY_PREFIX: Final = "nc_"


@dataclass(frozen=True, slots=True)
class Principal:
    account_id: str | None
    tier: Tier

    def can(self, entitlement: str) -> bool:
        return entitlement in self.tier.entitlements


ANONYMOUS: Final = Principal(None, tier_for("free"))


def key_from(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip() or None
    return request.headers.get("x-api-key") or None


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def resolve(conn: Connection, key: str | None) -> Principal:
    """No key is the free tier; a key that matches nothing is refused."""
    if key is None:
        return ANONYMOUS
    row = conn.execute(
        """
        SELECT a.account_id::text AS account_id, a.tier
          FROM platform_api_keys k
          JOIN platform_accounts a ON a.account_id = k.account_id
         WHERE k.key_sha256 = %s AND k.revoked_at IS NULL
        """,
        (key_hash(key),),
    ).fetchone()
    if row is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "unknown or revoked API key")
    return Principal(str(row["account_id"]), tier_for(str(row["tier"])))


def issue_key(
    conn: Connection, ledger: GatewayLedger, account_id: str, label: str = ""
) -> str:
    """Create a key, ledger first; only its hash is stored. Operator use only."""
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    digest = key_hash(key)
    ledger.append(
        "api_key_issued",
        {"account_id": account_id, "key_sha256": digest, "label": label},
    )
    conn.execute(
        "INSERT INTO platform_api_keys (account_id, key_sha256, label) VALUES (%s, %s, %s)",
        (account_id, digest, label),
    )
    return key
