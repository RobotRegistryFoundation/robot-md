"""Regenerate approver-enrollment-v0.1.json: shared vectors for the
rcan-hitl-approver-enrollment/0.1 payload (fingerprint, RFC 7638 thumbprint,
payload, the manifest entry it becomes, and payloads that must be refused).

Run from cli/: python tests/vectors/generate_approver_enrollment.py
Every value is exact (no randomness). The keys are public test values derived
from published labels; there is no private key in the file.
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from robot_md.approval import (
    ENROLLMENT_SCHEMA,
    approver_fingerprint,
    ed25519_jwk_thumbprint,
    entry_from_enrollment,
    format_fingerprint,
)

OUT = Path(__file__).with_name("approver-enrollment-v0.1.json")
ED_LABEL = "robot-md approver enrollment v0.1 TEST ed25519 seed (never use for real signing)"
PQ_LABEL = "robot-md approver enrollment v0.1 TEST stand-in for an ML-DSA-65 public key"


def main() -> None:
    sk = Ed25519PrivateKey.from_private_bytes(hashlib.sha256(ED_LABEL.encode()).digest())
    ed = sk.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    pq_hash = hashlib.sha256(PQ_LABEL.encode()).hexdigest()
    fp = approver_fingerprint(ed, pq_hash)
    thumb = ed25519_jwk_thumbprint(ed)
    base = {
        "schema": ENROLLMENT_SCHEMA,
        "ed25519_pub": base64.b64encode(ed).decode(),
        "pq_pub_sha256": pq_hash,
        "pq_kid": pq_hash[:8],
        "fingerprint": fp,
        "purpose": "hitl_approver",
        "key_storage": "keychain-biometric-current-set",
        "device_label": "test phone",
    }
    named = {**base, "principal_id": "phone-approver"}
    cases = []
    for name, payload in (("no_principal_uses_thumbprint", base), ("named_principal", named)):
        entry, got_fp = entry_from_enrollment(payload)
        assert got_fp == fp
        cases.append({"name": name, "payload": payload, "expect_entry": entry})
    refused = [
        ("fingerprint_altered", {**base, "fingerprint": "0" * 64}),
        ("key_storage_not_rcan", {**base, "key_storage": "software-file"}),
        ("purpose_not_approver", {**base, "purpose": "robot_identity"}),
        ("pq_kid_mismatch", {**base, "pq_kid": "00000000"}),
    ]
    for name, payload in refused:
        try:
            entry_from_enrollment(payload)
        except ValueError:
            pass
        else:  # pragma: no cover
            raise AssertionError(f"{name} was accepted")
    doc = {
        "format": "rcan-hitl-approver-enrollment-vectors/0.1",
        "status": "Draft. The payload is proposed to rcan-spec with HiTL approval assurance P3.",
        "regenerate": "cd cli && python tests/vectors/generate_approver_enrollment.py",
        "keys": {
            "warning": (
                "Public TEST values from published labels. Never trust them outside these vectors."
            ),
            "ed25519_seed_label": ED_LABEL,
            "ed25519_pub_base64": base64.b64encode(ed).decode(),
            "pq_pub_sha256_label": PQ_LABEL,
            "pq_pub_sha256": pq_hash,
        },
        "fingerprint": {
            "rule": (
                "sha256(raw ed25519_pub (32 bytes) || bytes.fromhex(pq_pub_sha256) (32 bytes)), "
                "lowercase hex"
            ),
            "hex": fp,
            "display": format_fingerprint(fp),
        },
        "ed25519_jwk_thumbprint": {
            "rule": "RFC 7638 over the Ed25519 OKP JWK, base64url, no padding",
            "value": thumb,
        },
        "accepted": cases,
        "refused": [{"name": n, "payload": p} for n, p in refused],
    }
    OUT.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
