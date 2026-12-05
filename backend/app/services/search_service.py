"""联网搜索兜底（博查 Web Search API）。

定位：**只在本地知识库零命中时**由 rag_service 调用一次——博查按次计费，
没必要每问必查。设置页 `config.search` 可随时开关 / 换 Key / 调条数，保存即热生效。

契约：
- `search()` 返回**归一成 chunk 形状**的列表（source_type='web'），
  可直接拼进 prompt、写进 rag_web_citation；
- 未启用或未配 Key → 返回 []（不抛异常：调用方是问答主链路，静默跳过最安全）；
- 网络/鉴权/限流失败 → 记 warning 并返回 []，绝不让兜底把问答打挂。

博查接口（按 2026-12 官方文档 https://docs.bocha.cn/api/web-search 核对）：
POST https://api.bocha.cn/v1/web-search
Authorization: Bearer <API KEY>
{"query": "...", "count": 8, "freshness": "noLimit", "summary": true, "exclude": "csdn.net,blog.csdn.net"}
- count 取值 1–50（我们限制在 20 以内，够用且响应更快）；
- freshness: noLimit / oneDay / oneWeek / oneMonth / oneYear（也支持日期范围）；
- summary 默认 false，必须显式传 true，否则只有 snippet；
- **站点屏蔽用原生 exclude 字段**（`|` 或 `,` 分隔，最多 100 个），
  本地仍保留一次过滤做双保险——exclude 写错格式时上游可能直接 400。
响应 `data.webPages.value[]`，字段 name/url/snippet/summary/siteName/datePublished。
早期文档把域名写成 api.bochaai.com，两个都能通，这里默认 .cn，可配 base_url 覆盖。
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

import httpx

from app.services import config_service

logger = logging.getLogger(__name__)

BOCHA_BASE = "https://api.bocha.cn/v1/web-search"
PROVIDERS = ("bocha",)
FRESHNESS = ("noLimit", "oneYear", "oneMonth", "oneWeek", "oneDay")

# 默认值与设置页表单同源（config_service.DEFAULT_CONFIG["search"]）
_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "provider": "bocha",
    "api_key": "",
    "base_url": "",
    "count": 8,
    "max_chars": 1200,
    "timeout": 20,
    "freshness": "noLimit",
    "block_sites": "",
}


class SearchNotConfigured(RuntimeError):
    """未启用或没配 API Key（API 层转 400）。"""


class SearchError(RuntimeError):
    """调用失败（鉴权 / 限流 / 超时），消息里带上游原文片段。"""


def search_params(conn) -> dict[str, Any]:
    """读并钳制 config.search：库里的脏值不会把搜索搞挂（与 retrieval 同一套思路）。"""
    raw = config_service.get_raw(conn, "search") or {}
    out = {**_DEFAULTS, **{k: v for k, v in raw.items() if k in _DEFAULTS}}

    def _num(v: Any, lo: float, hi: float, default: float) -> float:
        try:
            n = float(v)
        except (TypeError, ValueError):
            return default
        if n != n:  # NaN
            return default
        return max(lo, min(hi, n))

    flag = out.get("enabled")
    out["enabled"] = _DEFAULTS["enabled"] if flag is None else \
        str(flag).strip().lower() not in ("false", "0", "off", "no", "")
    provider = str(out.get("provider") or "bocha").strip().lower()
    out["provider"] = provider if provider in PROVIDERS else "bocha"
    out["count"] = int(round(_num(out.get("count"), 1, 20, 8)))
    out["max_chars"] = int(round(_num(out.get("max_chars"), 200, 4000, 1200)))
    out["timeout"] = int(round(_num(out.get("timeout"), 5, 60, 20)))
    fresh = str(out.get("freshness") or "noLimit").strip()
    out["freshness"] = fresh if fresh in FRESHNESS else "noLimit"
    out["api_key"] = str(out.get("api_key") or "").strip()
    out["base_url"] = str(out.get("base_url") or "").strip()
    raw_blocks = str(out.get("block_sites") or "")
    out["block_sites"] = [s.strip().lower() for s in raw_blocks.replace("，", ",").split(",") if s.strip()]
    return out


def enabled(conn) -> bool:
    """是否具备兜底条件（开关打开 + 有 Key）。"""
    p = search_params(conn)
    return bool(p["enabled"] and p["api_key"])


def search(conn, query: str, count: int | None = None, api_key: str | None = None) -> list[dict]:
    """执行一次联网搜索，返回 chunk 形状的列表；未启用/失败一律返回 []。

    count / api_key 传值优先（设置页「测试连接」会用表单里的临时 Key，
    不必先保存就能试）。
    """
    query = (query or "").strip()
    if not query:
        return []
    p = search_params(conn)
    key = (api_key or p["api_key"]).strip()
    if not key:
        logger.info("联网兜底跳过：未配置 API Key")
        return []
    if api_key is None and not p["enabled"]:
        logger.info("联网兜底跳过：开关未启用")
        return []

    n = count or p["count"]
    # 多要几条再筛：下面要按站点屏蔽 + 同站去重，只取 n 条时筛完常常不够。
    # 博查按「次」计费、不按返回条数，多取不额外花钱（官方上限 50）。
    fetch_n = min(30, n * 2 + 4)
    t0 = time.perf_counter()
    try:
        rows = _bocha(query, key, fetch_n, p["freshness"], p["timeout"], p["base_url"],
                      _exclude_str(p["block_sites"]))
    except SearchNotConfigured:
        raise
    except Exception as e:  # noqa: BLE001 —— 兜底失败只记录，不影响问答
        logger.warning("联网搜索失败（%s）：%s", p["provider"], str(e)[:200])
        return []

    rows = _drop_blocked(rows, p["block_sites"])
    rows = _diversify(rows)
    chunks = [_to_chunk(r, p["max_chars"]) for r in rows[:n]]
    chunks = [c for c in chunks if c["content"]]
    logger.info("联网兜底：%r → %d 条（%.2fs）", query, len(chunks), time.perf_counter() - t0)
    return chunks


def probe(conn, query: str, api_key: str | None = None, base_url: str | None = None) -> dict:
    """设置页「测试连接」：回传命中数 / 首条标题 / 耗时，失败带错误原文。"""
    query = (query or "AkaiRye 售后知识库").strip()
    p = search_params(conn)
    key = (api_key or p["api_key"]).strip()
    if not key:
        return {"ok": False, "error": "尚未填写 API Key"}
    t0 = time.perf_counter()
    try:
        rows = _bocha(query, key, min(3, p["count"]), p["freshness"], p["timeout"],
                      (base_url if base_url is not None else p["base_url"]))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "provider": p["provider"], "error": str(e)[:300]}
    elapsed = int((time.perf_counter() - t0) * 1000)
    first = rows[0] if rows else None
    return {
        "ok": True,
        "provider": p["provider"],
        "count": len(rows),
        "elapsed_ms": elapsed,
        "first": {"title": first.get("name"), "url": first.get("url"), "site": first.get("siteName")}
        if first else None,
    }


# ---- 博查 ------------------------------------------------------------------


def _bocha(query: str, key: str, count: int, freshness: str, timeout: int,
           base_url: str = "", exclude: str = "") -> list[dict]:
    url = base_url.strip() or BOCHA_BASE
    body = {"query": query, "count": count, "freshness": freshness, "summary": True}
    if exclude:
        body["exclude"] = exclude
    try:
        resp = httpx.post(
            url,
            json=body,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            timeout=timeout,
        )
    except httpx.TimeoutException as e:
        raise SearchError(f"请求超时（{timeout}s）") from e
    except httpx.HTTPError as e:
        raise SearchError(f"网络错误：{e}") from e

    if resp.status_code != 200:
        raise SearchError(f"HTTP {resp.status_code}：{resp.text[:160]}")

    try:
        payload = resp.json()
    except ValueError as e:
        raise SearchError("返回不是 JSON") from e

    # 上游失败时给的是 {code, msg/message, ...}。注意 **code 可能是字符串**（文档错误示例
    # 写的是 "403"），成功时同样可能是 "200"——按数字比较会把正常响应误判成失败。
    if isinstance(payload, dict):
        code = payload.get("code")
        if code is not None and str(code).strip() not in ("200", "0"):
            raise SearchError(str(payload.get("msg") or payload.get("message") or code)[:200])

    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    values = ((data or {}).get("webPages") or {}).get("value") or []
    return [v for v in values if isinstance(v, dict)]


def _to_chunk(row: dict, max_chars: int) -> dict:
    """把一条博查结果转成 chunk 形状（字段与 rag_service._compose_user 对齐）。"""
    text = (row.get("summary") or row.get("snippet") or "").strip()
    site = (row.get("siteName") or "").strip()
    url = (row.get("url") or "").strip()
    title = (row.get("name") or "").strip()
    published = str(row.get("datePublished") or "")[:10]
    return {
        "id": None,
        "source_type": "web",
        "note_path": None,
        "manual_id": None,
        "manual_name": None,
        "title_path": "",           # 网页没有章节路径，来源靠 site_name
        "page": None,
        "content": text[:max_chars],
        "url": url,
        "site_name": site or _host_of(url),
        "title": title,
        "published": published,
    }


def _host_of(url: str) -> str:
    try:
        from urllib.parse import urlparse

        return (urlparse(url).hostname or url)[:60]
    except Exception:  # noqa: BLE001
        return url[:60]


def _exclude_str(blocks: list[str]) -> str:
    """把屏蔽站点拼成博查 `exclude` 参数。

    只放行长得像域名的（字母数字点连字符）——用户手填的「CSDN」「博客园」这类中文名
    传上去会让上游 400，本地 `_drop_blocked` 也认不出。沿用旧口径：匹配不上的条目
    留在本地过滤环节，不阻断整次搜索。
    """
    valid = [b for b in blocks if re.fullmatch(r"[a-z0-9][a-z0-9.\-]{2,78}", b or "")]
    return ",".join(valid[:100])


def _drop_blocked(rows: list[dict], blocks: list[str]) -> list[dict]:
    """按域名后缀丢掉屏蔽站点（文档分享站的试读片段会挤掉真正有用的资料）。

    上游 `exclude` 已经过滤过一轮，这里是兜底：include/exclude 对个别站点不生效，
    或用户填的是子域写法时，仍要保证不出现在结果里。
    """
    if not blocks:
        return rows
    kept = []
    for r in rows:
        host = _host_of((r.get("url") or "")).lower()
        if any(host == b or host.endswith("." + b) for b in blocks):
            continue
        kept.append(r)
    return kept


def _base_domain(host: str) -> str:
    """粗粒度「注册域名」：wljfa.com / changshou.wljfa.com / x.wljfa.com.cn 归到同一站。"""
    parts = [p for p in (host or "").lower().split(".") if p]
    if len(parts) <= 2:
        return ".".join(parts)
    # 常见二级后缀（.com.cn / .net.cn / .co.uk …）要多留一段
    if len(parts) >= 3 and parts[-1] in ("cn", "uk", "jp", "au") and parts[-2] in (
        "com", "net", "org", "gov", "edu", "co", "ac",
    ):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _diversify(rows: list[dict], per_site: int = 2) -> list[dict]:
    """同一站点最多留 per_site 条：企业黄页/城市分站的同质结果会把名额吃光。"""
    seen: dict[str, int] = {}
    kept = []
    for r in rows:
        base = _base_domain(_host_of(r.get("url") or ""))
        if seen.get(base, 0) >= per_site:
            continue
        seen[base] = seen.get(base, 0) + 1
        kept.append(r)
    return kept
