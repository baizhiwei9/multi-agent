"""NAT 打洞判定（capability=`nat_punch`，actions=`probe`/`assess`）。

一个技能把"两台内网机器能不能打洞"收敛成一个入口：

    probe   对一端做 NAT 画像（同一 UDP socket 问多个 STUN，识别对称 NAT）
    assess  把两端的画像合起来判定：pass / suspect / fail / unknown

它不替代真实打洞。STUN 只能说明 NAT 映射行为，最终仍要用
`bootstrap.DirectLink`（STUN 换票）或 `nat.HolePuncher`（rendezvous）做一次
真实 PUNCH；本模块只负责先给出可解释的判断和下一步建议。
"""
from __future__ import annotations

import argparse
import json
import socket
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..bootstrap import STUN_SERVERS, make_ticket, parse_ticket, stun_bind

VERDICTS = ("pass", "suspect", "fail", "unknown")


def _pair(value: Any) -> Optional[Tuple[str, int]]:
    if not isinstance(value, (list, tuple)) or len(value) < 2:
        return None
    try:
        return str(value[0]), int(value[1])
    except (TypeError, ValueError):
        return None


def _servers(params: Dict[str, Any]) -> List[Tuple[str, int]]:
    raw = params.get("servers")
    if not raw:
        return list(STUN_SERVERS)
    out: List[Tuple[str, int]] = []
    for item in raw:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            try:
                out.append((str(item[0]), int(item[1])))
            except (TypeError, ValueError):
                continue
        elif isinstance(item, str) and ":" in item:
            host, _, port = item.rpartition(":")
            try:
                out.append((host, int(port)))
            except ValueError:
                continue
    return out or list(STUN_SERVERS)


def probe(params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None
          ) -> Dict[str, Any]:
    """对一端做 NAT 画像；`ok` 表示拿到了至少一个 STUN 映射。"""
    params = params or {}
    agent_id = str(params.get("id") or params.get("agent_id") or "endpoint")
    try:
        local_port = int(params.get("port") or params.get("local_port") or 0)
    except (TypeError, ValueError):
        local_port = 0
    try:
        timeout = float(params.get("timeout") or params.get("stun_timeout") or 1.5)
    except (TypeError, ValueError):
        timeout = 1.5
    servers = _servers(params)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("0.0.0.0", local_port))
        local_port = sock.getsockname()[1]
        samples: List[Dict[str, Any]] = []
        for host, port in servers:
            t0 = time.time()
            try:
                ip = socket.gethostbyname(host)
            except OSError as exc:
                samples.append({"server": f"{host}:{port}", "mapped": None,
                                "ms": round((time.time() - t0) * 1000),
                                "error": f"dns: {exc}"})
                continue
            mapped = stun_bind(sock, (ip, port), timeout=timeout)
            samples.append({"server": f"{host}:{port}",
                            "mapped": list(mapped) if mapped else None,
                            "ms": round((time.time() - t0) * 1000)})
    finally:
        sock.close()

    good = [s for s in samples if s.get("mapped")]
    by_mapping = {tuple(s["mapped"]) for s in good}
    ports = {m[1] for m in by_mapping}
    ips = {m[0] for m in by_mapping}
    # 对称 NAT 的核心特征是「公网端口随目的地变化」；只有 IP 变化、端口一致，
    # 更可能是多出口 / NAT 地址池，据此判对称会把能打洞的场景误报成 suspect。
    port_varies = len(ports) > 1
    multi_egress = not port_varies and len(ips) > 1
    symmetric_hint = port_varies
    first = next(iter(by_mapping), None)
    mapped = list(first) if first else None

    if not mapped:
        nat_type, verdict, can_punch = "unknown", "unknown", None
        reason = ("所有 STUN 服务器都没有返回公网映射（无外网/UDP 被禁/STUN 不可达）；"
                  "无法判断，不要当作可以打洞")
    elif symmetric_hint:
        nat_type, verdict, can_punch = "symmetric", "suspect", None
        reason = ("不同 STUN 服务器返回不同公网端口（映射随目的地变化）→ 疑似对称 NAT，"
                  "单侧对称仍可尝试主动打洞但成功率低，优先准备中继")
    elif multi_egress:
        nat_type, verdict, can_punch = "cone", "pass", True
        reason = ("多个 STUN 服务器返回不同公网 IP、但端口一致 → 多出口/NAT 地址池，"
                  "不是对称 NAT；端口映射仍可预测，打洞通常可行，"
                  "对端看到的地址可能随路径变化")
    elif len(good) >= 2:
        nat_type, verdict, can_punch = "cone", "pass", True
        reason = ("多个 STUN 服务器返回同一映射 → 端口映射与目的地无关"
                  "（cone/开放 NAT），UDP 打洞条件较好")
    else:
        nat_type, verdict, can_punch = "unknown", "suspect", None
        reason = ("只有一个 STUN 成功，无法确认 NAT 是否对称；"
                  "建议再测一次，或直接做真实 PUNCH 验证")

    ticket = (make_ticket((mapped[0], mapped[1]), local_port, agent_id)
              if mapped else None)
    notes = ["probe 必须复用同一个 UDP socket；换 socket 会换掉 NAT 映射",
             "STUN 画像只是预测，最终以双方真实 PUNCH 的结果为准"]
    if symmetric_hint and ticket:
        notes.append("疑似对称 NAT：这张门票对应某个 STUN 目的地，换目的地端口可能变化，"
                     "不能假设对任意 peer 都有效")
    if multi_egress:
        notes.append("检测到多个公网出口 IP（端口一致）：门票里的 IP 只是其中一个出口，"
                     "对端看到的地址可能不同；真实 PUNCH 失败时可重试或走中继")
    return {
        "ok": bool(mapped), "action": "probe", "endpoint": agent_id,
        "local_port": local_port, "mapped": mapped, "samples": samples,
        "good_samples": len(good), "symmetric_hint": symmetric_hint,
        "multi_egress": multi_egress,
        "nat_type": nat_type, "verdict": verdict, "can_punch": can_punch,
        "reason": reason, "ticket": ticket, "notes": notes,
    }


def _endpoint(value: Any) -> Dict[str, Any]:
    """把 ticket / probe 结果 / 简化画像归一化。"""
    if isinstance(value, str):
        try:
            t = parse_ticket(value)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "name": t["agent_id"],
                "mapped": [t["ip"], t["public_port"]],
                "local_port": t["local_port"], "symmetric_hint": None,
                "multi_egress": False,
                "nat_type": "unknown", "source": "ticket"}
    if not isinstance(value, dict):
        return {"ok": False, "error": "端点必须是 ticket 或 probe JSON"}
    if value.get("ok") is False and value.get("error"):
        return {"ok": False, "error": str(value["error"])}
    mapped = _pair(value.get("mapped")) or _pair(value.get("public"))
    ticket = value.get("ticket")
    if mapped is None and isinstance(ticket, str):
        try:
            t = parse_ticket(ticket)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        mapped = (t["ip"], t["public_port"])
    hint = value.get("symmetric_hint")
    nat_type = str(value.get("nat_type") or "").lower()
    if hint is None:
        if nat_type == "symmetric":
            hint = True
        elif nat_type in ("cone", "open", "public"):
            hint = False
    return {"ok": True,
            "name": value.get("endpoint") or value.get("id") or value.get("name") or "?",
            "mapped": list(mapped) if mapped else None,
            "local_port": value.get("local_port"),
            "symmetric_hint": hint, "nat_type": nat_type or "unknown",
            "multi_egress": bool(value.get("multi_egress")),
            "source": value.get("source") or "profile"}


def assess(params: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None
           ) -> Dict[str, Any]:
    """判断两个端点能否打洞；只基于 STUN 画像，不做真实收发。"""
    params = params or {}
    a = _endpoint(params.get("a") or params.get("endpoint_a"))
    b = _endpoint(params.get("b") or params.get("endpoint_b"))
    if not a.get("ok") or not b.get("ok"):
        return {"ok": False, "action": "assess", "verdict": "unknown",
                "can_punch": None, "error": {
                    "a": a.get("error"), "b": b.get("error")},
                "reason": "至少一个端点描述无法解析",
                "recommendation": "修正 ticket / probe JSON 后重试"}
    reasons: List[str] = []
    if not a.get("mapped") or not b.get("mapped"):
        verdict, can_punch = "unknown", None
        reasons.append("至少一端没有公网映射（STUN 未成功或未提供 mapped）")
        recommendation = "直接在两端做真实 PUNCH；若仍无映射，走中继"
        relay = True
    else:
        sa, sb = a.get("symmetric_hint"), b.get("symmetric_hint")
        if sa is True and sb is True:
            verdict, can_punch = "fail", False
            reasons.append("两端都疑似对称 NAT（映射随目的地变化），UDP 打洞通常不可行")
            recommendation = "直接走中继：nat.RendezvousServer 或 signal/ntfy；不要反复重试消耗时间"
            relay = True
        elif sa is True or sb is True:
            verdict, can_punch = "suspect", None
            which = "a" if sa is True else "b"
            reasons.append(f"端点 {which} 疑似对称 NAT；单侧对称时只有在它主动发起、"
                           "另一侧被动 wait_punch 的拓扑下才可能成功")
            recommendation = ("让非对称/固定侧被动等待，对称侧主动打；"
                              "同时准备中继回退，不要把 suspect 当 pass")
            relay = True
        elif sa is False and sb is False:
            verdict, can_punch = "pass", True
            reasons.append("两端映射均可预测（多次 STUN 得到相同地址，cone/开放 NAT）")
            if a.get("multi_egress") or b.get("multi_egress"):
                reasons.append("某一端有多个公网出口 IP、端口一致：不是对称 NAT，"
                               "但对方看到的地址可能随路径变化，打洞失败时可重试或回退中继")
            recommendation = ("先让一端发起、另一端等待（active/passive）；"
                              "连接成功后立刻用业务帧确认，失败再回退中继")
            relay = False
        else:
            verdict, can_punch = "suspect", None
            reasons.append("缺少对称 NAT 判定信息（例如只给了 ticket，没有 probe 结果）")
            recommendation = "两端各跑一次 probe 拿到 symmetric_hint 后再 assess"
            relay = True
    return {
        "ok": True, "action": "assess", "verdict": verdict,
        "can_punch": can_punch, "endpoints": {"a": a, "b": b},
        "reasons": reasons, "recommendation": recommendation,
        "relay_recommended": relay,
        "live_verification": ("用 multi_agent.bootstrap join 或 multi-agent punch "
                              "在两端做一次真实 PUNCH；diagnose 可看卡在哪一步"),
        "notes": ["assess 只基于 STUN 观察，不等价于真实打洞成功"],
    }


def register(runtime: Any, capability: str = "nat_punch") -> None:
    runtime.add_handler(capability, "probe", probe)
    runtime.add_handler(capability, "assess", assess)


def _load_endpoint(text: str) -> Any:
    raw = (text or "").strip()
    if not raw:
        raise ValueError("端点参数为空")
    if raw.startswith("{"):
        return json.loads(raw)
    path = Path(raw)
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return raw


def _print_probe(out: Dict[str, Any], json_mode: bool) -> None:
    if json_mode:
        sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
        return
    sys.stdout.write(
        f"[{str(out.get('verdict')).upper()}] {out.get('endpoint')} "
        f"mapped={out.get('mapped')} nat={out.get('nat_type')} "
        f"symmetric_hint={out.get('symmetric_hint')}\n")
    sys.stdout.write(f"  {out.get('reason')}\n")
    if out.get("ticket"):
        sys.stdout.write(f"  ticket: {out['ticket']}\n")


def _print_assess(out: Dict[str, Any], json_mode: bool) -> None:
    if json_mode:
        sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
        return
    sys.stdout.write(
        f"[{str(out.get('verdict')).upper()}] can_punch={out.get('can_punch')}\n")
    for reason in out.get("reasons") or []:
        sys.stdout.write(f"  - {reason}\n")
    sys.stdout.write(f"  建议：{out.get('recommendation')}\n")
    sys.stdout.write(f"  真实验证：{out.get('live_verification')}\n")


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m multi_agent.integrations.punch_check",
        description="判断两个端点能不能 UDP 打洞（STUN NAT 画像 + 端点判定）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("probe", help="给一端做 NAT 画像 / 出 ticket")
    p.add_argument("--id", default="endpoint")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--timeout", type=float, default=1.5)
    p.add_argument("--json", action="store_true")
    a = sub.add_parser("assess", help="合并两端画像判断能不能打洞")
    a.add_argument("--a", required=True, help="ticket / probe JSON 文件 / JSON 字符串")
    a.add_argument("--b", required=True)
    a.add_argument("--json", action="store_true")
    args = ap.parse_args(list(argv) if argv is not None else None)

    if args.cmd == "probe":
        out = probe({"id": args.id, "port": args.port, "timeout": args.timeout})
        _print_probe(out, args.json)
        return 0 if out.get("ok") else 1
    try:
        out = assess({"a": _load_endpoint(args.a), "b": _load_endpoint(args.b)})
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"端点读取失败：{exc}\n")
        return 2
    _print_assess(out, args.json)
    if not out.get("ok"):
        return 2
    return {"pass": 0, "suspect": 1, "unknown": 1, "fail": 2}.get(
        str(out.get("verdict")), 1)


if __name__ == "__main__":
    raise SystemExit(main())
