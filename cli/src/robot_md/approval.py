"""HiTL approvals: an approver's key, and the signed RCAN AUTHORIZE it makes.

robot-md-gateway accepts a human's approval of a HiTL-gated INVOKE as an RCAN
AUTHORIZE (MessageType 45, rcan-spec §16.4) signed under RCAN message-signing
v1 (ML-DSA-65 + Ed25519) by one of the manifest's ``safety.hitl_approvers``
(robot_md_gateway.cert.authorize). Its ``thought_id`` names one exact INVOKE:
``msg_id``, ``ruri``, ``scope``, ``tool_name`` and ``tool_args``.

The flow:

1. ``robot-md approver init --principal craig``: a key pair for a person,
   kept on that person's machine, and the entry to add to ROBOT.md (then
   re-sign the manifest).
2. ``robot-md invoke ROBOT.md --tool arm.home --hold held.json``: the INVOKE,
   written down instead of sent.
3. ``robot-md authorize held.json --approver-key ...``: shows the person the
   command, and signs an AUTHORIZE for it only if they say yes.
4. ``robot-md invoke ROBOT.md --envelope held.json --authorization auth.json``:
   sends it, re-stamped (the approval does not cover the timestamp).
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from robot_md.signing import (
    SigningKeypair,
    generate_keypair,
    keypair_from_json,
    ml_dsa_json,
)

APPROVER_DIR = Path.home() / ".robot-md" / "approvers"

#: Size of an ML-DSA-65 public key (FIPS 204).
ML_DSA_65_PUBLIC_KEY_BYTES = 1952

#: RCAN MessageType of AUTHORIZE (rcan-spec §3.2, §16.4).
AUTHORIZE_MESSAGE_TYPE = 45


def default_key_path(principal_id: str) -> Path:
    return APPROVER_DIR / f"{principal_id}.approver.json"


def _check_principal(principal_id: str) -> str:
    pid = principal_id.strip()
    if not pid or any(c in pid for c in "/\\\n\r\t") or pid in (".", ".."):
        raise ValueError(f"principal id {principal_id!r} must be a plain name")
    return pid


def save_approver(
    path: Path, principal_id: str, kp: SigningKeypair, *, force: bool = False
) -> Path:
    """Write the key file, mode 0600 from creation. Refuses to replace an
    existing file unless ``force``: a manifest pins this exact key, and a new
    one would silently stop every approval verifying."""
    principal_id = _check_principal(principal_id)
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(path.parent, 0o700)
    data = {
        "kind": "robot-md-hitl-approver",
        "principal_id": principal_id,
        "pq_kid": kp.pq_kid,
        "ml_dsa": ml_dsa_json(kp),
        "ed25519": {
            "pub": base64.b64encode(kp.ed25519_pub).decode(),
            "sec": base64.b64encode(kp.ed25519_sec).decode(),
        },
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if force else os.O_EXCL)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        raise FileExistsError(
            f"{path} already exists; it may be pinned in a manifest. "
            "Pass --force to replace it, then update every manifest that lists it."
        ) from None
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps(data, indent=2) + "\n")
    os.chmod(path, 0o600)
    return path


def init_approver(
    principal_id: str, path: Path | None = None, *, force: bool = False
) -> tuple[Path, SigningKeypair]:
    principal_id = _check_principal(principal_id)
    kp = generate_keypair()
    out = save_approver(path or default_key_path(principal_id), principal_id, kp, force=force)
    return out, kp


def load_approver(path: Path) -> tuple[str, SigningKeypair]:
    data = json.loads(Path(path).expanduser().read_text())
    if data.get("kind") != "robot-md-hitl-approver":
        raise ValueError(f"{path} is not a robot-md approver key (run `robot-md approver init`)")
    kp = keypair_from_json(data)
    return _check_principal(data["principal_id"]), kp


#: ``purpose`` of a key that may sign HiTL approvals (RCAN AUTHORIZE) and
#: nothing else. An approver entry without ``purpose`` is read as this.
APPROVER_PURPOSE = "hitl_approver"

#: ``key_storage`` of a key kept in a robot-md approver key file (mode 0600):
#: the RCAN value ``software`` (rcan-spec HiTL approval assurance P1/P3).
KEY_STORAGE_SOFTWARE = "software"

#: ``schema`` of an approver enrollment payload (schema/v1/hitl-approver-enrollment.schema.json).
ENROLLMENT_SCHEMA = "rcan-hitl-approver-enrollment/0.1"


def manifest_entry(principal_id: str, kp: SigningKeypair) -> dict[str, str]:
    """The ``safety.hitl_approvers`` entry that pins this key."""
    return {
        "principal_id": principal_id,
        "ed25519_pub": base64.b64encode(kp.ed25519_pub).decode(),
        "pq_pub_sha256": hashlib.sha256(kp.ml_dsa.public_key_bytes).hexdigest(),
        "purpose": APPROVER_PURPOSE,
        "key_storage": KEY_STORAGE_SOFTWARE,
    }


def manifest_entry_yaml(principal_id: str, kp: SigningKeypair) -> str:
    e = manifest_entry(principal_id, kp)
    return (
        "safety:\n  hitl_approvers:\n"
        f"    - principal_id: {e['principal_id']}\n"
        f"      ed25519_pub: {e['ed25519_pub']}\n"
        f"      pq_pub_sha256: {e['pq_pub_sha256']}\n"
        f"      purpose: {e['purpose']}\n"
        f"      key_storage: {e['key_storage']}\n"
    )


# ---------------------------------------------------------------- enrollment
#
# A device that holds a new approver key (a phone, or a laptop with a
# `robot-md approver init` key) hands the cell its public keys as an
# enrollment payload, usually a QR code. The payload is not signed: the person
# compares the fingerprint the device shows with the one the cell shows, and
# the manifest is re-signed after the entry is written. Format:
# schema/v1/hitl-approver-enrollment.schema.json.


def approver_fingerprint(ed25519_pub: bytes, pq_pub_sha256: str) -> str:
    """SHA-256 (hex) of the raw Ed25519 public key followed by the raw
    SHA-256 of the ML-DSA-65 public key. Covers both halves of the hybrid key."""
    if len(ed25519_pub) != 32:
        raise ValueError("ed25519_pub must be 32 bytes")
    pq = bytes.fromhex(pq_pub_sha256)
    if len(pq) != 32:
        raise ValueError("pq_pub_sha256 must be a SHA-256 hex digest")
    return hashlib.sha256(ed25519_pub + pq).hexdigest()


def format_fingerprint(fingerprint: str) -> str:
    """The fingerprint in groups of four, for a person to compare."""
    fp = fingerprint.lower()
    return " ".join(fp[i : i + 4] for i in range(0, len(fp), 4))


def ed25519_jwk_thumbprint(ed25519_pub: bytes) -> str:
    """RFC 7638 thumbprint (SHA-256, base64url) of the Ed25519 OKP JWK: the
    principal_id of an enrollment that names none."""
    x = base64.urlsafe_b64encode(ed25519_pub).rstrip(b"=").decode()
    jwk = json.dumps({"crv": "Ed25519", "kty": "OKP", "x": x}, separators=(",", ":"))
    digest = hashlib.sha256(jwk.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def enrollment_payload(
    principal_id: str, kp: SigningKeypair, *, device_label: str, key_storage: str
) -> dict[str, str]:
    """The enrollment payload for a key this machine holds."""
    e = manifest_entry(principal_id, kp)
    return {
        "schema": ENROLLMENT_SCHEMA,
        "principal_id": principal_id,
        "ed25519_pub": e["ed25519_pub"],
        "pq_pub_sha256": e["pq_pub_sha256"],
        "pq_kid": kp.pq_kid,
        "fingerprint": approver_fingerprint(kp.ed25519_pub, e["pq_pub_sha256"]),
        "purpose": APPROVER_PURPOSE,
        "key_storage": key_storage,
        "device_label": device_label,
    }


def _enrollment_schema() -> dict[str, Any]:
    from importlib.resources import files

    path = files("robot_md").joinpath("schemas/v1/hitl-approver-enrollment.schema.json")
    with path.open("r") as fh:
        return json.load(fh)


def decode_enrollment(text: str) -> dict[str, Any]:
    """The payload as JSON: the decoded QR text, either the JSON itself or
    its base64url encoding."""
    raw = text.strip()
    if not raw:
        raise ValueError("enrollment payload is empty")
    if not raw.startswith("{"):
        try:
            raw = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            raise ValueError("enrollment payload is neither JSON nor base64url JSON") from None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ValueError(f"enrollment payload is not valid JSON: {e}") from None
    if not isinstance(data, dict):
        raise ValueError("enrollment payload must be a JSON object")
    return data


def entry_from_enrollment(payload: dict[str, Any]) -> tuple[dict[str, str], str]:
    """Check an enrollment payload and return (the ``safety.hitl_approvers``
    entry, the fingerprint). Raises ``ValueError`` on anything that does not
    hold: schema, key sizes, the ML-DSA-65 key hash and the fingerprint."""
    import jsonschema

    errors = sorted(
        jsonschema.Draft202012Validator(_enrollment_schema()).iter_errors(payload),
        key=lambda e: list(e.absolute_path),
    )
    if errors:
        err = errors[0]
        where = ".".join(str(p) for p in err.absolute_path) or "<payload>"
        raise ValueError(f"enrollment payload: {where}: {err.message}")

    ed = base64.b64decode(payload["ed25519_pub"], validate=True)
    if len(ed) != 32:
        raise ValueError("enrollment payload: ed25519_pub is not a 32-byte key")
    pq_hash = payload.get("pq_pub_sha256")
    if "pq_pub" in payload:
        pq_pub = base64.b64decode(payload["pq_pub"], validate=True)
        if len(pq_pub) != ML_DSA_65_PUBLIC_KEY_BYTES:
            raise ValueError(
                f"enrollment payload: pq_pub is {len(pq_pub)} bytes, "
                f"an ML-DSA-65 public key is {ML_DSA_65_PUBLIC_KEY_BYTES}"
            )
        computed = hashlib.sha256(pq_pub).hexdigest()
        if pq_hash is not None and pq_hash.lower() != computed:
            raise ValueError("enrollment payload: pq_pub_sha256 does not match pq_pub")
        pq_hash = computed
    pq_hash = pq_hash.lower()
    if payload.get("pq_kid") is not None and payload["pq_kid"] != pq_hash[:8]:
        raise ValueError("enrollment payload: pq_kid does not match the ML-DSA-65 key")
    fingerprint = approver_fingerprint(ed, pq_hash)
    if payload["fingerprint"].lower() != fingerprint:
        raise ValueError(
            "enrollment payload: fingerprint does not match its keys "
            "(the code was misread or altered); nothing written"
        )
    principal = payload.get("principal_id") or ed25519_jwk_thumbprint(ed)
    entry = {
        "principal_id": principal,
        "ed25519_pub": base64.b64encode(ed).decode(),
        "pq_pub_sha256": pq_hash,
        "purpose": payload["purpose"],
        "key_storage": payload["key_storage"],
        "device_label": payload["device_label"],
    }
    return entry, fingerprint


def _split_manifest(text: str) -> tuple[str, str]:
    """(frontmatter YAML, rest of the file starting at the closing ``---``)."""
    if not text.startswith("---"):
        raise ValueError("manifest has no leading '---' frontmatter marker")
    end = text.find("\n---", 3)
    if end < 0:
        raise ValueError("manifest has no closing '---' frontmatter marker")
    return text[3:end].lstrip("\n"), text[end + 4 :]


def add_approver_to_manifest_text(
    text: str, entry: dict[str, str], *, replace: bool = False
) -> str:
    """``text`` with ``entry`` in ``safety.hitl_approvers`` and any signature
    footer removed (the old signature no longer covers the file; the manifest
    must be re-signed). Comments and layout are kept.

    Refuses a key that is already listed, and a principal_id that is already
    listed with another key unless ``replace``.
    """
    import io

    from ruamel.yaml import YAML

    from robot_md.manifest_sig import strip_footer

    fm_text, rest = _split_manifest(strip_footer(text))
    y = YAML()
    y.preserve_quotes = True
    y.indent(mapping=2, sequence=4, offset=2)
    data = y.load(fm_text)
    if not isinstance(data, dict):
        raise ValueError("manifest frontmatter is not a mapping")
    safety = data.get("safety")
    if safety is None:
        safety = data["safety"] = {}
    if not isinstance(safety, dict):
        raise ValueError("safety must be a mapping")
    approvers = safety.get("hitl_approvers")
    if approvers is None:
        approvers = safety["hitl_approvers"] = []
    if not isinstance(approvers, list):
        raise ValueError("safety.hitl_approvers must be a list")

    with contextlib.suppress(AttributeError):
        approvers.fa.set_block_style()  # `hitl_approvers: []` would stay flow style
    listed = [e for e in approvers if isinstance(e, dict)]
    for existing in listed:
        if existing.get("ed25519_pub") == entry["ed25519_pub"]:
            raise ValueError(f"this key is already enrolled as {existing.get('principal_id')!r}")
    same = [
        i
        for i, e in enumerate(approvers)
        if isinstance(e, dict) and e.get("principal_id") == entry["principal_id"]
    ]
    if same and not replace:
        raise ValueError(
            f"principal {entry['principal_id']!r} is already enrolled with another "
            "key; pass --replace to swap it (for a lost or re-enrolled device)"
        )
    if same:
        for i in reversed(same[1:]):
            del approvers[i]
        approvers[same[0]] = dict(entry)
    else:
        approvers.append(dict(entry))

    buf = io.StringIO()
    y.dump(data, buf)
    return "---\n" + buf.getvalue().rstrip("\n") + "\n---" + rest


def thought_id(envelope: dict[str, Any]) -> str:
    """What the gateway requires an AUTHORIZE for this INVOKE to carry."""
    from robot_md_gateway.cert.authorize import invoke_thought_id

    return invoke_thought_id(envelope)


def describe(envelope: dict[str, Any]) -> str:
    """What a person is being asked to approve, in full."""
    args = json.dumps(envelope.get("tool_args") or {}, indent=2, sort_keys=True)
    lines = [
        f"robot      {envelope.get('ruri')}",
        f"tool       {envelope.get('tool_name')}",
        f"scope      {envelope.get('scope')}",
    ]
    if envelope.get("actuator_name"):
        lines.append(f"actuator   {envelope.get('actuator_name')}")
    lines += [f"msg_id     {envelope.get('msg_id')}", "args"]
    lines += ["  " + ln for ln in args.splitlines()]
    return "\n".join(lines)


def build_authorize(
    envelope: dict[str, Any],
    principal_id: str,
    kp: SigningKeypair,
    *,
    approve: bool = True,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """An AUTHORIZE for ``envelope``, signed under RCAN message-signing v1 with
    ``pq_signing_pub`` included (the gateway pins the full key, not pq_kid)."""
    from rcan.message_signing import sign_message_v1

    message = {
        "message_type": AUTHORIZE_MESSAGE_TYPE,
        "ruri": envelope["ruri"],
        "thought_id": thought_id(envelope),
        "principal_id": principal_id,
        "decision": "APPROVE" if approve else "REJECT",
        "timestamp_ms": now_ms if now_ms is not None else int(time.time() * 1000),
        "message_id": str(uuid.uuid4()),
    }
    return sign_message_v1(
        message,
        kp.ml_dsa,
        ed25519_secret=kp.ed25519_sec,
        ed25519_public=kp.ed25519_pub,
        include_public_key=True,
    )
