"""MCP resource payload builders.

Each function takes an McpContext and returns a JSON-serialisable value.
Wrapped by @server.resource() in server.py. Pure — no I/O — so tests
don't need to start FastMCP.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from robot_md.context import emit_context
from robot_md.parser import ParsedRobotMd, parse_file

RRF_RESOLVER_BASE = "https://robotregistryfoundation.org/r"

_SAFE_URI_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _sanitize_robot_name(name: str | None) -> str:
    """Make `name` safe for MCP resource URIs.

    FastMCP rejects whitespace in URIs; slashes silently change URI
    depth. Strip everything outside [A-Za-z0-9_-], fall back to 'robot'
    if the result is empty.
    """
    if not isinstance(name, str):
        return "robot"
    cleaned = _SAFE_URI_RE.sub("-", name).strip("-")
    return cleaned or "robot"


def _safe_iter(v: Any) -> Any:
    return v if v is not None else ()


def load_current_parsed(ctx: Any) -> ParsedRobotMd | None:
    """Re-parse ``ctx.manifest_path`` on disk when available, else use ``ctx.parsed``.

    Gives the core manifest resources live-reload parity with ``robot-md-mcp``
    while still working for synthetic unit-test contexts with no file on disk.
    """
    manifest_path = getattr(ctx, "manifest_path", None)
    if manifest_path is not None:
        try:
            path = Path(manifest_path)
            if path.is_file():
                return parse_file(path)
        except Exception:
            pass
    return getattr(ctx, "parsed", None)


def frontmatter(ctx: Any) -> dict[str, Any]:
    """Full parsed YAML frontmatter of ROBOT.md (live-reloaded)."""
    parsed = load_current_parsed(ctx)
    if parsed is None or not isinstance(parsed.frontmatter, dict):
        return {}
    return dict(parsed.frontmatter)


def capabilities(ctx: Any) -> list[Any]:
    """Declared capabilities[] array from ROBOT.md (live-reloaded)."""
    caps = frontmatter(ctx).get("capabilities")
    return list(caps) if isinstance(caps, list) else []


def safety(ctx: Any) -> dict[str, Any]:
    """Declared safety block from ROBOT.md (live-reloaded)."""
    sec = frontmatter(ctx).get("safety")
    return dict(sec) if isinstance(sec, dict) else {}


def body(ctx: Any) -> str:
    """Operator-authored Markdown body of ROBOT.md (live-reloaded)."""
    parsed = load_current_parsed(ctx)
    if parsed is None or not isinstance(parsed.body, str):
        return ""
    return parsed.body


def identity(ctx: Any) -> str:
    """Compact one-line plaintext robot identity summary (live-reloaded)."""
    fm = frontmatter(ctx)
    meta = fm.get("metadata") if isinstance(fm.get("metadata"), dict) else {}
    physics = fm.get("physics") if isinstance(fm.get("physics"), dict) else {}

    name = str(meta.get("robot_name") or "<unnamed>").strip()
    rtype = str(physics.get("type") or "unknown").strip()
    dof = physics.get("dof")
    shape = f"{rtype} ({dof} DoF)" if dof is not None else rtype

    parts: list[str] = [name, shape]
    hw_bits = [str(meta[k]).strip() for k in ("manufacturer", "model", "version") if meta.get(k)]
    if hw_bits:
        parts.append(" ".join(hw_bits))

    rrn = meta.get("rrn")
    if isinstance(rrn, str) and rrn.strip():
        clean_rrn = rrn.strip()
        parts.append(f"RRN {clean_rrn} ({RRF_RESOLVER_BASE}/{clean_rrn})")
    else:
        parts.append("unregistered")

    return " — ".join(parts).replace("\n", " ")


def context(ctx: Any) -> str:
    """Claude-ready Markdown briefing assembled from ROBOT.md (live-reloaded)."""
    parsed = load_current_parsed(ctx)
    if parsed is None:
        return "# Robot context\n\n_No ROBOT.md manifest loaded._\n"

    rendered = emit_context(parsed).rstrip()
    fm = parsed.frontmatter if isinstance(parsed.frontmatter, dict) else {}
    meta = fm.get("metadata") if isinstance(fm.get("metadata"), dict) else {}
    rrn = meta.get("rrn")

    extra: list[str] = []
    if isinstance(rrn, str) and rrn.strip():
        extra.append(f"Public resolver: {RRF_RESOLVER_BASE}/{rrn.strip()}")
    extra.extend(
        [
            "## Motion & safety boundary",
            "",
            "- All physical motion goes exclusively through `robot-md-gateway`, which enforces "
            "manifest limits, credentials, and HITL gates.",
            "- The `estop` tool is a software stop, not an ISO 13850 hardware E-stop; an "
            "operator at the machine must be able to reach an independent hardware stop.",
            "- A reply in chat is never human-in-the-loop authorization.",
        ]
    )
    return rendered + "\n\n" + "\n".join(extra) + "\n"


def calibration_status(ctx: Any) -> dict[str, str]:
    """Summarise calibration state: zero cal, hand-eye extrinsic, poses.ready."""
    _MISSING = {"zero": "missing", "hand_eye": "missing", "poses_ready": "missing"}
    spec = getattr(ctx, "spec", None)
    if spec is None:
        return _MISSING

    # poses.ready
    poses_attr = getattr(getattr(spec, "physics", None), "poses", {}) or {}
    poses_ready = "ok" if poses_attr.get("ready") else "missing"

    # hand_eye extrinsic
    cams = getattr(getattr(spec, "physics", None), "cameras", ()) or ()
    hand_eye = "ok" if (cams and any(getattr(c, "extrinsic", None) for c in cams)) else "missing"

    # zero_pose_steps — inspect per-joint. 'ok' only if every declared
    # kinematic joint carries a non-None zero_pose_steps. Missing if any
    # joint lacks it OR no kinematics declared.
    kin = getattr(getattr(spec, "physics", None), "kinematics", ()) or ()
    if not kin:
        zero = "missing"
    else:

        def _has_zero(j: Any) -> bool:
            if isinstance(j, dict):
                return j.get("zero_pose_steps") is not None
            return getattr(j, "zero_pose_steps", None) is not None

        zero = "ok" if all(_has_zero(j) for j in kin) else "missing"

    return {"zero": zero, "hand_eye": hand_eye, "poses_ready": poses_ready}


def learned_skills(ctx: Any) -> list[dict]:
    spec = getattr(ctx, "spec", None)
    if spec is None:
        return []
    return [
        {
            "id": s.id,
            "status": s.status,
            "validated": list(s.validated),
            "blocked_by": list(s.blocked_by),
            "notes": s.notes,
            "recorded_at": s.recorded_at,
        }
        for s in _safe_iter(getattr(spec, "learned_skills", ()))
    ]


def poses(ctx: Any) -> dict[str, dict]:
    spec = getattr(ctx, "spec", None)
    if spec is None:
        return {}
    poses_attr = getattr(getattr(spec, "physics", None), "poses", {}) or {}
    return {
        name: {
            "joints": dict(p.joints),
            "description": p.description,
            "source": p.source,
            "taught_at": p.taught_at,
        }
        for name, p in poses_attr.items()
    }


def recent_invocations(ctx: Any) -> list[dict]:
    """Last ≤100 paired tool.call/tool.result invocations, newest-first."""
    log = getattr(ctx, "invocation_log", None)
    if log is None:
        return []
    return log.snapshot()


def recent_errors(ctx: Any) -> list[dict]:
    """View over recent_invocations filtered to status != 'ok'."""
    log = getattr(ctx, "invocation_log", None)
    if log is None:
        return []
    return log.snapshot_errors()
