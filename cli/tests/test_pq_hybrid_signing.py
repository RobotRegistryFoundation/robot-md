"""pqc-hybrid-v1 (ML-DSA-65 + Ed25519) in robot-md: seed-based key files, the
v=3 manifest footer, hybrid INVOKE envelopes, and the cross-repo check that
what this CLI signs verifies in robot-md-gateway under its no-downgrade rule."""

from __future__ import annotations

import base64
import json
import uuid
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey, MLDSA65PublicKey
from typer.testing import CliRunner

from robot_md import signing
from robot_md.manifest_sig import _SIG_RE, signed_manifest_text, verify_manifest_text
from robot_md.signing import (
    generate_keypair,
    hybrid_sign,
    hybrid_verify,
    keypair_from_json,
    load_key_file,
    ml_dsa_json,
)

BODY = "---\nmetadata:\n  rrn: RRN-000000000011\n---\n# robot\n\nsome body.\n"
KID = "bob-manifest-2026"


def _ed_pub(kp):
    return Ed25519PrivateKey.from_private_bytes(kp.ed25519_sec).public_key()


def _key_file(tmp_path: Path, kp, name="op.key.json") -> Path:
    path = tmp_path / name
    path.write_text(
        json.dumps(
            {
                "pq_kid": kp.pq_kid,
                "ml_dsa": ml_dsa_json(kp),
                "ed25519": {
                    "pub": base64.b64encode(kp.ed25519_pub).decode(),
                    "sec": base64.b64encode(kp.ed25519_sec).decode(),
                },
            }
        )
    )
    return path


# ---------------------------------------------------------------- key files


def test_new_keys_carry_a_seed_and_both_backends_agree():
    kp = generate_keypair()
    assert kp.ml_dsa_seed is not None and len(kp.ml_dsa_seed) == 32
    pyca = MLDSA65PrivateKey.from_seed_bytes(kp.ml_dsa_seed)
    assert pyca.public_key().public_bytes_raw() == kp.ml_dsa.public_key_bytes
    from dilithium_py.ml_dsa import ML_DSA_65

    sig = ML_DSA_65.sign(kp.ml_dsa._secret_key, b"m")  # rcan's backend, same key
    MLDSA65PublicKey.from_public_bytes(kp.ml_dsa.public_key_bytes).verify(sig, b"m")


def test_keystore_writes_seed_and_reads_it_back(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kp = generate_keypair()
    path = signing.save_keypair("RRN-000000000011", kp)
    data = json.loads(path.read_text())
    assert set(data["ml_dsa"]) == {"pub", "seed", "sec"}
    loaded = signing.load_keypair("RRN-000000000011")
    assert loaded.ml_dsa_seed == kp.ml_dsa_seed and loaded.pq_kid == kp.pq_kid


def test_seed_only_key_file_loads_and_signs(tmp_path):
    """A key written by a seed-only producer (rcan >= 3.10, robot-md-gateway
    keygen) has no ml_dsa.sec."""
    kp = generate_keypair()
    data = json.loads(_key_file(tmp_path, kp).read_text())
    del data["ml_dsa"]["sec"]
    (tmp_path / "seed.json").write_text(json.dumps(data))
    loaded = load_key_file(tmp_path / "seed.json")
    value = hybrid_sign(loaded, b"x")
    assert hybrid_verify(
        value, b"x", ed25519_pub=kp.ed25519_pub, ml_dsa_pub=kp.ml_dsa.public_key_bytes
    )
    assert loaded.ml_dsa._secret_key is not None  # rcan sign_body still works


def test_legacy_expanded_only_key_file_loads_and_signs(tmp_path):
    from dilithium_py.ml_dsa import ML_DSA_65

    pk, sk = ML_DSA_65.keygen()
    ed = Ed25519PrivateKey.generate()
    data = {
        "pq_kid": signing.kid_from_pub(pk),
        "ml_dsa": {"pub": base64.b64encode(pk).decode(), "sec": base64.b64encode(sk).decode()},
        "ed25519": {
            "pub": base64.b64encode(ed.public_key().public_bytes_raw()).decode(),
            "sec": base64.b64encode(ed.private_bytes_raw()).decode(),
        },
    }
    kp = keypair_from_json(data)
    assert kp.ml_dsa_seed is None
    assert hybrid_verify(hybrid_sign(kp, b"x"), b"x", ed25519_pub=kp.ed25519_pub, ml_dsa_pub=pk)
    # And saved back out, it stays expanded-only (no seed is invented).
    assert set(ml_dsa_json(kp)) == {"pub", "sec"}


def test_key_file_with_a_mismatched_seed_or_pq_kid_is_refused(tmp_path):
    kp, other = generate_keypair(), generate_keypair()
    data = json.loads(_key_file(tmp_path, kp).read_text())
    data["ml_dsa"]["seed"] = base64.b64encode(other.ml_dsa_seed).decode()
    with pytest.raises(ValueError, match="does not match"):
        keypair_from_json(data)
    data = json.loads(_key_file(tmp_path, kp).read_text())
    data["pq_kid"] = "00000000"
    (tmp_path / "bad.json").write_text(json.dumps(data))
    with pytest.raises(ValueError, match="pq_kid"):
        load_key_file(tmp_path / "bad.json")


def test_approver_keys_are_seed_based(tmp_path):
    from robot_md.approval import init_approver, load_approver

    path, kp = init_approver("craig", tmp_path / "craig.approver.json")
    assert "seed" in json.loads(path.read_text())["ml_dsa"]
    _pid, loaded = load_approver(path)
    assert loaded.ml_dsa_seed == kp.ml_dsa_seed


def test_publisher_key_mints_with_a_seed(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    from robot_md.publisher_key import load_or_mint_publisher_key, publisher_key_dir

    kp = load_or_mint_publisher_key("octo")
    seed = (publisher_key_dir("octo") / "ml-dsa.seed").read_bytes()
    assert MLDSA65PrivateKey.from_seed_bytes(seed).public_key().public_bytes_raw() == (
        kp.pq_signing_pub
    )


# ---------------------------------------------------------------- v=3 footer


def test_v3_footer_round_trip_and_format():
    kp = generate_keypair()
    signed = signed_manifest_text(BODY, kp, kid=KID)
    m = _SIG_RE.search(signed)
    assert m.group("v") == "3" and m.group("pq_kid") == kp.pq_kid
    assert m.group("sig").startswith("pqc-hybrid-v1.")
    assert verify_manifest_text(signed, _ed_pub(kp), kp.ml_dsa.public_key_bytes) == (True, KID)
    # v=3 cannot be checked without the ML-DSA-65 key.
    assert not verify_manifest_text(signed, _ed_pub(kp))[0]
    # Re-signing replaces a v=3 footer too.
    assert signed_manifest_text(signed, kp, kid=KID).count("ROBOT-MD-SIG") == 1


def test_v3_tampered_body_or_ml_dsa_half_fails():
    kp = generate_keypair()
    signed = signed_manifest_text(BODY, kp, kid=KID)
    assert not verify_manifest_text(
        signed.replace("some body", "same body"), _ed_pub(kp), kp.ml_dsa.public_key_bytes
    )[0]
    m = _SIG_RE.search(signed)
    prefix, ed, ml = m.group("sig").split(".")
    flipped = ml[:-2] + ("A" if ml[-2] != "A" else "B") + ml[-1]
    bad = signed.replace(m.group("sig"), f"{prefix}.{ed}.{flipped}")
    assert not verify_manifest_text(bad, _ed_pub(kp), kp.ml_dsa.public_key_bytes)[0]


def test_v3_stripped_to_v2_is_refused_for_a_signer_with_an_ml_dsa_key():
    kp = generate_keypair()
    signed = signed_manifest_text(BODY, kp, kid=KID)
    m = _SIG_RE.search(signed)
    ed = m.group("sig").split(".")[1]
    ed_std = base64.b64encode(base64.urlsafe_b64decode(ed + "==")).decode()
    stripped = signed[: m.start()] + f"\n<!-- ROBOT-MD-SIG v=2 kid={KID} sig={ed_std} -->\n"
    ok, reason = verify_manifest_text(stripped, _ed_pub(kp), kp.ml_dsa.public_key_bytes)
    assert not ok and "no downgrade" in reason


def test_v2_is_classical_and_require_pq_refuses_it():
    priv = Ed25519PrivateKey.generate()
    signed = signed_manifest_text(BODY, priv, kid=KID)
    assert "v=2" in signed
    assert verify_manifest_text(signed, priv.public_key()) == (True, KID)
    assert not verify_manifest_text(signed, priv.public_key(), require_pq=True)[0]


# ---------------------------------------------------------------- envelopes


def test_keystore_signed_invoke_is_hybrid():
    from robot_md.invoke import build_envelope, sign_envelope

    kp = generate_keypair()
    env = build_envelope(
        ruri="rcan://RRN-000000000011/arm",
        tool_name="arm.home",
        tool_args={},
        manifest_path="/x/ROBOT.md",
    )
    signed = sign_envelope(env, kp, kid=kp.pq_kid)
    sig = signed["envelope_signature"]
    assert sig["alg"] == "pqc-hybrid-v1" and sig["pq_kid"] == kp.pq_kid
    assert "envelope_signature" not in env


# ---------------------------------------------------------------- cross-repo


gateway_pq = pytest.importorskip("robot_md_gateway.pq")


class _RRF:
    """kid -> both public keys, the way RRF /v2/keys answers."""

    def __init__(self, kid, ed_pub, ml_dsa_pub):
        self.kid = kid
        self.pem = ed_pub.public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        self.pq = ml_dsa_pub

    def resolve_public_key_pem(self, kid):
        return self.pem if kid == self.kid else None

    def resolve_pq_public_key(self, kid):
        return self.pq if kid == self.kid else None


def test_cli_signed_manifest_verifies_in_the_gateway(tmp_path):
    """`robot-md sign-manifest` with a key file from `robot-md-gateway keygen`
    writes a v=3 footer the gateway accepts as pqc-hybrid-v1, refuses once its
    ML-DSA half is stripped, and accepts under require_pq."""
    from robot_md_gateway.manifest_provenance import verify_manifest

    from robot_md.__main__ import app

    key = tmp_path / "bob-manifest.key.json"
    signer = gateway_pq.generate_key_file(key)
    manifest = tmp_path / "ROBOT.md"
    manifest.write_text(BODY)
    result = CliRunner().invoke(
        app, ["sign-manifest", str(manifest), "--operator-key", str(key), "--kid", KID]
    )
    assert result.exit_code == 0, result.output
    assert "v=3" in result.output
    rrf = _RRF(KID, signer.ed25519.public_key(), signer.ml_dsa_public)
    verdict = verify_manifest(manifest, resolver=rrf, require_pq=True)
    assert verdict.accepted and verdict.profile == "pqc-hybrid-v1", verdict.reason

    text = manifest.read_text()
    m = _SIG_RE.search(text)
    ed = m.group("sig").split(".")[1]
    ed_std = base64.b64encode(base64.urlsafe_b64decode(ed + "==")).decode()
    manifest.write_text(text[: m.start()] + f"\n<!-- ROBOT-MD-SIG v=2 kid={KID} sig={ed_std} -->\n")
    verdict = verify_manifest(manifest, resolver=rrf)
    assert not verdict.accepted and "no downgrade" in verdict.reason


def test_cli_keystore_file_signs_v3_and_pem_needs_classical(tmp_path):
    from robot_md_gateway.manifest_provenance import verify_manifest

    from robot_md.__main__ import app

    kp = generate_keypair()  # a robot-md keystore-shaped file
    key = _key_file(tmp_path, kp)
    manifest = tmp_path / "ROBOT.md"
    manifest.write_text(BODY)
    assert (
        CliRunner()
        .invoke(app, ["sign-manifest", str(manifest), "--operator-key", str(key), "--kid", KID])
        .exit_code
        == 0
    )
    rrf = _RRF(KID, _ed_pub(kp), kp.ml_dsa.public_key_bytes)
    assert verify_manifest(manifest, resolver=rrf).profile == "pqc-hybrid-v1"

    priv = Ed25519PrivateKey.generate()
    pem = tmp_path / "op.pem"
    pem.write_bytes(
        priv.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    refused = CliRunner().invoke(
        app, ["sign-manifest", str(manifest), "--operator-key", str(pem), "--kid", KID]
    )
    assert refused.exit_code != 0 and "--classical" in refused.output
    assert (
        CliRunner()
        .invoke(
            app,
            [
                "sign-manifest",
                str(manifest),
                "--operator-key",
                str(pem),
                "--kid",
                KID,
                "--classical",
            ],
        )
        .exit_code
        == 0
    )
    classical_rrf = _RRF(KID, priv.public_key(), None)
    verdict = verify_manifest(manifest, resolver=classical_rrf)
    assert verdict.accepted and verdict.classical_only
    assert not verify_manifest(manifest, resolver=classical_rrf, require_pq=True).accepted


def test_hybrid_invoke_verifies_in_the_gateway_and_stripped_does_not():
    from robot_md_gateway.cert.envelope import verify_envelope

    from robot_md.invoke import build_envelope, sign_envelope

    kp = generate_keypair()
    env = build_envelope(
        ruri="rcan://RRN-000000000011/arm",
        tool_name="arm.home",
        tool_args={"speed": 0.2},
        manifest_path="/x/ROBOT.md",
    )
    env["msg_id"] = str(uuid.uuid4())
    signed = sign_envelope(env, kp, kid=kp.pq_kid)
    rrf = _RRF(kp.pq_kid, _ed_pub(kp), kp.ml_dsa.public_key_bytes)
    result = verify_envelope(signed, resolver=rrf, require_pq=True)
    assert result.accepted and result.profile == "pqc-hybrid-v1", result.reason
    ed = signed["envelope_signature"]["sig"].split(".")[1]
    signed["envelope_signature"] = {
        "kid": kp.pq_kid,
        "sig": base64.b64encode(base64.urlsafe_b64decode(ed + "==")).decode(),
    }
    assert not verify_envelope(signed, resolver=rrf).accepted
