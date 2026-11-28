"""robot-md MCP server (stdio).

Manifest tools and resources, read-only perception, and the motion tools.
The motion tools (`execute_capability`, `execute_task`, `estop`) are clients
of robot-md-gateway: nothing in this process writes to the robot. See
`robot_md.gateway_client`. `estop_clear` refuses: clearing a stop is the
person's, with their own credential.

Tools that can block (the gateway calls, camera reads, the spatial-eval runs)
are async and do their blocking work in a worker thread, so a stop is never
queued behind them.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import sys
import threading
from pathlib import Path

import anyio.to_thread
from mcp.server.fastmcp import Context
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

from robot_md import gateway_client
from robot_md.mcp.context import McpContext, load_context
from robot_md.mcp.tools.doctor_summary import doctor_summary_tool
from robot_md.mcp.tools.estop import estop_clear_tool, estop_tool
from robot_md.mcp.tools.render import render_tool
from robot_md.mcp.tools.validate import validate_tool


def find_manifest_via_cwd_walk(start: Path) -> Path | None:
    """Walk up from `start` looking for ROBOT.md. Returns the path or None.

    Stops at the filesystem root. Used by `robot-md mcp` (no positional arg)
    and by the plugin's .mcp.json that spawns `robot-md mcp` from the
    project directory at session start.
    """
    current = start.resolve()
    while True:
        candidate = current / "ROBOT.md"
        if candidate.is_file():
            return candidate
        if current.parent == current:  # filesystem root
            return None
        current = current.parent


def _tool_meta(
    title: str,
    *,
    read_only: bool,
    destructive: bool,
    idempotent: bool,
    open_world: bool,
) -> dict:
    """Keyword arguments for `server.tool()`: a title plus all four MCP hints.

    Every tool states every hint, so a client never has to fall back on the
    spec's defaults (which assume a destructive, open-world tool). Hints are
    advisory: the gateway, not these flags, decides what moves. Choose them
    from what the implementation does, not from the tool's name:

    - read_only: cannot change any state. No file write (including logs and
      the dashboard event file), no network write, no motion, no key or
      registry change.
    - destructive: may overwrite or remove something, or make the robot
      movable or move it.
    - idempotent: calling again with the same arguments has no further effect.
    - open_world: reaches outside this process and the manifest: the robot,
      a camera, the gateway, a model API or the registry.

    tests/unit/test_mcp_tool_annotations.py pins the read-only set.
    """
    return {
        "title": title,
        "annotations": ToolAnnotations(
            title=title,
            readOnlyHint=read_only,
            destructiveHint=destructive,
            idempotentHint=idempotent,
            openWorldHint=open_world,
        ),
    }


def build_server(ctx: McpContext):
    """Build a FastMCP server with the render/validate/estop tools bound to ctx."""
    from contextlib import asynccontextmanager

    from mcp.server.fastmcp import FastMCP

    # SP-AN v2: per-session SessionRegistry replaces v1 active-session capture.
    # MCP subscribe/unsubscribe handlers (registered below on the underlying
    # lowlevel server) maintain entries; the SP-HP queue subscribers fan-out
    # via registry.emit() so every subscribed session gets its notification.
    from robot_md.mcp.resource_subscribers import SessionRegistry

    _an_registry = SessionRegistry()

    @asynccontextmanager
    async def _lifespan(_server):
        from robot_md.hotplug.queue import _DEFAULT_PATH as _HOTPLUG_QUEUE_PATH
        from robot_md.mcp.resource_subscribers import (
            FilePollFallback,
            HotplugResourceSubscriber,
            make_registry_emit,
        )
        from robot_md.mcp.resources.hotplug_pending import URI as _U

        emit = make_registry_emit(_an_registry, _U)
        sub = HotplugResourceSubscriber(on_change=emit)
        fallback = FilePollFallback(
            queue_path=_HOTPLUG_QUEUE_PATH,
            on_change=emit,
            interval=2.0,
        )
        await sub.start()
        await fallback.start()
        try:
            yield {}
        finally:
            await sub.stop()
            await fallback.stop()

    from robot_md.mcp.resources import _sanitize_robot_name

    robot_name = _sanitize_robot_name(ctx.spec.metadata.robot_name if ctx.spec else None)

    _instructions = (
        f"You are connected to the robot-md MCP server for `{robot_name}`. "
        f"Read `robot-md://{robot_name}/context` (or `/identity`, `/capabilities`, `/safety`, "
        f"`/frontmatter`, `/body`) before acting or summarizing the robot; do not invent "
        "capabilities or limits not declared in ROBOT.md. "
        "All physical motion goes exclusively through robot-md-gateway (never directly from this "
        "process). The `estop` tool is a software stop, not an ISO 13850 hardware E-stop — a "
        "person at the machine must be able to reach an independent hardware stop. "
        "A chat reply is never human-in-the-loop authorization."
    )

    server = FastMCP("robot-md", instructions=_instructions, lifespan=_lifespan)

    # SP-AN v2: attach lowlevel subscribe/unsubscribe handlers to the
    # underlying mcp.server.lowlevel.Server. FastMCP doesn't expose these
    # decorators directly; we reach the inner server via _mcp_server.
    from mcp.server.lowlevel.server import request_ctx as _request_ctx

    _inner = server._mcp_server

    @_inner.subscribe_resource()
    async def _on_subscribe(uri):
        try:
            session = _request_ctx.get().session
        except LookupError:
            return
        _an_registry.add(str(uri), session)

    @_inner.unsubscribe_resource()
    async def _on_unsubscribe(uri):
        try:
            session = _request_ctx.get().session
        except LookupError:
            return
        _an_registry.remove(str(uri), session)

    # SP-AN v2: lowlevel.Server hard-codes resources.subscribe=False in its
    # capability builder regardless of whether subscribe handlers are attached.
    # Override the public get_capabilities to flip the bit so MCP-spec-strict
    # clients honor notifications/resources/updated.
    import mcp.types as _mcp_types

    _orig_get_caps = _inner.get_capabilities

    def _get_caps_with_subscribe(notif_opts, exp_caps):
        caps = _orig_get_caps(notif_opts, exp_caps)
        if caps.resources is not None:
            caps.resources = _mcp_types.ResourcesCapability(
                subscribe=True,
                listChanged=caps.resources.listChanged,
            )
        return caps

    _inner.get_capabilities = _get_caps_with_subscribe  # type: ignore[method-assign]

    # Test seam: tests reach the registry via server._span_registry to
    # drive emit() without spinning up the daemon side.
    server._span_registry = _an_registry  # type: ignore[attr-defined]

    # Read-only: formats the manifest loaded at startup.
    @server.tool(
        **_tool_meta(
            "Render frontmatter as YAML",
            read_only=True,
            destructive=False,
            idempotent=True,
            open_world=False,
        )
    )
    def render() -> str:
        """Strip prose and return the frontmatter as canonical YAML."""
        return render_tool(ctx)

    # Read-only: checks the manifest loaded at startup.
    @server.tool(
        **_tool_meta(
            "Validate ROBOT.md",
            read_only=True,
            destructive=False,
            idempotent=True,
            open_world=False,
        )
    )
    def validate() -> dict:
        """Validate the served ROBOT.md against the v1 schema and body rules."""
        return validate_tool(ctx)

    # Tools that can block are async and do the blocking work in a worker
    # thread. FastMCP runs a sync tool on the event loop itself, so a stop sent
    # while such a tool ran would have waited for it to finish.

    # Writes: sets the local latch, audits, and sends the stop to the gateway.
    # Not destructive: it stops motion. Repeating it stops a stopped robot.
    @server.tool(
        **_tool_meta(
            "Stop the robot",
            read_only=False,
            destructive=False,
            idempotent=True,
            open_world=True,
        )
    )
    async def estop() -> dict:
        """Stop the robot through robot-md-gateway.

        Sets this server's own latch, so no further motion leaves it, then sends
        the gateway's declared stop (arm.estop by default) and waits at most
        2 s. The actuator holds its pose in software; this is not a hardware
        e-stop. Returns an error, telling the person to use the hardware stop,
        whenever the gateway does not confirm the stop. Runs even while another
        call is waiting on the gateway.
        """
        try:
            result = await anyio.to_thread.run_sync(functools.partial(estop_tool, ctx))
        except Exception as e:  # estop_tool never raises; this is a second net
            from robot_md.mcp.tools.estop import not_confirmed

            # estop_tool sets this server's latch first. If it never ran, set
            # it here, so no further motion leaves and `local_latch` is true.
            set_at = None
            with contextlib.suppress(Exception):  # the answer below still goes out
                set_at = ctx.estop.set()
            result = not_confirmed(
                set_at=set_at,
                stop_tool="the declared stop",
                error={"reason": "stop_path_error", "message": type(e).__name__},
            )
        if not result.get("ok"):
            raise ToolError(json.dumps(result, default=str))
        return result

    # Writes: audits the refusal and publishes it to the dashboard event file.
    # Neither destructive nor open-world: it refuses, sends nothing and leaves
    # the latch set. Repeating it refuses again.
    @server.tool(
        **_tool_meta(
            "Clear the stop (always refused)",
            read_only=False,
            destructive=False,
            idempotent=True,
            open_world=False,
        )
    )
    async def estop_clear() -> dict:
        """Refused: clearing a stop is the person's, with their own credential.

        Clearing a stop makes the robot movable again. This server never holds
        the commission-tier credential it takes and sends nothing; the result
        says how the person clears the gateway and the actuator, and that
        reconnecting this MCP server releases its own latch. Always returns an
        error.
        """
        result = await anyio.to_thread.run_sync(functools.partial(estop_clear_tool, ctx))
        if not result.get("ok"):
            raise ToolError(json.dumps(result, default=str))
        return result

    # Destructive: moves the robot through the gateway. dry_run sends nothing,
    # but hints describe the tool, not one call.
    @server.tool(
        **_tool_meta(
            "Run one capability",
            read_only=False,
            destructive=True,
            idempotent=False,
            open_world=True,
        )
    )
    async def execute_capability(
        capability: str,
        args: dict | None = None,
        dry_run: bool = False,
    ) -> dict:
        """Send one declared capability to robot-md-gateway (POST /v1/invoke).

        The gateway decides and its actuator bounds the motion; this returns the
        gateway's answer (status ok, denied or error) as given. status ok means
        the gateway ran it, not that the arm arrived: check `reached` and
        `stopped_by_estop`. Nothing in this server writes to the robot.

        Refuses, and sends nothing: with no configured gateway; while this
        server's stop latch is set; while another motion from this server is
        in flight (busy; reads still go); when a configured signing key can't
        be loaded or can't sign (signing_failed); and for every motion while
        ROBOT.md has a gate that needs a person, which is any hitl_gates entry
        that doesn't say require_auth: false, on any scope but `commission`.
        Such a gate covers every motion, whatever scope it names
        (`destructive`, `system`, `arm` or a capability's name). It needs a
        person's confirmation from outside this conversation, and none can
        reach this server yet. dry_run=true returns the envelope that would be
        sent, and sends nothing.
        """
        from robot_md.mcp.tools.execute_capability import execute_capability_tool

        return await anyio.to_thread.run_sync(
            functools.partial(
                execute_capability_tool,
                ctx,
                capability=capability,
                args=dict(args or {}),
                dry_run=dry_run,
            )
        )

    # Destructive: every planned step is an execute_capability call.
    @server.tool(
        **_tool_meta(
            "Run a task",
            read_only=False,
            destructive=True,
            idempotent=False,
            open_world=True,
        )
    )
    async def execute_task(
        prompt: str,
        context: dict | None = None,
        dry_run: bool = False,
    ) -> dict:
        """Plan a natural-language task as capability steps; send each to the gateway.

        Each step goes through execute_capability, so robot-md-gateway decides
        every one. The first step the gateway does not run ends the task.
        """
        from robot_md.mcp.tools.execute_task import execute_task_tool

        return await anyio.to_thread.run_sync(
            functools.partial(
                execute_task_tool,
                ctx,
                prompt=prompt,
                context=context,
                dry_run=dry_run,
            )
        )

    # Read-only: grabs one camera frame and runs a detector. Open world: the camera.
    @server.tool(
        **_tool_meta(
            "Find an object with the camera",
            read_only=True,
            destructive=False,
            idempotent=True,
            open_world=True,
        )
    )
    async def vision_find(descriptor_id: str) -> dict:
        """Detect one declared object descriptor. Returns camera-frame XYZ (mm)."""
        from robot_md.mcp.tools import vision_find as vision_find_module

        return await anyio.to_thread.run_sync(
            functools.partial(vision_find_module.vision_find_tool, ctx, descriptor_id=descriptor_id)
        )

    # Destructive: rewrites ROBOT.md frontmatter with yaml.safe_dump (comments and
    # formatting are lost) and replaces any entry with the same id.
    @server.tool(
        **_tool_meta(
            "Record a learned skill",
            read_only=False,
            destructive=True,
            idempotent=True,
            open_world=False,
        )
    )
    def record_skill(
        skill_id: str,
        status: str = "ok",
        validated: list[str] | None = None,
        blocked_by: list[str] | None = None,
        notes: str | None = None,
    ) -> dict:
        """Append/upsert a learned_skills[] entry on the served ROBOT.md."""
        from robot_md.mcp.tools.record_skill import record_skill_tool

        return record_skill_tool(
            ctx,
            skill_id=skill_id,
            status=status,
            validated=validated,
            blocked_by=blocked_by,
            notes=notes,
        )

    # Not read-only: each step publishes to the dashboard event file. probe_direction
    # refuses, so nothing moves; capture and detect read the camera.
    @server.tool(
        **_tool_meta(
            "Discover the scene",
            read_only=False,
            destructive=False,
            idempotent=False,
            open_world=True,
        )
    )
    async def discover(steps: list[dict], mcp_ctx: Context | None = None) -> dict:
        """Run the declarative discovery pipeline.

        Supported steps: capture, detect (camera reads). probe_direction is
        refused: it moved a joint, and motion goes only through
        robot-md-gateway. See
        docs/superpowers/specs/2026-04-19-claude-triad-gap-analysis.md §8.

        FastMCP injects `mcp_ctx` for progress notifications; direct callers
        may omit it and `report_progress` will be skipped.
        """
        from robot_md.mcp.tools.discover import discover_tool

        return await discover_tool(ctx, steps=steps, mcp_ctx=mcp_ctx)

    # Read-only: summarises the manifest loaded at startup.
    @server.tool(
        **_tool_meta(
            "Manifest health summary",
            read_only=True,
            destructive=False,
            idempotent=True,
            open_world=False,
        )
    )
    def doctor_summary() -> dict:
        """Read-only manifest-only sanity check.

        Returns schema status, identity fields, driver summary, HITL gates,
        E-stop config, and registration status. Cheaper and safer than
        `robot-md doctor` (which also probes network + drivers). Use when
        the operator asks "is everything OK", "quick-check", or "what's the
        state of the manifest". For live hardware diagnostics, tell the
        operator to run `robot-md doctor` from the shell.
        """
        return doctor_summary_tool(ctx)

    # ── SP6 spatial-intelligence eval tools ──────────────────────────────────
    # 9 tools wrapping cli/src/robot_md/spatial_eval/* core logic. Each public
    # shim only exposes JSON-serializable args; the underlying *_tool functions
    # have private `_*` injection kwargs for tests, kept off the FastMCP surface.

    # Read-only: reads the manifest and checks an environment variable.
    @server.tool(
        **_tool_meta(
            "Spatial eval preflight",
            read_only=True,
            destructive=False,
            idempotent=True,
            open_world=False,
        )
    )
    def spatial_eval_dry_run() -> dict:
        """Preflight: spatial-eval section, ANTHROPIC_API_KEY, judge camera."""
        from robot_md.mcp.tools.spatial_eval.dry_run import dry_run_tool

        return dry_run_tool(ctx)

    # Writes ROBOT.md, but only inserts a block, and not twice.
    @server.tool(
        **_tool_meta(
            "Add spatial eval section",
            read_only=False,
            destructive=False,
            idempotent=True,
            open_world=False,
        )
    )
    def spatial_eval_init(units: list[str]) -> dict:
        """Scaffold the spatial-eval: section into the served ROBOT.md."""
        from robot_md.mcp.tools.spatial_eval.init import init_tool

        return init_tool(ctx, units=units)

    # Read-only: reads a packaged fixture file.
    @server.tool(
        **_tool_meta(
            "Spatial eval fixture kit",
            read_only=True,
            destructive=False,
            idempotent=True,
            open_world=False,
        )
    )
    def spatial_eval_kit() -> dict:
        """Return the v1 fixture-kit BOM and grid-mat path."""
        from robot_md.mcp.tools.spatial_eval.kit import kit_tool

        return kit_tool(ctx)

    # Not read-only: calls model APIs, which spends credits. Writes no files.
    @server.tool(
        **_tool_meta(
            "Run spatial eval probe track",
            read_only=False,
            destructive=False,
            idempotent=False,
            open_world=True,
        )
    )
    async def spatial_eval_run_probe(
        units: list[str] | None = None, baseline_only: bool = False
    ) -> dict:
        """Run the probe track. Returns Score JSON probe section."""
        from robot_md.mcp.tools.spatial_eval import run_probe as run_probe_module

        return await anyio.to_thread.run_sync(
            functools.partial(
                run_probe_module.run_probe_tool, ctx, units=units, baseline_only=baseline_only
            )
        )

    # Destructive: writes an evidence packet and Score.json, overwriting them when
    # run_dir names an existing run. Signs with the robot key.
    @server.tool(
        **_tool_meta(
            "Run spatial eval execute track",
            read_only=False,
            destructive=True,
            idempotent=False,
            open_world=True,
        )
    )
    async def spatial_eval_run_execute(
        units: list[str] | None = None,
        trials_per_unit: int = 10,
        run_dir: str | None = None,
    ) -> dict:
        """Run the execute track on hardware. Returns Score JSON + run_dir."""
        from pathlib import Path as _Path

        from robot_md.mcp.tools.spatial_eval.run_execute import run_execute_tool

        return await anyio.to_thread.run_sync(
            functools.partial(
                run_execute_tool,
                ctx,
                units=units,
                trials_per_unit=trials_per_unit,
                run_dir=_Path(run_dir) if run_dir else None,
            )
        )

    # Destructive: probe track plus execute track; rewrites Score.json.
    @server.tool(
        **_tool_meta(
            "Run full spatial eval",
            read_only=False,
            destructive=True,
            idempotent=False,
            open_world=True,
        )
    )
    async def spatial_eval_run_full(
        units: list[str] | None = None,
        trials_per_unit: int = 10,
        run_dir: str | None = None,
    ) -> dict:
        """Run both tracks (probe + execute) and merge results."""
        from pathlib import Path as _Path

        from robot_md.mcp.tools.spatial_eval.run_full import run_full_tool

        return await anyio.to_thread.run_sync(
            functools.partial(
                run_full_tool,
                ctx,
                units=units,
                trials_per_unit=trials_per_unit,
                run_dir=_Path(run_dir) if run_dir else None,
            )
        )

    # Read-only: reads an evidence packet and returns a recomputed score.
    @server.tool(
        **_tool_meta(
            "Replay spatial eval score",
            read_only=True,
            destructive=False,
            idempotent=True,
            open_world=False,
        )
    )
    def spatial_eval_replay(run_dir: str) -> dict:
        """Recompute Score JSON from an existing evidence packet without re-running."""
        from pathlib import Path as _Path

        from robot_md.mcp.tools.spatial_eval.replay import replay_tool

        return replay_tool(ctx, run_dir=_Path(run_dir))

    # Read-only: reads the keystore and may GET the RRF public key.
    @server.tool(
        **_tool_meta(
            "Verify spatial eval signature",
            read_only=True,
            destructive=False,
            idempotent=True,
            open_world=True,
        )
    )
    def spatial_eval_verify(score_json: str) -> dict:
        """Verify a Score JSON's RCAN ML-DSA signature.

        Loads the signing keypair from ~/.robot-md/keys/<rrn>.signing.json
        for the score's `rrn` and verifies `rcan_signature` against the
        canonical bytes of the score with `rcan_signature` cleared. Returns
        `attestation: self-attested` on success. Returns a clean
        keystore-miss error if the keypair isn't on disk (the robot was
        registered elsewhere or the keystore was cleaned up). The signer
        side (run_execute_tool emitting an `rcan_signature` on Score.json)
        is a separate follow-up.
        """
        from robot_md.mcp.tools.spatial_eval.verify import verify_tool

        return verify_tool(ctx, score_json=score_json)

    # Network write: POSTs the signed score to RRF. Not idempotent: a resubmit is
    # another submission.
    @server.tool(
        **_tool_meta(
            "Submit spatial eval to RRF",
            read_only=False,
            destructive=False,
            idempotent=False,
            open_world=True,
        )
    )
    async def spatial_eval_submit_to_rrf(run_dir: str) -> dict:
        """Submit signed evidence to RRF §27 (Phase 1 stub for now)."""
        from robot_md.mcp.tools.spatial_eval.submit_to_rrf import submit_to_rrf_tool

        return await anyio.to_thread.run_sync(
            functools.partial(submit_to_rrf_tool, ctx, run_dir=run_dir)
        )

    # Read-only: it reads ~/.robot-md/hotplug-events.jsonl directly and never
    # opens an EventQueue, so a missing queue is not created and malformed
    # lines are counted in the reply, not appended to the file as an alert.
    @server.tool(
        **_tool_meta(
            "Review pending hot-plug events",
            read_only=True,
            destructive=False,
            idempotent=True,
            open_world=False,
        )
    )
    def hotplug_review() -> dict:
        """Return all currently-pending (unresolved) hot-plug events for operator review."""
        from robot_md.mcp.tools.hotplug_review import hotplug_review_tool

        return hotplug_review_tool()

    # Destructive: bind rewrites ROBOT.md frontmatter with yaml.safe_dump.
    # Idempotent: a repeated call on a resolved event returns already_resolved
    # before any write, and a bind whose driver is already declared leaves
    # ROBOT.md byte-identical, so repeating a call changes nothing.
    @server.tool(
        **_tool_meta(
            "Bind or reject a hot-plug event",
            read_only=False,
            destructive=True,
            idempotent=True,
            open_world=False,
        )
    )
    def hotplug_confirm(
        event_id: str,
        decision: str,
        choice_index: int | None = None,
    ) -> dict:
        """Bind or reject a pending hot-plug event. decision is 'bind' or 'reject'."""
        from robot_md.mcp.tools.hotplug_confirm import hotplug_confirm_tool

        return hotplug_confirm_tool(
            event_id=event_id,
            decision=decision,
            choice_index=choice_index,
        )

    # ── Core manifest resources (parity with robot-md-mcp; live-reloaded) ────
    @server.resource(f"robot-md://{robot_name}/identity", mime_type="text/plain")
    def _resource_identity() -> str:
        from robot_md.mcp.resources import identity as _identity

        return _identity(ctx)

    @server.resource(f"robot-md://{robot_name}/context", mime_type="text/markdown")
    def _resource_context() -> str:
        from robot_md.mcp.resources import context as _context

        return _context(ctx)

    @server.resource(f"robot-md://{robot_name}/frontmatter", mime_type="application/json")
    def _resource_frontmatter() -> str:
        from robot_md.mcp.resources import frontmatter as _frontmatter

        return json.dumps(_frontmatter(ctx), indent=2, default=str)

    @server.resource(f"robot-md://{robot_name}/capabilities", mime_type="application/json")
    def _resource_capabilities() -> str:
        from robot_md.mcp.resources import capabilities as _capabilities

        return json.dumps(_capabilities(ctx), indent=2, default=str)

    @server.resource(f"robot-md://{robot_name}/safety", mime_type="application/json")
    def _resource_safety() -> str:
        from robot_md.mcp.resources import safety as _safety

        return json.dumps(_safety(ctx), indent=2, default=str)

    @server.resource(f"robot-md://{robot_name}/body", mime_type="text/markdown")
    def _resource_body() -> str:
        from robot_md.mcp.resources import body as _body

        return _body(ctx)

    # ── Runtime resources ────────────────────────────────────────────────────
    @server.resource(f"robot-md://{robot_name}/learned_skills", mime_type="application/json")
    def _resource_learned_skills() -> str:
        import json

        from robot_md.mcp.resources import learned_skills as _ls

        return json.dumps(_ls(ctx), indent=2)

    @server.resource(f"robot-md://{robot_name}/calibration_status", mime_type="application/json")
    def _resource_calibration_status() -> str:
        import json

        from robot_md.mcp.resources import calibration_status as _cs

        return json.dumps(_cs(ctx), indent=2)

    @server.resource(f"robot-md://{robot_name}/poses", mime_type="application/json")
    def _resource_poses() -> str:
        import json

        from robot_md.mcp.resources import poses as _poses

        return json.dumps(_poses(ctx), indent=2)

    @server.resource(f"robot-md://{robot_name}/recent_invocations", mime_type="application/json")
    def _resource_recent_invocations() -> str:
        import json

        from robot_md.mcp.resources import recent_invocations as _ri

        return json.dumps(_ri(ctx), indent=2)

    @server.resource(f"robot-md://{robot_name}/recent_errors", mime_type="application/json")
    def _resource_recent_errors() -> str:
        import json

        from robot_md.mcp.resources import recent_errors as _re

        return json.dumps(_re(ctx), indent=2)

    # SP-AN v2: hot-plug pending events. Sessions opt in via MCP
    # resources/subscribe; the SessionRegistry routes queue-change emits
    # to every currently-subscribed session.
    from robot_md.mcp.resources.hotplug_pending import URI as _HOTPLUG_PENDING_URI

    @server.resource(_HOTPLUG_PENDING_URI, mime_type="application/json")
    def _resource_hotplug_pending() -> str:
        import json

        from robot_md.mcp.resources.hotplug_pending import build_pending_payload

        return json.dumps(build_pending_payload(), indent=2)

    # ── Prompts (slash commands in Claude Desktop/Code) ──────────────────────
    # Raw robot name for human-readable prompt text (trimmed, not URI-sanitized).
    _raw_robot_name = (ctx.spec.metadata.robot_name if ctx.spec else None) or robot_name

    @server.prompt(
        name="brief-me",
        title=f"Brief me on {_raw_robot_name}",
        description=(
            f"Produce a concise operator briefing on {_raw_robot_name}: identity, "
            "capabilities, safety gates, current registration status. Read the context "
            "resource; do not guess."
        ),
    )
    def _prompt_brief_me() -> list[dict]:
        return [
            {
                "role": "user",
                "content": (
                    f"Read the resource `robot-md://{robot_name}/context` (or its narrower "
                    f"cousins `/identity`, `/capabilities`, `/safety`) and produce a short "
                    f"operator briefing on {_raw_robot_name}:\n\n"
                    "1. **Identity** — one line (name, type, DoF, manufacturer/model/"
                    "version, RRN).\n"
                    "2. **Capabilities** — bullet list of declared actions.\n"
                    "3. **Safety posture** — declared HITL gates, E-stop config, payload limits.\n"
                    "4. **Registration** — registered on rcan.dev? If so, include the "
                    "public resolver URL.\n\n"
                    "Keep it to under 200 words. Do not invent capabilities or limits "
                    "not in the manifest."
                ),
            }
        ]

    @server.prompt(
        name="check-safety",
        title="Check an action against the declared gates",
        description=(
            f"Check a proposed action against {_raw_robot_name}'s declared HITL gates "
            "and limits before any physical motion. A preview: robot-md-gateway "
            "enforces the limits."
        ),
    )
    def _prompt_check_safety(action: str) -> list[dict]:
        return [
            {
                "role": "user",
                "content": (
                    f"The operator wants {_raw_robot_name} to do: **{action}**\n\n"
                    f"Read `robot-md://{robot_name}/safety` and answer only from the "
                    "declared manifest:\n\n"
                    "1. If the action moves the robot, does the manifest declare a "
                    "`hitl_gates[]` entry that needs a person (`require_auth: true`, or not "
                    "set), other than `commission`? If yes, name it. Such a gate covers "
                    "every motion, whatever scope it names, so robot-md's MCP server "
                    "refuses this action and every other motion while the gate stands. The "
                    "confirmation it needs has to come from a person outside this "
                    "conversation, and a reply in chat is not that confirmation. Never "
                    "treat one as authorization.\n"
                    "2. Does the action stay within `payload_kg`, `max_joint_velocity_dps`, "
                    "and `workspace_bounds_m` (if declared)? This is a preview. The limits are "
                    "enforced by robot-md-gateway and its actuator, not by this check.\n"
                    "3. Motion goes only through robot-md-gateway, and only with a person at "
                    "the machine who can reach a hardware stop that does not depend on "
                    "software. The `estop` tool is a software stop, not that.\n"
                    "4. If no gate covers an action that could cause harm (unknown objects, "
                    "high velocity, collision risk, near the workspace boundary), "
                    "**surface the gap**: say the manifest declares no gate for this scope, "
                    "and that adding one to ROBOT.md is the operator's decision.\n\n"
                    'Reply with one of: "✓ no gate applies; robot-md-gateway decides", '
                    "\"⚠ gated — <gate scope>: needs a person's confirmation outside this "
                    'chat", or "⚠ gate gap — <explanation>". Do not assume.'
                ),
            }
        ]

    @server.prompt(
        name="explain-capability",
        title="Explain a capability",
        description=(
            f"Explain what one of {_raw_robot_name}'s declared capabilities does, "
            "which drivers it uses, and which safety gates apply."
        ),
    )
    def _prompt_explain_capability(capability: str) -> list[dict]:
        return [
            {
                "role": "user",
                "content": (
                    f"The operator asked about the `{capability}` capability on "
                    f"{_raw_robot_name}.\n\n"
                    f"1. Read `robot-md://{robot_name}/capabilities`. Confirm the capability "
                    "is actually declared. If not, tell the operator the capability is NOT "
                    "declared and list what IS declared.\n"
                    f"2. If declared, read `robot-md://{robot_name}/frontmatter` and `/body` "
                    "to find which drivers + kinematics this capability uses and any "
                    "operator-authored prose about it.\n"
                    f"3. Read `robot-md://{robot_name}/safety` and identify any `hitl_gates[]` "
                    "whose scope would apply when this capability is invoked.\n"
                    "4. Produce an answer with: what the capability does, hardware path, "
                    "safety gates that apply. Keep to under 150 words."
                ),
            }
        ]

    @server.prompt(
        name="manifest-status",
        title="Quick status check on the ROBOT.md",
        description=(
            f"Run the doctor_summary tool and translate the JSON into a "
            f"human-readable health summary for {_raw_robot_name}."
        ),
    )
    def _prompt_manifest_status() -> list[dict]:
        return [
            {
                "role": "user",
                "content": (
                    f"Call the `doctor_summary` tool and translate its JSON output into a "
                    f"short status report for {_raw_robot_name}:\n\n"
                    "- ✓ Schema valid? (if not, list the errors)\n"
                    "- ✓ Registered on rcan.dev? (if so, note the RRN)\n"
                    "- Drivers: per-driver port/host summary\n"
                    "- HITL gates: count + scopes\n"
                    "- E-stop: software/hardware/response time\n"
                    "- Any obvious gaps or things the operator should know\n\n"
                    "Keep it under 150 words. This is a quick-check, not a full diagnosis "
                    "— for that, suggest the operator run `robot-md doctor` from the shell."
                ),
            }
        ]

    return server


def start_gateway_check(ctx: McpContext, *, timeout_s: float = 2.0) -> threading.Thread:
    """Check once, in the background, whether the configured robot-md-gateway
    has robot-md-gateway#35's safety routes (`check_gateway_generation`).

    When it doesn't, warn on stderr and put the warning in every motion and
    stop result from then on, where Claude, and so the person, sees it.
    Nothing else changes: this server still sends to an older gateway, and
    that gateway still decides. When the check can't tell (no gateway
    answering, or one that lists no routes), it says nothing.
    """

    def _run() -> None:
        if os.environ.get("ROBOT_MD_SKIP_GATEWAY_CHECK") == "1":
            return
        try:
            config = gateway_client.config_for_context(ctx)
            result = gateway_client.check_gateway_generation(config, timeout_s=timeout_s)
        except Exception:  # a check must never take the server down
            return
        if result["result"] == "lacks_safety_routes":
            ctx.gateway_warnings.append(result["detail"])
            print(f"robot-md-mcp: warning: {result['detail']}", file=sys.stderr)

    thread = threading.Thread(target=_run, name="robot-md-gateway-check", daemon=True)
    thread.start()
    return thread


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: robot-md-mcp <ROBOT.md>", file=sys.stderr)
        return 2
    manifest = Path(sys.argv[1])
    try:
        ctx = load_context(manifest)
    except Exception as e:
        print(f"robot-md-mcp: fatal: {e}", file=sys.stderr)
        return 1
    server = build_server(ctx)
    start_gateway_check(ctx)
    server.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
