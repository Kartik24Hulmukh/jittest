"""Optional BoundaryAttest Interop Profile v0.2 receipt exporter.

Converts a verified jittest receipt into the strict 3-key BoundaryAttest v0.2
envelope ``{"claim", "signature", "public_key_id"}`` signed over UTF-8 RFC 8785
(JCS) canonical bytes produced by the optional ``rfc8785`` package.

Core ``jittest`` keeps ``dependencies = []``; install ``jittest[interop]`` for
RFC 8785 canonicalization. We deliberately fail closed instead of hand-rolling
float formatting.

Semantic mapping note (BoundaryAttest PR #32):
  * ``proven_catch`` / ``reproduction_catch`` -> ``"supported"`` (schema 2.1)
  * ``not_caught``, ``non_discriminating``, ``refuted``, ``collection_catch``,
    ``inconclusive``, refusals, and errors -> ``"not_established"``
  * ``"contradicted"`` is reserved strictly for a failed replay of a claimed
    catching test accompanied by ``replay_evidence_sha256``.
Ordinary SLSA VSA projection remains blocked across all three states pending
resolution of BoundaryAttest #32 findings.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import _ed25519
from .receipt import (
    _DEFAULT_KEY_PATH,
    CRYPTOGRAPHY,
    SigningKeyError,
    _matches_signer,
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
MAX_INPUT_BYTES = 5 * 1024 * 1024
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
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


def _load_existing_seed_and_pub(
    key_path: Path | str | None,
    *,
    backend: str | None = None,
) -> tuple[bytes, bytes]:
    """Load an existing Ed25519 private key seed and its raw 32-byte public key."""
    resolved = _resolve_key_path(key_path)
    if not resolved.is_file():
        raise SigningKeyError(f"signing key not found: {resolved}")
    seed = get_or_create_signing_key(resolved)
    chosen = _select_backend(backend)
    if chosen == CRYPTOGRAPHY and _HAS_CRYPTOGRAPHY:
        priv = ed25519.Ed25519PrivateKey.from_private_bytes(seed)
        pub_bytes = priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        return seed, pub_bytes
    if chosen == CRYPTOGRAPHY:
        raise SigningKeyError("cryptography backend requested but not installed")
    return seed, _ed25519.secret_to_public(seed)


def export_public_key_spki_pem(
    key_path: Path | str | None = None,
    *,
    backend: str | None = None,
) -> bytes:
    """Return the SPKI PEM public key corresponding to an existing Ed25519 private key."""
    _, pub_bytes = _load_existing_seed_and_pub(key_path, backend=backend)
    der = SPKI_ED25519_PREFIX + pub_bytes
    body = base64.encodebytes(der).decode("ascii").strip()
    return f"-----BEGIN PUBLIC KEY-----\n{body}\n-----END PUBLIC KEY-----\n".encode("ascii")


def verdict_to_interop_status(verdict: str | None, *, replay_failed: bool = False) -> str:
    """Map a jittest verdict to BoundaryAttest tri-state verification semantics."""
    if verdict in _CATCH_VERDICTS:
        return "contradicted" if replay_failed else "supported"
    return "not_established"


def _resolve_key_path(key_path: Path | str | None) -> Path:
    if key_path is not None:
        return Path(key_path).expanduser().resolve()
    env_p = os.getenv("JITTEST_SIGNING_KEY_PATH")
    if env_p and env_p.strip():
        return Path(env_p.strip()).expanduser().resolve()
    return _DEFAULT_KEY_PATH.resolve()


def _iso_utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def build_interop_claim(
    receipt: dict[str, Any],
    *,
    execution_trust: str,
    receipt_role: str = "client_observed",
    source_verifying_key: str = "",
    replay_failed: bool = False,
    replay_evidence_sha256: str | None = None,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Build a BoundaryAttest Interop v0.2 claim without host-path metadata.

    When ``source_verifying_key`` is provided, ``metadata["source_verifying_key_sha256"]``
    is the SHA-256 hex digest of its lowercase ASCII hex string (not the raw
    32-byte key and not the SPKI-DER ``public_key_id``).
    """
    if receipt_role not in ("client_observed", "server_attested"):
        raise ValueError(f"unsupported receipt_role: {receipt_role}")
    raw_prov = receipt.get("provenance")
    provenance: dict[str, Any] = raw_prov if isinstance(raw_prov, dict) else {}
    verdict = receipt.get("verdict") if isinstance(receipt.get("verdict"), str) else ""
    digest = hashlib.sha256(canonical_bytes(receipt)).hexdigest()
    ts = timestamp or _iso_utc_now()
    metadata: dict[str, Any] = {
        "jittest_schema_version": str(receipt.get("schema_version", "")),
        "jittest_verdict": verdict,
        "disposition": str(receipt.get("disposition", "")),
        "rerun_agreement": bool(receipt.get("rerun_agreement", False)),
        "execution_trust": execution_trust,
        "vsa_projection_status": "blocked_per_boundaryattest_32",
    }
    if source_verifying_key:
        metadata["source_verifying_key_sha256"] = hashlib.sha256(
            source_verifying_key.lower().encode("ascii")
        ).hexdigest()
    for key in ("repo_canonical", "base_sha", "head_sha", "test_file_sha256"):
        val = provenance.get(key)
        if isinstance(val, str) and val:
            metadata[key] = val
    if replay_failed:
        metadata["replay_failed"] = True
        if replay_evidence_sha256:
            metadata["replay_evidence_sha256"] = replay_evidence_sha256.lower()
    claim: dict[str, Any] = {
        "receipt_version": "0.2",
        "receipt_role": receipt_role,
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


def _sign_claim_with_seed(
    claim: dict[str, Any],
    seed: bytes,
    *,
    backend: str | None = None,
    payload: bytes | None = None,
) -> dict[str, Any]:
    """Sign ``claim`` over JCS bytes with an already-loaded Ed25519 seed."""
    jcs_bytes = canonical_bytes(claim) if payload is None else payload
    chosen = _select_backend(backend)
    if chosen == CRYPTOGRAPHY and _HAS_CRYPTOGRAPHY:
        priv = ed25519.Ed25519PrivateKey.from_private_bytes(seed)
        sig_bytes = priv.sign(jcs_bytes)
        pub_bytes = priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
    elif chosen == CRYPTOGRAPHY:
        raise SigningKeyError("cryptography backend requested but not installed")
    else:
        sig_bytes = _ed25519.sign(seed, jcs_bytes)
        pub_bytes = _ed25519.secret_to_public(seed)
    return {
        "claim": claim,
        "signature": base64.b64encode(sig_bytes).decode("ascii"),
        "public_key_id": public_key_id_from_raw(pub_bytes),
    }


def sign_interop_claim(
    claim: dict[str, Any],
    *,
    key_path: Path | str | None = None,
    backend: str | None = None,
    create_key: bool = False,
) -> dict[str, Any]:
    """Sign ``claim`` over JCS bytes and emit the strict 3-key v0.2 envelope."""
    resolved = _resolve_key_path(key_path)
    if not resolved.is_file() and not create_key:
        raise SigningKeyError(
            f"signing key not found: {resolved}; pass an existing key or create_key=True (--create-key)"
        )
    payload = canonical_bytes(claim)
    seed = get_or_create_signing_key(resolved)
    return _sign_claim_with_seed(claim, seed, backend=backend, payload=payload)


def export_interop_receipt(
    artifact: Path | str | dict[str, Any],
    *,
    fmt: str = "boundaryattest-v0.2",
    signing_key: Path | str | None = None,
    create_key: bool = False,
    expected_signer: str | Path | None = None,
    expected_base: str | None = None,
    expected_head: str | None = None,
    expected_test_sha256: str | None = None,
    expected_repo: str | None = None,
    strict_signer: bool = False,
    require_confined: bool = False,
    server_attested: bool = False,
    allow_legacy_supported: bool = False,
    replay_failed: bool = False,
    replay_evidence_sha256: str | None = None,
    backend: str | None = None,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Verify a jittest receipt and export a signed BoundaryAttest v0.2 envelope.

    When ``server_attested=True``, both the input receipt signer and the
    re-signing ``signing_key`` must match ``expected_signer`` (via
    ``jittest.receipt._matches_signer`` using raw Ed25519 key hex, 16-hex
    raw-key fingerprint, or an allowlist file); missing keys are refused
    before creation.
    """
    if fmt != "boundaryattest-v0.2":
        raise ValueError(f"unsupported interop format: {fmt}")

    if replay_failed:
        if not replay_evidence_sha256 or not _SHA256_HEX_RE.fullmatch(
            replay_evidence_sha256.strip().lower()
        ):
            raise ValueError(
                "replay_failed=True requires a 64-hex replay_evidence_sha256 digest"
            )
        replay_evidence_sha256 = replay_evidence_sha256.strip().lower()

    if isinstance(artifact, dict):
        receipt_dict = artifact
    else:
        p = Path(artifact)
        if p.stat().st_size > MAX_INPUT_BYTES:
            raise ValueError(f"receipt artifact exceeds {MAX_INPUT_BYTES} bytes")
        loaded = json.loads(p.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
        if not isinstance(loaded, dict):
            raise ValueError("receipt artifact root must be a JSON object")
        receipt_dict = loaded

    res = verify_receipt(
        receipt_dict,
        expected_signer=expected_signer,
        expected_base=expected_base,
        expected_head=expected_head,
        expected_test_sha256=expected_test_sha256,
        expected_repo=expected_repo,
        strict_signer=strict_signer,
        require_confined=require_confined,
    )
    if not res.valid:
        raise ValueError(f"refusing to export invalid receipt: {res.reason}")

    re_seed: bytes | None = None
    if server_attested:
        if not expected_signer or res.signer_status != "TRUSTED":
            raise ValueError(
                "server_attested role requires expected_signer matching a TRUSTED signer"
            )
        re_seed, re_pub = _load_existing_seed_and_pub(signing_key, backend=backend)
        re_key_hex = re_pub.hex()
        re_fp = hashlib.sha256(re_pub).hexdigest()[:16]
        if not _matches_signer(str(expected_signer), re_key_hex, re_fp):
            re_spki_id = public_key_id_from_raw(re_pub)
            raise ValueError(
                "server_attested role requires re-signing key to match expected_signer "
                f"(re-signing key id {re_spki_id}, fingerprint {re_fp})"
            )
        role = "server_attested"
    else:
        role = "client_observed"

    verdict = receipt_dict.get("verdict") if isinstance(receipt_dict.get("verdict"), str) else ""
    if (
        res.schema_status == "VALID_LEGACY"
        and verdict in _CATCH_VERDICTS
        and not replay_failed
        and not allow_legacy_supported
    ):
        raise ValueError(
            "refusing to export legacy schema 2.0 catch as 'supported' without allow_legacy_supported=True"
        )

    source_vk = ""
    if isinstance(res.details, dict):
        source_vk = str(res.details.get("verifying_key", "") or "")

    claim = build_interop_claim(
        receipt_dict,
        execution_trust=res.execution_trust,
        receipt_role=role,
        source_verifying_key=source_vk,
        replay_failed=replay_failed,
        replay_evidence_sha256=replay_evidence_sha256,
        timestamp=timestamp,
    )
    if re_seed is not None:
        return _sign_claim_with_seed(claim, re_seed, backend=backend)
    return sign_interop_claim(
        claim,
        key_path=signing_key,
        backend=backend,
        create_key=create_key,
    )
