import time

import pytest

from multi_agent.client import AgentRuntime
from multi_agent.coordinator import CoordinatorAgent
from multi_agent.dbmanager import DBClient, DBManager
from multi_agent.pipelines import PIPELINES
from multi_agent.server import HubServer

TOKEN = "ref-token"
BIG = 30000


def _spec():
    return {
        "name": "refs",
        "concurrency": 2,
        "steps": [
            {"name": "a", "capability": "slow", "action": "big", "params": {}},
            {"name": "b", "capability": "slow", "action": "echo",
             "params": {"digest": "${refs.a.summary}", "bytes": "${refs.a.bytes}",
                        "sha": "${refs.a.sha256}", "ref": "${refs.a.ref}"},
             "depends_on": ["a"]},
            {"name": "c", "capability": "slow", "action": "echo",
             "params": {"full": "${refs.a.body}"}, "depends_on": ["a"]},
            {"name": "d", "capability": "slow", "action": "echo",
             "params": {"legacy": "${steps.a.result}"}, "depends_on": ["a"]},
        ],
    }


@pytest.fixture
def stack(monkeypatch):
    monkeypatch.setenv("MULTI_AGENT_REF_MAX_CHARS", "1000")
    srv = HubServer(host="127.0.0.1", port=0, db_path=":memory:", token=TOKEN)
    srv.start_background()

    dbm = DBManager(":memory:")
    rt_db = AgentRuntime(srv.url, "db-manager",
                         [{"name": "db", "actions": list(DBManager.ACTIONS)}],
                         token=TOKEN, concurrency=4, poll_wait=1)
    dbm.attach(rt_db)
    rt_db.start()

    rt = AgentRuntime(srv.url, "slow-agent",
                      [{"name": "slow", "actions": ["big", "echo"]}],
                      token=TOKEN, concurrency=4, poll_wait=1)
    rt.add_handler("slow", "big", lambda p, c: "y" * BIG)
    rt.add_handler("slow", "echo", lambda p, c: {"got": p})
    rt.start()

    db = DBClient(srv.url, token=TOKEN)
    ca = CoordinatorAgent(srv.url, token=TOKEN, db=db)
    rt_co = AgentRuntime(srv.url, "coordinator",
                         [{"name": "coordinator",
                           "actions": ["start", "status", "runs", "resume", "notify"]}],
                         token=TOKEN, concurrency=2, poll_wait=1)
    ca.attach(rt_co)
    rt_co.start()

    yield srv, ca
    rt_co.stop()
    rt.stop()
    rt_db.stop()
    srv.stop()
    dbm.close()


def test_artifact_meta_and_refs(stack):
    _, ca = stack
    PIPELINES["refs"] = _spec()
    run = ca.coord.start("refs", {})
    snap = ca.coord.wait(run["run_id"], timeout=25)
    assert snap["state"] == "succeeded"
    run_id = run["run_id"]

    meta = snap["steps"]["a"]["artifact"]
    assert meta["bytes"] == BIG
    assert meta["ref"] == f"{run_id}:a"
    assert len(meta["sha256"]) == 16
    assert meta["summary"].endswith("…") and len(meta["summary"]) == 201

    got_b = snap["steps"]["b"]["result"]["got"]
    assert got_b["bytes"] == BIG
    assert got_b["ref"] == f"{run_id}:a"
    assert got_b["sha"] == meta["sha256"]
    assert got_b["digest"] == meta["summary"]

    got_c = snap["steps"]["c"]["result"]["got"]
    assert "已截断" in got_c["full"] and len(got_c["full"]) < BIG

    got_d = snap["steps"]["d"]["result"]["got"]
    assert got_d["legacy"] == "y" * BIG, "旧写法 ${steps.x.result} 必须原样返回全文"