"""robot-md invoke — production RCAN INVOKE envelope sender.

Builds a signed RCAN INVOKE envelope and POSTs it to a robot-md-gateway
`/v1/invoke` endpoint. Operators use this for real dispatches; cookbook
readers use it as the actuation step in beat 6.

No mocks. No demo flags. The signing path uses the operator's
`~/.robot-md/keys/<rrn>.signing.json` keypair (same convention as
`robot-md register`).
"""

from __future__ import annotations

import base64
import json
import secrets
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from rcan.audit_bundle import canonical_json

from robot_md.gateway_client import _opener
from robot_md.signing import PQC_HYBRID_ALG, SigningKeypair, hybrid_sign, load_key_file

#: Stop tools: the tools an actuator declares in `stop_capabilities`, which a
#: robot-md-gateway routes as stops. so-arm101-actuator declares `arm.estop`.
#: An envelope for one of these defaults to scope SAFETY.
STOP_TOOLS: frozenset[str] = frozenset({"arm.estop"})

#: Clear tools: the tools that release an actuator's stop latch. Not a motion,
#: and so-arm101-actuator gives `arm.estop.clear` to the commission tier only.
#: An envelope for one of these defaults to scope COMMISSION.
CLEAR_TOOLS: frozenset[str] = frozenset({"arm.estop.clear"})

#: Read tools: tools that read and move nothing. The MCP server uses this same
#: set (`execute_capability.READ_ONLY_CAPABILITIES`): it sends them under
#: OBSERVE and lets them past its stop latch. An envelope for one defaults to
#: scope OBSERVE here too. robot-md never labels a motion OBSERVE itself; only
#: a person's own `--scope OBSERVE` does. That matters because the gateway
#: refuses a tool sent under OBSERVE (`tool_scope`) only when its actuator
#: declares that tool as motion: so-arm101-actuator 0.2.2 declares nothing,
#: and its `home` and `move` sent under OBSERVE ran on robot-md-gateway
#: 0.5.0a9. No name here is a motion tool of a shipped actuator:
#: so-arm101-actuator's are `arm.home`, `arm.reach`, `arm.reach_point`,
#: `arm.move_to`, `move`, `home` and `move_to`, and oak-d-actuator has none.
READ_TOOLS: frozenset[str] = frozenset(
    {
        "status.report",
        "vision.describe",
        "arm.state",
        "perceive.rgb",
        "perceive.depth",
        # The actuators' own names: so-arm101-actuator's reads, and
        # oak-d-actuator's camera reads.
        "read_state",
        "state",
        "perceive",
        "read_rgb",
        "read_depth",
    }
)


def default_scope(tool_name: str) -> str:
    """The scope an envelope gets when the caller names none: SAFETY for a
    stop, COMMISSION for its clear, OBSERVE for a read, `actuate` for anything
    else.

    The gateway's tier gate keys off the scope, and a gateway older than
    robot-md-gateway#35 refuses a read-tier `arm.estop` under scope `actuate`
    (403 `tier_policy`), although so-arm101-actuator gives its stop to the read
    tier on purpose. A gateway with #35 judges a declared stop as SAFETY
    whatever the scope says; this default makes older gateways agree.

    With `ROBOT_MD_HITL_FROM_MANIFEST=1`, which install-gateway writes, the
    gateway judges a request its actuator doesn't declare as motion by this
    label. The so-arm101 preset's `system` gate covers ACTUATE, so the
    person's clear and reads sent as `actuate` were refused (`hitl_required`).
    No gate a shipped preset declares covers COMMISSION or OBSERVE. A manifest
    that gates `commission` itself still refuses the clear.
    """
    if tool_name in STOP_TOOLS:
        return "SAFETY"
    if tool_name in CLEAR_TOOLS:
        return "COMMISSION"
    if tool_name in READ_TOOLS:
        return "OBSERVE"
    return "actuate"


def build_envelope(
    *,
    ruri: str,
    tool_name: str,
    tool_args: dict[str, Any],
    manifest_path: str,
    scope: str | None = None,
    actuator_name: str | None = None,
) -> dict[str, Any]:
    """Construct a fresh RCAN INVOKE envelope.

    Returned dict shape matches `robot_md_gateway.receiver.InvokeEnvelope`
    plus `nonce` + `timestamp_ms` for replay protection. `scope` defaults to
    `default_scope(tool_name)`.

    `actuator_name` is required by a gateway configured with multiple actuators
    (it is ignored in single-actuator mode). When set it is included in the
    signed pre-image, so it must be present before `sign_envelope`.
    """
    if scope is None:
        scope = default_scope(tool_name)
    envelope: dict[str, Any] = {
        "msg_id": str(uuid.uuid4()),
        "type": "rcan/v1/invoke",
        "ruri": ruri,
        "scope": scope,
        "tool_name": tool_name,
        "tool_args": tool_args,
        "manifest_path": manifest_path,
        "nonce": secrets.token_hex(16),
        "timestamp_ms": int(time.time() * 1000),
    }
    if actuator_name is not None:
        envelope["actuator_name"] = actuator_name
    return envelope


#: Members a held INVOKE may not carry: it is signed when it is sent.
_UNSIGNED_ONLY = ("envelope_signature", "authorization")


def write_held_envelope(path: Path, envelope: dict[str, Any]) -> None:
    """Write an unsent, unsigned INVOKE for a person to approve."""
    held = {k: v for k, v in envelope.items() if k not in _UNSIGNED_ONLY}
    Path(path).write_text(json.dumps(held, indent=2, sort_keys=True) + "\n")


def load_held_envelope(path: Path) -> dict[str, Any]:
    data = json.loads(Path(path).read_text())
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not an INVOKE object")
    for key in ("msg_id", "ruri", "scope", "tool_name", "manifest_path"):
        if not isinstance(data.get(key), str) or not data[key]:
            raise ValueError(f"{path} is not a held INVOKE (no {key})")
    for key in _UNSIGNED_ONLY:
        data.pop(key, None)
    return data


def restamp(envelope: dict[str, Any]) -> dict[str, Any]:
    """A held INVOKE with the current time. An approval binds msg_id, ruri,
    scope, tool_name and tool_args, not the time, so a person can take a minute
    to approve without the gateway's freshness check refusing the send."""
    return {**envelope, "timestamp_ms": int(time.time() * 1000)}


def sign_envelope_with_ed25519(
    envelope: dict[str, Any],
    private_key: ed25519.Ed25519PrivateKey,
    *,
    kid: str,
) -> dict[str, Any]:
    """Sign an envelope with a raw Ed25519 private key; return a signed copy.

    CLASSICAL SIGNATURE ONLY. Kept for operator keys that have no ML-DSA-65 half
    on record. A gateway refuses it when the kid's key on record has an
    ML-DSA-65 half, or when it requires pqc-hybrid-v1; prefer ``sign_envelope``
    with a hybrid key.

    Signature is over `canonical_json(signed_envelope, exclude="envelope_signature")`
    matching the gateway's `verify_envelope` pre-image.

    Returns: a new dict (input is not mutated) with `envelope_signature` set.
    """
    out = dict(envelope)
    out["envelope_signature"] = {"kid": kid, "sig": ""}  # placeholder for canon
    pre = canonical_json(out, exclude="envelope_signature")
    sig = private_key.sign(pre)
    out["envelope_signature"] = {"kid": kid, "sig": base64.b64encode(sig).decode()}
    return out


def sign_envelope(
    envelope: dict[str, Any],
    keypair: SigningKeypair,
    *,
    kid: str,
) -> dict[str, Any]:
    """Sign an envelope pqc-hybrid-v1 with a hybrid key; return a signed copy.

    ``envelope_signature`` is ``{kid, alg: "pqc-hybrid-v1", pq_kid,
    sig: "pqc-hybrid-v1.<ed25519 b64url>.<ml-dsa-65 b64url>"}``: Ed25519 and
    ML-DSA-65 over the same canonical bytes as before, and the gateway requires
    both to verify. The advertised `kid` must resolve at RRF `/v2/keys/<kid>`
    (with both public keys). `robot-md register` binds the robot's own `pq_kid`
    as an `operator-envelope` authority, so it resolves once registered; a
    separate operator key file (`load_operator_key` / `--operator-key`) keeps
    envelope signing off the robot's keystore.
    """
    out = dict(envelope)
    out.pop("envelope_signature", None)
    pre = canonical_json(out, exclude="envelope_signature")
    out["envelope_signature"] = {
        "kid": kid,
        "alg": PQC_HYBRID_ALG,
        "pq_kid": keypair.pq_kid,
        "sig": hybrid_sign(keypair, pre),
    }
    return out


def load_operator_key(path: Path) -> SigningKeypair | ed25519.Ed25519PrivateKey:
    """An operator signing key: a hybrid JSON key file (keystore shape, or
    `robot-md-gateway keygen` output), or an Ed25519 PEM (classical only)."""
    raw = Path(path).read_bytes()
    if raw.lstrip().startswith(b"{"):
        return load_key_file(Path(path))
    return load_operator_ed25519(Path(path))


def load_operator_ed25519(pem_path: Path) -> ed25519.Ed25519PrivateKey:
    """Load an operator Ed25519 private key from a PEM file.

    Raises ValueError if the PEM is not an Ed25519 key.
    """
    key = serialization.load_pem_private_key(pem_path.read_bytes(), password=None)
    if not isinstance(key, ed25519.Ed25519PrivateKey):
        raise ValueError(
            f"{pem_path}: operator key must be an Ed25519 private key (got {type(key).__name__})"
        )
    return key


def load_bearer_for_tier(yaml_path: Path, tier: str) -> str:
    """Load the first bearer token matching `tier` from a gateway bearers.yaml.

    Accepts both legacy list-of-entries shape and v0.5.0a1+ dict shape with
    a top-level `bearers:` key (mirrors gateway `BearerStore.from_yaml`).
    """
    if not yaml_path.exists():
        raise FileNotFoundError(f"bearers file not found: {yaml_path}")
    data = yaml.safe_load(yaml_path.read_text())
    if isinstance(data, dict):
        rows = data.get("bearers") or []
    elif isinstance(data, list):
        rows = data
    else:
        raise ValueError(
            f"{yaml_path}: top-level must be a list (legacy) or dict with 'bearers' key"
        )
    for row in rows:
        if row.get("tier") == tier:
            return str(row["token"])
    raise LookupError(f"no bearer entry with tier {tier!r} in {yaml_path}")


def invoke_envelope(
    *,
    envelope: dict[str, Any],
    gateway_url: str,
    bearer: str,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """POST a (signed or unsigned) envelope to `<gateway_url>/v1/invoke`.

    Returns the parsed JSON response body on 2xx. On 4xx/5xx raises
    RuntimeError with the status code and response body included.
    """
    url = gateway_url.rstrip("/") + "/v1/invoke"
    body = json.dumps(envelope).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {bearer}",
            "Content-Type": "application/json",
        },
    )
    try:
        with _opener().open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body_text = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"gateway returned {e.code}: {body_text}") from e


def fetch_last_audit_entry(
    *,
    gateway_url: str,
    bearer: str,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """GET `<gateway_url>/v1/audit/last`, return parsed JSON body."""
    url = gateway_url.rstrip("/") + "/v1/audit/last"
    req = urllib.request.Request(
        url,
        method="GET",
        headers={"Authorization": f"Bearer {bearer}"},
    )
    try:
        with _opener().open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body_text = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"gateway returned {e.code}: {body_text}") from e
