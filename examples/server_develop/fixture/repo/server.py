"""最小服务端示例：路由、鉴权与几个玩家接口。"""

ROUTES = {}


def route(method, path, auth=False):
    def deco(fn):
        ROUTES[(method, path)] = {"auth": bool(auth), "handler": fn}
        return fn
    return deco


def dispatch(method, path, payload=None, role="player"):
    payload = payload or {}
    item = ROUTES.get((method, path))
    if not item:
        return {"ok": False, "error": "NOT_FOUND"}
    if item["auth"] and role not in ("admin", "service"):
        return {"ok": False, "error": "FORBIDDEN"}
    return item["handler"](payload, role)


@route("POST", "/v1/player/login", auth=False)
def login(payload, role):
    return {"ok": True, "token": "token-1"}


@route("GET", "/v1/player/profile", auth=True)
def profile(payload, role):
    return {"ok": True, "player_id": payload.get("player_id") or "p-1"}


@route("POST", "/v1/player/ban", auth=False)
def ban(payload, role):
    return {"ok": True, "banned": payload.get("player_id") or "p-1"}
