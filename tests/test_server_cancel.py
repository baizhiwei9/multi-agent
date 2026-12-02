# -*- coding: utf-8 -*-
"""无 body 的端点：取消任务不该被强制要求带参数（issue #16）。

`POST /v1/tasks/{id}/cancel` 原来无条件解析 body，空 body 直接 400：
运维脚本 `curl -X POST .../cancel` 必须先塞 `-d '{}'`，很容易踩。
改成「取消类端点空 body 当 `{}`」，其余端点（如提交任务）仍要求 body。
"""
from __future__ import annotations

import http.client
import json

from multi_agent.server import HubServer

TOKEN = "cancel-token"


def _post(port: int, path: str, body: bytes | None = None) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        headers = {"X-Hub-Token": TOKEN, "Content-Type": "application/json"}
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, (json.loads(raw) if raw else {})
    finally:
        conn.close()


def test_cancel_without_body_is_accepted():
    srv = HubServer(host="127.0.0.1", port=0, db_path=":memory:", token=TOKEN)
    srv.start_background()
    try:
        task, _ = srv.hub.store.create(capability="demo", action="echo", params={},
                                       timeout_s=30)
        status, body = _post(srv.port, f"/v1/tasks/{task['id']}/cancel")
        assert status == 200
        assert body["state"] == "canceled"

        # 再取消一次（已终态）也应幂等，而不是 400
        status2, body2 = _post(srv.port, f"/v1/tasks/{task['id']}/cancel")
        assert status2 == 200 and body2["state"] == "canceled"
    finally:
        srv.stop()


def test_cancel_with_body_still_works():
    srv = HubServer(host="127.0.0.1", port=0, db_path=":memory:", token=TOKEN)
    srv.start_background()
    try:
        task, _ = srv.hub.store.create(capability="demo", action="echo", params={},
                                       timeout_s=30)
        status, body = _post(srv.port, f"/v1/tasks/{task['id']}/cancel",
                             body=json.dumps({"reason": "stuck"}).encode())
        assert status == 200 and body["state"] == "canceled"
    finally:
        srv.stop()


def test_submit_without_body_still_rejected():
    """放宽只给「取消」这类无参端点；提交任务仍然必须有 body。"""
    srv = HubServer(host="127.0.0.1", port=0, db_path=":memory:", token=TOKEN)
    srv.start_background()
    try:
        status, body = _post(srv.port, "/v1/tasks")
        assert status == 400
        assert body["error"]["code"] == "bad_request"
    finally:
        srv.stop()
