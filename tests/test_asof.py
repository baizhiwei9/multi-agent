"""as_of：解析、钳制与流水线注入。

回测/历史复盘的错误不是"算错"，而是"看见未来"。这里核三件事：
1. 解析：几种写法都认，形似日期（2026-02-30）不认；
2. 钳制：晚于今天一律按今天，并留 finding（不静默吞）；
3. 注入：建 run 时校验、步骤声明 `as_of: True` 才注入、模板 `${as_of}` 可用。
"""
import pytest

from multi_agent.client import AgentRuntime
from multi_agent.coordinator import CoordinatorAgent
from multi_agent.dbmanager import DBClient, DBManager
from multi_agent.frameworks import asof
from multi_agent.pipelines import PIPELINES
from multi_agent.server import HubServer

TOKEN = "asof-token"
SEEN = []


# ---------------------------------------------------------------- 单元
def test_normalize_forms():
    assert asof.normalize("2026-11-27") == "2026-11-27"
    assert asof.normalize("20261127") == "2026-11-27"
    assert asof.normalize("2026/11/27") == "2026-11-27"
    assert asof.normalize("2026-11-27T15:00:00") == "2026-11-27"
    assert asof.normalize("2026-02-30") is None      # 形似但不是日期
    assert asof.normalize("") is None
    assert asof.normalize(None) is None


def test_parse_rejects_bad():
    with pytest.raises(ValueError):
        asof.parse("十一月")
    assert asof.parse("20261127") == "2026-11-27"


def test_end_ymd_and_clamp():
    assert asof.end_ymd("2026-11-27") == "20261127"
    assert asof.clamp("2099-01-01") == asof.today()
    assert asof.clamp("2026-11-27") == "2026-11-27"


def test_bind_optional_required_future_and_bad():
    assert asof.bind({}) == (None, [])
    with pytest.raises(ValueError):
        asof.bind({}, require=True)
    value, findings = asof.bind({"as_of": "2099-01-01"})
    assert value == asof.today() and findings, "未来日期要钳制并留 finding"
    with pytest.raises(ValueError):
        asof.bind({"as_of": "not-a-date"})


# ---------------------------------------------------------------- 编排集成
@pytest.fixture
def stack():
    SEEN.clear()
    srv = HubServer(host="127.0.0.1", port=0, db_path=":memory:", token=TOKEN)
    srv.start_background()
    dbm = DBManager(":memory:")
    rt_db = AgentRuntime(srv.url, "db-manager",
                         [{"name": "db", "actions": list(DBManager.ACTIONS)}],
                         token=TOKEN, concurrency=2, poll_wait=1)
    dbm.attach(rt_db)
    rt_db.start()

    rt = AgentRuntime(srv.url, "probe",
                      [{"name": "probe", "actions": ["run"]}],
                      token=TOKEN, concurrency=2, poll_wait=1)

    def _run(p, c):
        SEEN.append(dict(p))
        return {"as_of": p.get("as_of"), "tag": p.get("tag")}

    rt.add_handler("probe", "run", _run)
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


def _pipeline(**params):
    spec = {"name": "asof_probe", "as_of": "required",
            "steps": [{"name": "probe", "capability": "probe", "action": "run",
                       "params": {"tag": "x"}, "as_of": True}]}
    spec.update(params)
    return spec


def test_required_as_of_rejected_at_start(stack):
    """建 run 时就拒绝：格式错不能留到运行期（那时已经跑了一半）。"""
    _, ca = stack
    PIPELINES["asof_probe"] = _pipeline()
    with pytest.raises(ValueError):
        ca.coord.start("asof_probe", {})
    with pytest.raises(ValueError):
        ca.coord.start("asof_probe", {"as_of": "bad"})


def test_as_of_normalized_and_injected(stack):
    _, ca = stack
    PIPELINES["asof_probe"] = _pipeline()
    run = ca.coord.start("asof_probe", {"as_of": "20261127"})
    snap = ca.coord.wait(run["run_id"], timeout=20)
    assert snap["state"] == "succeeded", snap
    assert snap["as_of"] == "2026-11-27", "run 快照要带规范化后的 as_of"
    assert SEEN and SEEN[0]["as_of"] == "2026-11-27", "步骤要收到注入的 as_of"


def test_template_as_of_reaches_params(stack):
    _, ca = stack
    PIPELINES["asof_probe"] = {
        "name": "asof_probe", "as_of": "required",
        "steps": [{"name": "probe", "capability": "probe", "action": "run",
                   "params": {"tag": "${as_of}"}, "as_of": True}]}
    run = ca.coord.start("asof_probe", {"as_of": "2026-11-27"})
    snap = ca.coord.wait(run["run_id"], timeout=20)
    assert snap["state"] == "succeeded", snap
    assert SEEN[0]["tag"] == "2026-11-27", "`${as_of}` 模板应取到 run 级截止日"


def test_step_without_declaration_not_injected(stack):
    """没声明 `as_of: True` 的步骤不注入：塞给不认这个键的 handler 会 TypeError。"""
    _, ca = stack
    PIPELINES["asof_probe"] = {
        "name": "asof_probe", "as_of": "required",
        "steps": [{"name": "probe", "capability": "probe", "action": "run",
                   "params": {"tag": "plain"}}]}
    run = ca.coord.start("asof_probe", {"as_of": "2026-11-27"})
    snap = ca.coord.wait(run["run_id"], timeout=20)
    assert snap["state"] == "succeeded", snap
    assert "as_of" not in SEEN[0], SEEN[0]


def test_installed_production_pipelines_require_as_of(stack):
    """生产/回测项目声明 requires_as_of 后，安装出的流水线缺 as_of 必须在建 run 前拒绝。"""
    from multi_agent.projects import install_pipelines
    from multi_agent.projects.base import Project, ProjectRegistry

    install_pipelines()
    for name in ("stock_matt", "futures_balance", "futures_balance_debate"):
        assert PIPELINES[name].get("as_of") == "required", name
        with pytest.raises(ValueError):
            stack[1].coord.start(name, {})
    # 要求 as_of 的探针项目走 install_pipelines 也能端到端跑通
    reg = ProjectRegistry()

    class ProbeReq(Project):
        name = "probe-req"
        requires_as_of = True
        default_params = {"wrap_up": {"enabled": False},
                          "plan_graph": {"enabled": False}}
        roles = ()
        pipeline = None

    # Project.validate 要求角色非空；直接注册一个最小合法项目（复用 probe capability）
    from multi_agent.projects.base import RoleSpec

    class ProbeReq2(ProbeReq):
        roles = (RoleSpec("probe", ["run"], "probe"),)
        pipeline = {"name": "probe_req", "steps": [
            {"name": "step", "capability": "probe", "action": "run",
             "params": {"tag": "r"}, "as_of": True}]}

    reg.register(ProbeReq2())
    install_pipelines(reg)
    assert PIPELINES["probe_req"].get("as_of") == "required"
    with pytest.raises(ValueError):
        stack[1].coord.start("probe_req", {})
    run = stack[1].coord.start("probe_req", {"as_of": "20261127"})
    snap = stack[1].coord.wait(run["run_id"], timeout=20)
    assert snap["state"] == "succeeded", snap
    assert snap["as_of"] == "2026-11-27"


def test_future_as_of_clamped_with_warning(stack):
    _, ca = stack
    PIPELINES["asof_probe"] = _pipeline()
    run = ca.coord.start("asof_probe", {"as_of": "2099-01-01"})
    snap = ca.coord.wait(run["run_id"], timeout=20)
    assert snap["state"] == "succeeded", snap
    assert snap["as_of"] == asof.today()
    assert any(w.get("step") == "as_of" for w in (snap.get("warnings") or [])), snap.get("warnings")