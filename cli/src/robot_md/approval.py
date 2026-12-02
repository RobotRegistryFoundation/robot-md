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

from rcan.crypto import MlDsaKeyPair

from robot_md.signing import SigningKeypair, generate_keypair, kid_from_pub

APPROVER_DIR = Path.home() / ".robot-md" / "approvers"

#: RCAN MessageType of AUTHORIZE (rcan-spec §3.2, §16.4).
AUTHORIZE_MESSAGE_TYPE = 45


def default_key_path(principal_id: str) -> Path:
    return APPROVER_DIR / f"{principal_id}.approver.json"


def _check_principal(principal_id: str) -> str:
    pid = principal_id.strip()
    if not pid or any(c in pid for c in "/\\\n\r\t") or pid in (".", ".."):
        raise ValueError(f"principal id {principal_id!r} must be a plain name")
    return pid


def save_approver(path: Path, principal_id: str, kp: SigningKeypair, *,
                  force: bool = False) -> Path:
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
        "ml_dsa": {
            "pub": base64.b64encode(kp.ml_dsa.public_key_bytes).decode(),
            "sec": base64.b64encode(kp.ml_dsa._secret_key).decode(),
        },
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


def init_approver(principal_id: str, path: Path | None = None, *,
                  force: bool = False) -> tuple[Path, SigningKeypair]:
    principal_id = _check_principal(principal_id)
    kp = generate_keypair()
    out = save_approver(path or default_key_path(principal_id), principal_id, kp, force=force)
    return out, kp


def load_approver(path: Path) -> tuple[str, SigningKeypair]:
    data = json.loads(Path(path).expanduser().read_text())
    if data.get("kind") != "robot-md-hitl-approver":
        raise ValueError(f"{path} is not a robot-md approver key (run `robot-md approver init`)")
    ml_pub = base64.b64decode(data["ml_dsa"]["pub"])
    kp = SigningKeypair(
        ml_dsa=MlDsaKeyPair(key_id=kid_from_pub(ml_pub), public_key_bytes=ml_pub,
                            _secret_key=base64.b64decode(data["ml_dsa"]["sec"])),
        ed25519_pub=base64.b64decode(data["ed25519"]["pub"]),
        ed25519_sec=base64.b64decode(data["ed25519"]["sec"]),
        pq_kid=kid_from_pub(ml_pub),
    )
    return _check_principal(data["principal_id"]), kp


def manifest_entry(principal_id: str, kp: SigningKeypair) -> dict[str, str]:
    """The ``safety.hitl_approvers`` entry that pins this key."""
    return {
        "principal_id": principal_id,
        "ed25519_pub": base64.b64encode(kp.ed25519_pub).decode(),
        "pq_pub_sha256": hashlib.sha256(kp.ml_dsa.public_key_bytes).hexdigest(),
    }


def manifest_entry_yaml(principal_id: str, kp: SigningKeypair) -> str:
    e = manifest_entry(principal_id, kp)
    return ("safety:\n  hitl_approvers:\n"
            f"    - principal_id: {e['principal_id']}\n"
            f"      ed25519_pub: {e['ed25519_pub']}\n"
            f"      pq_pub_sha256: {e['pq_pub_sha256']}\n")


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


def build_authorize(envelope: dict[str, Any], principal_id: str, kp: SigningKeypair, *,
                    approve: bool = True, now_ms: int | None = None) -> dict[str, Any]:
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
    return sign_message_v1(message, kp.ml_dsa, ed25519_secret=kp.ed25519_sec,
                           ed25519_public=kp.ed25519_pub, include_public_key=True)
