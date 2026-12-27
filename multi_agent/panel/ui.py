"""管理面板页面（单文件、无外部依赖，塞进服务端直接吐）。

页面按「人怎么用」排，不按数据结构排：
1. 先看家底：多少 Agent / 角色 / 技能 / 知识库 / 模型，谁能派活、谁不能（为什么不能）；
2. 再看小组：每个 Agent 一行，角色=员工，标出忙/空闲/已认领，能直接认领或派活；
3. 挂载关系单独一张表：角色 → Agent → 模型 → 技能 → 知识库，一眼看出挂在哪一级；
4. 最后是任务与模板：派过的活、待认领的活。

所有能力开关都走服务端判断（`PanelState`），页面只负责把失败原因原样显示出来——
不在前端重复一遍「模型有没有配」的规则，否则两边迟早不一致。
"""
from __future__ import annotations

PANEL_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Multi-Agent 管理面板</title>
<style>
  :root { color-scheme: light dark; --bg:#f6f7f9; --fg:#1b1c1f; --card:#fff; --line:#8883;
          --muted:#6a6b70; --blue:#0b6bcb; --green:#1a7f37; --red:#b42318; --amber:#9a6700; }
  @media (prefers-color-scheme: dark) {
    :root { --bg:#141416; --fg:#e9e9ec; --card:#1d1d21; --muted:#9a9aa2; --line:#5554; }
  }
  * { box-sizing: border-box; }
  body { font: 14px/1.55 -apple-system, "Segoe UI", "Noto Sans SC", sans-serif;
         margin: 0; padding: 18px 22px 70px; background: var(--bg); color: var(--fg); }
  h1 { font-size: 19px; margin: 0; }
  h2 { font-size: 15px; margin: 24px 0 10px; display: flex; align-items: center; gap: 8px; }
  h2 .count { font-weight: 400; font-size: 12px; color: var(--muted); }
  .top { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
  .badge { font-size: 12px; padding: 2px 8px; border-radius: 999px; border: 1px solid var(--line);
           color: var(--muted); white-space: nowrap; }
  .badge.mode { color: var(--blue); border-color: var(--blue); }
  .badge.ok { color: var(--green); border-color: var(--green); }
  .badge.bad { color: var(--red); border-color: var(--red); }
  .sub { color: var(--muted); margin: 6px 0 4px; }
  button { font: inherit; font-size: 12.5px; padding: 4px 10px; border-radius: 6px;
           border: 1px solid var(--line); background: var(--card); color: var(--fg);
           cursor: pointer; }
  button:hover:not(:disabled) { border-color: var(--blue); color: var(--blue); }
  button:disabled { opacity: .45; cursor: not-allowed; }
  button.primary { border-color: var(--blue); color: var(--blue); }
  code, .mono { font-family: ui-monospace, Menlo, monospace; font-size: 12px; }
  .muted { color: var(--muted); }
  .ok { color: var(--green); } .bad { color: var(--red); } .warn { color: var(--amber); }
  .metrics { display: flex; gap: 9px; flex-wrap: wrap; margin-top: 10px; }
  .metric { background: var(--card); border: 1px solid var(--line); border-radius: 9px;
            padding: 7px 13px; min-width: 92px; }
  .metric b { display: block; font-size: 19px; line-height: 1.3; }
  .metric span { font-size: 11.5px; color: var(--muted); }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(330px, 1fr)); gap: 10px; }
  .card { background: var(--card); border: 1px solid var(--line); border-radius: 10px;
          padding: 11px 13px; }
  .card h3 { font-size: 14px; margin: 0 0 2px; display: flex; align-items: center; gap: 7px;
             flex-wrap: wrap; }
  .row { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; }
  .roles { margin: 7px 0 6px; display: flex; flex-direction: column; gap: 4px; }
  .role { display: flex; gap: 7px; align-items: center; padding: 3px 7px;
          border: 1px dashed var(--line); border-radius: 7px; flex-wrap: wrap; }
  .role .nm { font-weight: 600; }
  .chip { font-size: 11.5px; padding: 1px 7px; border-radius: 999px;
          background: color-mix(in srgb, var(--blue) 9%, transparent);
          border: 1px solid var(--line); color: var(--muted); white-space: nowrap; }
  .st-idle { color: var(--green); } .st-claimed { color: var(--amber); } .st-busy { color: var(--blue); }
  table { width: 100%; border-collapse: collapse; background: var(--card); font-size: 13px; }
  th, td { text-align: left; padding: 5px 8px; border-bottom: 1px solid var(--line);
           vertical-align: top; }
  th { color: var(--muted); font-weight: 600; font-size: 12px; }
  .box { background: var(--card); border: 1px solid var(--line); border-radius: 10px; padding: 11px 13px; }
  input, select, textarea { font: inherit; font-size: 13px; padding: 5px 7px; border-radius: 6px;
                            border: 1px solid var(--line); background: var(--bg); color: var(--fg); }
  textarea { width: 100%; min-height: 54px; font-family: ui-monospace, Menlo, monospace; }
  .form { display: flex; gap: 8px; flex-wrap: wrap; align-items: flex-end; }
  .form label { display: flex; flex-direction: column; gap: 3px; font-size: 12px; color: var(--muted); }
  #toast { position: fixed; right: 18px; bottom: 18px; max-width: 460px; padding: 9px 13px;
           border-radius: 9px; background: var(--card); border: 1px solid var(--line);
           box-shadow: 0 6px 22px #0003; display: none; white-space: pre-wrap; }
  .hidden { display: none; }
  details > summary { cursor: pointer; color: var(--muted); font-size: 12.5px; }
  details textarea { width: 100%; }
  /* 统计柱状图：纯 DOM 柱，不引外部图表库 */
  .bars { display: flex; gap: 8px; align-items: flex-end; padding: 6px 2px 0;
          min-height: 150px; overflow-x: auto; }
  .bar-wrap { display: flex; flex-direction: column; align-items: center; gap: 2px;
              min-width: 46px; }
  .bar { width: 24px; border-radius: 4px 4px 0 0; background: var(--blue); }
  .bar.ok { background: var(--green); } .bar.warn { background: var(--amber); }
  .bar.bad { background: var(--red); } .bar.mute { background: #94a3b8; }
  .bar-val { font-size: 11px; color: var(--muted); }
  .bar-lb { font-size: 11px; color: var(--muted); max-width: 64px; overflow: hidden;
            text-overflow: ellipsis; white-space: nowrap; }
  .bar-stack { display: flex; flex-direction: column-reverse; width: 24px; gap: 1px; }
  .bar-seg { width: 24px; }
  mark { background: #fde68a; color: #111; border-radius: 2px; padding: 0 1px; }
  #filterBar .form label { min-width: 120px; }
</style>
</head>
<body>
<div class="top">
  <h1 id="title">管理面板</h1>
  <span class="badge mode" id="mode">panel</span>
  <span class="badge" id="hub">Hub 未配置</span>
  <span class="badge" id="src"></span>
  <span style="flex:1"></span>
  <button onclick="goHome()">← 园区管理台</button>
  <button class="primary" onclick="openLatestDag()">看最近一轮 DAG</button>
  <button onclick="load()">刷新</button>
  <button onclick="reloadProfile()">重载 profile</button>
</div>
<div class="sub" id="desc"></div>
<div class="metrics" id="metrics"></div>
<div id="warnings"></div>
<div id="dataInterface"></div>

<h2>统计 <span class="count" id="statsNote"></span></h2>
<div class="box">
  <div class="grid" style="grid-template-columns:repeat(auto-fit,minmax(300px,1fr))">
    <div><div class="sub">每个 Agent 的角色构成（在跑 / 已认领 / 空闲）</div>
      <div id="chartAgents"></div></div>
    <div><div class="sub">角色状态分布</div><div id="chartStates"></div></div>
    <div><div class="sub">模型档位使用数（谁在用）</div><div id="chartModels"></div></div>
  </div>
  <div class="sub muted" style="margin-top:6px">图表跟着下面的搜索 / 筛选联动；鼠标悬停看明细。</div>
</div>

<h2>搜索与筛选 <span class="count" id="filterScope">作用于 Agent / 角色 / 技能 / 知识库 / 模型</span></h2>
<div class="box" id="filterBar">
  <div class="form">
    <label style="flex:1;min-width:240px">关键字
      <input id="q" placeholder="Agent / 角色 / 技能 / 知识库 / 模型" oninput="applyFilters()">
    </label>
    <label>Agent<select id="fAgent" onchange="applyFilters()"><option value="">全部</option></select></label>
    <label>角色状态<select id="fState" onchange="applyFilters()">
      <option value="">全部</option><option value="idle">空闲</option>
      <option value="claimed">已认领</option><option value="busy">在跑</option></select></label>
    <label>模型类别<select id="fKind" onchange="applyFilters()">
      <option value="">全部</option><option value="think">思考</option>
      <option value="judge">判别</option><option value="none">无模型</option></select></label>
    <label>能否派活<select id="fDeploy" onchange="applyFilters()">
      <option value="">全部</option><option value="ok">可派活</option>
      <option value="no">不可派活</option></select></label>
    <button onclick="resetFilters()">重置</button>
    <span class="muted" id="filterHit"></span>
  </div>
</div>

<h2>正在执行 <span class="count" id="runningCount"></span></h2>
<div class="box" id="runningBox"></div>

<h2>安排工作 <span class="count">给当前公司/部门输入目标或命令</span></h2>
<div class="box">
  <div class="form">
    <label style="flex:1;min-width:280px">工作内容 / 目标
      <textarea id="quickGoal" rows="2" placeholder="例如：分析今日半导体板块资金面并给出结论"></textarea>
    </label>
    <label style="flex:1;min-width:200px">图片 / 附件（可选，可多选）
      <input id="quickImages" type="file" accept="image/*,.pdf,.csv,.json,.txt" multiple>
    </label>
    <button id="quickAssignBtn" class="primary" onclick="quickAssign()">安排</button>
    <span class="muted" id="quickState"></span>
  </div>
  <div class="sub muted">这里原样通过 Hub 协议发给本部门 Agent（和聊天窗口同一套原生 DSH 指令/技能/工具）；
    需要看逐节点 DAG 时用下方“编排执行”。</div>
  <div style="margin-top:8px">
    <button onclick="requestResource()">申请空闲 Agent 资源</button>
    <span class="muted" id="leaseState"></span>
  </div>
  <div class="sub" id="lastSubmit"></div>
  <div class="sub muted">“安排”会调用本部门原生 Agent；下方“编排执行”才走角色拆单 DAG。</div>
</div>

<h2>Hub 连接 <span class="count">高级：旧版固定团队模板；新登记请用顶部「登记入口」</span></h2>
<div class="box">
  <div class="form">
    <label style="flex:1;min-width:240px">Hub URL
      <input id="hubUrl" class="mono" placeholder="http://127.0.0.1:8787">
    </label>
    <label>Hub Token（可选，只留内存）
      <input id="hubToken" type="password" autocomplete="off" placeholder="留空=沿用已有 token">
    </label>
    <button class="primary" onclick="connectHub()">接通 Hub</button>
    <span class="muted" id="hubConn"></span>
  </div>
  <div class="sub muted">出站接入：在对应机器上运行生成的 attach 命令，它会主动注册、心跳、长轮询领任务并回传结果；不需要向 Hub 推绑定器文件。支持 Claude Code / Codex / OpenClaw（龙虾）/ Hermes / DSH（DeepSeek Harness）/ 自定义命令。Token 不写入状态文件、不回显。</div>
  <div id="teams" class="grid" style="margin-top:8px"></div>
</div>

<h2>在线 Agent <span class="count">已连上 Hub 的 Agent（含未登记模板的 attach Agent）；可移除/解绑</span></h2>
<div class="box" id="liveAgents"></div>

<h2>费用 <span class="count" id="costNote">按角色 / 轮次（一次派活）汇总，口径同 usage 账本</span></h2>
<div class="box" id="cost"></div>

<h2>角色活动 <span class="count" id="activityCount"></span></h2>
<div class="box" style="padding:0;overflow:auto"><table id="activity">
  <thead><tr><th>时间</th><th>角色</th><th>动作</th><th>Agent</th><th>状态</th>
    <th>结果摘要</th><th>轮次</th><th>图</th></tr></thead>
  <tbody></tbody></table></div>

<h2>团队派活 <span class="count">派给团队经理，由经理往下拆；派完点任务上的 DAG 看调用图</span></h2>
<div class="box" id="teamDispatch"></div>

<h2>无模板编排 <span class="count">没有模板时先拆 DAG → 校验 → 按注册能力派活 → 统一归并</span></h2>
<div class="box">
  <div class="form">
    <label style="flex:1;min-width:260px">目标
      <input id="oGoal" placeholder="例：分析今日半导体板块资金面并给出结论">
    </label>
    <label>模板（可选）
      <select id="oTemplate"><option value="">（无模板：自动拆单）</option></select>
    </label>
    <label style="flex:1;min-width:200px">参数（JSON）
      <input id="oParams" class="mono" value='{}'>
    </label>
    <button id="orchestrateBtn" class="primary" onclick="orchestrateGoal()">编排执行</button>
    <button onclick="load()">刷新状态</button>
  </div>
  <div class="sub muted">有模板直接派给模板经理；无模板走规划档拆图并校验，再按能力目录的模型/槽位/自我上报名单派发。</div>
  <div id="orchRuns" style="margin-top:8px"></div>
</div>

<h2>Agent 小组 <span class="count" id="agentsCount"></span></h2>
<div class="grid" id="agents"></div>

<h2>派活 <span class="count">派给具体角色；模型没配的角色会被直接拦下</span></h2>
<div class="box">
  <div class="form">
    <label>角色<select id="dRole"></select></label>
    <label>动作<select id="dAction"></select></label>
    <label>Agent（可选）<select id="dAgent"></select></label>
    <label>模型要求<select id="dModelKind">
      <option value="">不限</option><option value="judge">判别模型</option>
      <option value="think">思考模型</option></select></label>
    <label style="flex:1;min-width:220px">参数（JSON）
      <input id="dParams" class="mono" value='{"topic":"今日A股"}'>
    </label>
    <button id="dispatchBtn" class="primary" onclick="dispatchTask()">派活</button>
  </div>
</div>

<h2>任务库 <span class="count" id="queueCount"></span></h2>
<div class="box">
  <div class="sub" id="queueMeta"></div>
  <div style="margin:10px 0">
    <div class="sub muted">把一条「输入窗口任务」放进库：由打开的面板页按 DOM id 把文本/图片塞进输入框，再触发下一步；任务里的 JSON 就是当时的完整内容。</div>
    <textarea id="uiTaskSpec" rows="3" class="mono" style="width:100%">{"windows":{"quickGoal":{"type":"text","value":"分析今日半导体板块资金面"}},"next":{"action":"click","id":"quickAssignBtn"}}</textarea>
    <button class="primary" onclick="enqueueUiTask()">入任务库（填窗口）</button>
  </div>
  <div style="overflow:auto"><table id="queue">
    <thead><tr><th>任务</th><th>角色/动作</th><th>Agent</th><th>状态</th>
      <th>尝试</th><th>Hub 任务</th><th>创建时间</th><th>错误</th><th></th></tr></thead>
    <tbody></tbody></table></div>
</div>

<h2>新建角色 <span class="count">写 overlay，不动原 YAML</span></h2>
<div class="box">
  <div class="form">
    <label>角色名<input id="rName" placeholder="analyst_flow"></label>
    <label>所属 Agent<select id="rAgent"></select></label>
    <label>动作（逗号分隔）<input id="rActions" placeholder="argue"></label>
    <label>模型档（可选）<select id="rModel"></select></label>
    <label>标题<input id="rTitle" placeholder="资金面分析师"></label>
    <label>想做（逗号分隔）<input id="rWant" placeholder="资金面分析"></label>
    <label>能做（逗号分隔）<input id="rCan" placeholder="研报解读"></label>
    <button onclick="createRole()">创建</button>
  </div>
</div>

<h2>挂载关系 <span class="count">角色=员工，Agent=小组；知识库可挂 Agent / 角色 / 技能，取并集</span></h2>
<div class="box" style="padding:0;overflow:auto">
  <table id="mounts">
    <thead><tr><th>角色</th><th>Agent</th><th>模型（判别/思考）</th><th>技能</th>
      <th>知识库</th><th>可派活</th></tr></thead>
    <tbody></tbody>
  </table>
</div>

<h2>技能 <span class="count" id="skillsCount"></span></h2>
<div class="box" style="padding:0;overflow:auto"><table id="skills">
  <thead><tr><th>技能</th><th>类型</th><th>路径</th><th>工具</th><th>自带知识库</th><th>说明</th></tr></thead>
  <tbody></tbody></table></div>

<h2>知识库 <span class="count" id="kbCount"></span></h2>
<div class="box" style="padding:0;overflow:auto"><table id="kb">
  <thead><tr><th>知识库</th><th>类型</th><th>路径 / 配置</th><th>存在</th><th>挂给</th><th>说明</th></tr></thead>
  <tbody></tbody></table></div>

<h2>模型 <span class="count" id="modelsCount"></span></h2>
<div class="box" style="padding:0;overflow:auto"><table id="models">
  <thead><tr><th>档位</th><th>类别</th><th>模型</th><th>思考</th><th>provider</th>
    <th>Token 环境变量</th><th>已配置</th><th>谁在用</th></tr></thead>
  <tbody></tbody></table></div>

<h2>任务 <span class="count" id="tasksCount"></span></h2>
<div class="box" style="padding:0;overflow:auto"><table id="tasks">
  <thead><tr><th>任务</th><th>角色/动作</th><th>Agent</th><th>状态</th><th>模型</th>
    <th>错误</th><th>图</th></tr></thead>
  <tbody></tbody></table></div>

<h2>模式对照 <span class="count">插件 / 独立 / 面板</span></h2>
<details class="box"><summary>展开三模式与规则</summary><div id="modes"></div></details>

<div id="dagModal" style="display:none;position:fixed;inset:0;z-index:50;background:#0008;
     overflow:auto;padding:18px">
  <div class="box" style="max-width:1500px;margin:0 auto;background:var(--card)">
    <div class="row"><h2 id="dagTitle" style="margin:0"></h2><span style="flex:1"></span>
      <button onclick="closeDag()">关闭</button></div>
    <div class="sub" id="dagMeta"></div>
    <div id="dag" style="position:relative;overflow:auto"></div>
  </div>
</div>
<div id="toast"></div>
<script>
let DATA = null, MODES = [];
const PARAMS = new URLSearchParams(location.search);
const APP = PARAMS.get("app") || "";
const TOKEN = PARAMS.get("token") || "";
const UI_CLIENT = (location.pathname + location.search).slice(0, 180);
let WAIT_JS_ALLOWED = __WAIT_JS_ALLOWED__;
const BASE = "__PANEL_BASE__";
let TEAMS = [];
const $ = id => document.getElementById(id);
const esc = s => String(s == null ? "" : s).replace(/[&<>"']/g,
  c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
// 用于 HTML 内联事件处理器里的 JS 字符串参数：JSON 编码后再做 HTML 属性转义，
// 浏览器先解 HTML 实体再交给 JS 解析，避免 esc 把单引号变成 &#39; 后被还原造成注入。
const jsq = s => esc(JSON.stringify(String(s == null ? "" : s)));
function toast(msg, bad) {
  const el = $("toast");
  el.textContent = msg;
  el.style.display = "block";
  el.style.borderColor = bad ? "var(--red)" : "var(--green)";
  clearTimeout(el._t); el._t = setTimeout(() => el.style.display = "none", bad ? 7000 : 3200);
}
function goHome() {
  location.href = (BASE || "") + "/" + (TOKEN ? "?token=" + encodeURIComponent(TOKEN) : "");
}
async function api(path, body, opts) {
  const opt = body ? {method: "POST", headers: {"Content-Type": "application/json"},
                      body: JSON.stringify(body)} : {headers: {}};
  if (TOKEN) opt.headers["X-Panel-Token"] = TOKEN;
  let url = APP ? path + (path.includes("?") ? "&" : "?") + "app=" + encodeURIComponent(APP) : path;
  if (BASE) url = BASE + url;
  const r = await fetch(url, opt);
  const d = await r.json().catch(() => ({ok: false, error: "响应不是 JSON"}));
  const allowNotOk = !!(opts && opts.allowNotOk);
  if (!r.ok || (d.ok === false && !allowNotOk)) {
    throw new Error(d.error || ("HTTP " + r.status));
  }
  return d;
}

function panelHref(href) {
  if (!href) return "";
  const sep = href.includes("?") ? "&" : "?";
  return (BASE || "") + href + (TOKEN ? sep + "token=" + encodeURIComponent(TOKEN) : "");
}

// ================= 搜索 / 筛选 / 统计柱状图 =================
// 筛选只作用在“组织关系”上（Agent、角色、技能、知识库、模型），
// 运行态（正在执行、活动、任务库、费用）不受影响；能力判定仍只认服务端。
const F = {q: "", agent: "", state: "", kind: "", deploy: ""};

// 角色状态归一：inventory 在 Hub 未配置/未探测时 state 为 null，页面原本就当“空闲”显示，
// 这里 surfaced 成同一个口径，否则按状态筛选/出图会全落空。
const stOf = r => (r && r.state) || "idle";

// 命中高亮：先按位置切分原文再逐段转义，避免把标签注入进来
function hl(s) {
  const q = F.q ? F.q.trim() : "";
  const text = String(s == null ? "" : s);
  if (!q) return esc(text);
  const lower = text.toLowerCase(), lq = q.toLowerCase();
  const out = [];
  let i = 0;
  while (i <= text.length) {
    const j = lower.indexOf(lq, i);
    if (j < 0) { out.push(esc(text.slice(i))); break; }
    out.push(esc(text.slice(i, j)));
    out.push("<mark>" + esc(text.slice(j, j + q.length)) + "</mark>");
    i = j + q.length;
  }
  return out.join("");
}

// 柱状图（纯 DOM，无外部依赖）：items = [{label, value, cls, tip}]
function barChart(elId, items) {
  const el = $(elId);
  if (!el) return;
  if (!items || !items.length) { el.innerHTML = '<div class="muted">没有数据</div>'; return; }
  const H = 110;
  const max = Math.max(1, ...items.map(x => Number(x.value) || 0));
  el.innerHTML = '<div class="bars">' + items.map(x => {
    const v = Number(x.value) || 0;
    const h = v ? Math.max(4, Math.round(v / max * H)) : 0;
    return `<div class="bar-wrap" title="${esc(x.tip || (x.label + "：" + v))}">
      <div class="bar-val">${v}</div>
      <div class="bar ${x.cls || ""}" style="height:${h}px"></div>
      <div class="bar-lb">${esc(x.label)}</div></div>`;
  }).join("") + "</div>";
}

// 堆叠柱：每个 Agent 的角色构成（系列从下到上按 series 顺序）
function stackChart(elId, items, series) {
  const el = $(elId);
  if (!el) return;
  if (!items || !items.length) { el.innerHTML = '<div class="muted">没有数据</div>'; return; }
  const H = 110;
  const totals = items.map(x => series.reduce((s, k) => s + (x.values[k.key] || 0), 0));
  const max = Math.max(1, ...totals);
  el.innerHTML = '<div class="bars">' + items.map((x, idx) => {
    const total = totals[idx];
    const h = total ? Math.max(4, Math.round(total / max * H)) : 0;
    const segs = series.map(k => {
      const v = x.values[k.key] || 0;
      if (!v || !total) return "";
      return `<div class="bar-seg" style="height:${Math.round(v / total * h)}px;background:${k.color}"></div>`;
    }).join("");
    const tip = x.label + "：" + series.map(k => k.label + (x.values[k.key] || 0)).join(" / ");
    return `<div class="bar-wrap" title="${esc(tip)}">
      <div class="bar-val">${total}</div>
      <div class="bar-stack" style="height:${h}px">${segs}</div>
      <div class="bar-lb">${esc(x.label)}</div></div>`;
  }).join("") + "</div>";
}

function filteredData() {
  const d = DATA || {};
  const q = F.q.trim().toLowerCase();
  const hit = s => !q || String(s == null ? "" : s).toLowerCase().includes(q);
  const roleFilterOn = !!(F.state || F.kind || F.deploy);

  const roleHit = r => {
    if (F.state && stOf(r) !== F.state) return false;
    if (F.kind) {
      const k = r.effective_model ? (r.effective_model.kind || "") : "";
      if (F.kind === "none" ? !!r.effective_model : k !== F.kind) return false;
    }
    const ok = !!(r.deployable && r.deployable.ok);
    if (F.deploy === "ok" && !ok) return false;
    if (F.deploy === "no" && ok) return false;
    if (!q) return true;
    return [r.name, r.agent, (r.actions || []).join(" "),
            (r.effective_skills || []).join(" "), (r.effective_knowledge || []).join(" "),
            r.effective_model ? r.effective_model.model : "", r.title].some(hit);
  };

  const agents = [];
  for (const a of (d.agents || [])) {
    if (F.agent && a.id !== F.agent) continue;
    const rv = (a.role_views || []).filter(roleHit);
    const selfHit = !q || [a.id, a.title, (a.skills || []).join(" "),
                           (a.knowledge || []).join(" ")].some(hit);
    if (!rv.length && !(selfHit && !roleFilterOn)) continue;
    agents.push(Object.assign({}, a, {role_views: rv}));
  }

  const roles = (d.roles || []).filter(r =>
    (!F.agent || r.agent === F.agent) && roleHit(r));
  const skills = (d.skills || []).filter(s => !q || [s.name, s.kind, s.path,
    (s.tools || []).join(" "), (s.knowledge || []).join(" "), s.description].some(hit));
  const knowledge = (d.knowledge || []).filter(k => !q || [k.name, k.kind, k.path,
    k.config, k.description].some(hit));
  const models = (d.models || []).filter(m => !q || [m.key, m.model, m.provider,
    m.kind === "think" ? "思考" : "判别"].some(hit));

  return {agents, roles, skills, knowledge, models,
          tasks: d.tasks || [], templates: d.templates || [],
          dispatchable_actions: d.dispatchable_actions || []};
}

function renderCharts(f) {
  const roles = f.roles || [];
  const models = f.models || [];
  const items = (f.agents || []).map(a => {
    const rv = a.role_views || [];
    return {label: a.id, values: {
      idle: rv.filter(r => stOf(r) === "idle").length,
      claimed: rv.filter(r => stOf(r) === "claimed").length,
      busy: rv.filter(r => stOf(r) === "busy").length,
    }};
  });
  stackChart("chartAgents", items, [
    {key: "idle", label: "空闲", color: "#1a7f37"},
    {key: "claimed", label: "已认领", color: "#9a6700"},
    {key: "busy", label: "在跑", color: "#0b6bcb"},
  ]);
  barChart("chartStates", [
    {label: "空闲", value: roles.filter(r => stOf(r) === "idle").length, cls: "ok"},
    {label: "已认领", value: roles.filter(r => stOf(r) === "claimed").length, cls: "warn"},
    {label: "在跑", value: roles.filter(r => stOf(r) === "busy").length, cls: ""},
    {label: "不可派活", cls: "bad",
     value: roles.filter(r => !(r.deployable && r.deployable.ok)).length},
  ]);
  barChart("chartModels", models.map(m => ({
    label: m.key,
    value: roles.filter(r => r.deployable && r.deployable.model_key === m.key).length,
    cls: m.configured ? "ok" : "bad",
    tip: `${m.key} · ${m.model || "未填"} · ${m.configured ? "已配置" : "空"}`,
  })));
  const note = $("statsNote");
  if (note) note.textContent = `当前显示：Agent ${(f.agents || []).length} · 角色 ${roles.length}`;
}

function renderFilterOptions(d) {
  const sel = $("fAgent");
  if (!sel) return;
  const keep = F.agent;
  sel.innerHTML = '<option value="">全部</option>' + (d.agents || []).map(a =>
    `<option value="${esc(a.id)}">${esc(a.title || a.id)} · ${esc(a.id)}</option>`).join("");
  sel.value = keep;
  if (sel.value !== keep) { F.agent = ""; sel.value = ""; }
}

// 只重绘受筛选影响的区块（不动运行态与表单），图表跟同一份 filtered 数据走
function applyView() {
  if (!DATA) return;
  const f = filteredData();
  const d = DATA;
  renderAgents(f.agents);
  renderMounts(f);
  renderTables(f);
  renderCharts(f);
  const hit = $("filterHit");
  if (hit) {
    hit.textContent = `显示 Agent ${f.agents.length}/${(d.agents || []).length}`
      + ` · 角色 ${f.roles.length}/${(d.roles || []).length}`
      + ` · 技能 ${f.skills.length}/${(d.skills || []).length}`
      + ` · 知识库 ${f.knowledge.length}/${(d.knowledge || []).length}`
      + ` · 模型 ${f.models.length}/${(d.models || []).length}`;
  }
}

function applyFilters() {
  F.q = $("q") ? $("q").value : "";
  F.agent = $("fAgent") ? $("fAgent").value : "";
  F.state = $("fState") ? $("fState").value : "";
  F.kind = $("fKind") ? $("fKind").value : "";
  F.deploy = $("fDeploy") ? $("fDeploy").value : "";
  applyView();
}
function resetFilters() {
  ["q", "fAgent", "fState", "fKind", "fDeploy"].forEach(id => {
    if ($(id)) $(id).value = "";
  });
  applyFilters();
}

function metric(v, k, cls) {
  return `<div class="metric"><b class="${cls || ""}">${esc(v)}</b><span>${esc(k)}</span></div>`;
}
function renderHead(d) {
  const p = d.profile, c = d.counts, h = d.hub;
  $("title").textContent = p.title || p.name || "管理面板";
  $("mode").textContent = p.mode + (p.kind ? " · " + p.kind : "");
  $("src").textContent = p.source ? p.source.split("/").slice(-2).join("/") : "";
  $("desc").textContent = p.description || "";
  const hub = $("hub");
  hub.textContent = h.offline ? "快照离线 · 运行态未知"
    : (!h.configured ? "Hub 未配置（只看组织关系）"
      : (h.online ? `Hub 在线 · ${h.agents_alive} 个 Agent · ${h.tasks_running} 个任务在跑`
                  : "Hub 离线 · " + (h.error || "")));
  hub.className = "badge " + (h.offline || !h.configured ? "" : (h.online ? "ok" : "bad"));
  $("metrics").innerHTML =
    metric(c.agents, "Agent 小组") + metric(c.roles, "角色（员工）")
    + metric(`${c.deployable_roles}/${c.roles}`, "可派活角色",
             c.deployable_roles < c.roles ? "warn" : "ok")
    + metric(c.skills, "技能") + metric(c.knowledge, "知识库")
    + metric(`${c.judge_models}`, "判别模型") + metric(`${c.think_models}`, "思考模型")
    + metric(c.tasks, "任务模板")
    + (d.task_queue && d.task_queue.enabled
        ? metric(`${(d.task_queue.counts || {}).running || 0}/`
                 + `${(d.task_queue.counts || {}).unfinished || 0}`,
                 "任务库执行中/未完成", "warn")
        : "");
  $("warnings").innerHTML = (d.warnings || []).length
    ? `<div class="sub warn">注意：${d.warnings.map(esc).join("；")}</div>` : "";
}

function roleRow(r, agentId) {
  const d = r.deployable || {};
  const st = r.state === "busy" ? "st-busy" : (r.state === "claimed" ? "st-claimed" : "st-idle");
  const stText = r.state === "busy" ? "在跑" : (r.state === "claimed" ? "已认领" : "空闲");
  const model = r.effective_model
    ? `${esc(r.effective_model.model)} <span class="muted">(${esc(r.effective_model.kind === "think" ? "思考" : "判别")})</span>`
    : '<span class="bad">无模型</span>';
  return `<div class="role">
    <span class="nm">${hl(r.name)}</span>
    <span class="chip mono">${esc((r.actions || []).join("/"))}</span>
    <span class="${st}">${stText}</span>
    ${model}
    ${d.ok ? "" : `<span class="bad" title="${esc(d.reason)}">不可派活</span>`}
    <span style="flex:1"></span>
    ${r.state === "idle"
      ? `<button ${d.ok ? "" : "disabled"} onclick="claimRole(${jsq(r.name)},${jsq(agentId)})">认领</button>`
      : `<button onclick="releaseRole(${jsq(r.name)})">释放</button>`}
    <button ${d.ok ? "" : "disabled"} onclick="quickDispatch(${jsq(r.name)})">派活</button>
  </div>`;
}
function renderAgents(agents) {
  $("agentsCount").textContent = agents.length + " 个";
  $("agents").innerHTML = agents.map(a => {
    const roles = a.role_views || [];
    const live = a.registered ? (a.alive ? '<span class="ok">在线</span>' : '<span class="warn">注册过期</span>')
                              : '<span class="muted">未注册进程</span>';
    const idle = a.alive ? (a.idle ? '<span class="ok">空闲可接活</span>' : '<span class="warn">占用中</span>') : "";
    const claim = a.claim || {};
    const slot = a.registered
      ? `<span class="badge">槽位 ${esc(a.in_use || 0)}/${esc(a.slots || 0)} · 可用 ${esc(a.available_slots || 0)}</span>`
      : "";
    const liveModel = (a.live && (a.live.model || (a.live.models || []).length))
      ? `<div class="sub">注册模型：${esc(a.live.model || "-")}${a.live.model_kind ? " · " + esc(a.live.model_kind) : ""}
          ${(a.live.models || []).length ? " · [" + esc(a.live.models.join("、")) + "]" : ""}</div>`
      : "";
    return `<div class="card">
      <h3>${hl(a.title || a.id)} <code class="muted">${hl(a.id)}</code>
        ${live} ${idle}
        ${a.manager ? `<span class="badge">经理 ${esc(a.manager)}</span>` : ""}
        <span class="badge">认领${claim.enabled ? "开" : "关"} · 上限 ${claim.max_inflight || 1}</span>
        ${slot}
      </h3>
      ${liveModel}
      <div class="sub">${roles.length} 个角色 · ${(a.skills || []).length} 个技能 ·
        ${(a.knowledge || []).length} 个知识库 · ${a.deployable ? '<span class="ok">可派活</span>' : '<span class="bad">有角色不可派活</span>'}</div>
      <div class="roles">${roles.map(r => roleRow(r, a.id)).join("") || '<span class="muted">没有角色</span>'}</div>
      <div class="row">${(a.skills || []).map(s => `<span class="chip">技能 ${esc(s)}</span>`).join("")}
        ${(a.knowledge || []).map(k => `<span class="chip">知识库 ${esc(k)}</span>`).join("")}</div>
    </div>`;
  }).join("") || '<div class="muted">这份 profile 里没有 Agent</div>';
}

function renderForms(d) {
  const roles = d.roles || [];
  const liveMap = new Map();
  (d.dispatchable_actions || []).forEach(c => {
    if (c.profile_defined) return;
    let item = liveMap.get(c.role);
    if (!item) {
      item = {name: c.role, actions: [], live_only: true,
              deployable: {ok: true},
              effective_model: {kind: c.model_kind || "", model: c.model || ""}};
      liveMap.set(c.role, item);
    }
    (c.actions || [c.action]).forEach(a => {
      if (a && !item.actions.includes(a)) item.actions.push(a);
    });
  });
  const allRoles = roles.concat([...liveMap.values()]);
  $("dRole").innerHTML = allRoles.map(r =>
    `<option value="${esc(r.name)}">${esc(r.name)}${r.live_only ? "（在线未登记）" : (r.deployable && r.deployable.ok ? "" : "（不可派活）")}</option>`).join("");
  $("dAction").innerHTML = (allRoles[0] ? allRoles[0].actions : []).map(a =>
    `<option value="${esc(a)}">${esc(a)}</option>`).join("");
  $("dRole").onchange = () => {
    const r = allRoles.find(x => x.name === $("dRole").value);
    $("dAction").innerHTML = ((r && r.actions) || []).map(a =>
      `<option value="${esc(a)}">${esc(a)}</option>`).join("");
  };
  const agents = d.agents || [];
  $("dAgent").innerHTML = '<option value="">（按角色归属）</option>' +
    agents.map(a => `<option value="${esc(a.id)}">${esc(a.id)}</option>`).join("");
  $("rAgent").innerHTML = agents.map(a =>
    `<option value="${esc(a.id)}">${esc(a.id)} · ${esc(a.title || "")}</option>`).join("");
  $("rModel").innerHTML = '<option value="">（继承 Agent / 默认）</option>' +
    (d.models || []).map(m => `<option value="${esc(m.key)}">${esc(m.key)} · ${esc(m.model || "未填模型")}</option>`).join("");
  if ($("oTemplate")) {
    $("oTemplate").innerHTML = '<option value="">（无模板：自动拆单）</option>' +
      (d.templates || []).map(t => `<option value="${esc(t.id)}">${esc(t.title || t.id)} · ${esc(t.capability)}/${esc(t.action)}</option>`).join("");
  }
}

function renderDataInterface(d) {
  const box = $("dataInterface");
  if (!box) return;
  if (!d) {
    box.innerHTML = '<div class="sub bad">数据接口状态未返回。</div>';
    return;
  }
  const ok = !!d.ok;
  const items = (d.items || []).map(x =>
    `<span class="chip ${x.ok ? "ok" : "bad"}" title="${esc(x.detail || "")}">${x.ok ? "✓" : "✗"} ${esc(x.name)}</span>`
  ).join(" ");
  box.innerHTML = `<div class="box ${ok ? "ok" : "bad"}" style="margin-top:7px;border-color:${ok ? "var(--green)" : "var(--red)"}">
    <b>${ok ? "数据接口已接入" : "数据接口未接入"}</b> ${items}
    ${d.error ? `<span class="warn"> ${esc(d.error)}</span>` : ""}
    ${d.datahub ? `<span class="muted mono"> DataHub=${esc(d.datahub)}</span>` : ""}
    ${d.ak_data ? `<span class="muted mono"> AKData=${esc(d.ak_data)}</span>` : ""}
  </div>`;
}

function renderMounts(d) {
  $("mounts").querySelector("tbody").innerHTML = (d.roles || []).map(r => {
    const m = r.effective_model;
    const mk = m ? `${esc(m.model)} <span class="muted">${esc(m.kind === "think" ? "思考" : "判别")}${m.reasoning ? "·开思考" : ""}</span>` : '<span class="bad">无</span>';
    const ok = r.deployable || {};
    const reports = [];
    if ((r.want_to_do || []).length) reports.push("想做：" + r.want_to_do.map(esc).join("、"));
    if ((r.can_do || []).length) reports.push("能做：" + r.can_do.map(esc).join("、"));
    return `<tr>
      <td><b>${hl(r.name)}</b><div class="muted">${esc((r.actions || []).join("/"))}</div>
        ${reports.length ? `<div class="muted" style="font-size:12px">${reports.join(" · ")}</div>` : ""}</td>
      <td><code>${esc(r.agent || "-")}</code></td>
      <td>${mk}<div class="muted">档位 ${esc(r.deployable && r.deployable.model_key || "-")}</div></td>
      <td>${(r.effective_skills || []).map(s => `<span class="chip">${esc(s)}</span>`).join(" ") || '<span class="muted">-</span>'}</td>
      <td>${(r.effective_knowledge || []).map(k => `<span class="chip">${esc(k)}</span>`).join(" ") || '<span class="muted">-</span>'}</td>
      <td class="${ok.ok ? "ok" : "bad"}" title="${esc(ok.reason || "")}">${ok.ok ? "可以" : "不行"}</td>
    </tr>`;
  }).join("") || '<tr><td colspan="6" class="muted">没有角色</td></tr>';
}

function fmtMoney(value, code) {
  const c = code || "CNY";
  return (c === "CNY" ? "¥" : c + " ") + Number(value || 0).toFixed(4);
}
function renderCost(d) {
  const c = d.cost || {};
  const box = $("cost");
  if (!c.events) {
    box.innerHTML = `<span class="muted">最近 ${esc(c.window_hours || 168)} 小时没有模型调用记录
      （账本目录由 MULTI_AGENT_USAGE_DIR 决定；没回 usage 的调用不计钱）。</span>`;
    return;
  }
  const lr = c.latest_round;
  let html = `<div class="metrics">
    ${lr ? metric(fmtMoney(lr.total, lr.currency), "最近一轮（" + (lr.round || "-") + "）", "ok") : ""}
    ${metric(fmtMoney(c.total, c.currency), "近 " + c.window_hours + " 小时合计")}
    ${metric(c.events, "调用记录")}
    ${metric(c.metered + "/" + c.events, "有 usage")}
    ${c.failed ? metric(c.failed, "失败调用", "bad") : ""}
  </div>`;
  if ((c.missing || []).length) {
    html += `<div class="sub warn">未定价模型（按 0 计）：${c.missing.map(esc).join("、")}</div>`;
  }
  const rounds = (c.rounds || []).slice(0, 12);
  if (rounds.length) {
    html += `<div style="overflow:auto;margin-top:8px"><table>
      <thead><tr><th>轮次</th><th>角色</th><th>调用</th><th>费用</th><th>未计量</th><th>时间</th></tr></thead>
      <tbody>${rounds.map(r => `<tr>
        <td class="mono">${esc(r.round)}</td>
        <td>${(r.roles || []).map(x => `<span class="chip">${esc(x)}</span>`).join(" ") || "-"}</td>
        <td>${esc(r.events)}</td>
        <td><b>${esc(fmtMoney(r.total, r.currency))}</b></td>
        <td>${esc(r.unmetered || 0)}</td>
        <td class="muted">${esc(r.since || "")}</td></tr>`).join("")}</tbody></table></div>`;
  }
  const roles = c.roles || [];
  if (roles.length) {
    html += `<details style="margin-top:8px"><summary>按角色分项（${roles.length}）</summary>
      <table><thead><tr><th>角色</th><th>调用</th><th>费用</th><th>模型</th></tr></thead>
      <tbody>${roles.map(r => `<tr>
        <td><b>${esc(r.role)}</b></td><td>${esc(r.calls)}</td>
        <td>${esc(fmtMoney(r.total, c.currency))}</td>
        <td class="muted">${esc((r.models || []).join("、"))}</td></tr>`).join("")}</tbody></table>
    </details>`;
  }
  box.innerHTML = html;
}
function renderActivity(d) {
  const rows = d.activity || [];
  $("activityCount").textContent = rows.length + " 条";
  $("activity").querySelector("tbody").innerHTML = rows.map(a => `<tr>
    <td class="muted mono">${esc(a.created_iso || "")}</td>
    <td><b>${esc(a.role || "-")}</b></td>
    <td><code>${esc(a.action || "")}</code></td>
    <td><code>${esc(a.agent_id || "")}</code></td>
    <td>${esc(a.state || "")}</td>
    <td class="muted">${esc(a.summary || a.error || "")}</td>
    <td class="mono muted">${esc(a.round || "")}</td>
    <td>${a.id ? `<button onclick="openTask(${jsq(a.id)})">DAG</button>` : ""}</td></tr>`).join("")
    || '<tr><td colspan="8" class="muted">还没有角色活动记录（Hub 上有任务，或本面板派过活之后会出现在这里）</td></tr>';
}

function renderHubForm(h) {
  const inp = $("hubUrl");
  if (inp && document.activeElement !== inp) inp.value = h.url || "";
  const tok = $("hubToken");
  if (tok) tok.placeholder = h.token_set ? "已配置（不回显；留空沿用）" : "可选；只留内存";
  const conn = $("hubConn");
  if (conn) {
    conn.textContent = h.url
      ? ((h.token_set ? "token 已载入内存 · " : "未设 token · ")
         + (h.online ? "在线" : (h.offline ? "快照离线" : "离线/未探测")))
      : "未填 Hub URL";
  }
}
function renderTeams(payload) {
  const box = $("teams");
  if (!box) return;
  TEAMS = (payload && payload.teams) || [];
  if (!TEAMS.length) {
    box.innerHTML = '<div class="muted">当前公司/部门没有固定 Agent 模板；Agent 从园区公共资源池租用。</div>';
    return;
  }
  const usableTeams = TEAMS.filter(t => (t.agents || []).length);
  if (!usableTeams.length) {
    box.innerHTML = '<div class="muted">当前公司/部门没有固定 Agent 模板；Agent 从园区公共资源池租用，请在页面顶部「安排工作」里点「申请空闲 Agent 资源」。旧版「登记团队」只给有固定 Agent 的团队模板保存选择并生成 attach 命令，不会把 Agent 叫过来，也不会让 Agent 上线。</div>';
    return;
  }
  TEAMS = usableTeams;
  box.innerHTML = TEAMS.map(t => {
    const presetOptions = (a) => (t.attach_presets || a.attach_presets || [])
      .map(p => `<option value="${esc(p.id)}" ${p.id === a.attach_preset ? "selected" : ""} title="${esc(p.note || "")}">${esc(p.label || p.id)}</option>`).join("");
    const agentRows = (t.agents || []).map(a => {
      const st = a.alive
        ? `<span class="ok">在线 · 可用 ${esc(a.available_slots)}/${esc(a.slots)}</span>`
        : (a.registered ? '<span class="warn">注册过期</span>' : '<span class="muted">未启动</span>');
      const selectId = `attachPreset_${t.id}_${a.id}`;
      const cmdId = `attachCmd_${t.id}_${a.id}`;
      const customId = `attachCustom_${t.id}_${a.id}`;
      const customHidden = a.attach_preset === "custom" ? "" : " hidden";
      return `<div class="role">
        <span class="nm">${esc(a.id)}</span>
        ${(a.roles || []).map(r => `<span class="chip mono">${esc(r)}</span>`).join("")}
        <span class="chip">${esc(a.model_name || a.model || "无模型")}${a.model_kind ? " · " + esc(a.model_kind) : ""}</span>
        <span class="chip">槽位 ${esc(a.slots)}</span>
        ${st}
        <span style="flex:1"></span>
        <select id="${esc(selectId)}" title="选择这个 Agent 的运行时"
          onchange="selectAttachPreset(${jsq(t.id)},${jsq(a.id)},this.value)">${presetOptions(a)}</select>
        <button onclick="copyAttach(${jsq(t.id)},${jsq(a.id)})">复制 attach 命令</button>
        <button onclick="removeAgent(${jsq(t.id)},${jsq(a.id)})">移除</button>
      </div>
      <div id="${esc(customId)}" class="row" style="margin:0 0 6px 7px${a.attach_preset === "custom" ? "" : ";display:none"}">
        <input id="attachCustomInput_${esc(t.id)}_${esc(a.id)}" class="mono" style="flex:1;min-width:220px"
          placeholder="自定义命令，如 my-agent run --json（stdin 传任务；可用 {prompt} 占位）"
          value="${esc(a.custom_command || "")}">
        <button onclick="saveCustomCommand(${jsq(t.id)},${jsq(a.id)})">保存自定义命令</button>
      </div>
      <details style="margin:0 0 6px 7px"><summary>接入命令（${esc(a.id)} · ${esc(a.attach_preset || "claude")}）</summary>
        <textarea id="${esc(cmdId)}" readonly rows="2" class="mono" style="min-height:auto;margin-top:4px">${esc(a.attach_command || "")}</textarea>
      </details>`;
    }).join("");
    const roleChips = (t.roles || []).slice(0, 8).map(r =>
      `<span class="chip" title="${esc((r.actions || []).join("/"))}">${esc(r.name)}${r.deployable ? "" : "（不可派）"}</span>`).join(" ");
    const moreRoles = (t.roles || []).length > 8 ? `<span class="muted">+${(t.roles || []).length - 8}</span>` : "";
    return `<div class="card">
      <h3>${esc(t.title || t.id)} <code class="muted">${esc(t.id)}</code>
        ${t.registered ? '<span class="badge ok">已登记</span>' : '<span class="badge">未登记</span>'}
        <span class="badge ${t.online_agents ? "ok" : ""}">在线 ${esc(t.online_agents)}/${esc(t.total_agents)}</span>
        <span style="flex:1"></span>
        <button class="primary" onclick="registerTeam(${jsq(t.id)})">${t.registered ? "重新生成 attach 命令" : "保存模板并生成 attach 命令"}</button>
      </h3>
      <div class="sub">${esc(t.description || "")}</div>
      <div class="sub muted">角色 ${esc((t.roles || []).length)} · 任务模板 ${esc((t.tasks || []).length)} ·
        模型 ${esc((t.models || []).map(m => m.key).join(" / ") || "-")} · Hub <code>${esc(t.hub_url || "")}</code></div>
      <div class="row" style="margin:4px 0">${roleChips}${moreRoles}</div>
      <div class="roles">${agentRows || '<span class="muted">没有 Agent</span>'}</div>
      <div class="sub muted">登记只记录团队选择；每个 Agent 可选运行时（Claude Code / Codex / 龙虾 / Hermes / DSH / 自定义）并复制对应 attach 命令，进程跑起来后才算在线。</div>
    </div>`;
  }).join("");
}
function renderLiveAgents(d) {
  const box = $("liveAgents");
  if (!box) return;
  const agents = d.live_agents || [];
  if (!agents.length) {
    box.innerHTML = '<span class="muted">当前没有在线 Agent。在 Agent 机器上跑 attach 命令后会出现在这里。</span>';
    return;
  }
  box.innerHTML = '<table><thead><tr><th>Agent</th><th>角色</th><th>模型</th>'
    + '<th>槽位</th><th>状态</th><th></th></tr></thead><tbody>' +
    agents.map(a => {
      const st = a.alive
        ? (a.available_slots > 0
            ? `<span class="ok">在线 · 可用 ${esc(a.available_slots)}/${esc(a.slots)}</span>`
            : `<span class="warn">在线 · 满载 ${esc(a.in_use)}/${esc(a.slots)}</span>`)
        : '<span class="muted">不在线</span>';
      const models = (a.models || []).map(m => m.key || m.model).filter(Boolean).join(" / ");
      return `<tr>
        <td><b>${esc(a.title || a.id)}</b> ${a.live_only ? '<span class="badge">未登记</span>' : ""}
          <div class="muted mono">${esc(a.id)}</div></td>
        <td>${(a.roles || []).map(r => `<span class="chip mono">${esc(r)}</span>`).join(" ") || "-"}</td>
        <td class="muted">${esc(a.model || models || "-")}${a.model_kind ? " · " + esc(a.model_kind) : ""}</td>
        <td>${esc(a.in_use)}/${esc(a.slots)}</td>
        <td>${st}</td>
        <td><button onclick="removeAgent('',${jsq(a.id)})">移除</button></td>
      </tr>`;
    }).join("") + '</tbody></table>';
}

function removeAgent(teamId, agentId) {
  if (!confirm("解除 " + agentId + " 的绑定？会从 Hub 移除并让远端 attach 进程停止。")) return;
  post("/api/agents/remove", {agent_id: agentId, team_id: teamId || ""});
}

function renderTeamDispatch(d) {
  const agents = d.agents || [], templates = d.templates || [], roles = d.roles || [];
  const idle = d.idle_agents || [];
  let html = idle.length
    ? `<div class="sub">空闲可接活：${idle.map(a =>
        `<span class="chip" title="${esc((a.models || []).map(m => `${m.key}=${m.model || "未填"}`).join("; "))}">${esc(a.title || a.id)}${a.live_only ? "（未登记）" : ""} · ${esc((a.roles || []).join("/"))} · ${esc((a.models || []).map(m => `${m.key}(${m.kind === "think" ? "思考" : "判别"})`).join("/") || (a.model_kinds || []).join("/"))} · 可用 ${esc(a.available_slots || 0)}/${esc(a.slots || 0)}</span>`
      ).join(" ")}</div>`
    : '<div class="sub muted">当前没有在线的空闲团队（或 Hub 上的 Agent id 与 profile 团队 id 不一致）</div>';
  const teams = agents.filter(a => a.manager);
  if (!teams.length) {
    $("teamDispatch").innerHTML = html +
      '<div class="muted">profile 没有配置团队经理（agents[].manager）</div>';
    return;
  }
  html += '<div class="grid" style="margin-top:8px">' + teams.map(a => {
    const mgr = roles.find(r => r.name === a.manager) || {};
    const m = mgr.effective_model || {};
    const kind = m.kind === "think" ? "思考模型" : (m.kind === "judge" ? "判别模型" : "未配模型");
    const status = !a.registered ? '<span class="muted">离线</span>'
      : (a.alive ? (a.idle ? '<span class="ok">空闲</span>' : '<span class="warn">占用中</span>')
                 : '<span class="warn">注册过期</span>');
    const tpls = templates.filter(t => t.capability === a.manager &&
                                        (!t.agent || t.agent === a.id));
    return `<div class="card">
      <h3>${esc(a.title || a.id)} <code class="muted">${esc(a.id)}</code> ${status}</h3>
      <div class="sub">经理：<b>${esc(a.manager)}</b>（${esc(kind)}） ·
        团队角色 ${esc((a.roles || []).join("/"))}</div>
      <div class="roles">${tpls.map(t => `<div class="role">
        <span class="nm">${esc(t.title || t.id)}</span>
        <span class="chip mono">${esc(t.capability)}/${esc(t.action)}</span>
        ${t.model_kind ? `<span class="chip">要求${esc(t.model_kind === "think" ? "思考" : "判别")}</span>` : ""}
        <span style="flex:1"></span>
        <button class="primary" onclick="dispatchTemplate(${jsq(a.id)},${jsq(t.id)})">派给这个团队</button>
      </div>`).join("") || '<span class="muted">没有匹配经理角色的任务模板；可在下方按角色派活</span>'}</div>
    </div>`;
  }).join("") + '</div>';
  $("teamDispatch").innerHTML = html;
}

function renderOrchestrations(d) {
  const runs = (d.orchestrations || []).slice().reverse();
  const box = $("orchRuns");
  if (!box) return;
  if (!runs.length) {
    box.innerHTML = '<span class="muted">还没有编排记录。填目标直接“编排执行”，或选模板按原经理链路直派。</span>';
    return;
  }
  box.innerHTML = runs.slice(0, 8).map(r => {
    const nodes = r.nodes || {};
    const byTask = (r.cost && r.cost.by_task) || {};
    const nodeRows = (r.plan && r.plan.nodes || []).map(n => {
      const s = nodes[n.id] || {};
      const nc = byTask[s.task_id] || null;
      const ncText = nc ? ` · ${fmtMoney(nc.total, (r.cost && r.cost.currency) || "CNY")}` : "";
      return `<tr><td class="mono">${esc(n.id)}</td>
        <td><code>${esc(n.capability || "")}/${esc(n.action || "")}</code></td>
        <td>${esc(s.state || "pending")}${ncText}${s.error ? ` · <span class="bad">${esc(s.error).slice(0, 60)}</span>` : ""}</td></tr>`;
    }).join("");
    const merged = r.merge || {};
    const src = r.mode === "template" ? "模板直派" : (r.plan_source || "");
    const logArt = (r.artifacts || []).find(a => a.name === "execution-log.md");
    const logLink = logArt && logArt.href
      ? `<a class="navlink" href="${esc(panelHref(logArt.href))}" target="_blank">执行日志</a>` : "";
    const artifactLinks = (r.artifacts || []).map(a => {
      const href = panelHref(a.href || "");
      if (!href) return "";
      return `<a class="navlink" href="${esc(href)}" target="_blank">${esc(a.label || a.name || "下载")}</a>`;
    }).filter(Boolean).join(" ");
    return `<div class="card" id="${esc(r.id)}" style="margin-top:6px">
      <h3>${esc(r.goal || r.id)} <code class="muted">${esc(r.id)}</code>
        <span class="chip">${esc(r.state || "")}</span>
        <span class="chip">${esc(src)}</span>
        ${r.cost ? `<span class="chip">本轮 ${esc(fmtMoney(r.cost.total, r.cost.currency || "CNY"))}</span>` : ""}
        ${logLink}
        ${r.plan_degraded ? `<span class="warn">降级：${esc(r.plan_reason || "")}</span>` : ""}
      </h3>
      <div class="muted mono">round ${esc(r.round || "")} · ${esc(r.created ? new Date(r.created * 1000).toLocaleString() : "")}
        ${r.note ? " · " + esc(r.note) : ""}${r.error ? " · " + esc(r.error) : ""}</div>
      ${r.persistence_error ? `<div class="bad">状态落盘失败：${esc(r.persistence_error)}</div>` : ""}
      ${nodeRows ? `<table style="margin-top:6px"><thead><tr><th>节点</th><th>能力/动作</th><th>状态</th></tr></thead><tbody>${nodeRows}</tbody></table>` : ""}
      ${r.output ? `<details style="margin-top:6px" open><summary>归并结果（${esc(merged.source || "")}）</summary><pre style="white-space:pre-wrap">${esc(r.output)}</pre></details>` : ""}
      ${r.execution_log ? `<details style="margin-top:6px"><summary>执行日志</summary><pre style="white-space:pre-wrap">${esc(r.execution_log)}</pre></details>` : ""}
      ${artifactLinks ? `<div class="sub" style="margin-top:6px">输出文件：${artifactLinks}</div>` : ""}
    </div>`;
  }).join("");
}

const DONE_STATES = new Set(["succeeded", "failed", "cancelled", "canceled",
                             "timeout", "expired", "partial", "degraded", "planned"]);
const stateIsActive = s => !!s && !DONE_STATES.has(String(s));
function renderRunning(d) {
  const box = $("runningBox");
  if (!box) return;
  const runs = (d.orchestrations || []).filter(r => stateIsActive(r.state)).slice().reverse();
  const tasks = (d.activity || []).filter(a => stateIsActive(a.state));
  $("runningCount").textContent = `${runs.length} 个编排 · ${tasks.length} 个任务`;
  let html = "";
  if (runs.length) {
    html += '<div class="sub muted">正在跑的编排（每 15 秒自动刷新；点编排 ID 查看节点状态）：</div>';
    html += runs.map(r => {
      const nodes = (r.plan && r.plan.nodes) || [];
      const current = nodes.map(n => {
        const s = ((r.nodes || {})[n.id] || {});
        return {n, st: s.state || "pending", err: s.error || ""};
      }).filter(x => stateIsActive(x.st));
      const currentHtml = current.length
        ? current.slice(0, 4).map(x => `<span class="chip">${esc(x.n.id)} · ${esc(x.st)}</span>`).join(" ")
        : '<span class="muted">等待节点状态</span>';
      return `<div class="card" style="margin-top:6px">
        <h3><a href="#${esc(r.id)}">${esc(r.goal || r.id)}</a>
          <code class="muted">${esc(r.id)}</code>
          <span class="chip">${esc(r.state || "")}</span>
          ${r.plan_degraded ? `<span class="warn">降级规划</span>` : ""}</h3>
        <div class="sub">当前节点：${currentHtml}
          ${r.error ? ` · <span class="bad">${esc(r.error)}</span>` : ""}</div>
      </div>`;
    }).join("");
  }
  if (tasks.length) {
    const rows = tasks.slice(0, 8).map(a => `<tr>
      <td class="mono"><a href="javascript:void(0)" onclick="openTask(${jsq(a.id)})">${esc(a.id)}</a></td>
      <td><code>${esc(a.role || "")}/${esc(a.action || "")}</code></td>
      <td><code>${esc(a.agent_id || "")}</code></td>
      <td>${esc(a.state || "")}</td>
      <td class="muted">${esc(a.summary || a.error || "")}</td>
      <td class="muted">${esc(a.source || "")}</td></tr>`).join("");
    html += `<table style="margin-top:8px"><thead><tr><th>正在执行的任务</th><th>角色/动作</th>
      <th>Agent</th><th>状态</th><th>最近信息</th><th>来源</th></tr></thead><tbody>${rows}</tbody></table>`;
  }
  box.innerHTML = html || '<div class="muted">当前没有正在执行的任务。提交工作后，这里会出现在最前面，并每 15 秒自动刷新；点任务 ID 看 DAG，点编排 ID 看节点执行详情。</div>';
}

function closeDag() {
  $("dagModal").style.display = "none";
  load();
}
async function openTask(id) {
  try {
    const g = await api("/api/task/" + encodeURIComponent(id));
    renderDag(g);
  } catch (e) {
    toast("DAG 加载失败：" + e.message, true);
  }
}
function renderDag(g) {
  const nodes = g.nodes || [], edges = g.edges || [];
  const byId = {};
  nodes.forEach(n => { byId[n.id] = n; });
  const parents = {};
  edges.forEach(e => { (parents[e.to] = parents[e.to] || []).push(e.from); });
  const levels = {};
  function lvl(id, seen) {
    if (levels[id] != null) return levels[id];
    seen = seen || new Set();
    if (seen.has(id)) return 0;
    seen.add(id);
    const ps = (parents[id] || []).filter(p => byId[p]);
    const v = ps.length ? 1 + Math.max(...ps.map(p => lvl(p, new Set(seen)))) : 0;
    levels[id] = v;
    return v;
  }
  nodes.forEach(n => lvl(n.id));
  const groups = {};
  nodes.forEach(n => {
    const l = levels[n.id] || 0;
    (groups[l] = groups[l] || []).push(n);
  });
  const maxLevel = Math.max(0, ...nodes.map(n => levels[n.id] || 0));
  const maxRows = Math.max(1, ...Object.values(groups).map(v => v.length));
  const W = Math.max(680, (maxLevel + 1) * 300 + 40);
  const H = Math.max(240, maxRows * 98 + 60);
  const pos = {};
  Object.keys(groups).forEach(l => groups[l].forEach((n, i) => {
    pos[n.id] = {x: 20 + Number(l) * 300, y: 20 + i * 98};
  }));
  const edgeSvg = edges.filter(e => pos[e.from] && pos[e.to]).map(e => {
    const a = pos[e.from], b = pos[e.to];
    const x1 = a.x + 130, y1 = a.y + 72, x2 = b.x + 130, y2 = b.y;
    const mid = (y1 + y2) / 2;
    return `<path d="M${x1} ${y1} L${x1} ${mid} L${x2} ${mid} L${x2} ${y2}"
      fill="none" stroke="#94a3b8" stroke-width="2"/>`;
  }).join("");
  const cards = nodes.map(n => {
    const p = pos[n.id] || {x: 20, y: 20};
    const active = ["running", "assigned", "queued"].includes(n.state);
    const color = n.state === "succeeded" ? "#16a34a" : n.state === "failed" ? "#dc2626"
      : (active ? "#2563eb" : "#94a3b8");
    const bg = n.state === "succeeded" ? "#dcfce7" : n.state === "failed" ? "#fee2e2"
      : (active ? "#dbeafe" : "#f1f5f9");
    return `<div style="position:absolute;left:${p.x}px;top:${p.y}px;width:260px;
      border:${n.root ? "3px" : "2px"} solid ${color};background:${bg};border-radius:8px;
      padding:7px 9px;box-sizing:border-box">
      <div style="font-weight:600">${esc(n.capability)}/${esc(n.action)}
        ${n.root ? '<span class="chip">根</span>' : ""}</div>
      <div class="muted mono">${esc(n.id)} · ${esc(n.agent_id || "未分配")}</div>
      <div>${esc(n.state)} · ${esc(n.updated_iso || n.created_iso || "")}</div>
      ${n.cost ? `<div class="muted">费用 ${esc(fmtMoney(n.cost.total, g.currency || "CNY"))}</div>` : ""}
      ${n.error ? `<div class="bad" title="${esc(n.error)}">${esc(n.error).slice(0, 80)}</div>`
        : (n.summary ? `<div class="muted">${esc(n.summary).slice(0, 80)}</div>` : "")}
    </div>`;
  }).join("");
  $("dagTitle").textContent = "DAG 调用图 · " + (g.round || g.task_id || "");
  const cost = g.cost
    ? ` · 本轮费用 ${esc(fmtMoney(g.cost.total, g.cost.currency || g.currency))}`
    : "";
  $("dagMeta").innerHTML = `任务 ${esc(g.task_id || "")} · 节点 ${nodes.length} · 边 ${edges.length}${cost}`;
  $("dag").innerHTML = `<div style="position:relative;width:${W}px;height:${H}px;min-width:100%">
    <svg width="${W}" height="${H}" style="position:absolute;left:0;top:0;pointer-events:none">${edgeSvg}</svg>
    ${cards}
  </div>`;
  $("dagModal").style.display = "block";
}

function renderTables(d) {
  $("skillsCount").textContent = (d.skills || []).length + " 个";
  $("skills").querySelector("tbody").innerHTML = (d.skills || []).map(s => `<tr>
    <td><b>${hl(s.name)}</b></td><td>${esc(s.kind)}</td>
    <td class="mono muted">${esc(s.path || "-")}</td>
    <td>${(s.tools || []).map(t => `<span class="chip">${esc(t)}</span>`).join(" ") || "-"}</td>
    <td>${(s.knowledge || []).map(k => `<span class="chip">${esc(k)}</span>`).join(" ") || "-"}</td>
    <td class="muted">${esc(s.description || "")}</td></tr>`).join("")
    || '<tr><td colspan="6" class="muted">没有技能</td></tr>';

  const mountOf = kb => {
    const out = [];
    (d.agents || []).forEach(a => { if ((a.knowledge || []).includes(kb)) out.push("Agent " + a.id); });
    (d.roles || []).forEach(r => {
      if ((r.knowledge || []).includes(kb)) out.push("角色 " + r.name);
      if ((r.effective_knowledge || []).includes(kb)) out.push("→" + r.name);
    });
    (d.skills || []).forEach(s => { if ((s.knowledge || []).includes(kb)) out.push("技能 " + s.name); });
    return [...new Set(out)];
  };
  $("kbCount").textContent = (d.knowledge || []).length + " 个";
  $("kb").querySelector("tbody").innerHTML = (d.knowledge || []).map(k => `<tr>
    <td><b>${hl(k.name)}</b></td><td>${esc(k.kind)}</td>
    <td class="mono muted">${esc(k.path || k.config || "-")}</td>
    <td class="${k.exists === false ? "bad" : (k.exists ? "ok" : "muted")}">${k.exists === false ? "缺失" : (k.exists ? "在" : "未判")}</td>
    <td>${mountOf(k.name).map(x => `<span class="chip">${esc(x)}</span>`).join(" ") || '<span class="muted">未挂</span>'}</td>
    <td class="muted">${esc(k.description || "")}</td></tr>`).join("")
    || '<tr><td colspan="6" class="muted">没有知识库</td></tr>';

  const usersOf = key => (d.roles || []).filter(r => r.deployable && r.deployable.model_key === key)
    .map(r => r.name);
  $("modelsCount").textContent = (d.models || []).length + " 个";
  $("models").querySelector("tbody").innerHTML = (d.models || []).map(m => `<tr>
    <td><code>${hl(m.key)}</code></td>
    <td>${m.kind === "think" ? "思考模型" : "判别模型"}</td>
    <td>${esc(m.model || "-")}</td><td>${m.reasoning ? "开" : "关"}</td>
    <td>${esc(m.provider || "-")}</td><td class="mono muted">${esc(m.token_env || "-")}</td>
    <td class="${m.configured ? "ok" : "bad"}">${m.configured ? "已配置" : "空"}</td>
    <td>${usersOf(m.key).map(x => `<span class="chip">${esc(x)}</span>`).join(" ") || '<span class="muted">没人用</span>'}</td></tr>`).join("")
    || '<tr><td colspan="8" class="muted">没有模型档位</td></tr>';

  $("tasksCount").textContent = (d.tasks || []).length + " 条";
  $("tasks").querySelector("tbody").innerHTML = (d.tasks || []).slice().reverse().map(t => `<tr>
    <td class="mono"><a href="javascript:void(0)" onclick="openTask(${jsq(t.hub_task || t.id)})">${esc(t.id)}</a></td>
    <td><code>${esc(t.capability)}/${esc(t.action)}</code></td>
    <td><code>${esc(t.agent_id || "")}</code></td><td>${esc(t.state)}</td>
    <td class="muted">${esc(t.model ? t.model.model : "")}</td>
    <td class="bad">${esc(t.error || "")}</td>
    <td><button onclick="openTask(${jsq(t.hub_task || t.id)})">DAG</button></td></tr>`).join("")
    || '<tr><td colspan="7" class="muted">还没有派过活</td></tr>';
}

function renderModes() {
  $("modes").innerHTML = MODES.map(m => `<div style="margin:8px 0">
    <b>${esc(m.title)}</b> <code class="muted">${esc(m.name)}</code>
    <div class="muted">谁持有会话：${esc(m.owner)}</div>
    <div class="muted">任务从哪来：${esc(m.dispatch)} · 人：${esc(m.human_in_loop)}</div>
    <div class="muted">入口：<code>${esc(m.entry)}</code></div>
    <div>${m.rules.map(r => `<span class="chip">${esc(r)}</span>`).join(" ")}</div>
  </div>`).join("");
}

async function load() {
  try {
    const [d, o, t, diag] = await Promise.all([
      api("/api/panel"), api("/api/overview"),
      api("/api/teams").catch(() => ({ok: true, teams: []})),
      api("/api/diagnostics", null, {allowNotOk: true})
        .catch(e => ({ok: false, error: e.message, items: []})),
    ]);
    DATA = d; MODES = o.modes || [];
    renderHead(d); renderDataInterface(diag); renderHubForm(d.hub || {}); renderTeams(t);
    renderRunning(d); renderLiveAgents(d);
    renderTeamDispatch(d); renderForms(d);
    renderCost(d); renderActivity(d);
    renderOrchestrations(d); renderTaskQueue(d); renderModes();
    renderFilterOptions(d); applyView();
  } catch (e) { toast("加载失败：" + e.message + "（若是 401，请在地址后加 ?token=…）", true); }
}
async function post(path, body) {
  try {
    const r = await api(path, body);
    toast("完成：" + JSON.stringify(r).slice(0, 200));
    await load();
  } catch (e) { toast("失败：" + e.message, true); }
}
const claimRole = (role, agent) => post("/api/claim", {role, agent});
const releaseRole = role => post("/api/release", {role});
function quickDispatch(role) {
  const r = (DATA.roles || []).find(x => x.name === role);
  const action = (r && r.actions && r.actions[0]) || "";
  post("/api/dispatch", {role, action, params: {source: "panel"}});
}
function dispatchTask() {
  let params = {};
  try { params = JSON.parse($("dParams").value || "{}"); }
  catch (e) { return toast("参数不是合法 JSON：" + e.message, true); }
  post("/api/dispatch", {role: $("dRole").value, action: $("dAction").value,
                         params, agent: $("dAgent").value,
                         model_kind: $("dModelKind").value});
}
function dispatchTemplate(agentId, templateId) {
  const t = (DATA.templates || []).find(x => x.id === templateId);
  if (!t) return;
  post("/api/dispatch", {role: t.capability, action: t.action,
                         params: t.params || {}, agent: agentId,
                         model_kind: t.model_kind || ""});
}
const QUEUE_STATE = {queued: "排队", running: "执行中", succeeded: "已完成",
                     failed: "失败", canceled: "已取消"};
function renderTaskQueue(d) {
  const q = d.task_queue || {};
  const c = q.counts || {};
  const box = $("queue");
  if (!box) return;
  $("queueCount").textContent = q.enabled
    ? `${c.running || 0} 个执行中 · ${c.unfinished || 0} 个未完成`
    : (q.configured ? "初始化失败" : "静态快照");
  $("queueMeta").innerHTML = q.enabled
    ? `后端 <b>${esc(q.backend)}</b> · 并发上限 ${esc(q.concurrency)} · 夜间巡检 ${esc(q.nightly || "关")}`
      + ` · 任务历史保留 ${esc(q.retention_days || 0)} 天`
      + ` · 已完成 ${esc(c.succeeded || 0)} · 失败 ${esc(c.failed || 0)}`
      + (q.error ? ` · <span class="bad">${esc(q.error)}</span>` : "")
      + (q.last_nightly && q.last_nightly.date
          ? ` · 上次巡检 ${esc(q.last_nightly.date)}（重排 ${esc(q.last_nightly.requeued || 0)}，清理 ${esc(q.last_nightly.purged || 0)}）`
          : "")
    : (q.configured
        ? `<span class="bad">任务库不可用：${esc(q.error || "初始化失败")}</span>`
        : '<span class="muted">当前页面未连接任务库（静态快照只读）</span>');
  box.querySelector("tbody").innerHTML = (q.tasks || []).map(t => {
    const st = t.status || "";
    const cls = st === "succeeded" ? "ok" : (st === "failed" ? "bad"
      : (st === "running" ? "warn" : ""));
    const act = [];
    if (st === "queued")
      act.push(`<button onclick="queueCancel('${esc(t.id)}')">取消</button>`);
    if (st === "failed" || st === "canceled")
      act.push(`<button onclick="queueRetry('${esc(t.id)}')">重试</button>`);
    const params = t.params ? JSON.stringify(t.params) : "";
    return `<tr>
      <td class="mono">${esc(t.id)}</td>
      <td><span class="chip">${esc(t.kind === "ui" ? "UI 填窗口" : "派活")}</span>
        <code>${esc(t.capability || "")}/${esc(t.action || "")}</code>
        ${params ? `<div class="muted" title="${esc(params)}" style="max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(params)}</div>` : ""}</td>
      <td><code>${esc(t.agent_id || "")}</code></td>
      <td class="${cls}">${esc(QUEUE_STATE[st] || st)}</td>
      <td>${esc(t.attempts || 0)}/${esc(t.max_attempts || 0)}</td>
      <td class="mono muted">${esc(t.hub_task_id || "")}</td>
      <td class="muted">${esc(t.created_iso || "")}</td>
      <td class="bad">${esc(t.error || "")}</td>
      <td>${act.join(" ")}</td></tr>`;
  }).join("") || `<tr><td colspan="9" class="muted">${q.enabled ? "任务库是空的" : "—"}</td></tr>`;
}
function queueCancel(id) { post("/api/task-queue/cancel", {id}); }
function queueRetry(id) { post("/api/task-queue/retry", {id}); }
function enqueueUiTask() {
  let spec = null;
  try { spec = JSON.parse($("uiTaskSpec").value || "{}"); }
  catch (e) { return toast("UI 任务 JSON 不合法：" + e.message, true); }
  post("/api/task-queue/ui", spec);
}
let UI_POLLING = false;
async function fillUiWindow(id, raw) {
  const el = document.getElementById(id);
  if (!el) throw new Error("页面没有输入窗口：" + id);
  const spec = (raw && typeof raw === "object") ? raw : {value: raw};
  let kind = String(spec.type || spec.kind || "auto").toLowerCase();
  if (kind === "auto") {
    if (el.tagName === "SELECT") kind = "select";
    else if (el.type === "file") kind = "file";
    else if (el.type === "checkbox" || el.type === "radio") kind = "checkbox";
    else kind = "text";
  }
  if (kind === "file" || kind === "image") {
    let files = Array.isArray(spec.files) ? spec.files : [];
    if (!files.length && (spec.base64 || spec.data || spec.value)) {
      files = [{name: spec.name || "file",
                base64: spec.base64 || spec.data || spec.value}];
    }
    if (!files.length) throw new Error("窗口 " + id + " 没有文件数据");
    const dt = new DataTransfer();
    for (const f of files) {
      let rawData = String((f && (f.base64 || f.data || f.value)) || "");
      if (!rawData) throw new Error("窗口 " + id + " 的文件数据为空");
      let mime = "";
      if (rawData.startsWith("data:")) {
        const parts = rawData.split(",");
        mime = parts[0].slice(5).split(";")[0];
        rawData = parts[1] || "";
      }
      const bin = atob(rawData);
      const bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
      dt.items.add(new File([bytes], (f && f.name) || "file", {type: mime}));
    }
    el.files = dt.files;
    el.dispatchEvent(new Event("change", {bubbles: true}));
    return;
  }
  if (kind === "select") {
    const vals = Array.isArray(spec.value) ? spec.value.map(String)
      : [String(spec.value == null ? "" : spec.value)];
    for (const opt of el.options) opt.selected = vals.includes(String(opt.value));
    el.dispatchEvent(new Event("change", {bubbles: true}));
    return;
  }
  if (kind === "checkbox" || kind === "radio") {
    el.checked = !!spec.value;
    el.dispatchEvent(new Event("change", {bubbles: true}));
    return;
  }
  if (!["text", "textarea", "number", "password", "search"].includes(kind)) {
    throw new Error("窗口 " + id + " 类型不支持：" + kind);
  }
  const value = spec.value == null ? "" : String(spec.value);
  if ("value" in el) el.value = value; else el.innerText = value;
  el.dispatchEvent(new Event("input", {bubbles: true}));
  el.dispatchEvent(new Event("change", {bubbles: true}));
}
function uiWait(ms) { return new Promise(resolve => setTimeout(resolve, ms)); }
async function uiWaitFor(fn, seconds) {
  const deadline = Date.now() + Math.max(1, Number(seconds) || 10) * 1000;
  while (Date.now() < deadline) {
    if (fn()) return;
    await uiWait(100);
  }
  throw new Error("等待下一步超时");
}
async function uiRunNext(spec) {
  const nxt = spec.next || {};
  const action = (typeof nxt === "string" ? "click" : (nxt.action || (nxt.id ? "click" : "none")));
  if (action === "click") {
    const id = typeof nxt === "string" ? nxt : nxt.id;
    if (!id) throw new Error("next 缺少按钮 id");
    const el = document.getElementById(id);
    if (!el) throw new Error("页面没有下一步按钮：" + id);
    el.click();
  } else if (action !== "none") {
    throw new Error("next.action 不支持：" + action);
  }
  const wait = spec.wait || nxt.wait || null;
  if (wait && wait.selector) {
    const sel = wait.selector;
    await uiWaitFor(() => {
      const el = document.querySelector(sel);
      if (!el) return false;
      if (wait.visible && !(el.offsetWidth || el.offsetHeight || el.getClientRects().length)) return false;
      if (wait.text != null && !String(el.innerText || el.textContent || "").includes(String(wait.text))) return false;
      if (wait.value != null && String(el.value == null ? "" : el.value) !== String(wait.value)) return false;
      if (wait.attr && wait.attrName && el.getAttribute(String(wait.attrName)) !== String(wait.attr)) return false;
      return true;
    }, wait.timeout);
  } else if (wait && wait.text != null && !wait.selector) {
    const needle = String(wait.text);
    await uiWaitFor(() => String(document.body.innerText || "").includes(needle), wait.timeout);
  } else if (wait && wait.js) {
    // wait.js 是页面里 eval 任务 JSON 的字符串；未显式开启（profile task_queue.allow_wait_js）
    // 一律不执行，让入队时就被服务端拦下，这里再兜一层。
    if (!WAIT_JS_ALLOWED) {
      throw new Error("wait.js 已被禁用：请改用 selector/text/visible/attr 声明式条件");
    }
    await uiWaitFor(() => {
      try { return !!(new Function("return (" + wait.js + ")")()); } catch (e) { return false; }
    }, wait.timeout);
  } else {
    await uiWait(300);
  }
}
async function pollUiTasks() {
  if (UI_POLLING || document.visibilityState === "hidden") return;
  UI_POLLING = true;
  try {
    const q = await api("/api/task-queue?status=queued&kind=ui&limit=20");
    for (const t of (q.tasks || [])) {
      const summarySpec = t.params || {};
      const summaryWindows = summarySpec.windows || {};
      const summaryIds = Object.keys(summaryWindows);
      if (summarySpec.app && APP && String(summarySpec.app) !== String(APP)) continue;
      // 列表接口会剥掉内联 base64/大附件，只用来筛窗口 id；真正认领后再取详情。
      if (!summaryIds.length || !summaryIds.every(id => !!document.getElementById(id))) continue;
      const claimed = await api("/api/task-queue/ui/claim", {
        id: t.id, client: UI_CLIENT
      }).catch(() => null);
      if (!claimed || !claimed.ok) continue;
      let heartbeat = null;
      try {
        const detail = await api("/api/task-queue/task?id=" + encodeURIComponent(t.id));
        if (!detail || !detail.ok || !detail.task) throw new Error((detail && detail.error) || "任务详情读取失败");
        const spec = detail.task.params || {};
        const windows = spec.windows || {};
        const ids = Object.keys(windows);
        heartbeat = setInterval(() => {
          api("/api/task-queue/ui/heartbeat", {id: t.id, client: UI_CLIENT}).catch(() => null);
        }, 30000);
        for (const id of ids) await fillUiWindow(id, windows[id]);
        await uiRunNext(spec);
        const captured = {};
        if (spec.capture && typeof spec.capture === "object") {
          for (const [key, wid] of Object.entries(spec.capture)) {
            const el = document.getElementById(String(wid));
            captured[key] = el ? (("value" in el) ? el.value : el.innerText) : null;
          }
        }
        await api("/api/task-queue/ui/complete", {
          id: t.id, ok: true, client: UI_CLIENT,
          result: {filled: ids, captured, at: new Date().toISOString()},
        }).catch(() => null);
      } catch (e) {
        await api("/api/task-queue/ui/complete", {
          id: t.id, ok: false, client: UI_CLIENT,
          error: String((e && e.message) || e),
        }).catch(() => null);
      } finally {
        if (heartbeat) clearInterval(heartbeat);
      }
    }
  } catch (e) { /* 任务库不可用或网络抖动：下一轮再试 */ }
  finally { UI_POLLING = false; }
}
function showOrchLink(id) {
  const box = $("lastSubmit");
  if (!box) return;
  box.innerHTML = id
    ? `最近提交：<a href="#${esc(id)}">${esc(id)}</a> · <a href="#${esc(id)}">查看当前执行详情</a>`
    : "";
}
function showTaskLink(task) {
  const box = $("lastSubmit");
  if (!box || !task) return;
  const graphId = task.hub_task || task.id || "";
  box.innerHTML = `最近提交：<a href="javascript:void(0)" onclick="openTask(${jsq(graphId)})">${esc(task.id || graphId)}</a> · 打开 DAG 看待执行内容`;
}
async function quickAssign() {
  const goal = $("quickGoal").value.trim();
  if (!goal) return toast("请先写要安排的工作", true);
  const state = $("quickState");
  state.textContent = "提交中…";
  try {
    const input = $("quickImages");
    const files = Array.from((input && input.files) || []);
    const images = [];
    for (const f of files) {
      const data = await new Promise((resolve, reject) => {
        const fr = new FileReader();
        fr.onload = () => resolve(String(fr.result || "").split(",").pop() || "");
        fr.onerror = () => reject(fr.error || new Error("读取文件失败"));
        fr.readAsDataURL(f);
      });
      images.push({name: f.name, type: f.type || "", data_base64: data});
    }
    const r = await api("/api/assign", {goal, images});
    $("quickGoal").value = "";
    if (input) input.value = "";
    const runId = (r.run || {}).id || "";
    state.textContent = "已提交";
    await load();
    showOrchLink(runId);
    toast("已提交工作" + (runId ? "：" + runId : ""));
  } catch (e) {
    state.textContent = "提交失败";
    toast("安排失败：" + e.message, true);
  }
}
async function requestResource() {
  if (!APP) return toast("先切换到具体公司/部门再申请 Agent 资源", true);
  const state = $("leaseState");
  state.textContent = "申请中…";
  try {
    const r = await api("/api/workspace/resources/lease", {company_id: APP});
    state.textContent = "已申请：" + (r.agent_id || "");
    toast("已申请空闲 Agent 资源");
    await load();
  } catch (e) {
    state.textContent = "申请失败";
    toast("申请失败：" + e.message, true);
  }
}
async function orchestrateGoal() {
  let params = {};
  try { params = JSON.parse($("oParams").value || "{}"); }
  catch (e) { return toast("参数不是合法 JSON：" + e.message, true); }
  try {
    const r = await api("/api/orchestrate", {
      goal: $("oGoal").value.trim(), template_id: $("oTemplate").value,
      params, wait: false,
    });
    toast(r.mode === "template" ? "已按模板直派" : ("已提交编排：" + ((r.run || {}).id || "")));
    await load();
    if (r.mode === "template" && r.task) showTaskLink(r.task);
    else showOrchLink((r.run || {}).id || "");
  } catch (e) { toast("编排失败：" + e.message, true); }
}
function createRole() {
  post("/api/roles", {name: $("rName").value.trim(), agent: $("rAgent").value,
                      actions: $("rActions").value, model: $("rModel").value,
                      title: $("rTitle").value,
                      want_to_do: $("rWant") ? $("rWant").value : "",
                      can_do: $("rCan") ? $("rCan").value : ""});
}
async function reloadProfile() {
  try {
    const r = await api("/api/reload", {});
    if (r && typeof r.wait_js_allowed === "boolean") WAIT_JS_ALLOWED = r.wait_js_allowed;
    toast("完成：" + JSON.stringify(r).slice(0, 200));
    await load();
  } catch (e) { toast("失败：" + e.message, true); }
}
async function connectHub() {
  const url = $("hubUrl").value.trim();
  const token = $("hubToken").value.trim();
  if (!url) return toast("先填 Hub URL", true);
  try {
    const r = await api("/api/hub", {url, token});
    $("hubToken").value = "";
    const h = r.hub || {};
    toast(h.online ? "Hub 已接通" :
      ("URL 已保存；当前探测：" + (h.error || (h.offline ? "快照离线" : "离线"))));
    await load();
  } catch (e) { toast("接通失败：" + e.message, true); }
}
async function registerTeam(teamId) {
  try {
    const r = await api("/api/teams/register", {team_id: teamId});
    toast(r.note || "模板已保存，attach 命令已生成；需要 Agent 机器执行命令后主动注册");
    await load();
  } catch (e) { toast("登记失败：" + e.message, true); }
}
function fallbackCopy(text) {
  const ta = document.createElement("textarea");
  ta.value = text; document.body.appendChild(ta); ta.select();
  try { document.execCommand("copy"); } catch (e) {}
  ta.remove();
}
function findTeamAgent(teamId, agentId) {
  const team = TEAMS.find(x => x.id === teamId);
  return [team, team && (team.agents || []).find(x => x.id === agentId)];
}
function selectedAttachCommand(teamId, agentId) {
  const [team, agent] = findTeamAgent(teamId, agentId);
  if (!agent) return "";
  const sel = $("attachPreset_" + teamId + "_" + agentId);
  const preset = sel ? sel.value : (agent.attach_preset || "claude");
  if (preset === "custom") {
    // 服务端 attach_commands.custom 已带 --hub/--id/--role/--command 与 token 引用；
    // 前端不能把自定义命令直接拼在 --preset custom 后面（会被当成位置参数）。
    return (agent.attach_commands && agent.attach_commands.custom) || "";
  }
  return (agent.attach_commands && agent.attach_commands[preset]) || agent.attach_command || "";
}
async function selectAttachPreset(teamId, agentId, preset) {
  const [, agent] = findTeamAgent(teamId, agentId);
  if (!agent) return;
  agent.attach_preset = preset;
  const ta = $("attachCmd_" + teamId + "_" + agentId);
  if (ta) ta.value = selectedAttachCommand(teamId, agentId);
  const customRow = $("attachCustom_" + teamId + "_" + agentId);
  if (customRow) customRow.style.display = preset === "custom" ? "" : "none";
  try {
    const r = await api("/api/teams/preset", {team_id: teamId, agent_id: agentId, preset});
    if (r.agent && r.agent.attach_commands) agent.attach_commands = r.agent.attach_commands;
    if (r.agent && Object.prototype.hasOwnProperty.call(r.agent, "custom_command")) {
      agent.custom_command = r.agent.custom_command || "";
    }
    if (ta) ta.value = selectedAttachCommand(teamId, agentId);
  } catch (e) { toast("保存接入方式失败：" + e.message, true); }
}
async function saveCustomCommand(teamId, agentId) {
  const inp = $("attachCustomInput_" + teamId + "_" + agentId);
  const command = inp ? inp.value.trim() : "";
  if (!command) return toast("先填自定义命令", true);
  try {
    const r = await api("/api/teams/preset", {team_id: teamId, agent_id: agentId, preset: "custom", command});
    toast(r.note || "自定义命令已保存");
    await load();
  } catch (e) { toast("保存自定义命令失败：" + e.message, true); }
}
function copyAttach(teamId, agentId) {
  const [, agent] = findTeamAgent(teamId, agentId);
  if (!agent) return toast("没找到这个 Agent 的接入命令", true);
  const cmd = selectedAttachCommand(teamId, agentId);
  if (!cmd) return toast("这个 Agent 还没有可用的接入命令", true);
  const done = () => toast("已复制 " + agent.id + " 的 attach 命令（token 走 $MULTI_AGENT_TOKEN）");
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(cmd).then(done, () => { fallbackCopy(cmd); done(); });
  } else { fallbackCopy(cmd); done(); }
}
function openLatestDag() {
  const id = (DATA && DATA.latest_round_task) || "";
  if (!id) return toast("还没有带轮次的 Hub 任务；先派一轮活", true);
  openTask(id);
}
load();
setInterval(() => { if (document.visibilityState === "visible") load(); }, 15000);
setInterval(() => { if (document.visibilityState === "visible") pollUiTasks(); }, 2000);
setTimeout(pollUiTasks, 500);
</script>
</body>
</html>
"""
