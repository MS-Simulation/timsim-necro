"""The MCP surface, driven in-process through the SDK client."""
import anyio
import pytest
from mcp import Client

from timsim_mcp.server import build_server

from conftest import PRESET, wait_for


def tools_of(svc):
    async def go():
        async with Client(build_server(svc)) as c:
            return {t.name: t for t in (await c.list_tools()).tools}
    return anyio.run(go)


def test_run_tools_only_with_permission(make_service):
    ro = tools_of(make_service(allow_run=False))
    assert {"capabilities", "list_presets", "describe_preset", "list_assets", "plan", "status", "list_jobs",
            "results"} <= set(ro)
    assert "submit" not in ro and "cancel" not in ro
    assert not any("sign" in n for n in ro)
    rw = tools_of(make_service(allow_run=True))
    assert {"submit", "cancel"} <= set(rw)
    assert rw["cancel"].annotations.destructive_hint is True
    assert ro["status"].annotations.read_only_hint is True


def test_end_to_end_through_mcp(make_service):
    svc = make_service(start=True)

    async def go():
        async with Client(build_server(svc)) as c:
            presets = (await c.call_tool("list_presets", {})).structured_content
            desc = (await c.call_tool("describe_preset", {"preset_id": PRESET})).structured_content
            plan = (await c.call_tool("plan", {"preset_id": PRESET, "replicates": 1})).structured_content
            bad = await c.call_tool("plan", {"preset_id": PRESET, "replicates": 9})
            sub = (await c.call_tool("submit", {"plan_token": plan["plan_token"],
                                                 "idempotency_key": "e2e"})).structured_content
            return presets, desc, plan, bad, sub

    presets, desc, plan, bad, sub = anyio.run(go)
    assert presets["result"][0]["id"] == PRESET
    assert desc["evidence"]["validated"]["status"] is False
    assert bad.is_error and "tested for 1..2" in bad.content[0].text
    jid = sub["job_id"]
    wait_for(lambda: svc.store.get(jid)["state"] == "succeeded")

    async def fin():
        async with Client(build_server(svc)) as c:
            st = (await c.call_tool("status", {"job_id": jid})).structured_content
            res = (await c.call_tool("results", {"job_id": jid})).structured_content
            jobs = (await c.call_tool("list_jobs", {})).structured_content
            caps = (await c.call_tool("capabilities", {})).structured_content
            return st, res, jobs, caps

    st, res, jobs, caps = anyio.run(fin)
    assert st["state"] == "succeeded" and st["retry_after"] is None
    assert res["complete"] and len(res["artifacts"]) == 2
    assert jobs["result"][0]["job_id"] == jid
    assert caps["permissions"] == {"run": True, "search": False, "sign": False}


def test_input_schema_rejects_bad_ids(make_service):
    svc = make_service()

    async def go():
        async with Client(build_server(svc)) as c:
            return await c.call_tool("status", {"job_id": "../../etc"})

    assert anyio.run(go).is_error
