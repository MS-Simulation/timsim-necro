"""The MCP surface (MCP_PLAN.md principle 8).

Always registered (read-only): capabilities, list_presets, describe_preset, list_assets, plan, status,
list_jobs, results. `plan` writes only a plan record and a temporary directory.
Registered only with --allow-run: submit, cancel. Search presets additionally need --allow-search.
There is no signing tool: timsim-mcp generates data, and mzprov-mcp signs it.

Run:  timsim-mcp --config server.toml [--allow-run] [--allow-search] [--transport stdio|streamable-http]
"""
from __future__ import annotations

import argparse
import sys
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

from . import __version__
from .config import ConfigError, ServerConfig, load_config
from .service import Service, ServiceError

INSTRUCTIONS = """\
Generate simulated LC-IMS-MS datasets (timsim v2) from validated presets. You cannot set simulator
flags; you pick a preset and a replicate count within its tested range.

Workflow: capabilities -> list_presets -> describe_preset (read its evidence) -> plan -> submit (needs
run permission) -> status (poll no faster than its retry_after) -> results.

Every preset reports three evidence levels: executable, resource_tested, validated. Tell the user which
levels apply, and do not present an unvalidated preset's output as validated. The server never signs
data; to attest a finished run, use mzprov on its artifacts. Reuse the same idempotency_key when you
retry a submit, so a lost response cannot start the job twice. If you lose a job id, use list_jobs."""

RO = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)

Replicates = Annotated[int, Field(ge=1, le=100, description="Replicate count; must lie in the preset's tested range")]
JobId = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^job-[0-9]{8}-[0-9]{6}-[0-9a-f]{8}$")]
PlanToken = Annotated[str, Field(pattern=r"^plan-[0-9a-f]{32}$")]
IdemKey = Annotated[str, Field(min_length=1, max_length=200,
                               description="Client-chosen key; resubmitting with the same key returns the same job")]
State = Literal["queued", "running", "succeeded", "failed", "cancelled", "interrupted"]


def _call(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except ServiceError as e:
        raise ToolError(str(e)) from e


def build_server(svc: Service) -> MCPServer:
    mcp = MCPServer("timsim", instructions=INSTRUCTIONS, version=__version__)
    cfg: ServerConfig = svc.cfg

    @mcp.tool(annotations=RO)
    def capabilities() -> dict[str, Any]:
        """What this machine can do: permissions, presets runnable here (with the reason if not), free disk
        and RAM, and the necroflow/flow/binaries in use."""
        return _call(svc.capabilities)

    @mcp.tool(annotations=RO)
    def list_presets() -> list[dict[str, Any]]:
        """All presets, each with platform, acquisition, size, tested replicate range and evidence levels."""
        return [p.public() for p in svc.presets.values()]

    @mcp.tool(annotations=RO)
    def describe_preset(preset_id: Annotated[str, Field(max_length=100)]) -> dict[str, Any]:
        """One preset in full: summary, evidence records (what was run, what passed, what failed), resource
        budget, required assets and the frozen simulator configuration."""
        return _call(lambda: svc.preset(preset_id).public(detail=True))

    @mcp.tool(annotations=RO)
    def list_assets() -> list[dict[str, Any]]:
        """Registered input assets (reference blanks, FASTAs, specs) and whether each is present here."""
        return _call(svc.registry.describe)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True,
                                          openWorldHint=False))
    def plan(preset_id: Annotated[str, Field(max_length=100)], replicates: Replicates,
             include_search: bool = False) -> dict[str, Any]:
        """Resolve a preset into the exact runs, check them against the simulator's job contract, and return
        a plan_token bound to the current inputs. Runs nothing. include_search adds the preset's search and
        scoring stage (needs search permission)."""
        return _call(svc.plan, preset_id, replicates, include_search)

    @mcp.tool(annotations=RO)
    def status(job_id: JobId) -> dict[str, Any]:
        """A job's state, current stage, heartbeat age, bounded log tail and retry_after (seconds)."""
        return _call(svc.status, job_id)

    @mcp.tool(annotations=RO)
    def list_jobs(state: State | None = None,
                  limit: Annotated[int, Field(ge=1, le=200)] = 20) -> list[dict[str, Any]]:
        """Recent jobs, newest first; use it to recover job ids."""
        return _call(svc.list_jobs, state, limit)

    @mcp.tool(annotations=RO)
    def results(job_id: JobId) -> dict[str, Any]:
        """Artifact metadata for a finished job: per output, its path relative to server_root, size and
        sha256. A job that did not succeed reports its partial outputs as incomplete."""
        return _call(svc.results, job_id)

    if cfg.allow_run:
        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True,
                                              openWorldHint=False))
        def submit(plan_token: PlanToken, idempotency_key: IdemKey) -> dict[str, Any]:
            """Queue a planned job. Refused if the plan's inputs changed, the queue is full or disk would fall
            below the reserve. The same idempotency_key always returns the same job."""
            return _call(svc.submit, plan_token, idempotency_key)

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True,
                                              openWorldHint=False))
        def cancel(job_id: JobId) -> dict[str, Any]:
            """Cancel a queued or running job. A running job's process tree gets SIGTERM, then SIGKILL after a
            grace period; partial outputs are kept as incomplete."""
            return _call(svc.cancel, job_id)

    return mcp


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="timsim-mcp", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True, help="server TOML (state_dir, assets, ...)")
    ap.add_argument("--allow-run", action="store_true", help="register submit/cancel (runs simulations)")
    ap.add_argument("--allow-search", action="store_true", help="allow presets' search stage (licensed engines)")
    ap.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    ap.add_argument("--host", default="127.0.0.1", help="HTTP bind address; there is no built-in auth")
    ap.add_argument("--port", type=int, default=8000)
    a = ap.parse_args(argv)
    try:
        cfg = load_config(a.config, allow_run=a.allow_run, allow_search=a.allow_search)
        svc = Service(cfg)
    except (ConfigError, ValueError) as e:
        print(f"timsim-mcp: {e}", file=sys.stderr)
        return 2
    svc.start()
    server = build_server(svc)
    try:
        if a.transport == "stdio":
            server.run("stdio")
        else:
            server.run("streamable-http", host=a.host, port=a.port)
    finally:
        svc.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
