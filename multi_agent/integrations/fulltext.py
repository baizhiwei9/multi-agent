"""通稿正文的取用与逐句比对（fulltext）。

为什么单独成模块：政策会议类验收不能只看「有没有给一个官方域 url」，得核对
事实确实出自通稿原文。取文与比对集中在这里，规则一处改、各处生效：

1) **先正则清洗再比对** —— 页面里 script/style/注释/导航/页脚/版权/责任编辑
   占了大头，直接纯文本化会把噪声一起吃进上下文（token 白烧），也容易让关键词
   命中变成假命中。这里先按标签块整段剪掉，再按「电头 → 尾部标记」截正文段。
2) **只比关键句** —— facts 每条必须带 `quote`（原文摘句），在正文里定位；正文
   本身不回传，evidence 只留命中率与不命中片段（默认截到 40 字）。
3) **一处联网** —— `fetch_official_text` 是唯一出网函数：限官方域、限体积、限
   超时，编码按「声明 → utf-8 → gb18030」回退，抓完算指纹，便于审计复现。
"""
from __future__ import annotations

import difflib
import hashlib
import re
from datetime import datetime, timezone
from html import unescape as _unescape
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urlparse
from urllib.request import Request, urlopen

#: 政策会议通稿的官方发布域（含子域，如 gs.news.cn）——按 host 后缀判，防 lookalike
OFFICIAL_DOMAINS = ("gov.cn", "news.cn", "xinhuanet.com", "people.com.cn")

UA = ("Mozilla/5.0 (compatible; MultiAgentFramework-plan-accept/1.0; "
      "+https://github.com/baizhiwei9/multi-agent)")
MAX_BYTES = 2 * 1024 * 1024        # 单页上限，防被大页面拖死
TIMEOUT = 15.0
DEFAULT_MAX_CHARS = 200_000        # 清洗后文本上限
MIN_BODY_CHARS = 200               # 短于此视为没抽到正文（页面改版/反爬页）
GRAM = 4                           # n-gram 长度：中文 4 字足够定位

_BLOCK_NOISE = ("script", "style", "noscript", "iframe", "svg", "head", "nav",
                "footer", "aside", "form", "select", "button", "template")
_NOISE_RE = re.compile(r"<(?P<tag>%s)\b[^>]*>.*?</(?P=tag)\s*>" % "|".join(_BLOCK_NOISE),
                       re.S | re.I)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_TAG_RE = re.compile(r"<[^>]{1,500}>")
_WS_RE = re.compile(r"[ \t\r\f\v\u3000]+")
_NL_RE = re.compile(r"\n\s*\n+")
#: 通稿电头（正文起点）与尾部噪声（正文终点）
_LEAD_RE = re.compile(r"新华社[^\n]{0,40}?\d{1,2}月\d{1,2}日电")
_TAIL_RE = re.compile(r"\n?\s*(?:责任编辑|（完）|【纠错】|版权所有|Copyrights|ICP备|主办|"
                      r"未经许可|互联网新闻信息服务许可证|扫一扫|分享到|相关阅读|"
                      r"返回顶部|打印本页|关闭窗口)")
#: 正文末尾的访问统计数字串（常裸写在页脚，无标签包裹）
_TAIL_NUM_RE = re.compile(r"\n\d{18,}\s*$")
_NORM_RE = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff]+")


def url_host(url: str) -> str:
    """取 host（不含端口、路径、查询串）。"""
    try:
        return (urlparse(str(url or "")).hostname or "").lower()
    except (ValueError, TypeError):
        return ""


def host_in_domains(host: str, domains: Sequence[str]) -> bool:
    """按域名后缀判归属：`gs.news.cn` 算 news.cn，`fakegov.cn.evil.com` 不算 gov.cn。"""
    return bool(host) and any(host == d or host.endswith("." + d) for d in domains)


def strip_html(raw_html: Any, max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """HTML → 干净纯文本：先整块剪掉噪声标签，再去标签、还原实体、压缩空白。"""
    text = _COMMENT_RE.sub(" ", str(raw_html or ""))
    text = _NOISE_RE.sub(" ", text)
    text = _TAG_RE.sub("\n", text)
    text = _unescape(text)
    text = _WS_RE.sub(" ", text)
    text = _NL_RE.sub("\n", text)
    return text.strip()[:max_chars]


def extract_main_text(text: Any) -> str:
    """从清洗后文本里截正文段：以「新华社…电」为起点，遇到尾部标记即止。

    抽不到电头也照样返回（有些转载页把电头删了），但短于 MIN_BODY_CHARS 就视为
    没抽到正文，返回空串——让上层判 UNJUDGEABLE，而不是拿页脚去比对。
    """
    body = str(text or "")
    lead = _LEAD_RE.search(body)
    start = lead.start() if lead else 0
    tail = _TAIL_RE.search(body, start)
    end = tail.start() if tail else len(body)
    body = _TAIL_NUM_RE.sub("", body[start:end]).strip()
    return body if len(normalize(body)) >= MIN_BODY_CHARS else ""


def normalize(text: Any) -> str:
    """比对口径：只留中英数字，抹平全半角与标点差异（省算力，也避免标点噪声）。"""
    return _NORM_RE.sub("", str(text or ""))


def _gram_index(b: str, gram: int = GRAM) -> Dict[str, List[int]]:
    """给正文建 n-gram 索引（一次），供多条摘句共用，避免每条都全量滑窗。"""
    index: Dict[str, List[int]] = {}
    for i in range(len(b) - gram + 1):
        index.setdefault(b[i:i + gram], []).append(i)
    return index


def _candidates(q: str, index: Dict[str, List[int]], gram: int = GRAM,
                limit: int = 64) -> List[int]:
    """用摘句里的 n-gram 反查候选起点：只比「确实共字」的位置，不做无意义滑窗。"""
    offsets = set()
    for i in range(len(q) - gram + 1):
        for pos in index.get(q[i:i + gram], ()):  # type: ignore[arg-type]
            offsets.add(max(0, pos - i))
        if len(offsets) >= limit:
            break
    return sorted(offsets)[:limit]


def _ratio_normalized(q: str, b: str, index: Optional[Dict[str, List[int]]] = None,
                      max_windows: int = 4000) -> float:
    if not q or not b:
        return 0.0
    if q in b:
        return 1.0
    n = len(q)
    if n > len(b):
        return round(difflib.SequenceMatcher(None, q, b).ratio(), 4)
    index = index if index is not None else _gram_index(b)
    best = 0.0
    for off in _candidates(q, index)[:max_windows]:
        seg = b[off:off + n]
        best = max(best, difflib.SequenceMatcher(None, q, seg).ratio())
        if best >= 0.999:
            break
    return round(best, 4)


def match_ratio(quote: Any, body: Any, max_windows: int = 4000) -> float:
    """摘句在正文中的匹配度（0~1）。

    完全包含直接 1.0；否则用 n-gram 索引找出「确实共字」的候选窗口再比相似度。
    不做首尾字符预筛——改一个字也要能认出来（那正是要抓的改写）。
    """
    return _ratio_normalized(normalize(quote), normalize(body), max_windows=max_windows)


def _facts_rows(facts: Any) -> List[Dict[str, Any]]:
    if isinstance(facts, dict):
        return [{**row, "_key": key} for key, row in facts.items() if isinstance(row, dict)]
    if isinstance(facts, (list, tuple)):
        return [row for row in facts if isinstance(row, dict)]
    return []


def compare_facts(facts: Any, body: Any, min_ratio: float = 0.85,
                  clip: int = 40) -> Dict[str, Any]:
    """逐条核对 facts 的原文摘句。不回传正文，只回命中率与不命中的短片段。"""
    rows = _facts_rows(facts)
    pairs: List[Any] = []
    no_quote: List[Dict[str, Any]] = []
    for idx, row in enumerate(rows):
        quote = row.get("quote") or row.get("原文摘句") or row.get("源句")
        if not isinstance(quote, str) or not normalize(quote):
            no_quote.append({"index": idx, "id": row.get("id") or row.get("_key")})
            continue
        pairs.append((idx, quote))
    b_norm = normalize(body)
    gram_index = _gram_index(b_norm) if b_norm else {}
    missed = []
    for idx, quote in pairs:
        ratio = _ratio_normalized(normalize(quote), b_norm, gram_index)
        if ratio < min_ratio:
            missed.append({"index": idx, "quote": quote[:clip], "ratio": ratio})
    return {
        "total": len(rows),
        "checked": len(pairs),
        "matched": len(pairs) - len(missed),
        "missed": missed,
        "no_quote": no_quote,
        "min_ratio": min_ratio,
        "body_chars": len(str(body or "")),
    }


def _decode(raw: bytes, declared: Optional[str] = None) -> str:
    """编码回退：先信声明，再严格 utf-8，最后 gb18030（中文站兜底，不静默丢字）。"""
    if declared:
        try:
            return raw.decode(declared, "strict")
        except (LookupError, UnicodeDecodeError):
            pass
    try:
        return raw.decode("utf-8", "strict")
    except UnicodeDecodeError:
        return raw.decode("gb18030", "replace")


def fetch_official_text(url: str, timeout: float = TIMEOUT,
                        max_bytes: int = MAX_BYTES) -> Dict[str, Any]:
    """抓官方通稿正文（唯一联网点）。

    规范：只允许 http/https、只允许官方域（含子域）、限体积、限超时；抓完返回
    清洗后的正文与指纹，正文长度仍在调用方控制内，不打印全文。
    """
    parsed = urlparse(str(url or ""))
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"只允许 http/https，收到 {parsed.scheme!r}")
    host = (parsed.hostname or "").lower()
    if not host_in_domains(host, OFFICIAL_DOMAINS):
        raise ValueError(f"非官方发布域，拒绝抓取：{host or url!r}")
    req = Request(url, headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"})
    with urlopen(req, timeout=timeout) as resp:
        raw = resp.read(max_bytes)
        declared = resp.headers.get_content_charset()
    text = extract_main_text(strip_html(_decode(raw, declared)))
    return {
        "url": url,
        "host": host,
        "text": text,
        "chars": len(text),
        "bytes": len(raw),
        "charset": declared,
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()[:16],
        "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }