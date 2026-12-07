"""HiTL approvals end to end: approver key -> held INVOKE -> AUTHORIZE -> a real
robot-md-gateway that requires a signed AUTHORIZE (robot-md-gateway#48)."""

from __future__ import annotations

import json
import os
import socket
import stat
import threading
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from robot_md.__main__ import app

gateway_authorize = pytest.importorskip(
    "robot_md_gateway.cert.authorize", reason="robot-md-gateway with signed HiTL approvals"
)

runner = CliRunner()


def _operator_pem(path: Path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    priv = Ed25519PrivateKey.generate()
    path.write_bytes(
        priv.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return priv.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )


def test_approver_init_writes_a_private_key_and_will_not_replace_it(tmp_path):
    key = tmp_path / "craig.approver.json"
    res = runner.invoke(app, ["approver", "init", "--principal", "craig", "--out", str(key)])
    assert res.exit_code == 0, res.output
    assert stat.S_IMODE(os.stat(key).st_mode) == 0o600
    assert "hitl_approvers:" in res.stdout and "principal_id: craig" in res.stdout
    again = runner.invoke(app, ["approver", "init", "--principal", "craig", "--out", str(key)])
    assert again.exit_code != 0 and "already exists" in again.output
    shown = runner.invoke(app, ["approver", "show", str(key)])
    assert shown.exit_code == 0 and shown.stdout == res.stdout


def test_approver_init_refuses_a_path_like_principal(tmp_path):
    res = runner.invoke(
        app, ["approver", "init", "--principal", "../x", "--out", str(tmp_path / "k.json")]
    )
    assert res.exit_code != 0


# --- a real gateway --------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def robot(tmp_path, monkeypatch):
    """A signed ROBOT.md that gates `destructive` behind an approver, and a gateway
    serving it that accepts only a signed AUTHORIZE."""
    import uvicorn
    from robot_md_gateway.actuator import NoOpActuator
    from robot_md_gateway.cert.policy import ToolAllowlist
    from robot_md_gateway.receiver import make_app

    monkeypatch.setenv("HOME", str(tmp_path))
    key = tmp_path / "craig.approver.json"
    res = runner.invoke(app, ["approver", "init", "--principal", "craig", "--out", str(key)])
    assert res.exit_code == 0, res.output
    entry = res.stdout.split("hitl_approvers:\n", 1)[1]
    manifest = tmp_path / "ROBOT.md"
    manifest.write_text(
        "---\nmetadata:\n  robot_name: bench\n  manufacturer: acme\n  model: arm\n"
        "  rrn: RRN-000000000099\n"
        "safety:\n  hitl_gates:\n    - scope: destructive\n      require_auth: true\n"
        "  hitl_approvers:\n" + entry + "---\n# bench\n"
    )
    pub = _operator_pem(tmp_path / "op.pem")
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
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(gw, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield {"manifest": manifest, "key": key, "url": f"http://127.0.0.1:{port}", "dir": tmp_path}
    server.should_exit = True
    thread.join(timeout=5)


def _invoke(robot, *extra):
    return runner.invoke(
        app,
        [
            "invoke",
            str(robot["manifest"]),
            "--no-sign",
            "--gateway",
            robot["url"],
            "--bearer",
            "tok",
            *extra,
        ],
    )


def test_a_gated_motion_needs_the_humans_signed_approval(robot):
    denied = _invoke(robot, "--tool", "arm.home", "--scope", "MANIPULATE")
    assert denied.exit_code != 0
    assert "hitl_required" in denied.output and "invoke-sha256:" in denied.output

    held = robot["dir"] / "held.json"
    res = runner.invoke(
        app,
        [
            "invoke",
            str(robot["manifest"]),
            "--tool",
            "arm.home",
            "--scope",
            "MANIPULATE",
            "--args",
            '{"speed": 0.2}',
            "--hold",
            str(held),
        ],
    )
    assert res.exit_code == 0, res.output
    assert "held, not sent" in res.output and "arm.home" in res.output

    # the person reads it and says no: nothing is signed
    no = runner.invoke(
        app, ["authorize", str(held), "--approver-key", str(robot["key"])], input="n\n"
    )
    assert no.exit_code != 0 and not (robot["dir"] / "held.json.authorize.json").exists()

    yes = runner.invoke(app, ["authorize", str(held), "--approver-key", str(robot["key"]), "--yes"])
    assert yes.exit_code == 0, yes.output
    auth = robot["dir"] / "held.json.authorize.json"
    message = json.loads(auth.read_text())
    assert message["message_type"] == 45 and message["decision"] == "APPROVE"

    sent = _invoke(robot, "--envelope", str(held), "--authorization", str(auth))
    assert sent.exit_code == 0, sent.output

    # the same approval and msg_id again: spent
    again = _invoke(robot, "--envelope", str(held), "--authorization", str(auth))
    assert again.exit_code != 0


def test_an_approval_does_not_cover_a_changed_command(robot):
    held = robot["dir"] / "held.json"
    runner.invoke(
        app,
        [
            "invoke",
            str(robot["manifest"]),
            "--tool",
            "arm.home",
            "--scope",
            "MANIPULATE",
            "--hold",
            str(held),
        ],
    )
    runner.invoke(app, ["authorize", str(held), "--approver-key", str(robot["key"]), "--yes"])
    env = json.loads(held.read_text())
    env["tool_args"] = {"speed": 9}
    held.write_text(json.dumps(env))
    sent = _invoke(
        robot,
        "--envelope",
        str(held),
        "--authorization",
        str(robot["dir"] / "held.json.authorize.json"),
    )
    assert sent.exit_code != 0 and "thought_id" in sent.output


def test_a_reject_is_a_deny(robot):
    held = robot["dir"] / "held.json"
    runner.invoke(
        app,
        [
            "invoke",
            str(robot["manifest"]),
            "--tool",
            "arm.home",
            "--scope",
            "MANIPULATE",
            "--hold",
            str(held),
        ],
    )
    runner.invoke(
        app, ["authorize", str(held), "--approver-key", str(robot["key"]), "--reject", "--yes"]
    )
    sent = _invoke(
        robot,
        "--envelope",
        str(held),
        "--authorization",
        str(robot["dir"] / "held.json.authorize.json"),
    )
    assert sent.exit_code != 0 and "REJECT" in sent.output


def test_hold_and_envelope_flags_are_exclusive(robot):
    res = runner.invoke(
        app,
        [
            "invoke",
            str(robot["manifest"]),
            "--tool",
            "arm.home",
            "--envelope",
            "x.json",
            "--bearer",
            "tok",
        ],
    )
    assert res.exit_code != 0 and "exactly one" in res.output
