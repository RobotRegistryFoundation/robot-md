"""ROBOT.md provenance-footer signing (the producer side).

robot-md-gateway only actuates against a manifest that carries a provenance
signature footer, signed by a key whose public half resolves at RRF
`/v2/keys/<kid>`. The gateway verifies it in
`robot_md_gateway.manifest_provenance.verify_manifest`.

    <!-- ROBOT-MD-SIG v=3 kid=<kid> pq_kid=<8 hex> sig=pqc-hybrid-v1.<ed25519>.<ml-dsa> -->

v3 (the default) is profile pqc-hybrid-v1: Ed25519 and ML-DSA-65 (FIPS 204)
over the same bytes, each base64url without padding; both must verify.

    <!-- ROBOT-MD-SIG v=2 kid=<kid> sig=<base64> -->

v2 is Ed25519 only ("classical signature only"). It is written only on request
(`sign-manifest --classical`), for a signer with no ML-DSA-65 key on record.
A gateway refuses a v2 footer from a signer whose key on record has an
ML-DSA-65 half, and every v2 footer when it requires v3.

Both versions sign ``MANIFEST_SIG_CONTEXT`` followed by the manifest body: the
file content up to (but not including) the newline that immediately precedes
the footer comment. The prefix is domain separation. The same key may also
sign INVOKE envelopes, whose pre-image is canonical JSON (it always starts with
``{``); without the prefix, an envelope and its signature could be replayed as
a "manifest" whose body is that JSON. With it, no envelope signature verifies
as a manifest signature, and the other way round.

The unprefixed footer the first producer wrote (no ``v=``) is still recognised
so re-signing replaces it, but neither this module nor the gateway accepts it.

Keep this module in lock-step with the gateway's ``manifest_provenance``: the
footer regex, the context bytes and ``body = text[: match.start()]``.
"""

from __future__ import annotations

import base64
import re

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from robot_md.signing import PQC_HYBRID_ALG, SigningKeypair, hybrid_sign, hybrid_verify

#: Domain-separation prefix of the manifest signature pre-image. Must match
#: robot_md_gateway.manifest_provenance.MANIFEST_SIG_CONTEXT byte for byte. v3
#: signs the same bytes as v2, so the prefix keeps its v2 name.
MANIFEST_SIG_CONTEXT = b"robot-md/manifest-signature/v2\n"

# Must match robot_md_gateway.manifest_provenance._SIG_RE byte for byte. The
# optional ``v=`` group also matches the legacy unversioned footer.
_SIG_RE = re.compile(
    r"\n<!--\s*ROBOT-MD-SIG\s+(?:v=(?P<v>\d+)\s+)?kid=(?P<kid>\S+)"
    r"(?:\s+pq_kid=(?P<pq_kid>[0-9a-f]{8}))?"
    r"\s+sig=(?P<sig>[A-Za-z0-9+/=._-]+)\s*-->\s*\Z",
)


def manifest_preimage(body: str) -> bytes:
    """The exact bytes a v2 or v3 manifest signature covers."""
    return MANIFEST_SIG_CONTEXT + body.encode("utf-8")


def strip_footer(text: str) -> str:
    """Return `text` with any trailing ROBOT-MD-SIG footer (v3, v2 or legacy) removed.

    Re-signing is idempotent: strip the old footer before signing the body so
    repeated `sign-manifest` runs don't nest footers.
    """
    match = _SIG_RE.search(text)
    return text[: match.start()] if match else text


def signed_manifest_text(
    text: str,
    key: SigningKeypair | Ed25519PrivateKey,
    *,
    kid: str,
) -> str:
    """Return `text` with a fresh footer, replacing any existing one.

    A hybrid ``SigningKeypair`` writes v3 (pqc-hybrid-v1). A bare Ed25519 key
    writes v2 (classical signature only). The signature covers
    ``MANIFEST_SIG_CONTEXT`` + the body: the manifest content with any prior
    footer stripped and trailing newlines removed, which is what the gateway's
    ``text[: match.start()]`` recovers.
    """
    body = strip_footer(text).rstrip("\n")
    pre = manifest_preimage(body)
    if isinstance(key, Ed25519PrivateKey):
        sig = base64.b64encode(key.sign(pre)).decode()
        return f"{body}\n<!-- ROBOT-MD-SIG v=2 kid={kid} sig={sig} -->\n"
    sig = hybrid_sign(key, pre)
    return f"{body}\n<!-- ROBOT-MD-SIG v=3 kid={kid} pq_kid={key.pq_kid} sig={sig} -->\n"


def verify_manifest_text(
    text: str,
    pub: Ed25519PublicKey,
    ml_dsa_pub: bytes | None = None,
    *,
    require_pq: bool = False,
) -> tuple[bool, str]:
    """Verify a signed manifest's footer against the signer's keys.

    Returns (ok, kid_or_reason). Mirrors the gateway's verifier so callers can
    self-check before writing the file: v3 needs ``ml_dsa_pub`` and both halves;
    v2 is refused when ``ml_dsa_pub`` is given (no downgrade) or ``require_pq``.
    Does NOT resolve the kid at RRF.
    """
    match = _SIG_RE.search(text)
    if match is None:
        return False, "no ROBOT-MD-SIG footer (signature absent)"
    version = match.group("v")
    if version is None:
        return False, "legacy ROBOT-MD-SIG footer (no v=); re-sign with robot-md sign-manifest"
    pre = manifest_preimage(text[: match.start()])
    if version == "3":
        if ml_dsa_pub is None:
            return False, "v=3 footer: no ML-DSA-65 public key to check it against"
        from robot_md.signing import kid_from_pub

        if match.group("pq_kid") != kid_from_pub(ml_dsa_pub):
            return False, "pq_kid does not match the ML-DSA-65 public key"
        if not match.group("sig").startswith(PQC_HYBRID_ALG + "."):
            return False, "v=3 footer is not pqc-hybrid-v1"
        if not hybrid_verify(
            match.group("sig"), pre, ed25519_pub=pub.public_bytes_raw(), ml_dsa_pub=ml_dsa_pub
        ):
            return False, "signature did not verify against the body (both halves required)"
        return True, match.group("kid")
    if version != "2":
        return False, f"unknown ROBOT-MD-SIG footer version v={version}"
    if ml_dsa_pub is not None:
        return False, (
            "v=2 (classical signature only) from a signer with an ML-DSA-65 key; "
            "refused (no downgrade)"
        )
    if require_pq:
        return False, "v=2 footer is classical signature only; v=3 required"
    try:
        sig = base64.b64decode(match.group("sig"))
    except ValueError:
        return False, "signature is not valid base64"
    try:
        pub.verify(sig, pre)
    except InvalidSignature:
        return False, "signature did not verify against the body"
    return True, match.group("kid")
