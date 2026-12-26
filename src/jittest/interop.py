"""Optional BoundaryAttest Interop Profile v0.2 receipt exporter.

Converts a verified jittest receipt into the strict 3-key BoundaryAttest v0.2
envelope ``{"claim", "signature", "public_key_id"}`` signed over UTF-8 RFC 8785
(JCS) canonical bytes produced by the optional ``rfc8785`` package.

Core ``jittest`` keeps ``dependencies = []``; install ``jittest[interop]`` for
RFC 8785 canonicalization. We deliberately fail closed instead of hand-rolling
float formatting.

Semantic mapping note (BoundaryAttest PR #32):
  * ``proven_catch`` / ``reproduction_catch`` -> ``"supported"``
  * ``not_caught``, ``non_discriminating``, ``refuted``, ``collection_catch``,
    ``inconclusive``, refusals, and errors -> ``"not_established"``
  * ``"contradicted"`` is reserved strictly for a failed replay of a claimed
    catching test (``replay_failed=True`` on a catch verdict).
Ordinary SLSA VSA projection remains blocked across all three states pending
resolution of BoundaryAttest #32 findings.
"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import _ed25519
from .receipt import (
    CRYPTOGRAPHY,
    SigningKeyError,
    _reject_json_constant,
    _select_backend,
    get_or_create_signing_key,
    verify_receipt,
)

try:
    import rfc8785

    HAS_RFC8785 = True
except ImportError:
    rfc8785 = None  # type: ignore[assignment]
    HAS_RFC8785 = False

try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    _HAS_CRYPTOGRAPHY = True
except ImportError:
    _HAS_CRYPTOGRAPHY = False

SPKI_ED25519_PREFIX = bytes.fromhex("302a300506032b6570032100")
REQUIRED_CLAIM_FIELDS = (
    "receipt_version",
    "receipt_role",
    "event_id",
    "timestamp",
    "action_type",
    "status",
)
_CATCH_VERDICTS = frozenset({"proven_catch", "reproduction_catch"})


class InteropDependencyError(RuntimeError):
    """Raised when the optional ``rfc8785`` dependency is not installed."""


def canonical_bytes(value: Any) -> bytes:
    """Serialize ``value`` to RFC 8785 (JCS) canonical UTF-8 bytes."""
    if not HAS_RFC8785 or rfc8785 is None:
        raise InteropDependencyError(
            "optional dependency 'rfc8785>=0.1.2' is required for "
            "boundaryattest-v0.2 export; install with: pip install 'jittest[interop]'"
        )
    return bytes(rfc8785.dumps(value))


def public_key_id_from_raw(pub_bytes: bytes) -> str:
    """Return BoundaryAttest v0.2 ``sha256:<SPKI-DER-digest>`` key ID."""
    if len(pub_bytes) != 32:
        raise ValueError(f"Ed25519 public key must be 32 bytes, got {len(pub_bytes)}")
    return "sha256:" + hashlib.sha256(SPKI_ED25519_PREFIX + pub_bytes).hexdigest()


def verdict_to_interop_status(verdict: str | None, *, replay_failed: bool = False) -> str:
    """Map a jittest verdict to BoundaryAttest tri-state verification semantics."""
    if verdict in _CATCH_VERDICTS:
        return "contradicted" if replay_failed else "supported"
    return "not_established"


def _iso_utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def build_interop_claim(
    receipt: dict[str, Any],
    *,
    execution_trust: str,
    replay_failed: bool = False,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Build a BoundaryAttest Interop v0.2 claim without host-path metadata."""
    raw_prov = receipt.get("provenance")
    provenance: dict[str, Any] = raw_prov if isinstance(raw_prov, dict) else {}
    verdict = receipt.get("verdict") if isinstance(receipt.get("verdict"), str) else ""
    digest = hashlib.sha256(
        json.dumps(receipt, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()
    role = "server_attested" if execution_trust == "CONFINED" else "client_observed"
    ts = timestamp or _iso_utc_now()
    metadata: dict[str, Any] = {
        "jittest_schema_version": str(receipt.get("schema_version", "")),
        "jittest_verdict": verdict,
        "execution_trust": execution_trust,
        "vsa_projection_status": "blocked_per_boundaryattest_32",
    }
    for key in ("base_sha", "head_sha", "test_file_sha256"):
        val = provenance.get(key)
        if isinstance(val, str) and val:
            metadata[key] = val
    if replay_failed:
        metadata["replay_failed"] = True
    claim: dict[str, Any] = {
        "receipt_version": "0.2",
        "receipt_role": role,
        "event_id": f"jittest:{digest[:24]}",
        "timestamp": ts,
        "action_type": "jittest.differential_verify",
        "status": verdict_to_interop_status(verdict, replay_failed=replay_failed),
        "metadata": metadata,
    }
    for field in REQUIRED_CLAIM_FIELDS:
        if field not in claim:
            raise ValueError(f"missing required claim field: {field}")
    return claim


def sign_interop_claim(
    claim: dict[str, Any],
    *,
    key_path: Path | str | None = None,
    backend: str | None = None,
) -> dict[str, Any]:
    """Sign ``claim`` over JCS bytes and emit the strict 3-key v0.2 envelope."""
    payload = canonical_bytes(claim)
    seed = get_or_create_signing_key(key_path)
    chosen = _select_backend(backend)
    if chosen == CRYPTOGRAPHY and _HAS_CRYPTOGRAPHY:
        priv = ed25519.Ed25519PrivateKey.from_private_bytes(seed)
        sig_bytes = priv.sign(payload)
        pub_bytes = priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
    elif chosen == CRYPTOGRAPHY:
        raise SigningKeyError("cryptography backend requested but not installed")
    else:
        sig_bytes = _ed25519.sign(seed, payload)
        pub_bytes = _ed25519.secret_to_public(seed)
    return {
        "claim": claim,
        "signature": base64.b64encode(sig_bytes).decode("ascii"),
        "public_key_id": public_key_id_from_raw(pub_bytes),
    }


def export_interop_receipt(
    artifact: Path | str | dict[str, Any],
    *,
    fmt: str = "boundaryattest-v0.2",
    signing_key: Path | str | None = None,
    expected_signer: str | Path | None = None,
    strict_signer: bool = False,
    require_confined: bool = False,
    replay_failed: bool = False,
    backend: str | None = None,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Verify a jittest receipt and export a signed BoundaryAttest v0.2 envelope."""
    if fmt != "boundaryattest-v0.2":
        raise ValueError(f"unsupported interop format: {fmt}")

    if isinstance(artifact, dict):
        receipt_dict = artifact
    else:
        p = Path(artifact)
        loaded = json.loads(p.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
        if not isinstance(loaded, dict):
            raise ValueError("receipt artifact root must be a JSON object")
        receipt_dict = loaded

    res = verify_receipt(
        receipt_dict,
        expected_signer=expected_signer,
        strict_signer=strict_signer,
        require_confined=require_confined,
    )
    if not res.valid:
        raise ValueError(f"refusing to export invalid receipt: {res.reason}")

    claim = build_interop_claim(
        receipt_dict,
        execution_trust=res.execution_trust,
        replay_failed=replay_failed,
        timestamp=timestamp,
    )
    return sign_interop_claim(claim, key_path=signing_key, backend=backend)
