"""Tests for core manifest MCP resources and server instructions (parity with robot-md-mcp)."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

from robot_md.mcp.context import load_context
from robot_md.mcp.server import build_server, start_gateway_check

_RESOURCE_URI_RE = re.compile(r"robot-md://[A-Za-z0-9_.-]+/[A-Za-z0-9_/-]+")


def _copy_fixture(fixtures_dir: Path, tmp_path: Path) -> Path:
    src = fixtures_dir / "robot_md_oak_d_factory_cal.yaml"
    dst = tmp_path / "ROBOT.md"
    dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    return dst


def test_core_manifest_resources_are_registered_with_expected_mime_types(fixtures_dir, tmp_path):
    manifest = _copy_fixture(fixtures_dir, tmp_path)
    ctx = load_context(manifest)
    server = build_server(ctx)

    resources = asyncio.run(server.list_resources())
    by_uri = {str(r.uri): r for r in resources}
    robot_name = ctx.spec.metadata.robot_name

    expected = {
        f"robot-md://{robot_name}/identity": "text/plain",
        f"robot-md://{robot_name}/context": "text/markdown",
        f"robot-md://{robot_name}/frontmatter": "application/json",
        f"robot-md://{robot_name}/capabilities": "application/json",
        f"robot-md://{robot_name}/safety": "application/json",
        f"robot-md://{robot_name}/body": "text/markdown",
    }
    for uri, mime_type in expected.items():
        assert uri in by_uri, f"missing core resource {uri}; got {sorted(by_uri)}"
        assert by_uri[uri].mimeType == mime_type


def test_every_prompt_resource_uri_is_registered(fixtures_dir, tmp_path):
    """Regression: prompts previously pointed at /context, /safety, /capabilities,
    /frontmatter, and /body which were unregistered in the Python MCP server."""
    manifest = _copy_fixture(fixtures_dir, tmp_path)
    ctx = load_context(manifest)
    server = build_server(ctx)

    registered = {str(r.uri) for r in asyncio.run(server.list_resources())}
    prompt_calls = [
        ("brief-me", {}),
        ("check-safety", {"action": "move to ready"}),
        ("explain-capability", {"capability": "arm.move"}),
        ("manifest-status", {}),
    ]
    for name, args in prompt_calls:
        prompt_result = asyncio.run(server.get_prompt(name, args))
        text = "\n".join(getattr(m.content, "text", "") for m in prompt_result.messages)
        for uri in _RESOURCE_URI_RE.findall(text):
            assert uri in registered, f"prompt {name!r} references unregistered URI {uri}"


def test_core_resources_live_reload_and_use_canonical_rrn_url(fixtures_dir, tmp_path):
    manifest = _copy_fixture(fixtures_dir, tmp_path)
    ctx = load_context(manifest)
    server = build_server(ctx)
    robot_name = ctx.spec.metadata.robot_name

    # Read initial resources
    fm_contents = asyncio.run(server.read_resource(f"robot-md://{robot_name}/frontmatter"))
    fm = json.loads(fm_contents[0].content)
    assert fm["metadata"]["robot_name"] == robot_name

    caps_contents = asyncio.run(server.read_resource(f"robot-md://{robot_name}/capabilities"))
    assert isinstance(json.loads(caps_contents[0].content), list)

    safety_contents = asyncio.run(server.read_resource(f"robot-md://{robot_name}/safety"))
    assert isinstance(json.loads(safety_contents[0].content), dict)

    # Mutate ROBOT.md on disk (add RRN + unique body marker) and verify live reload
    raw = manifest.read_text(encoding="utf-8")
    raw = raw.replace(
        f"robot_name: {robot_name}",
        f"robot_name: {robot_name}\n  rrn: RRN-000000000099",
        1,
    )
    raw = raw + "\nLIVE_RELOAD_SENTINEL_126\n"
    manifest.write_text(raw, encoding="utf-8")

    id_text = asyncio.run(server.read_resource(f"robot-md://{robot_name}/identity"))[0].content
    assert "\n" not in id_text
    assert "https://robotregistryfoundation.org/r/RRN-000000000099" in id_text
    assert "rcan.dev/r/" not in id_text

    ctx_text = asyncio.run(server.read_resource(f"robot-md://{robot_name}/context"))[0].content
    assert "https://robotregistryfoundation.org/r/RRN-000000000099" in ctx_text
    assert "robot-md-gateway" in ctx_text
    assert "not an ISO 13850 hardware E-stop" in ctx_text
    assert "LIVE_RELOAD_SENTINEL_126" in ctx_text

    body_text = asyncio.run(server.read_resource(f"robot-md://{robot_name}/body"))[0].content
    assert "LIVE_RELOAD_SENTINEL_126" in body_text


def test_server_advertises_gateway_and_software_estop_instructions(fixtures_dir, tmp_path):
    manifest = _copy_fixture(fixtures_dir, tmp_path)
    ctx = load_context(manifest)
    server = build_server(ctx)

    instructions = server.instructions or ""
    assert "ROBOT.md" in instructions
    assert "robot-md-gateway" in instructions
    assert "software stop" in instructions
    assert "not an ISO 13850 hardware E-stop" in instructions


def test_start_gateway_check_honors_skip_env(fixtures_dir, tmp_path, monkeypatch):
    manifest = _copy_fixture(fixtures_dir, tmp_path)
    ctx = load_context(manifest)
    called = []

    from robot_md import gateway_client

    monkeypatch.setenv("ROBOT_MD_SKIP_GATEWAY_CHECK", "1")
    monkeypatch.setattr(
        gateway_client,
        "check_gateway_generation",
        lambda *a, **kw: called.append(True),
    )
    t = start_gateway_check(ctx)
    t.join(timeout=2.0)
    assert called == []
