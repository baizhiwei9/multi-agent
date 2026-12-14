"""研究探索框架：把「探索」变成可审计的轮次，而不是一句口头要求。

两个部件
--------
- ``LazinessAuditor``：对抗式检查一次研究有没有偷懒（没拉源码、用 proxy 顶替、
  结论没证据、只跑一条路径、提前停）。
- ``ExplorationLoop``：最多 7 轮的目标升级；每一轮必须提出**新的可证伪问题**并
  带来新证据，否则这一轮不算数。

设计约束：纯 stdlib、零 token。框架不替模型思考，只负责让"偷懒"变成硬失败。
"""
from .laziness import LazinessAuditor, RunRecord
from .explore import ExplorationLoop, ROUND_GOALS
from .objective import ObjectiveContract, check_artifact, check_plan, demo_contract
from .objectives import Constraint, Metric, ObjectiveSpec, default_spec
from .provenance import SourceRecord, check_source, find_tasks
from .ledger import CompletionLedger, StepRecord, StepSpec

__all__ = ["LazinessAuditor", "RunRecord", "ExplorationLoop", "ROUND_GOALS",
           "ObjectiveContract", "check_plan", "check_artifact", "demo_contract",
           "Metric", "Constraint", "ObjectiveSpec", "default_spec",
           "SourceRecord", "check_source", "find_tasks", "CompletionLedger", "StepRecord", "StepSpec"]
