"""同一套探索引擎，跑两个完全不同的领域——证明它跟"投资角色"没关系。

    python examples/exploration_search/run.py

两个域都只做两件事：`expand`（怎么派生下一批候选）与 `evaluate`（怎么打分）。
引擎负责选择/扩展/剪枝/回溯。

⚠️ 两个 `evaluate` 都是**确定性玩具模型**（不联网、不读行情、不做湿实验），
只为演示机制：换真实验证器（回测脚本、assay 结果、测试套件）就是真探索。
没接真验证器时不要拿这些分数当结论。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from multi_agent.projects.researcher import exploration as EX      # noqa: E402


# ═══════════════════════════════════════ 域一：策略收益研究（参数网格）
def strategy_expand(spec, k, node):
    """从当前参数组派生邻居：回看期 ±20 天、阈值 ±0.2 倍标准差。"""
    if spec is None:
        return [{"lookback": 40}, {"lookback": 60}, {"lookback": 120}]
    out = []
    if spec["lookback"] != 120:
        out.append({"lookback": min(240, spec["lookback"] + 60)})
    if spec["lookback"] > 20:
        out.append({"lookback": spec["lookback"] - 20})
    return out[:k]


def strategy_evaluate(spec):
    """玩具回测：收益随回看期先升后降（60 天附近最好），回撤超限直接判不可行。"""
    lb = int(spec.get("lookback") or 0)
    if lb < 20 or lb > 250:
        return {"ok": False, "score": 0.0, "reasons": [f"回看期 {lb} 天超出可回测范围"]}
    annual = 0.18 * (1 - abs(lb - 60) / 200.0)          # 60 天附近峰值
    drawdown = 0.06 + abs(lb - 60) / 1000.0
    if drawdown > 0.15:
        return {"ok": False, "score": 0.0,
                "reasons": [f"回撤 {drawdown:.1%} 超过 15% 预算"]}
    return {"ok": True, "score": round(annual * 100, 3),
            "reasons": [f"年化 {annual:.2%} / 回撤 {drawdown:.1%}"]}


# ═══════════════════════════════════════ 域二：药物研究（先导化合物优化）
def drug_expand(spec, k, node):
    """从母核上换取代基：每个位点加一个甲基/氟，或延长碳链。"""
    if spec is None:
        return [{"core": "A", "logp": 2.0}, {"core": "B", "logp": 2.0}]
    out = []
    for delta in (0.5, 1.0, -0.5):
        out.append({"core": spec["core"], "logp": round(spec["logp"] + delta, 1)})
    return out[:k]


def drug_evaluate(spec):
    """玩具 assay：活性在 logP≈3.0 最高，logP>4.5 判溶解度不可行（剪枝）。"""
    logp = float(spec.get("logp") or 0)
    if logp > 4.5:
        return {"ok": False, "score": 0.0, "reasons": [f"logP {logp} 溶解度不达标"]}
    ic50 = 8.5 - 1.4 * abs(logp - 3.0)                 # pIC50，峰在 3.0
    return {"ok": True, "score": round(ic50, 3),
            "reasons": [f"pIC50≈{ic50:.2f}（阈值 7.0 才算先导）"]}


def run(title, expand, evaluate, root, depth, max_evals):
    print(f"\n{'=' * 64}\n{title}\n{'=' * 64}")
    out = EX.search(expand, evaluate,
                    settings={"enabled": True, "breadth": 3, "depth": depth,
                              "max_evals": max_evals, "ucb_c": 1.2},
                    root=root)
    print(EX.format_tree(out))
    if out["ok"]:
        print(f"\n最优：{out['best']['spec']}  分数 {out['best']['score']}")
        print(f"回溯链：{' → '.join(str(s) for s in out['best']['path'])}")
    else:
        print("\n没有合格候选（全部被剪）")
    return out


if __name__ == "__main__":
    # 默认关：光有引擎不会自己跑，要显式 enabled
    print("默认配置：", {k: EX.settings()[k] for k in ("enabled", "breadth", "depth", "max_evals")})
    print("提示词触发：", EX.resolve({}, goal="帮我探索一下这个策略是不是能有更好收益")["triggered_by"])

    run("域一 · 策略收益：回看期该取多少天", strategy_expand, strategy_evaluate,
        root={"lookback": 60}, depth=2, max_evals=10)
    run("域二 · 药物研究：母核 A 的 logP 往哪调", drug_expand, drug_evaluate,
        root={"core": "A", "logp": 2.0}, depth=3, max_evals=10)