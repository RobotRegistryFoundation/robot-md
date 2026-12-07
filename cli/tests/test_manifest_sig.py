"""Tests for robot-md manifest provenance-footer signing (manifest_sig)."""

from __future__ import annotations

import base64

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from robot_md.manifest_sig import (
    _SIG_RE,
    MANIFEST_SIG_CONTEXT,
    signed_manifest_text,
    strip_footer,
    verify_manifest_text,
)

BODY = "---\nmetadata:\n  rrn: RRN-000000000011\n---\n# robot\n\nsome body.\n"


def test_sign_then_verify_roundtrip():
    priv = Ed25519PrivateKey.generate()
    signed = signed_manifest_text(BODY, priv, kid="bob-operator-2026")
    ok, kid = verify_manifest_text(signed, priv.public_key())
    assert ok
    assert kid == "bob-operator-2026"


def test_footer_format_and_signature_length():
    priv = Ed25519PrivateKey.generate()
    signed = signed_manifest_text(BODY, priv, kid="op-2026")
    match = _SIG_RE.search(signed)
    assert match is not None
    assert match.group("kid") == "op-2026"
    # Ed25519 signatures are exactly 64 bytes.
    assert len(base64.b64decode(match.group("sig"))) == 64


def test_signed_preimage_is_context_plus_text_before_footer():
    """The gateway verifies over CONTEXT + `text[: match.start()]`; our sig must match that."""
    priv = Ed25519PrivateKey.generate()
    signed = signed_manifest_text(BODY, priv, kid="op")
    match = _SIG_RE.search(signed)
    assert match.group("v") == "2"
    pre = MANIFEST_SIG_CONTEXT + signed[: match.start()].encode("utf-8")
    # Raises InvalidSignature if our signed pre-image differs from the gateway's.
    priv.public_key().verify(base64.b64decode(match.group("sig")), pre)


def test_resign_is_idempotent_single_footer():
    priv = Ed25519PrivateKey.generate()
    once = signed_manifest_text(BODY, priv, kid="op")
    twice = signed_manifest_text(once, priv, kid="op")
    assert twice.count("ROBOT-MD-SIG") == 1
    ok, _ = verify_manifest_text(twice, priv.public_key())
    assert ok


def test_strip_footer():
    priv = Ed25519PrivateKey.generate()
    signed = signed_manifest_text(BODY, priv, kid="op")
    assert "ROBOT-MD-SIG" not in strip_footer(signed)
    # No-op on an unsigned manifest.
    assert strip_footer(BODY) == BODY


def test_tamper_body_fails_verify():
    priv = Ed25519PrivateKey.generate()
    signed = signed_manifest_text(BODY, priv, kid="op")
    tampered = signed.replace("# robot", "# EVIL", 1)
    ok, reason = verify_manifest_text(tampered, priv.public_key())
    assert not ok
    assert "did not verify" in reason


def test_wrong_key_fails_verify():
    priv = Ed25519PrivateKey.generate()
    signed = signed_manifest_text(BODY, priv, kid="op")
    other_pub = Ed25519PrivateKey.generate().public_key()
    ok, _ = verify_manifest_text(signed, other_pub)
    assert not ok


def test_missing_footer_reason():
    ok, reason = verify_manifest_text(BODY, Ed25519PrivateKey.generate().public_key())
    assert not ok
    assert "no ROBOT-MD-SIG footer" in reason


def test_envelope_signature_does_not_verify_as_manifest_signature():
    """Domain separation: a signature over canonical-JSON envelope bytes, pasted
    into a manifest whose body is those bytes, must not verify."""
    from rcan.audit_bundle import canonical_json

    priv = Ed25519PrivateKey.generate()
    envelope = {"type": "INVOKE", "tool": "read_state", "envelope_signature": None}
    pre = canonical_json(envelope, exclude="envelope_signature")
    env_sig = base64.b64encode(priv.sign(pre)).decode()
    forged = pre.decode("utf-8") + f"\n<!-- ROBOT-MD-SIG v=2 kid=op sig={env_sig} -->\n"
    ok, reason = verify_manifest_text(forged, priv.public_key())
    assert not ok
    assert "did not verify" in reason


def test_legacy_unprefixed_footer_is_rejected_but_replaced_on_resign():
    priv = Ed25519PrivateKey.generate()
    body = BODY.rstrip("\n")
    legacy_sig = base64.b64encode(priv.sign(body.encode("utf-8"))).decode()
    legacy = f"{body}\n<!-- ROBOT-MD-SIG kid=op sig={legacy_sig} -->\n"
    ok, reason = verify_manifest_text(legacy, priv.public_key())
    assert not ok
    assert "legacy" in reason
    resigned = signed_manifest_text(legacy, priv, kid="op")
    assert resigned.count("ROBOT-MD-SIG") == 1
    assert verify_manifest_text(resigned, priv.public_key()) == (True, "op")


# ---- `robot-md sign-manifest` CLI ---------------------------------------------


def _operator_pem(tmp_path):
    from cryptography.hazmat.primitives import serialization

    priv = Ed25519PrivateKey.generate()
    pem = tmp_path / "op.priv.pem"
    pem.write_bytes(
        priv.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return priv, pem


def test_cli_sign_manifest_classical_writes_v2_footer_in_place(tmp_path):
    from typer.testing import CliRunner

    from robot_md.__main__ import app

    priv, pem = _operator_pem(tmp_path)
    manifest = tmp_path / "ROBOT.md"
    manifest.write_text(BODY)
    result = CliRunner().invoke(
        app,
        [
            "sign-manifest",
            str(manifest),
            "--operator-key",
            str(pem),
            "--kid",
            "op-2026",
            "--classical",
        ],
    )
    assert result.exit_code == 0, result.output
    text = manifest.read_text()
    assert "ROBOT-MD-SIG v=2 kid=op-2026" in text
    assert verify_manifest_text(text, priv.public_key()) == (True, "op-2026")
    assert not list(tmp_path.glob(".*sign-tmp"))


def test_cli_sign_manifest_out_leaves_source_untouched(tmp_path):
    from typer.testing import CliRunner

    from robot_md.__main__ import app

    _, pem = _operator_pem(tmp_path)
    manifest = tmp_path / "ROBOT.md"
    manifest.write_text(BODY)
    out = tmp_path / "signed.md"
    result = CliRunner().invoke(
        app,
        [
            "sign-manifest",
            str(manifest),
            "--operator-key",
            str(pem),
            "--kid",
            "op",
            "--out",
            str(out),
            "--classical",
        ],
    )
    assert result.exit_code == 0, result.output
    assert manifest.read_text() == BODY
    assert "ROBOT-MD-SIG v=2" in out.read_text()


def test_cli_sign_manifest_requires_operator_key(tmp_path):
    from typer.testing import CliRunner

    from robot_md.__main__ import app

    manifest = tmp_path / "ROBOT.md"
    manifest.write_text(BODY)
    result = CliRunner().invoke(app, ["sign-manifest", str(manifest), "--kid", "op"])
    assert result.exit_code != 0
    assert manifest.read_text() == BODY
