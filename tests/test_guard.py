"""防偷懒闸门：验证器单元 + 协调者端到端。

覆盖四类典型"少做/伪造"：
- 条数不足 → incomplete
- 同一条重复充数 → forged
- 缺必填字段 → incomplete
- 没有来源凭证 → forged
以及三种处置：fail 收口 / retry 重跑本步 / reflow 打回上游。
"""
import pytest

from multi_agent.client import AgentRuntime
from multi_agent.coordinator import Coordinator
from multi_agent.guard import (Collector, Goal, GuardFailed, evaluate, normalize,
                               sha256_of)
from multi_agent.server import HubServer

TOKEN = "guard-token"


def _records(n, *, dup=False, no_source=False, no_amount=False):
    out = []
    for i in range(n):
        rec = {"id": "same" if dup else f"p{i}", "amount": i * 10}
        if not no_source:
            rec["tool_call_id"] = f"call-{i}"
            rec["response_hash"] = f"h-{i}"
        if no_amount:
            rec.pop("amount")
        out.append(rec)
    return out


@pytest.fixture
def stack():
    srv = HubServer(host="127.0.0.1", port=0, db_path=":memory:", token=TOKEN)
    srv.start_background()
    state = {"sizes": [3], "calls": 0, "seed": [3]}

    rt = AgentRuntime(srv.url, "collector",
                      [{"name": "col", "actions": ["fetch", "seed"]}],
                      token=TOKEN, concurrency=2, poll_wait=1)

    def _fetch(p, c):
        sizes = state["sizes"]
        n = sizes.pop(0) if len(sizes) > 1 else sizes[0]
        state["calls"] += 1
        return {"records": _records(int(n)), "calls": 1}

    def _seed(p, c):
        sizes = state["seed"]
        n = sizes.pop(0) if len(sizes) > 1 else sizes[0]
        return {"n": int(n)}

    rt.add_handler("col", "fetch", _fetch)
    rt.add_handler("col", "seed", _seed)
    rt.start()

    coord = Coordinator(srv.url, token=TOKEN)
    yield srv, coord, state
    rt.stop()
    srv.stop()


def _spec(guard, *, name="g", extra=None):
    step = {"name": "fetch", "capability": "col", "action": "fetch",
            "params": {}, "guard": guard}
    step.update(extra or {})
    return {"name": name, "steps": [step]}


# ───────────────────────────────────────────── 验证器单元
def test_incomplete_when_short():
    v = evaluate({"records": _records(6)}, {"min": 10})
    assert not v["ok"] and v["verdict"] == "incomplete"
    assert v["detail"]["got"] == 6 and v["detail"]["target"] == 10


def test_missing_when_empty_or_no_list():
    assert evaluate({"records": []}, {"min": 1})["verdict"] == "missing"
    assert evaluate({"other": 1}, {"min": 1})["verdict"] == "missing"
    assert evaluate(None, {"min": 1})["verdict"] == "missing"


def test_duplicates_are_forged():
    v = evaluate({"records": _records(10, dup=True)}, {"min": 10, "unique_by": "id"})
    assert v["verdict"] == "forged" and v["detail"]["unique"] == 1


def test_sources_required():
    v = evaluate({"records": _records(3, no_source=True)},
                 {"min": 1, "sources": ["tool_call_id"]})
    assert v["verdict"] == "forged"


def test_required_fields():
    v = evaluate({"records": _records(3, no_amount=True)},
                 {"min": 1, "required": ["id", "amount"]})
    assert v["verdict"] == "incomplete" and v["detail"]["required"] == ["id", "amount"]


def test_estimate_words_blocked():
    v = evaluate({"records": _records(3), "note": "其余按比例推算"},
                 {"min": 1, "forbid_estimate": True})
    assert v["verdict"] == "drift"


def test_preset_and_normalize():
    assert normalize("strict")["unique_by"] == "id"
    assert normalize({"preset": "complete", "min": 5})["min"] == 5
    assert evaluate({"records": _records(2)}, "nonempty")["ok"]


def test_explicit_checks_list():
    v = evaluate({"records": _records(2)},
                 {"checks": [{"type": "min_items", "min": 5}]})
    assert v["verdict"] == "incomplete"


def test_sha_helpers_stable():
    a = sha256_of({"x": 1})
    assert a == sha256_of({"x": 1}) and a != sha256_of({"x": 2})


def test_collector_dedups_and_raises():
    goal = Goal(target_count=3, required_fields=("id", "amount"))
    col = Collector(goal)
    for i in range(2):
        col.add({"id": i, "amount": i}, tool_call_id=f"c{i}", response_hash="h")
    assert col.missing() == 1
    with pytest.raises(GuardFailed) as ei:
        col.assert_complete()
    assert ei.value.code == "incomplete"
    # 重复 add 同一个 key 是覆盖，不是追加：重试不会把 2 条变成 6 条
    col.add({"id": 0, "amount": 9}, tool_call_id="c0", response_hash="h")
    assert len(col.records) == 2
    col.add({"id": 2, "amount": 2}, tool_call_id="c2", response_hash="h")
    assert col.assert_complete()["ok"]


def test_collector_forged_without_source():
    col = Collector(Goal(target_count=1))
    col.add({"id": 1})
    with pytest.raises(GuardFailed) as ei:
        col.assert_complete()
    assert ei.value.code == "forged"


# ───────────────────────────────────────────── 协调者端到端
def test_guard_pass(stack):
    _, coord, _ = stack
    snap = coord.wait(coord.start(_spec({"min": 3}), {})["run_id"], timeout=15)
    assert snap["state"] == "succeeded"
    assert snap["steps"]["fetch"]["guard"]["verdict"] == "pass"


def test_guard_short_fails_run(stack):
    """要 3 条只给 2 条：判 incomplete，run 失败，不降级成"差不多"。"""
    _, coord, state = stack
    state["sizes"] = [2]
    snap = coord.wait(coord.start(_spec({"min": 3}), {})["run_id"], timeout=15)
    assert snap["state"] == "failed"
    step = snap["steps"]["fetch"]
    assert step["state"] == "failed"
    assert step["error"]["code"] == "guard_failed"
    assert step["guard"]["verdict"] == "incomplete"
    assert snap["guard"]["count"] == 1


def test_guard_dup_fails_run(stack):
    _, coord, state = stack

    def _dup(p, c):
        return {"records": _records(3, dup=True), "calls": 1}

    # 直接换掉 handler 的行为：用 sizes 控制不了重复，改用 capability 参数不走
    # —— 这里改用 guard 的 unique_by 判原样数据里的重复键
    state["sizes"] = [3]
    spec = _spec({"min": 3, "unique_by": "missing_key"})
    snap = coord.wait(coord.start(spec, {})["run_id"], timeout=15)
    assert snap["state"] == "failed"
    assert snap["steps"]["fetch"]["guard"]["verdict"] == "forged"


def test_guard_retry_then_pass(stack):
    """第一次只给 2 条，retry 后给 3 条：第二次通过，run 成功。"""
    _, coord, state = stack
    state["sizes"] = [2, 3]
    snap = coord.wait(coord.start(_spec({"min": 3, "on_fail": "retry",
                                         "max_retries": 1}), {})["run_id"], timeout=20)
    assert snap["state"] == "succeeded"
    assert snap["steps"]["fetch"]["guard_retries"] == 1
    assert snap["steps"]["fetch"]["result"]["records"]


def test_guard_retry_exhausted_fails(stack):
    _, coord, state = stack
    state["sizes"] = [2]
    snap = coord.wait(coord.start(_spec({"min": 3, "on_fail": "retry",
                                         "max_retries": 1}), {})["run_id"], timeout=20)
    assert snap["state"] == "failed"
    assert snap["steps"]["fetch"]["error"]["code"] == "guard_failed"


def test_guard_reflow_to_upstream(stack):
    """采集不足 → 打回上游 seed 重做，第二轮拿到足量数据。"""
    _, coord, state = stack
    state["seed"] = [1, 3]
    spec = {"name": "rf", "steps": [
        {"name": "seed", "capability": "col", "action": "seed", "params": {}},
        {"name": "fetch", "capability": "col", "action": "fetch",
         "params": {}, "depends_on": ["seed"],
         "guard": {"min": 3, "on_fail": "reflow"},
         "reflow": {"to": "seed", "on": ["fail"], "max_rounds": 1}},
    ]}
    snap = coord.wait(coord.start(spec, {})["run_id"], timeout=20)
    assert snap["state"] == "succeeded"
    assert snap["steps"]["fetch"].get("guard_retries") is None
    assert snap["steps"]["fetch"]["guard"]["verdict"] == "pass"


def test_guard_reflow_exhausted(stack):
    _, coord, state = stack
    state["seed"] = [1]
    state["sizes"] = [1]          # 上游怎么重做都拿不到 3 条 → 轮次用尽必须失败
    spec = {"name": "rf2", "steps": [
        {"name": "seed", "capability": "col", "action": "seed", "params": {}},
        {"name": "fetch", "capability": "col", "action": "fetch",
         "params": {}, "depends_on": ["seed"],
         "guard": {"min": 3, "on_fail": "reflow"},
         "reflow": {"to": "seed", "on": ["fail"], "max_rounds": 1}},
    ]}
    snap = coord.wait(coord.start(spec, {})["run_id"], timeout=20)
    assert snap["state"] == "failed"


def test_bad_on_fail_rejected_before_run(stack):
    _, coord, _ = stack
    with pytest.raises(ValueError):
        coord.start(_spec({"min": 1, "on_fail": "estimate"}), {})


def test_bad_guard_type_rejected(stack):
    _, coord, _ = stack
    with pytest.raises(ValueError):
        coord.start(_spec({"min": "abc"}), {})
    with pytest.raises(ValueError):
        coord.start(_spec(123), {})


def test_no_guard_untouched(stack):
    """没声明 guard 的步骤行为完全不变（默认不阻断）。"""
    _, coord, state = stack
    state["sizes"] = [2]
    spec = {"name": "plain", "steps": [
        {"name": "fetch", "capability": "col", "action": "fetch", "params": {}}]}
    snap = coord.wait(coord.start(spec, {})["run_id"], timeout=15)
    assert snap["state"] == "succeeded"
    assert "guard" not in snap["steps"]["fetch"]
    assert "guard" not in snap


def test_guard_min_from_params(stack):
    """分母可以来自运行参数，但由调用方给定，模型改不了。"""
    _, coord, _ = stack
    snap = coord.wait(coord.start(_spec({"min": "${params.want}"}),
                                  {"want": 3})["run_id"], timeout=15)
    assert snap["state"] == "succeeded"


def test_env_default_nonempty(stack, monkeypatch):
    """没写 guard、但开了 MULTI_AGENT_GUARD：仍会查"有没有产出"。"""
    _, coord, state = stack
    monkeypatch.setenv("MULTI_AGENT_GUARD", "strict")
    spec = {"name": "env", "steps": [
        {"name": "fetch", "capability": "col", "action": "fetch", "params": {},
         "guard": "nonempty"}]}
    state["sizes"] = [0]
    snap = coord.wait(coord.start(spec, {})["run_id"], timeout=15)
    assert snap["state"] == "failed"
    assert snap["steps"]["fetch"]["guard"]["verdict"] == "missing"

# ───────────────────────────────────────────── 默认就开（不需要任何声明）
def test_default_auto_catches_short_collection(stack):
    """不写 guard：参数里有目标条数，默认就按条数拦。"""
    _, coord, state = stack
    state["sizes"] = [2]
    spec = {"name": "auto", "steps": [
        {"name": "fetch", "capability": "col", "action": "fetch",
         "params": {"target": 3}}]}
    snap = coord.wait(coord.start(spec, {})["run_id"], timeout=15)
    assert snap["state"] == "failed"
    assert snap["steps"]["fetch"]["guard"]["verdict"] == "incomplete"
    assert snap["steps"]["fetch"]["error"]["code"] == "guard_failed"


def test_default_auto_passes_when_enough(stack):
    _, coord, _ = stack
    spec = {"name": "auto2", "steps": [
        {"name": "fetch", "capability": "col", "action": "fetch",
         "params": {"target": 3}}]}
    snap = coord.wait(coord.start(spec, {})["run_id"], timeout=15)
    assert snap["state"] == "succeeded"
    assert snap["steps"]["fetch"]["guard"]["verdict"] == "pass"


def test_default_auto_ignores_steps_without_target(stack):
    """没有分母、结果也不是列表：不判，不留字段——不凭空造失败。"""
    _, coord, state = stack
    spec = {"name": "auto3", "steps": [
        {"name": "seed", "capability": "col", "action": "seed", "params": {}}]}
    snap = coord.wait(coord.start(spec, {})["run_id"], timeout=15)
    assert snap["state"] == "succeeded"
    assert "guard" not in snap["steps"]["seed"]
    assert "guard" not in snap


def test_guard_false_turns_it_off(stack):
    """手空手关：一个 false 就关掉这一步。"""
    _, coord, state = stack
    state["sizes"] = [2]
    spec = {"name": "off1", "steps": [
        {"name": "fetch", "capability": "col", "action": "fetch",
         "params": {"target": 3}, "guard": False}]}
    snap = coord.wait(coord.start(spec, {})["run_id"], timeout=15)
    assert snap["state"] == "succeeded"
    assert "guard" not in snap["steps"]["fetch"]


def test_env_off_disables_default(stack, monkeypatch):
    monkeypatch.setenv("MULTI_AGENT_GUARD", "off")
    _, coord, state = stack
    state["sizes"] = [2]
    spec = {"name": "off2", "steps": [
        {"name": "fetch", "capability": "col", "action": "fetch",
         "params": {"target": 3}}]}
    snap = coord.wait(coord.start(spec, {})["run_id"], timeout=15)
    assert snap["state"] == "succeeded"
    assert "guard" not in snap["steps"]["fetch"]


def test_strict_env_flags_empty_result(stack, monkeypatch):
    """strict 才把"空产出"当失败；默认 auto 不这么做。"""
    monkeypatch.setenv("MULTI_AGENT_GUARD", "strict")
    _, coord, state = stack
    state["sizes"] = [0]
    spec = {"name": "strict1", "steps": [
        {"name": "fetch", "capability": "col", "action": "fetch", "params": {}}]}
    snap = coord.wait(coord.start(spec, {})["run_id"], timeout=15)
    assert snap["state"] == "failed"
    assert snap["steps"]["fetch"]["guard"]["verdict"] == "missing"


def test_require_nonempty_scalar_is_not_missing():
    """strict 的非空检查不能把合法标量结果当成缺少列表。"""
    assert evaluate("done", {"require_nonempty": True})["ok"]
    assert evaluate(123, {"require_nonempty": True})["ok"]
    assert not evaluate("", {"require_nonempty": True})["ok"]


def test_forbid_estimate_scalar_still_scans_text():
    assert evaluate("done", {"forbid_estimate": True})["ok"]
    v = evaluate("其余按比例推算", {"forbid_estimate": True})
    assert not v["ok"] and v["verdict"] == "drift"
