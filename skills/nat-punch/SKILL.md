---
name: nat-punch
description: 判断两个端点能不能 UDP 打洞：STUN 测 NAT 画像、端点判定 pass/suspect/fail、再给真实 PUNCH 验证入口；对称 NAT 明确建议中继
tags: nat, punch, stun, udp, p2p, punch-check, relay
---

# 两个端点能不能打洞

能力：`multi_agent.integrations.punch_check`
（Hub 上 `nat_punch/probe`、`nat_punch/assess`；CLI 同模块）。
底层复用 `multi_agent.bootstrap`（STUN / 门票 / DirectLink）和
`multi_agent.nat`（rendezvous / 中继），不重复实现打洞协议。

## 什么时候用

- 两台内网机器要不要尝试 UDP 直连、还是直接走中继。
- 拿到两个端点的 ticket / STUN 画像，需要一个明确的“能不能打洞”结论。
- 已经把 `bootstrap` 和 `nat` 两套打洞能力放一起了，这里就是统一判断入口。

## 步骤

1. **两端各跑一次 probe**（必须在各自机器上，且复用同一个 UDP socket）：

   ```bash
   python -m multi_agent.integrations.punch_check probe \
     --id my-agent --port 8792 --json > my-probe.json
   ```

   probe 会一次询问多个 STUN 服务器：公网**端口**随目的地变化 → `symmetric`；
   端口一致、仅出口 IP 不同（多出口 / NAT 地址池）→ `cone`，并同时给出
   `multi_egress=true`；只成功一个 → `unknown`；一个都没成功 → `ok=false`。

2. **合并两端画像做判定**：

   ```bash
   python -m multi_agent.integrations.punch_check assess \
     --a a-probe.json --b b-probe.json --json
   ```

   也可以直接传两个 ticket，但 ticket 不带 NAT 行为信息，结论只能是
   `suspect`，不要当 `pass`。

3. **判读**：

   | verdict | can_punch | 含义 |
   |---|---|---|
   | `pass` | `true` | 两端端口映射都可预测（多次 STUN 端口一致，cone/开放 NAT；含多出口 IP） |
   | `suspect` | `null` | 单侧疑似对称 NAT，或缺 probe 信息；可能可行，需按建议定向尝试 |
   | `fail` | `false` | 两端都疑似对称 NAT；打洞通常不可行，直接走中继 |
   | `unknown` | `null` | 至少一端没有公网映射，无法判断 |

   - 单侧对称：让疑似对称侧**主动发起**，另一侧被动 `wait_punch`；同时准备中继，
     不要把它记成通过。
   - 两端都对称或严格防火墙：用 `nat.RendezvousServer` 或 `signal`/ntfy 中继，
     不要反复消耗时间尝试打洞。

4. **真实打洞验证**（STUN 画像只是预测，最终以双向 PUNCH 为准）：

   ```bash
   # STUN 换票 + DirectLink 直连
   python -m multi_agent.bootstrap ticket --id my-agent
   python -m multi_agent.bootstrap join --id my-agent --peer-ticket '<对方门票>'

   # rendezvous / 中继
   multi-agent punch --rendezvous <公网IP>:8791 --id agent-a --peer agent-b --token ...
   multi-agent diagnose --rendezvous <公网IP>:8791 --peer agent-b --token ...
   ```

   真实 PUNCH 返回 `direct` 才算直连打通；返回 `relay` / `failed` 时必须如实记录，
   走对应中继。

## 硬边界

- probe/assess 只做 STUN 画像与判断，不做业务收发；不要声称“已经打通”。
- 没有公网映射是 `unknown`，不是 `pass`；ticket-only 是 `suspect`。
- 对称 NAT 只建议中继或定向主动尝试；两端都对称直接判 `fail`。
- 只有出口 IP 不同、端口一致（`multi_egress=true`）不是对称 NAT，判 `pass`，
  但对方看到的地址可能随路径变化，失败时重试或回退中继。
- 同一个 UDP socket 必须贯穿 STUN / PUNCH / 业务数据，换 socket 映射就变了。
- 结果是判断不是保证；生产用 `bootstrap join` 或 `nat.HolePuncher` 做最终验证。
