"""ROBOT.md provenance-footer signing (the producer side).

robot-md-gateway only actuates against a manifest that carries a provenance
signature footer:

    <!-- ROBOT-MD-SIG v=2 kid=<kid> sig=<base64> -->

signed by a key whose public half resolves at RRF `/v2/keys/<kid>`. The gateway
verifies it in `robot_md_gateway.manifest_provenance.verify_manifest`.

The signed pre-image is ``MANIFEST_SIG_CONTEXT`` followed by the manifest body:
the file content up to (but not including) the newline that immediately
precedes the footer comment. The prefix is domain separation. The same Ed25519
key may also sign INVOKE envelopes, whose pre-image is canonical JSON (it always
starts with ``{``); without the prefix, an envelope and its signature could be
replayed as a "manifest" whose body is that JSON. With it, no envelope signature
verifies as a manifest signature, and the other way round.

The unprefixed footer the first producer wrote (no ``v=2``) is still recognised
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

#: Domain-separation prefix of the manifest signature pre-image. Must match
#: robot_md_gateway.manifest_provenance.MANIFEST_SIG_CONTEXT byte for byte.
MANIFEST_SIG_CONTEXT = b"robot-md/manifest-signature/v2\n"

# Must match robot_md_gateway.manifest_provenance._SIG_RE byte for byte. The
# optional ``v=`` group also matches the legacy unversioned footer.
_SIG_RE = re.compile(
    r"\n<!--\s*ROBOT-MD-SIG\s+(?:v=(?P<v>\d+)\s+)?kid=(?P<kid>\S+)"
    r"\s+sig=(?P<sig>[A-Za-z0-9+/=]+)\s*-->\s*\Z",
)


def manifest_preimage(body: str) -> bytes:
    """The exact bytes a v2 manifest signature covers."""
    return MANIFEST_SIG_CONTEXT + body.encode("utf-8")


def strip_footer(text: str) -> str:
    """Return `text` with any trailing ROBOT-MD-SIG footer (v2 or legacy) removed.

    Re-signing is idempotent: strip the old footer before signing the body so
    repeated `sign-manifest` runs don't nest footers.
    """
    match = _SIG_RE.search(text)
    return text[: match.start()] if match else text


def signed_manifest_text(text: str, priv: Ed25519PrivateKey, *, kid: str) -> str:
    """Return `text` with a fresh v2 ROBOT-MD-SIG footer, replacing any existing one.

    The signature covers ``MANIFEST_SIG_CONTEXT`` + the body: the manifest content
    with any prior footer stripped and trailing newlines removed, which is what
    the gateway's ``text[: match.start()]`` recovers.
    """
    body = strip_footer(text).rstrip("\n")
    sig = base64.b64encode(priv.sign(manifest_preimage(body))).decode()
    return f"{body}\n<!-- ROBOT-MD-SIG v=2 kid={kid} sig={sig} -->\n"


def verify_manifest_text(text: str, pub: Ed25519PublicKey) -> tuple[bool, str]:
    """Verify a signed manifest's footer against `pub`.

    Returns (ok, kid_or_reason). Mirrors the gateway's verifier so callers can
    self-check before writing the file. Does NOT resolve the kid at RRF.
    """
    match = _SIG_RE.search(text)
    if match is None:
        return False, "no ROBOT-MD-SIG footer (signature absent)"
    if match.group("v") != "2":
        return False, "legacy ROBOT-MD-SIG footer (no v=2); re-sign with robot-md sign-manifest"
    try:
        sig = base64.b64decode(match.group("sig"))
    except ValueError:
        return False, "signature is not valid base64"
    try:
        pub.verify(sig, manifest_preimage(text[: match.start()]))
    except InvalidSignature:
        return False, "signature did not verify against the body"
    return True, match.group("kid")
