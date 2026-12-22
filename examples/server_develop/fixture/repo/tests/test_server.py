from server import ROUTES, dispatch


def test_login_is_public():
    res = dispatch("POST", "/v1/player/login", role="player")
    assert res["ok"] is True
    assert res["token"]


def test_profile_requires_auth():
    assert dispatch("GET", "/v1/player/profile", role="player")["error"] == "FORBIDDEN"
    assert dispatch("GET", "/v1/player/profile", role="admin")["ok"] is True


def test_ban_requires_service_auth():
    assert dispatch("POST", "/v1/player/ban", role="player")["error"] == "FORBIDDEN"
    assert dispatch("POST", "/v1/player/ban", role="service")["ok"] is True


def test_logout_exists():
    assert ("POST", "/v1/player/logout") in ROUTES
    assert dispatch("POST", "/v1/player/logout", role="admin")["ok"] is True
