"""Tests for `robot-md actuator revoke` and `robot-md actuator transfer`."""

from __future__ import annotations

import base64
import json

from typer.testing import CliRunner

from robot_md.__main__ import app

runner = CliRunner()


class _DummyKp:
    pq_kid = "publisher-alice"
    pq_signing_pub = b"PUB"
    pq_signing_sec = b"SEC"
    ed25519_pub = b"EPUB"
    ed25519_sec = b"ESEC"


def _record_rpn(monkeypatch, tmp_path, package_name: str, rpn: str):
    monkeypatch.setenv("HOME", str(tmp_path))
    p = tmp_path / ".robot-md" / "published" / f"{package_name}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"rpn": rpn, "record_url": "x"}))


def test_revoke_calls_rrf(monkeypatch, tmp_path):
    captured = {}

    def _fake(rpn, *, signed_body, timeout=10.0):
        captured["rpn"] = rpn
        captured["body"] = signed_body
        return {"rpn": rpn, "status": "revoked"}

    monkeypatch.setattr("robot_md.rrf_packages.revoke_package", _fake)
    monkeypatch.setattr("robot_md.publisher_key.load_or_mint_publisher_key", lambda u: _DummyKp())
    monkeypatch.setattr(
        "robot_md.actuator._sign",
        lambda fields, kp: {**fields, "sig": {"ml_dsa": "FAKE", "ed25519": "FAKE"}},
    )
    res = runner.invoke(
        app,
        [
            "actuator",
            "revoke",
            "RPN-000000000007",
            "--reason",
            "abandoned",
            "--github-user",
            "alice",
        ],
        env={"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "200"},
    )
    assert res.exit_code == 0, res.output
    assert captured["rpn"] == "RPN-000000000007"
    assert captured["body"]["reason"] == "abandoned"
    assert captured["body"]["rpn"] == "RPN-000000000007"
    assert captured["body"]["action"] == "revoke"
    assert "sig" in captured["body"]


def test_revoke_rejects_malformed_rpn(monkeypatch, tmp_path):
    monkeypatch.setattr("robot_md.publisher_key.load_or_mint_publisher_key", lambda u: _DummyKp())
    res = runner.invoke(
        app,
        ["actuator", "revoke", "garbage", "--reason", "test", "--github-user", "alice"],
        env={"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "200"},
    )
    assert res.exit_code != 0
    assert "RPN" in res.output or "malformed" in res.output.lower()


def test_revoke_requires_reason(monkeypatch, tmp_path):
    res = runner.invoke(
        app,
        ["actuator", "revoke", "RPN-000000000007", "--github-user", "alice"],
        env={"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "200"},
    )
    assert res.exit_code != 0
    assert "reason" in res.output.lower()


_ENV = {"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "200"}


def _fake_sign(monkeypatch):
    monkeypatch.setattr(
        "robot_md.actuator._sign",
        lambda fields, kp: {
            **fields,
            "sig": {"ml_dsa": "FAKE", "ed25519": "FAKE", "kid": kp.pq_kid},
        },
    )


class _NewOwnerKp(_DummyKp):
    pq_kid = "publisher-bob"
    pq_signing_pub = b"NEWPUB"
    ed25519_pub = b"NEWEPUB"


def test_signed_bodies_bind_rpn_and_action(monkeypatch):
    from robot_md.actuator import _build_revoke_body, _build_version_body

    _fake_sign(monkeypatch)
    v = _build_version_body("RPN-000000000007", "1.2.0", _DummyKp())
    r = _build_revoke_body("RPN-000000000007", "bad release", _DummyKp())
    assert (v["rpn"], v["action"], v["version"]) == ("RPN-000000000007", "version", "1.2.0")
    assert (r["rpn"], r["action"], r["reason"]) == ("RPN-000000000007", "revoke", "bad release")


def test_transfer_is_co_signed_by_both_owners(monkeypatch, tmp_path):
    captured = {}

    def _fake(rpn, *, signed_body, timeout=10.0):
        captured["rpn"] = rpn
        captured["body"] = signed_body
        return {"rpn": rpn}

    _fake_sign(monkeypatch)
    monkeypatch.setattr("robot_md.rrf_packages.transfer_package", _fake)

    # Step 1: the new owner signs an acceptance with their own key.
    monkeypatch.setattr(
        "robot_md.publisher_key.load_or_mint_publisher_key", lambda u: _NewOwnerKp()
    )
    accept = tmp_path / "accept.json"
    res = runner.invoke(
        app,
        [
            "actuator",
            "transfer-accept",
            "RPN-000000000007",
            "--out",
            str(accept),
            "--github-user",
            "bob",
        ],
        env=_ENV,
    )
    assert res.exit_code == 0, res.output

    # Step 2: the current owner co-signs and sends both halves.
    monkeypatch.setattr("robot_md.publisher_key.load_or_mint_publisher_key", lambda u: _DummyKp())
    res = runner.invoke(
        app,
        [
            "actuator",
            "transfer",
            "RPN-000000000007",
            "--accept",
            str(accept),
            "--github-user",
            "alice",
        ],
        env=_ENV,
    )
    assert res.exit_code == 0, res.output
    old, new = captured["body"]["by_old_key"], captured["body"]["by_new_key"]
    assert captured["rpn"] == "RPN-000000000007"
    for k in ("rpn", "action", "new_pq_signing_pub", "new_pq_kid", "new_ed25519_pub"):
        assert old[k] == new[k], k
    assert old["action"] == "transfer"
    assert new["new_pq_kid"] == "publisher-bob"
    assert new["new_ed25519_pub"] == base64.b64encode(b"NEWEPUB").decode()
    assert old["sig"]["kid"] == "publisher-alice"
    assert new["sig"]["kid"] == "publisher-bob"


def test_transfer_refuses_an_acceptance_for_another_package(monkeypatch, tmp_path):
    _fake_sign(monkeypatch)
    monkeypatch.setattr(
        "robot_md.publisher_key.load_or_mint_publisher_key", lambda u: _NewOwnerKp()
    )
    accept = tmp_path / "accept.json"
    runner.invoke(
        app,
        [
            "actuator",
            "transfer-accept",
            "RPN-000000000008",
            "--out",
            str(accept),
            "--github-user",
            "bob",
        ],
        env=_ENV,
    )
    res = runner.invoke(
        app,
        [
            "actuator",
            "transfer",
            "RPN-000000000007",
            "--accept",
            str(accept),
            "--github-user",
            "alice",
        ],
        env=_ENV,
    )
    assert res.exit_code != 0
    assert "RPN-000000000008" in res.output


def test_transfer_requires_an_acceptance(monkeypatch, tmp_path):
    res = runner.invoke(
        app,
        ["actuator", "transfer", "RPN-000000000007", "--github-user", "alice"],
        env=_ENV,
    )
    assert res.exit_code != 0


def test_revoke_propagates_rrf_404(monkeypatch, tmp_path):
    from robot_md.rrf_packages import PackageNotFoundError

    def _fake(*a, **kw):
        raise PackageNotFoundError("not found")

    monkeypatch.setattr("robot_md.rrf_packages.revoke_package", _fake)
    monkeypatch.setattr("robot_md.publisher_key.load_or_mint_publisher_key", lambda u: _DummyKp())
    monkeypatch.setattr(
        "robot_md.actuator._sign",
        lambda fields, kp: {**fields, "sig": {"ml_dsa": "FAKE", "ed25519": "FAKE"}},
    )
    res = runner.invoke(
        app,
        ["actuator", "revoke", "RPN-000000000099", "--reason", "x", "--github-user", "alice"],
        env={"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "200"},
    )
    assert res.exit_code != 0
    assert (
        "not found" in res.output.lower()
        or "404" in res.output.lower()
        or "no package" in res.output.lower()
    )
