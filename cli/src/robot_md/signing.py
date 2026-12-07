"""ML-DSA-65 + Ed25519 hybrid signing for robot-md.

Thin wrapper around rcan (signed-body shape that RRF's functions/_lib/verify.ts
expects), pyca ``cryptography>=50`` (ML-DSA-65 from a 32-byte FIPS 204 seed,
Ed25519) and, for keys written before seeds, dilithium-py.

Keystore layout: ~/.robot-md/keys/<rrn>.signing.json (mode 600), sibling
of the existing <rrn>.apikey::

    {"rrn", "pq_kid",
     "ml_dsa": {"pub", "seed", "sec"},   # seed: 32 bytes (new keys); sec: 4032-byte expanded
     "ed25519": {"pub", "sec"}, "created_at"}

New keys carry ``seed``, and also ``sec`` (derived from the seed) so released
robot-md versions and rcan's dilithium-py signer keep reading them. Keys from
before this change carry only ``sec``; they keep loading and signing.

Detached hybrid signatures (``hybrid_sign``) follow profile pqc-hybrid-v1
(rcan-spec docs/crypto/pqc-profile.md): Ed25519 and ML-DSA-65 over the same
bytes, written ``pqc-hybrid-v1.<ed25519 b64url>.<ml-dsa b64url>``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey
from rcan import canonical_json as _rcan_canonical_json
from rcan import sign_body as _rcan_sign_body
from rcan import verify_body as _rcan_verify_body
from rcan.crypto import MlDsaKeyPair

#: Profile name of a detached hybrid signature, and its value's prefix.
PQC_HYBRID_ALG = "pqc-hybrid-v1"
ML_DSA_65_SEED_BYTES = 32

KEYSTORE_DIR = Path.home() / ".robot-md" / "keys"
KEY_FILE_MODE = 0o600
KEY_DIR_MODE = 0o700


@dataclass
class SigningKeypair:
    """ML-DSA-65 + Ed25519 keypair bundle for a single robot."""

    ml_dsa: MlDsaKeyPair
    ed25519_pub: bytes  # 32 bytes raw
    ed25519_sec: bytes  # 32 bytes raw
    pq_kid: str  # first 8 hex of sha256(ml_dsa.public_key_bytes)
    #: 32-byte FIPS 204 seed. None for keys written before seeds were stored.
    ml_dsa_seed: bytes | None = None


def kid_from_pub(ml_dsa_pub: bytes) -> str:
    return hashlib.sha256(ml_dsa_pub).hexdigest()[:8]


def _expanded_from_seed(seed: bytes) -> tuple[bytes, bytes] | None:
    """(pub, 4032-byte expanded key) from a seed via dilithium-py, or None
    when dilithium-py is not installed."""
    try:
        from dilithium_py.ml_dsa import ML_DSA_65
    except ImportError:  # pragma: no cover - rcan[pq] installs it
        return None
    return ML_DSA_65.key_derive(seed)


def ml_dsa_keypair_from_seed(seed: bytes) -> MlDsaKeyPair:
    """An rcan MlDsaKeyPair for ``seed``: public key from pyca, expanded secret
    (for rcan's dilithium-py signer) derived from the same seed."""
    if len(seed) != ML_DSA_65_SEED_BYTES:
        raise ValueError("ML-DSA-65 seed must be 32 bytes")
    pub = MLDSA65PrivateKey.from_seed_bytes(seed).public_key().public_bytes_raw()
    derived = _expanded_from_seed(seed)
    if derived is not None and derived[0] != pub:
        raise ValueError("ML-DSA-65 seed expansion disagrees between backends")
    return MlDsaKeyPair(
        key_id=kid_from_pub(pub),
        public_key_bytes=pub,
        _secret_key=derived[1] if derived is not None else None,
    )


def generate_keypair() -> SigningKeypair:
    """A new identity. The ML-DSA-65 key comes from a fresh 32-byte seed."""
    seed = os.urandom(ML_DSA_65_SEED_BYTES)
    ml_kp = ml_dsa_keypair_from_seed(seed)
    ed_sec = ed25519.Ed25519PrivateKey.generate()
    return SigningKeypair(
        ml_dsa=ml_kp,
        ed25519_pub=ed_sec.public_key().public_bytes_raw(),
        ed25519_sec=ed_sec.private_bytes_raw(),
        pq_kid=kid_from_pub(ml_kp.public_key_bytes),
        ml_dsa_seed=seed,
    )


def ml_dsa_json(kp: SigningKeypair) -> dict[str, str]:
    """The key file's ``ml_dsa`` member: ``pub``, plus ``seed`` and/or ``sec``."""
    out = {"pub": base64.b64encode(kp.ml_dsa.public_key_bytes).decode()}
    if kp.ml_dsa_seed is not None:
        out["seed"] = base64.b64encode(kp.ml_dsa_seed).decode()
    if kp.ml_dsa._secret_key is not None:
        out["sec"] = base64.b64encode(kp.ml_dsa._secret_key).decode()
    if "seed" not in out and "sec" not in out:
        raise ValueError("keypair has no ML-DSA-65 private key to save")
    return out


def keypair_from_json(data: dict[str, Any], *, check_pq_kid: bool = False) -> SigningKeypair:
    """A SigningKeypair from a key file's JSON (keystore, approver, archive).

    Reads ``ml_dsa.seed`` when present (checked against ``ml_dsa.pub``), else
    the legacy expanded ``ml_dsa.sec``. With ``check_pq_kid`` a declared
    ``pq_kid`` must match the ML-DSA-65 public key.
    """
    ml = data["ml_dsa"]
    ml_pub = base64.b64decode(ml["pub"])
    seed = base64.b64decode(ml["seed"]) if ml.get("seed") else None
    if seed is not None:
        ml_kp = ml_dsa_keypair_from_seed(seed)
        if ml_kp.public_key_bytes != ml_pub:
            raise ValueError("ml_dsa.pub does not match ml_dsa.seed")
        if ml_kp._secret_key is None and ml.get("sec"):
            ml_kp = MlDsaKeyPair(
                key_id=ml_kp.key_id,
                public_key_bytes=ml_pub,
                _secret_key=base64.b64decode(ml["sec"]),
            )
    else:
        ml_kp = MlDsaKeyPair(
            key_id=kid_from_pub(ml_pub),
            public_key_bytes=ml_pub,
            _secret_key=base64.b64decode(ml["sec"]),
        )
    pq_kid = kid_from_pub(ml_pub)
    declared = data.get("pq_kid")
    if check_pq_kid and declared and declared != pq_kid:
        raise ValueError("pq_kid does not match the ML-DSA-65 public key")
    return SigningKeypair(
        ml_dsa=ml_kp,
        ed25519_pub=base64.b64decode(data["ed25519"]["pub"]),
        ed25519_sec=base64.b64decode(data["ed25519"]["sec"]),
        pq_kid=pq_kid,
        ml_dsa_seed=seed,
    )


def ml_dsa_sign(kp: SigningKeypair, message: bytes) -> bytes:
    """ML-DSA-65 (FIPS 204, pure, empty context) over ``message``: pyca from the
    seed when the key has one, else dilithium-py with the expanded key."""
    if kp.ml_dsa_seed is not None:
        return MLDSA65PrivateKey.from_seed_bytes(kp.ml_dsa_seed).sign(message)
    if kp.ml_dsa._secret_key is None:
        raise ValueError("keypair has no ML-DSA-65 private key")
    from dilithium_py.ml_dsa import ML_DSA_65

    return ML_DSA_65.sign(kp.ml_dsa._secret_key, message)


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    if not text or not all(c.isalnum() or c in "-_" for c in text):
        raise ValueError("not base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hybrid_sign(kp: SigningKeypair, message: bytes) -> str:
    """``pqc-hybrid-v1.<ed25519 b64url>.<ml-dsa-65 b64url>`` over ``message``."""
    ed = ed25519.Ed25519PrivateKey.from_private_bytes(kp.ed25519_sec).sign(message)
    return f"{PQC_HYBRID_ALG}.{_b64url(ed)}.{_b64url(ml_dsa_sign(kp, message))}"


def hybrid_verify(value: str, message: bytes, *, ed25519_pub: bytes, ml_dsa_pub: bytes) -> bool:
    """Both halves of a pqc-hybrid-v1 value must verify. False on any failure."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PublicKey

    try:
        prefix, ed_part, ml_part = value.split(".")
        if prefix != PQC_HYBRID_ALG:
            return False
        ed25519.Ed25519PublicKey.from_public_bytes(ed25519_pub).verify(
            _b64url_decode(ed_part), message
        )
        MLDSA65PublicKey.from_public_bytes(ml_dsa_pub).verify(_b64url_decode(ml_part), message)
    except (InvalidSignature, ValueError, TypeError, binascii.Error):
        return False
    return True


def load_key_file(path: Path) -> SigningKeypair:
    """A hybrid key from any file of the keystore's JSON shape: a robot's
    keystore, an approver key, or ``robot-md-gateway keygen`` output."""
    data = json.loads(Path(path).expanduser().read_text())
    if not isinstance(data, dict) or "ml_dsa" not in data or "ed25519" not in data:
        raise ValueError(f"{path} is not a hybrid key file (needs ed25519 and ml_dsa)")
    ed = data["ed25519"]
    if not ed.get("pub"):
        sec = base64.b64decode(ed["sec"])
        data = {
            **data,
            "ed25519": {
                **ed,
                "pub": base64.b64encode(
                    ed25519.Ed25519PrivateKey.from_private_bytes(sec)
                    .public_key()
                    .public_bytes_raw()
                ).decode(),
            },
        }
    return keypair_from_json(data, check_pq_kid=True)


def _keypath(rrn: str) -> Path:
    return Path.home() / ".robot-md" / "keys" / f"{rrn}.signing.json"


def save_keypair(rrn: str, kp: SigningKeypair) -> Path:
    keystore_dir = Path.home() / ".robot-md" / "keys"
    keystore_dir.mkdir(parents=True, exist_ok=True)
    with suppress(OSError):
        os.chmod(keystore_dir, KEY_DIR_MODE)
    path = _keypath(rrn)
    data = {
        "rrn": rrn,
        "pq_kid": kp.pq_kid,
        "ml_dsa": ml_dsa_json(kp),
        "ed25519": {
            "pub": base64.b64encode(kp.ed25519_pub).decode(),
            "sec": base64.b64encode(kp.ed25519_sec).decode(),
        },
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    # Write to tmp then rename to avoid partial writes; set mode 600 before content
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.chmod(tmp, KEY_FILE_MODE)
    tmp.replace(path)
    return path


def load_keypair(rrn: str) -> SigningKeypair | None:
    path = _keypath(rrn)
    if not path.exists():
        return None
    data = json.loads(path.read_text())
    kp = keypair_from_json(data)
    # Keep the file's own pq_kid label, as before (it is the kid RRF knows).
    if data.get("pq_kid"):
        kp.pq_kid = data["pq_kid"]
    return kp


# ----------------------------------------------------------------------
# v1.0.1 — dict-level signing now lives in rcan.hybrid + rcan.encoding.
# These thin adapters preserve robot-md's ergonomic SigningKeypair
# wrapper (one arg, unpacked to rcan's keyword form) so existing callers
# in register.py, benchmarks.py, etc. don't change.
# ----------------------------------------------------------------------


def canonical_json(body: dict[str, Any]) -> bytes:
    """Deterministic JSON — delegates to rcan.encoding.canonical_json."""
    return _rcan_canonical_json(body)


def sign_body(kp: SigningKeypair, body: dict[str, Any]) -> dict[str, Any]:
    """Unpack SigningKeypair and call rcan.hybrid.sign_body.

    Wire format unchanged: body + pq_signing_pub + pq_kid + sig.
    """
    return _rcan_sign_body(
        kp.ml_dsa,
        body,
        ed25519_secret=kp.ed25519_sec,
        ed25519_public=kp.ed25519_pub,
    )


def verify_body(signed: dict[str, Any]) -> bool:
    """Delegates to rcan.hybrid.verify_body with pq_signing_pub pulled from payload."""
    pq_pub_b64 = signed.get("pq_signing_pub")
    if not pq_pub_b64:
        return False
    try:
        pq_pub = base64.b64decode(pq_pub_b64)
    except (ValueError, binascii.Error):
        return False
    return _rcan_verify_body(signed, pq_pub)


def _verify_with_pq_pub(signed: dict[str, Any], pq_pub_b64: str) -> bool:
    """Verify a signed dict where the public key is *not* at top-level ``pq_signing_pub``.

    Used for the FriaDocument nested-key shape, where the public key lives under
    ``signing_key.public_key`` rather than top-level ``pq_signing_pub``.

    Re-injects ``pq_signing_pub`` from the supplied argument before delegating
    to ``_rcan_verify_body`` so the canonicalized pre-image matches what
    ``sign_body`` produced.

    Returns False on any decode/verify error (mirrors verify_body).
    """
    try:
        pq_pub = base64.b64decode(pq_pub_b64)
    except (ValueError, binascii.Error):
        return False
    signed_with_pub = {**signed, "pq_signing_pub": pq_pub_b64}
    return _rcan_verify_body(signed_with_pub, pq_pub)
