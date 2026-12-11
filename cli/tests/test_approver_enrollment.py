"""Approver key purpose and storage, the enrollment payload, `robot-md approver
add --from-qr`, and the HiTL slots new manifests are scaffolded with.

Every key here is generated for the test and thrown away.
"""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
from pathlib import Path

import jsonschema
import pytest
from typer.testing import CliRunner

from robot_md.__main__ import app
from robot_md.approval import (
    ENROLLMENT_SCHEMA,
    add_approver_to_manifest_text,
    approver_fingerprint,
    decode_enrollment,
    ed25519_jwk_thumbprint,
    enrollment_payload,
    entry_from_enrollment,
    format_fingerprint,
    manifest_entry,
)
from robot_md.manifest_sig import strip_footer
from robot_md.parser import parse_text
from robot_md.signing import generate_keypair
from robot_md.validate import validate

runner = CliRunner()
REPO = Path(__file__).resolve().parents[2]

MANIFEST = """---
rcan_version: "3.0"
metadata:
  robot_name: bench  # the bench arm
physics:
  type: arm
  dof: 6
drivers:
  - id: bus
    protocol: feetech
safety:
  estop:
    software: true
    response_ms: 200
  hitl_gates:
    - scope: destructive
      require_auth: true
---

# bench

## Identity

A test arm.

## What bench Can Do

Nothing.

## Safety Gates

Hardwired E-stop at the bench.
"""


def _schema() -> dict:
    return json.loads((REPO / "schema/v1/robot.schema.json").read_text())


def _errors(fm: dict) -> list[str]:
    v = jsonschema.Draft202012Validator(_schema())
    return [e.message for e in v.iter_errors(fm)]


def _base_fm(**safety_extra) -> dict:
    return {
        "rcan_version": "3.0",
        "metadata": {"robot_name": "bench"},
        "physics": {"type": "arm", "dof": 6},
        "drivers": [{"id": "bus", "protocol": "feetech"}],
        "safety": {"estop": {"software": True, "response_ms": 200}, **safety_extra},
    }


def _old_entry(kp=None) -> dict:
    kp = kp or generate_keypair()
    return {
        "principal_id": "alice",
        "ed25519_pub": base64.b64encode(kp.ed25519_pub).decode(),
        "pq_pub_sha256": hashlib.sha256(kp.ml_dsa.public_key_bytes).hexdigest(),
    }


def _phone_payload(kp=None, **over) -> dict:
    kp = kp or generate_keypair()
    p = enrollment_payload(
        "phone-approver",
        kp,
        device_label="test phone",
        key_storage="keychain-biometric-current-set",
    )
    p.update(over)
    return p


# --- schema ----------------------------------------------------------------------


def test_schema_copies_match():
    for name in ("robot.schema.json", "hitl-approver-enrollment.schema.json"):
        canon = (REPO / "schema/v1" / name).read_bytes()
        assert (REPO / "cli/src/robot_md/schemas/v1" / name).read_bytes() == canon, name
        assert (REPO / "site/schema/v1" / name).read_bytes() == canon, name


def test_both_schemas_are_valid_draft_2020_12():
    jsonschema.Draft202012Validator.check_schema(_schema())
    jsonschema.Draft202012Validator.check_schema(
        json.loads((REPO / "schema/v1/hitl-approver-enrollment.schema.json").read_text())
    )


def test_an_old_approver_entry_is_still_valid():
    assert _errors(_base_fm(hitl_approvers=[_old_entry()])) == []


def test_an_entry_with_purpose_storage_and_label_is_valid():
    e = {
        **_old_entry(),
        "purpose": "hitl_approver",
        "key_storage": "keychain-biometric-current-set",
        "device_label": "test phone",
    }
    assert _errors(_base_fm(hitl_approvers=[e])) == []
    assert _errors(_base_fm(hitl_approvers=[])) == []


@pytest.mark.parametrize(
    "bad",
    [
        {"purpose": "manifest_signing"},
        {"key_storage": "Secure Enclave"},
        {"device_label": ""},
        {"ed25519_pub": "not-a-key"},
        {"pq_pub_sha256": "abc"},
    ],
)
def test_a_malformed_approver_entry_is_refused(bad):
    assert _errors(_base_fm(hitl_approvers=[{**_old_entry(), **bad}]))


def test_an_entry_missing_a_pinned_key_is_refused():
    e = _old_entry()
    del e["pq_pub_sha256"]
    assert _errors(_base_fm(hitl_approvers=[e]))


def test_estop_device_ids():
    fm = _base_fm()
    fm["safety"]["estop"]["devices"] = [{"id": "estop-1", "location": "bench left"}]
    assert _errors(fm) == []
    fm["safety"]["estop"]["devices"] = [{"label": "no id"}]
    assert _errors(fm)
    fm["safety"]["estop"]["devices"] = [{"id": "has space"}]
    assert _errors(fm)


def test_rcan_hardware_safety_physical_estop_keeps_its_boolean_meaning():
    """RCAN rcan-config / Protocol 66 declare hardware_safety.physical_estop as a
    boolean. robot-md must not give that path a second, incompatible type."""
    import json as _json
    from importlib.resources import files

    schema = _json.loads(files("robot_md").joinpath("schemas/v1/robot.schema.json").read_text())
    assert "hardware_safety" not in schema["properties"]
    fm = _base_fm()
    fm["hardware_safety"] = {"physical_estop": True}
    assert _errors(fm) == []


@pytest.mark.parametrize(
    "value",
    [
        "software",
        "keychain-biometric-current-set",
        "secure-enclave",
        "tpm",
        "hsm",
        "hardware-token",
        "x-vendor-vault",
    ],
)
def test_key_storage_takes_the_rcan_vocabulary(value):
    e = {**_old_entry(), "key_storage": value}
    assert _errors(_base_fm(hitl_approvers=[e])) == []


@pytest.mark.parametrize("value", ["software-file", "keychain", "x-", "X-Vendor"])
def test_key_storage_outside_the_rcan_vocabulary_is_refused(value):
    e = {**_old_entry(), "key_storage": value}
    assert _errors(_base_fm(hitl_approvers=[e]))
    with pytest.raises(ValueError):
        entry_from_enrollment(_phone_payload(key_storage=value))


def test_a_repeated_estop_device_id_fails_validation():
    text = MANIFEST.replace(
        "    response_ms: 200\n",
        "    response_ms: 200\n    devices:\n      - id: estop-1\n      - id: estop-1\n",
    )
    result = validate(parse_text(text))
    assert result.code != 0 and any("repeated" in e for e in result.errors)


def test_a_principal_listed_twice_is_a_warning():
    e1, e2 = _old_entry(), _old_entry()
    listed = "".join(
        f"    - principal_id: {e['principal_id']}\n"
        f"      ed25519_pub: {e['ed25519_pub']}\n"
        f"      pq_pub_sha256: {e['pq_pub_sha256']}\n"
        for e in (e1, e2)
    )
    text = MANIFEST.replace("---\n\n# bench", "  hitl_approvers:\n" + listed + "---\n\n# bench")
    result = validate(parse_text(text))
    assert result.code == 0, result.errors
    assert any("principal_id 'alice' more than once" in w for w in result.warnings)


# --- the gateway reads both shapes -----------------------------------------------


def test_the_gateway_reads_old_and_new_entries():
    authorize = pytest.importorskip("robot_md_gateway.cert.authorize")
    kp_old, kp_new = generate_keypair(), generate_keypair()
    old = _old_entry(kp_old)
    new, _ = entry_from_enrollment(_phone_payload(kp_new))
    approvers = authorize.approvers_from_manifest({"hitl_approvers": [old, new]})
    assert [a.principal_id for a in approvers] == ["alice", "phone-approver"]
    assert approvers[1].ed25519_pub == kp_new.ed25519_pub
    assert approvers[1].pq_pub_sha256 == hashlib.sha256(kp_new.ml_dsa.public_key_bytes).hexdigest()


# --- the enrollment payload ------------------------------------------------------


def test_payload_round_trip():
    kp = generate_keypair()
    payload = _phone_payload(kp)
    assert payload["schema"] == ENROLLMENT_SCHEMA
    entry, fp = entry_from_enrollment(decode_enrollment(json.dumps(payload)))
    assert entry == {
        **manifest_entry("phone-approver", kp),
        "key_storage": "keychain-biometric-current-set",
        "device_label": "test phone",
    }
    assert fp == approver_fingerprint(kp.ed25519_pub, entry["pq_pub_sha256"])
    assert (
        fp
        == hashlib.sha256(
            kp.ed25519_pub + hashlib.sha256(kp.ml_dsa.public_key_bytes).digest()
        ).hexdigest()
    )
    assert len(format_fingerprint(fp).split()) == 16


def test_payload_as_base64url_json():
    payload = _phone_payload()
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    assert decode_enrollment(encoded) == payload


def test_payload_with_the_full_ml_dsa_key():
    kp = generate_keypair()
    payload = _phone_payload(kp)
    del payload["pq_pub_sha256"]
    payload["pq_pub"] = base64.b64encode(kp.ml_dsa.public_key_bytes).decode()
    entry, _ = entry_from_enrollment(payload)
    assert entry["pq_pub_sha256"] == hashlib.sha256(kp.ml_dsa.public_key_bytes).hexdigest()


def test_payload_whose_full_key_and_hash_disagree_is_refused():
    kp = generate_keypair()
    payload = _phone_payload(kp)
    payload["pq_pub"] = base64.b64encode(generate_keypair().ml_dsa.public_key_bytes).decode()
    with pytest.raises(ValueError, match="does not match pq_pub"):
        entry_from_enrollment(payload)


def test_payload_with_a_wrong_fingerprint_is_refused():
    payload = _phone_payload()
    fp = payload["fingerprint"]
    payload["fingerprint"] = ("0" if fp[0] != "0" else "1") + fp[1:]
    with pytest.raises(ValueError, match="fingerprint does not match"):
        entry_from_enrollment(payload)


def test_payload_with_a_swapped_key_is_refused():
    payload = _phone_payload()
    payload["ed25519_pub"] = base64.b64encode(generate_keypair().ed25519_pub).decode()
    with pytest.raises(ValueError, match="fingerprint does not match"):
        entry_from_enrollment(payload)


@pytest.mark.parametrize(
    "change",
    [
        {"schema": "something-else/9"},
        {"purpose": "manifest_signing"},
        {"key_storage": None},
        {"device_label": None},
        {"pq_pub_sha256": None},
        {"pq_kid": "00000000"},
    ],
)
def test_malformed_payloads_are_refused(change):
    payload = _phone_payload()
    for k, v in change.items():
        if v is None:
            payload.pop(k)
        else:
            payload[k] = v
    with pytest.raises(ValueError):
        entry_from_enrollment(payload)


def test_decode_refuses_garbage():
    for text in ("", "   ", "not json at all!", "[1, 2]"):
        with pytest.raises(ValueError):
            decode_enrollment(text)


def test_principal_defaults_to_the_rfc7638_thumbprint():
    # RFC 8037 appendix A.3: the Ed25519 example key and its thumbprint.
    x = "11qYAYKxCrfVS_7TyWQHOg7hcvPapiMlrwIaaPcHURo"
    pub = base64.urlsafe_b64decode(x + "=")
    assert ed25519_jwk_thumbprint(pub) == "kPrK_qmxVWaYVA9wwBF6Iuo3vVzz7TxHCTwXBygrS4k"
    payload = _phone_payload()
    payload.pop("principal_id")
    entry, _ = entry_from_enrollment(payload)
    assert entry["principal_id"] == ed25519_jwk_thumbprint(base64.b64decode(payload["ed25519_pub"]))


# --- writing into ROBOT.md ---------------------------------------------------------


def test_add_keeps_comments_and_drops_the_stale_signature():
    entry, _ = entry_from_enrollment(_phone_payload())
    signed = MANIFEST + "\n<!-- ROBOT-MD-SIG v=2 kid=op-1 sig=AAAA -->\n"
    out = add_approver_to_manifest_text(signed, entry)
    assert "ROBOT-MD-SIG" not in out
    assert "# the bench arm" in out
    fm = parse_text(out).frontmatter
    assert fm["safety"]["hitl_approvers"] == [entry]
    assert fm["safety"]["hitl_gates"] == [{"scope": "destructive", "require_auth": True}]
    assert out.endswith("Hardwired E-stop at the bench.\n")


def test_add_into_an_empty_flow_list_writes_block_style():
    text = MANIFEST.replace("  hitl_gates:", "  hitl_approvers: []\n  hitl_gates:")
    entry, _ = entry_from_enrollment(_phone_payload())
    out = add_approver_to_manifest_text(text, entry)
    assert "hitl_approvers:\n    - principal_id: phone-approver" in out


def test_add_refuses_a_key_already_listed_and_a_principal_without_replace():
    kp = generate_keypair()
    entry, _ = entry_from_enrollment(_phone_payload(kp))
    once = add_approver_to_manifest_text(MANIFEST, entry)
    with pytest.raises(ValueError, match="already enrolled as"):
        add_approver_to_manifest_text(once, {**entry, "principal_id": "someone-else"})
    other, _ = entry_from_enrollment(_phone_payload())
    with pytest.raises(ValueError, match="--replace"):
        add_approver_to_manifest_text(once, other)
    swapped = add_approver_to_manifest_text(once, other, replace=True)
    assert parse_text(swapped).frontmatter["safety"]["hitl_approvers"] == [other]


def _write_payload(tmp_path, payload) -> Path:
    p = tmp_path / "qr.txt"
    p.write_text(json.dumps(payload))
    return p


def test_cli_add_asks_and_writes_nothing_on_no(tmp_path):
    manifest = tmp_path / "ROBOT.md"
    manifest.write_text(MANIFEST)
    qr = _write_payload(tmp_path, _phone_payload())
    res = runner.invoke(app, ["approver", "add", str(manifest), "--from-qr", str(qr)], input="n\n")
    assert res.exit_code != 0
    assert "fingerprint" in res.output and manifest.read_text() == MANIFEST


def test_cli_add_from_stdin(tmp_path):
    manifest = tmp_path / "ROBOT.md"
    manifest.write_text(MANIFEST)
    payload = _phone_payload()
    res = runner.invoke(
        app,
        ["approver", "add", str(manifest), "--from-qr", "-", "--yes"],
        input=json.dumps(payload),
    )
    assert res.exit_code == 0, res.output
    assert "re-sign" in res.output
    fm = parse_text(manifest.read_text()).frontmatter
    assert fm["safety"]["hitl_approvers"][0]["device_label"] == "test phone"
    assert validate(parse_text(manifest.read_text())).code == 0


def test_cli_add_from_stdin_without_yes_only_shows_the_fingerprint(tmp_path):
    manifest = tmp_path / "ROBOT.md"
    manifest.write_text(MANIFEST)
    payload = _phone_payload()
    res = runner.invoke(
        app, ["approver", "add", str(manifest), "--from-qr", "-"], input=json.dumps(payload)
    )
    assert res.exit_code != 0
    assert format_fingerprint(payload["fingerprint"]) in res.output
    assert manifest.read_text() == MANIFEST


def test_cli_add_refuses_a_tampered_payload(tmp_path):
    manifest = tmp_path / "ROBOT.md"
    manifest.write_text(MANIFEST)
    payload = _phone_payload()
    payload["ed25519_pub"] = base64.b64encode(generate_keypair().ed25519_pub).decode()
    qr = _write_payload(tmp_path, payload)
    res = runner.invoke(app, ["approver", "add", str(manifest), "--from-qr", str(qr), "--yes"])
    assert res.exit_code != 0 and "fingerprint does not match" in res.output
    assert manifest.read_text() == MANIFEST


def test_show_enrollment_round_trips_through_add(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    key = tmp_path / "backup.approver.json"
    res = runner.invoke(app, ["approver", "init", "--principal", "backup", "--out", str(key)])
    assert res.exit_code == 0, res.output
    assert "fingerprint:" in res.output
    assert "purpose: hitl_approver" in res.stdout and "key_storage: software" in res.stdout
    shown = runner.invoke(
        app, ["approver", "show", str(key), "--enrollment", "--device-label", "drawer laptop"]
    )
    assert shown.exit_code == 0, shown.output
    payload = json.loads(shown.stdout)
    assert "sec" not in shown.stdout and payload["key_storage"] == "software"
    manifest = tmp_path / "ROBOT.md"
    manifest.write_text(MANIFEST)
    qr = _write_payload(tmp_path, payload)
    res = runner.invoke(app, ["approver", "add", str(manifest), "--from-qr", str(qr), "--yes"])
    assert res.exit_code == 0, res.output
    fp = format_fingerprint(payload["fingerprint"])
    assert fp in res.output
    entry = parse_text(manifest.read_text()).frontmatter["safety"]["hitl_approvers"][0]
    assert entry["principal_id"] == "backup" and entry["device_label"] == "drawer laptop"


# --- scaffolds -----------------------------------------------------------------------


def _scaffold(preset_name: str) -> dict:
    from robot_md.autodetect import Scan
    from robot_md.init import load_presets, merge_preset_into_draft

    preset = next(p for p in load_presets() if p.name == preset_name)
    return merge_preset_into_draft(preset, "bench", Scan())


def test_a_moving_robot_scaffold_carries_approvers_and_an_estop_id():
    fm = _scaffold("so_arm101")
    assert fm["safety"]["hitl_approvers"] == []
    stops = fm["safety"]["estop"]["devices"]
    assert [s["id"] for s in stops] == ["estop-1"]
    assert _errors(fm) == []


def test_a_sensor_only_scaffold_has_approvers_but_no_estop():
    fm = _scaffold("minimal")
    assert fm["safety"]["hitl_approvers"] == []
    assert "hardware_safety" not in fm and "devices" not in fm["safety"].get("estop", {})
    assert _errors(fm) == []


def test_scaffold_keeps_what_the_preset_declares(monkeypatch):
    from robot_md.init import _ensure_hitl_scaffold

    entry = _old_entry()
    fm = {
        "physics": {"dof": 6},
        "safety": {
            "hitl_approvers": [entry],
            "estop": {"software": True, "response_ms": 100, "devices": [{"id": "red-mushroom"}]},
        },
    }
    _ensure_hitl_scaffold(fm)
    assert fm["safety"]["hitl_approvers"] == [entry]
    assert fm["safety"]["estop"]["devices"] == [{"id": "red-mushroom"}]
    assert fm["safety"]["estop"]["response_ms"] == 100


def test_autodetect_draft_carries_the_slots_and_validates():
    from robot_md.autodetect import Device, Scan, emit_draft

    # A described device only: nothing here opens a port.
    bus = Device(role="servo-bus", driver_id="bus", protocol="feetech", label="test bus")
    fm = parse_text(emit_draft(Scan(devices=[bus]))).frontmatter
    assert fm["safety"]["hitl_approvers"] == []
    assert fm["safety"]["estop"]["devices"][0]["id"] == "estop-1"
    assert _errors(fm) == []
    bare = parse_text(emit_draft(Scan())).frontmatter
    assert bare["safety"]["hitl_approvers"] == [] and "devices" not in bare["safety"]["estop"]


# --- end to end: enroll, re-sign, approve through a real in-process gateway ---------


def test_enrolled_phone_key_approves_through_a_gateway(tmp_path, monkeypatch):
    pytest.importorskip("robot_md_gateway.cert.authorize")
    import socket

    import uvicorn
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from robot_md_gateway.actuator import NoOpActuator
    from robot_md_gateway.cert.policy import ToolAllowlist
    from robot_md_gateway.receiver import make_app

    from robot_md.approval import save_approver

    monkeypatch.setenv("HOME", str(tmp_path))
    # The "phone": a throwaway key that never leaves this test.
    kp = generate_keypair()
    phone_key = save_approver(tmp_path / "phone.approver.json", "phone-approver", kp)
    payload = _phone_payload(kp)

    manifest = tmp_path / "ROBOT.md"
    manifest.write_text(
        "---\nmetadata:\n  robot_name: bench\n  manufacturer: acme\n  model: arm\n"
        "  rrn: RRN-000000000099\n"
        "safety:\n  hitl_gates:\n    - scope: destructive\n      require_auth: true\n"
        "  hitl_approvers: []\n---\n# bench\n"
    )
    qr = _write_payload(tmp_path, payload)
    res = runner.invoke(app, ["approver", "add", str(manifest), "--from-qr", str(qr), "--yes"])
    assert res.exit_code == 0, res.output

    op = Ed25519PrivateKey.generate()
    (tmp_path / "op.pem").write_bytes(
        op.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    pub = op.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    res = runner.invoke(
        app,
        [
            "sign-manifest",
            str(manifest),
            "--operator-key",
            str(tmp_path / "op.pem"),
            "--kid",
            "op-1",
            "--classical",
        ],
    )
    assert res.exit_code == 0, res.output
    assert strip_footer(manifest.read_text()) != manifest.read_text()

    class _Resolver:
        def resolve_public_key_pem(self, kid):
            return pub if kid == "op-1" else None

    gw = make_app(
        resolver=_Resolver(),
        actuator=NoOpActuator(),
        actuator_config={},
        tool_allowlist=ToolAllowlist(allowed_tools=("arm.home",)),
        bearer_tiers={"tok": "actuate"},
        hitl_from_manifest=True,
        hitl_require_authorize=True,
    )
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(gw, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        url = f"http://127.0.0.1:{port}"
        held = tmp_path / "held.json"
        res = runner.invoke(
            app,
            [
                "invoke",
                str(manifest),
                "--tool",
                "arm.home",
                "--scope",
                "MANIPULATE",
                "--hold",
                str(held),
            ],
        )
        assert res.exit_code == 0, res.output
        res = runner.invoke(
            app, ["authorize", str(held), "--approver-key", str(phone_key), "--yes"]
        )
        assert res.exit_code == 0, res.output
        auth = tmp_path / "held.json.authorize.json"
        sent = runner.invoke(
            app,
            [
                "invoke",
                str(manifest),
                "--no-sign",
                "--gateway",
                url,
                "--bearer",
                "tok",
                "--envelope",
                str(held),
                "--authorization",
                str(auth),
            ],
        )
        assert sent.exit_code == 0, sent.output

        # A key that was never enrolled cannot approve.
        stranger = save_approver(
            tmp_path / "stranger.approver.json", "phone-approver", generate_keypair()
        )
        held2 = tmp_path / "held2.json"
        runner.invoke(
            app,
            [
                "invoke",
                str(manifest),
                "--tool",
                "arm.home",
                "--scope",
                "MANIPULATE",
                "--hold",
                str(held2),
            ],
        )
        runner.invoke(app, ["authorize", str(held2), "--approver-key", str(stranger), "--yes"])
        refused = runner.invoke(
            app,
            [
                "invoke",
                str(manifest),
                "--no-sign",
                "--gateway",
                url,
                "--bearer",
                "tok",
                "--envelope",
                str(held2),
                "--authorization",
                str(held2) + ".authorize.json",
            ],
        )
        assert refused.exit_code != 0
    finally:
        server.should_exit = True
        thread.join(timeout=5)


# --- shared vectors (robot-gate's pairing uses the same file) ------------------------

_ENROLL_VECTORS_PATH = Path(__file__).parent / "vectors" / "approver-enrollment-v0.1.json"
_ENROLL_VECTORS = json.loads(_ENROLL_VECTORS_PATH.read_text(encoding="utf-8"))


def test_enrollment_vectors_fingerprint_and_thumbprint():
    from robot_md.approval import approver_fingerprint, ed25519_jwk_thumbprint

    keys = _ENROLL_VECTORS["keys"]
    ed = base64.b64decode(keys["ed25519_pub_base64"])
    assert approver_fingerprint(ed, keys["pq_pub_sha256"]) == _ENROLL_VECTORS["fingerprint"]["hex"]
    fp = _ENROLL_VECTORS["fingerprint"]
    assert format_fingerprint(fp["hex"]) == fp["display"]
    assert ed25519_jwk_thumbprint(ed) == _ENROLL_VECTORS["ed25519_jwk_thumbprint"]["value"]


@pytest.mark.parametrize("case", _ENROLL_VECTORS["accepted"], ids=lambda c: c["name"])
def test_enrollment_vectors_accepted(case):
    entry, fp = entry_from_enrollment(case["payload"])
    assert entry == case["expect_entry"] and fp == _ENROLL_VECTORS["fingerprint"]["hex"]


@pytest.mark.parametrize("case", _ENROLL_VECTORS["refused"], ids=lambda c: c["name"])
def test_enrollment_vectors_refused(case):
    with pytest.raises(ValueError):
        entry_from_enrollment(case["payload"])
