# -*- coding: utf-8 -*-
"""Hub 重启恢复：`assigned` 残留不能无脑重派（issue #17）。

旧行为是启动时把所有 queued/assigned 全量重派：
- 卡了很久的 assigned 可能已经在旧进程里产生了副作用（写库、落文件），重跑等于二次执行；
- 残留多时启动瞬间开几十个线程抢 Agent，`registry.next()` 会把候选全标 tried 然后 no_agent。
"""
from __future__ import annotations

import time

from multi_agent.hub import Hub


def _task(hub: Hub, state: str, *, timeout_s: float = 10.0,
          age_s: float = 0.0, attempts: int = 0) -> str:
    task, _ = hub.store.create(capability="demo", action="echo", params={},
                               timeout_s=timeout_s)
    hub.store.update(task["id"], state=state, agent_id="a-old" if state == "assigned" else None,
                     attempts=attempts)
    if age_s:
        # store.update 会把 updated 拨到“现在”，这里借底层连接把时间拨回去，
        # 模拟「Hub 崩溃前派出去的任务」。
        with hub.store._lock:
            hub.store._conn.execute("UPDATE tasks SET updated=? WHERE id=?",
                                    (time.time() - age_s, task["id"]))
            hub.store._conn.commit()
    return task["id"]


def test_stale_assigned_is_timed_out_instead_of_redispatched():
    hub = Hub(db_path=":memory:")
    try:
        task_id = _task(hub, "assigned", timeout_s=10, age_s=60, attempts=1)

        assert hub.recover() == 0                     # 不重派

        snap = hub.store.get(task_id)
        assert snap["state"] == "timeout"
        assert snap["error"]["code"] == "recover_stale"
        events = [e["event"] for e in hub.store.events(task_id)]
        assert "timeout" in events and "assigned" not in events[-1:]
    finally:
        hub.store.close()


def test_fresh_assigned_defaults_to_no_redispatch():
    """issue #204：刚派出去的任务也可能已产生副作用，默认只标记不重派。"""
    hub = Hub(db_path=":memory:")
    try:
        task_id = _task(hub, "assigned", timeout_s=10, age_s=0, attempts=1)

        assert hub.recover() == 0

        snap = hub.store.get(task_id)
        assert snap["state"] == "failed"
        assert snap["error"]["code"] == "recover_possibly_executed"
    finally:
        hub.store.close()


def test_fresh_assigned_is_redispatched_with_allow_reexecute():
    hub = Hub(db_path=":memory:")
    try:
        task_id = _task(hub, "assigned", timeout_s=10, age_s=0, attempts=1)

        assert hub.recover(allow_reexecute=True) == 1

        deadline = time.time() + 5
        while time.time() < deadline:
            snap = hub.store.get(task_id)
            if snap["state"] in ("failed", "timeout", "succeeded", "canceled"):
                break
            time.sleep(0.02)
        assert hub.store.get(task_id)["state"] in ("failed", "timeout", "canceled")
    finally:
        hub.store.close()


def test_recover_caps_how_many_tasks_are_dispatched():
    hub = Hub(db_path=":memory:")
    try:
        for _ in range(5):
            _task(hub, "queued", timeout_s=10)

        assert hub.recover(max_dispatch=2) == 2        # 不是 5

        # 被派出去的 2 条会因为没有 Agent 而收尾；剩下 3 条必须原样留在
        # queued，等下一次 recover / 重启再处理。
        deadline = time.time() + 5
        while time.time() < deadline:
            if hub.store.count_by_state().get("queued") == 3:
                break
            time.sleep(0.02)
        assert hub.store.count_by_state().get("queued") == 3
    finally:
        hub.store.close()
