# 示例服务端设计

- `POST /v1/player/login`：公开登录接口。
- `GET /v1/player/profile`：需要玩家/管理员鉴权。
- `POST /v1/player/ban`：封禁玩家，只允许管理员/服务角色调用。
- `POST /v1/player/logout`：登出，需要鉴权；幂等键 `request_id`。
