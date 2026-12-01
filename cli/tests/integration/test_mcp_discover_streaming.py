"""Integration: verify `discover` emits MCP progress notifications per step."""

from __future__ import annotations

import json
import os
import queue
import site
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.integration,
    # Opt-in skip kept only as an escape hatch; root causes (select() on a
    # buffered proc.stdout BufferedReader losing already-buffered JSON-RPC
    # frames, undrained stderr=PIPE, and background startup threads) are fixed
    # below (issue #24).
    pytest.mark.skipif(
        os.environ.get("SKIP_FLAKY_DISCOVER") == "1",
        reason="skipped via SKIP_FLAKY_DISCOVER=1",
    ),
]

VENV_PY = sys.executable


def _build_env(home: Path) -> dict:
    """Build subprocess env with HOME override that still resolves robot_md.

    HOME override hides the real user's user-site (where robot_md's editable
    install .pth and the `mcp` SDK live). Propagate both the repo src dir and
    the parent's sys.path to the subprocess via PYTHONPATH so imports still
    resolve. Mirrors the pattern in test_mcp_server_backfill.py::_spawn.
    """
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    env["HOME"] = str(home)
    # Prevent background dashboard server and live gateway HTTP probes from
    # contending with the stdio test harness (issue #24).
    env["ROBOT_MD_DASHBOARD_DISABLED"] = "1"
    env["ROBOT_MD_SKIP_GATEWAY_CHECK"] = "1"
    src_dir = str(Path(__file__).resolve().parents[2] / "src")
    parent_paths = [src_dir, site.getusersitepackages()] + [p for p in site.getsitepackages() if p]
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join(
        [p for p in parent_paths if p] + ([existing_pp] if existing_pp else [])
    )
    return env


def _start_stderr_drain(stream) -> tuple[list[bytes], threading.Thread]:
    """Continuously drain child stderr so the OS pipe buffer can never fill and deadlock."""
    chunks: list[bytes] = []

    def _reader() -> None:
        try:
            for line in iter(stream.readline, b""):
                chunks.append(line)
        except Exception:
            pass

    thread = threading.Thread(target=_reader, name="mcp-test-stderr-drain", daemon=True)
    thread.start()
    return chunks, thread


def _start_stdout_reader(stream) -> tuple[queue.Queue[bytes | None], threading.Thread]:
    """Read newline-delimited JSON-RPC frames off proc.stdout into a Queue.

    Avoids the classic select() + io.BufferedReader deadlock (issue #24) where
    readline() pulls multiple frames (e.g. notifications/progress + the id=42
    reply) into Python's userspace buffer, draining the kernel pipe so a
    subsequent select() blocks forever even though the reply is already in RAM.
    """
    lines: queue.Queue[bytes | None] = queue.Queue()

    def _reader() -> None:
        try:
            for line in iter(stream.readline, b""):
                lines.put(line)
        finally:
            lines.put(None)

    thread = threading.Thread(target=_reader, name="mcp-test-stdout-reader", daemon=True)
    thread.start()
    return lines, thread


def _send(proc, body: dict) -> None:
    proc.stdin.write((json.dumps(body) + "\n").encode())
    proc.stdin.flush()


def _read_until_response(
    stdout_queue: queue.Queue[bytes | None],
    request_id: int,
    timeout_s: float = 30.0,
    stderr_chunks: list[bytes] | None = None,
):
    """Read lines until we get the reply with id == request_id.
    Returns (reply_dict, list_of_progress_notifications)."""
    progress: list[dict] = []
    end = time.monotonic() + timeout_s
    while True:
        remaining = end - time.monotonic()
        if remaining <= 0:
            err = b"".join(stderr_chunks or []).decode(errors="replace")
            raise TimeoutError(f"no reply for id={request_id} within {timeout_s}s; stderr:\n{err}")
        try:
            line = stdout_queue.get(timeout=remaining)
        except queue.Empty:
            err = b"".join(stderr_chunks or []).decode(errors="replace")
            raise TimeoutError(
                f"no reply for id={request_id} within {timeout_s}s; stderr:\n{err}"
            ) from None
        if line is None:
            err = b"".join(stderr_chunks or []).decode(errors="replace")
            raise RuntimeError(f"stream closed before reply; stderr:\n{err}")
        msg = json.loads(line.decode())
        if msg.get("method") == "notifications/progress":
            progress.append(msg["params"])
            continue
        if msg.get("id") == request_id:
            return msg, progress


def test_discover_emits_per_step_progress(fixtures_dir, tmp_path):
    manifest = fixtures_dir / "robot_md_oak_d_factory_cal.yaml"
    env = _build_env(tmp_path)
    proc = subprocess.Popen(
        [VENV_PY, "-m", "robot_md.mcp.server", str(manifest)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    stdout_queue, stdout_thread = _start_stdout_reader(proc.stdout)
    stderr_chunks, stderr_thread = _start_stderr_drain(proc.stderr)
    try:
        _send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "0"},
                },
            },
        )
        _read_until_response(stdout_queue, 1, timeout_s=30.0, stderr_chunks=stderr_chunks)
        _send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})

        # Two steps -> expect at least 2 progress notifications.
        _send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 42,
                "method": "tools/call",
                "params": {
                    "name": "discover",
                    "arguments": {"steps": [{"capture": {}}, {"detect": {"descriptors": []}}]},
                    "_meta": {"progressToken": "tok-42"},
                },
            },
        )
        reply, progress = _read_until_response(
            stdout_queue, 42, timeout_s=30.0, stderr_chunks=stderr_chunks
        )
        assert "result" in reply, f"discover call failed: {reply}"
        # Every progress notification for this call must carry the token.
        for p in progress:
            assert p.get("progressToken") == "tok-42"
        # At least 2 notifications (one per step). Allow more because
        # FastMCP may emit begin + complete frames.
        assert len(progress) >= 2, f"expected >=2 progress notifications, got {progress}"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)
        stdout_thread.join(timeout=1.0)
        stderr_thread.join(timeout=1.0)
