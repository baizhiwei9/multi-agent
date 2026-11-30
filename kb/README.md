# 角色知识库（每个角色一个目录）

每个角色一个目录，`config/detective_panel.json` 的 `kb.dirs` 配置：

```json
"kb": {
  "enabled": true,
  "dirs": {"analyst_macro": "kb/宏观", "supervisor": "kb/经理",
           "challenger": "kb/质询方", "audit": "kb/审计", "news": "kb/新闻"},
  "rag": {"cmd": "", "top_k": 3, "chunk_chars": 500, "max_chars": 1600}
}
```

- 分析师条目里的 `kb` 优先于 `kb.dirs`；两边都没有 → 该角色不注入知识库（不报错）。
- 支持格式：`.md` / `.markdown` / `.txt`（UTF-8）。加文件即生效，不用改代码。
- 切块：按空行分段，单块不超过 `chunk_chars`；检索词 = 议题 + 分给该角色的事件 + 席位关注点。
- 注入：命中前 `top_k` 块，总量不超过 `max_chars`；无命中且目录只有 ≤5 块时取前 2 块（岗位纪律类小目录）。

## RAG 接法（怎么塞进去是另一个程序的事）

本地兜底是关键词检索。要换成真正的 RAG（向量/混合），配 `kb.rag.cmd` 或环境变量 `KB_RAG_CMD`：

```
kb.rag.cmd = "python /path/to/rag_query.py"
```

调用契约（一行 JSON）：

- stdin：
  ```json
  {"role": "analyst_macro", "dir": "/abs/path/kb/宏观",
   "query": "国常会 降准 …", "top_k": 3, "max_chars": 1600}
  ```
- stdout：
  ```json
  {"chunks": [{"text": "……", "source": "政策传导笔记.md#2", "score": 0.83}]}
  ```
- 非 0 退出码 / stdout 不是合法 JSON / 超时 25s → 自动退回本地检索，并在知识库块里标 `degraded`，不阻断辩论。
- 入库（embedding、分块、增量更新）由该外部程序负责；本仓库只管「按角色目录检索 + 塞进提示词」。
