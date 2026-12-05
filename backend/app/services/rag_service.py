"""RAG 问答服务（C1 · FR-RAG-16~22）：混合检索 + RRF 融合 + 流式生成 + 引用落库。

依据：
- 02 文档管线 (3)：FTS5 关键词 + sqlite-vec 向量双路 → RRF 融合 → scope 过滤 → LLM 生成
  带来源角标；无命中明确"未找到"禁止编造（FR-RAG-20）；
- 中文提问 / 英文手册（2026-12-02）：召回前经 query_expand 把中文概念扩成英文术语，
  各占一路关键词召回 + 一次向量召回，解决「回零方式」搜不到 Homing Methods 的词汇缺口；
- 04 文档 Q-14：POST /api/rag/ask 立即返回 message_id，token 流经 WS rag.stream 推送；
  done=true 后前端 REST 补拉完整回答与引用；
- 04 文档 3.10 业务约束：同会话不允许并发提问（409 state_conflict）；
- R4：embedding 未配置时向量侧自动缺席（FTS-only 降级，与 indexer 一致）；
- FR-RAG-18：context.report 上报的"当前笔记"上下文用于 current 范围判定。
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone

from app.services import (
    branding, catalog, config_service, indexer, query_expand, reranker, search_service, textutil,
    topic_carry,
)
from app.ws.events import broker

logger = logging.getLogger(__name__)

RRF_K = 60          # RRF 常数（业界默认）
FTS_FETCH = 50      # 每路候选过取量（先过取再过滤 scope，避免 SQL 复杂化）
VEC_FETCH = 50
CMD_FETCH = 12      # 命令名精确匹配路：每个命令名最多补多少条候选
CMD_WEIGHT = 1.8    # 命令路在 RRF 里的权重：词条命中要比 bigram 沾边更值钱
# 目录映射路（LLM 从手册目录里挑章节）：按功能语义定位，对「位置触发 / 飞拍」这类
# 没有稳定中英对照的黑话最有效。权重略低于命令路——它是推测，选错会引噪声，
# 所以只求把目标章节送进候选池，最终去留交给精排。
CATALOG_WEIGHT = 1.2
# 目录映射命中的块前置条数上限：LLM 已按语义挑过章节，这些块不该被「一本文档最多 3 条」
# 的配额挤掉（实测「位置触发」选中了 PEG 两节，却被同文档的无关变量块占了名额）。
# 只前置这么多，是因为 LLM 也可能选错，留下的交给精排裁决。
CATALOG_PRIORITY = 4

# 「本地命中了但明显不相关」的精排分闸（2026-12-05）：真命中的实测区间是 0.63~1.00，
# 而「库里有这家品牌的手册、但没这条内容」只有 0.03~0.37（高创参数表答 E01 两次实测
# 0.153 / 0.373）。低于这条线按未命中处理，交给联网兜底——比让模型照着不相干的段落硬凑要诚实。
# 阈值留了 0.13 的余量：判错的代价只是多花一次搜索（约 3 分），而判漏会答错设备。
WEAK_HIT_RERANK = 0.5
DEFAULT_TOP_K = 8   # 进 prompt 的片段数（FR-RAG-22 Top-K 展示同源）

# 跨产品覆盖（多手册问答）：同一功能在不同产品手册里名称/写法不同（ACSPL 的 JOG、
# STX 的 J 命令、.NET 的 Jog Methods），纯按分数截断时名额会被相似度最高的一本吃满，
# 其它产品永远进不了 prompt。这几项控制"每本文档保底 1 条、单本最多几条"。
DOC_CAP = 3         # 单本文档最多进 prompt 的片段数
DOC_REL_FLOOR = 0.45  # 保底门槛：该手册最佳块的分数 ≥ 全局最佳 × 此比例才保底
# 同一本文档内部的补位放宽（跨语言检索的绝对分整体偏低，见 _select_with_coverage 注释）：
# 有像样命中时，最佳文档内部的门槛降到 rel_floor × 0.5（0.225），其它文档不变。
_SAME_DOC_MIN = 0.3
_SAME_DOC_RELAX = 0.5
CONCEPT_TAIL = r"\s*(?:command|commands|method|methods|function|functions|variable|variables|指令|命令|变量|函数)"

# 同会话并发防护（04 文档 3.10）：单进程单用户，set 足够
_generating: set[int] = set()
_gen_lock = threading.Lock()

# 自动感知上下文（FR-RAG-18）：WS context.report 上报的最新快照
_latest_context: dict = {}
_ctx_lock = threading.Lock()


# ---- 上下文（FR-RAG-18） ----------------------------------------------------

def update_context(payload: dict) -> None:
    """WS context.report 入口（events_ws 转发）；只保留已知键。

    前端历史上报字段名为 path（M2 笔记侧），此处兼容 path → notePath，
    避免上下文里永远缺笔记路径。
    """
    payload = dict(payload or {})
    if not payload.get("notePath") and payload.get("path"):
        payload["notePath"] = payload["path"]
    # manualId/Name/Page：PDF 手册页上报，让「当前笔记」在手册页落到具体这本 PDF
    snap = {
        k: payload.get(k)
        for k in ("notePath", "customer", "project", "manualId", "manualName", "manualPage")
        if payload.get(k)
    }
    with _ctx_lock:
        _latest_context.clear()
        _latest_context.update(snap)
    broker.publish("context.report", snap)


def current_context() -> dict:
    with _ctx_lock:
        return dict(_latest_context)


# ---- 会话 CRUD（FR-RAG-25/26，OQ-08 永久保留） --------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


DEFAULT_SESSION_TITLE = "新会话"
SESSION_TITLE_MAX = 24


def derive_session_title(question: str) -> str:
    """用首次提问的内容作会话标题：取首行、压缩空白、超长截断。

    标题纯展示用（下拉/列表），不参与检索与排序口径。
    """
    text = (question or "").strip()
    if not text:
        return DEFAULT_SESSION_TITLE
    first_line = text.splitlines()[0]
    flat = " ".join(first_line.split())
    if not flat:
        return DEFAULT_SESSION_TITLE
    return flat if len(flat) <= SESSION_TITLE_MAX else flat[:SESSION_TITLE_MAX].rstrip() + "…"


def list_sessions(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT id, title, created_at, updated_at FROM rag_session ORDER BY updated_at DESC, id DESC"
    ).fetchall()
    return [dict(r) for r in rows]


def create_session(conn, title: str | None = None) -> dict:
    now = _now()
    cur = conn.execute(
        "INSERT INTO rag_session (title, created_at, updated_at) VALUES (?, ?, ?)",
        (title or DEFAULT_SESSION_TITLE, now, now),
    )
    conn.commit()
    row = conn.execute("SELECT id, title, created_at, updated_at FROM rag_session WHERE id=?", (cur.lastrowid,)).fetchone()
    return dict(row)


def rename_session(conn, session_id: int, title: str) -> dict | None:
    cur = conn.execute(
        "UPDATE rag_session SET title=?, updated_at=? WHERE id=?", (title, _now(), session_id)
    )
    conn.commit()
    if cur.rowcount == 0:
        return None
    row = conn.execute("SELECT id, title, created_at, updated_at FROM rag_session WHERE id=?", (session_id,)).fetchone()
    return dict(row)


def _delete_message_refs(conn, session_id: int) -> None:
    """删除会话内消息前，先清掉指向它们的引用表（api-rules 禁级联，OQ-08）。

    两张表都要清：`rag_citation`（本地来源）和 `rag_web_citation`（v14 网页来源）。
    漏掉后者时 `DELETE FROM rag_message` 会撞 FOREIGN KEY constraint failed，
    表现为「清空」按钮点了没反应（后端 500）——2026-12-06 用户实测。
    """
    ids = "SELECT id FROM rag_message WHERE session_id=?"
    try:
        conn.execute(f"DELETE FROM rag_web_citation WHERE message_id IN ({ids})", (session_id,))
    except sqlite3.OperationalError:
        pass                      # 老库还没迁到 v14：没有这张表，跳过
    conn.execute(f"DELETE FROM rag_citation WHERE message_id IN ({ids})", (session_id,))


def _delete_session_tx(conn, session_id: int) -> bool:
    """单事务 citation → message → session（api-rules 禁级联，OQ-08）。"""
    _delete_message_refs(conn, session_id)
    conn.execute("DELETE FROM rag_message WHERE session_id=?", (session_id,))
    cur = conn.execute("DELETE FROM rag_session WHERE id=?", (session_id,))
    return cur.rowcount > 0


def delete_session(conn, session_id: int) -> bool:
    ok = _delete_session_tx(conn, session_id)
    conn.commit()
    return ok


def clear_sessions(conn) -> int:
    ids = [r["id"] for r in conn.execute("SELECT id FROM rag_session").fetchall()]
    for sid in ids:
        _delete_session_tx(conn, sid)
    conn.commit()
    return len(ids)


def clear_session_messages(conn, session_id: int) -> int | None:
    """清空单个会话的全部消息（保留会话本身）；会话不存在返回 None。

    与删除会话同口径：citation → message 顺序删除（api-rules 禁级联），
    会话 updated_at 刷新后仍可按最近活跃排序。
    """
    if conn.execute("SELECT 1 FROM rag_session WHERE id=?", (session_id,)).fetchone() is None:
        return None
    _delete_message_refs(conn, session_id)
    cur = conn.execute("DELETE FROM rag_message WHERE session_id=?", (session_id,))
    conn.execute("UPDATE rag_session SET updated_at=? WHERE id=?", (_now(), session_id))
    conn.commit()
    return cur.rowcount


def backfill_default_titles(conn) -> int:
    """把仍是默认标题的会话按「第一条提问」补齐（旧数据/重启后跑，幂等）。

    没有用户消息的空会话保持默认标题，不动。
    """
    rows = conn.execute("SELECT id FROM rag_session WHERE title=?", (DEFAULT_SESSION_TITLE,)).fetchall()
    changed = 0
    for row in rows:
        first = conn.execute(
            "SELECT content FROM rag_message WHERE session_id=? AND role='user' ORDER BY id LIMIT 1",
            (row["id"],),
        ).fetchone()
        if first is None:
            continue
        conn.execute(
            "UPDATE rag_session SET title=? WHERE id=?",
            (derive_session_title(first["content"]), row["id"]),
        )
        changed += 1
    if changed:
        conn.commit()
    return changed


def session_messages(conn, session_id: int) -> list[dict]:
    """会话消息（含每条 assistant 消息的 citations 数组与用户评价，供回放）。"""
    msgs = conn.execute(
        "SELECT m.id, m.session_id, m.role, m.content, m.scope_json, m.context_json, m.model_id,"
        " m.created_at, l.feedback"
        " FROM rag_message m LEFT JOIN rag_retrieval_log l ON l.message_id = m.id"
        " WHERE m.session_id=? ORDER BY m.id",
        (session_id,),
    ).fetchall()
    result = []
    for m in msgs:
        d = dict(m)
        d["scope"] = json.loads(d.pop("scope_json")) if d["scope_json"] else None
        d["context"] = json.loads(d.pop("context_json")) if d["context_json"] else None
        if d["role"] == "assistant":
            d["citations"] = citations_of_message(conn, d["id"])
        result.append(d)
    return result


def citations_of_message(conn, message_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT seq, source_type, source_name, chapter, page, snippet, note_path, manual_id, chunk_id"
        " FROM rag_citation WHERE message_id=? ORDER BY seq",
        (message_id,),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        # chunk 断链标记（FR-RAG-23）：chunk_id 存在但块已被重建/删除 → False
        d["chunk_valid"] = bool(d["chunk_id"]) and conn.execute(
            "SELECT 1 FROM chunk WHERE id=?", (d["chunk_id"],)
        ).fetchone() is not None
        out.append(d)
    # 网页来源（v13）：与本地引用同一套字段形状，前端只需多认一个 source_type='web'
    try:
        web_rows = conn.execute(
            "SELECT seq, site_name, url, title, snippet, published_at"
            " FROM rag_web_citation WHERE message_id=? ORDER BY seq",
            (message_id,),
        ).fetchall()
    except sqlite3.OperationalError:  # 老库尚未迁移 v13：按无网页来源处理
        web_rows = []
    for r in web_rows:
        out.append({
            "seq": r["seq"], "source_type": "web", "source_name": r["site_name"],
            "chapter": r["title"], "page": None, "snippet": r["snippet"],
            "note_path": None, "manual_id": None, "chunk_id": None,
            "url": r["url"], "published": r["published_at"], "chunk_valid": True,
        })
    out.sort(key=lambda d: d["seq"])
    return out


# ---- 混合检索（FR-RAG-16/17） --------------------------------------------------

def _scope_predicate(conn, scope: dict) -> object:
    """返回 chunk 行 → bool 的范围判定函数（FR-RAG-17 四种模式）。"""
    mode = scope.get("mode") or "all"
    if mode == "all":
        return lambda chunk: True

    customer = scope.get("customer")
    project = scope.get("project")
    # 前端显式传了 customer/project（即使是 null）→ 以它为准，不再回落到进程级快照：
    # 页面切走后快照可能已过期，回落会导致"范围内查不到"或"范围外的结果"。
    explicit = "customer" in scope or "project" in scope
    if mode in ("current", "project") and not explicit:
        ctx = current_context()
        customer, project = ctx.get("customer"), ctx.get("project")

    # PDF 手册页：当前范围 = 这一本手册。优先级高于客户/项目——手册页没有笔记上下文，
    # 若继续按 customer/project 过滤只会得到空结果。
    manual_id = scope.get("manualId")
    if manual_id is None and mode == "current":
        manual_id = current_context().get("manualId")
    if manual_id is not None and mode in ("current", "project"):
        try:
            mid = int(manual_id)
        except (TypeError, ValueError):
            mid = None
        if mid is not None:
            return lambda chunk: chunk.get("manual_id") == mid

    if mode in ("current", "project") and (not customer and not project):
        # 无客户/项目可感知 → 再看能不能落到具体某一篇笔记（笔记页的「当前笔记」）
        note_path = scope.get("notePath")
        if note_path is None and mode == "current":
            note_path = current_context().get("notePath")
        if mode == "current" and note_path:
            # 「当前笔记」= 这一篇：按 note_path 精确匹配。之前用客户名近似，
            # 同一客户的其它笔记（如安图生物的 20260825 / 20260904）会一起混进来。
            return lambda chunk: chunk.get("note_path") == note_path
        # 无上下文可感知 → 等同全库（与前端提示一致；否则会过滤掉全部块）
        return lambda chunk: True

    def pred(chunk: dict) -> bool:
        if mode == "brand":
            # 手册按 brand 字段精确匹配；笔记按「整篇标签 或 该块正文命中别名」（v9）。
            # 客户名不再作为品牌依据（客户不会叫 ACS/高创），一篇售后笔记可同时属于多个品牌，
            # 所以混合笔记里讲 ACS 的段落和讲 CDHD 的段落各归各家。
            brands = scope.get("brands") or []
            if not brands:
                return False
            if chunk.get("manual_id"):
                return chunk.get("manual_brand") in brands
            if set(chunk.get("note_brands") or []) & set(brands):
                return True
            return branding.block_mentions(chunk.get("content") or "", brands)
        # current / project：客户或项目命中即纳入
        if customer and chunk.get("customer") == customer:
            return True
        if project and chunk.get("project") == project:
            return True
        return False

    return pred


def _scope_is_all(scope: dict) -> bool:
    """范围是否「全库」。非全库时召回要过取——scope 过滤发生在召回之后。"""
    return (scope.get("mode") or "all") == "all"


def _enrich(conn, rows: list[dict]) -> list[dict]:
    """附展示字段：笔记取 customer/project/品牌标签，手册取名称/品牌（引用与提示词都要用）。"""
    paths = {r["note_path"] for r in rows if r["note_path"]}
    info = {}
    for p in paths:
        row = conn.execute("SELECT customer, project_name FROM note_file WHERE path=?", (p,)).fetchone()
        info[p] = (row["customer"], row["project_name"]) if row else (None, None)

    # 笔记品牌标签（v9）：整篇命中的品牌；块级命中在 _scope_predicate 里另算
    note_brands: dict[str, list[str]] = {}
    if paths:
        marks = ",".join("?" * len(paths))
        try:
            for r in conn.execute(
                f"SELECT note_path, brand FROM note_brand WHERE note_path IN ({marks})", tuple(paths)
            ).fetchall():
                note_brands.setdefault(r["note_path"], []).append(r["brand"])
        except sqlite3.OperationalError:  # 老库尚未迁移 v9：按无标签处理，不阻断检索
            logger.debug("note_brand 表不存在，跳过笔记品牌标签")

    manual_ids = {r["manual_id"] for r in rows if r.get("manual_id")}
    manuals: dict[int, tuple[str | None, str | None]] = {}
    for mid in manual_ids:
        row = conn.execute("SELECT name, brand FROM manual WHERE id=?", (mid,)).fetchone()
        manuals[mid] = (row["name"], row["brand"]) if row else (None, None)

    for r in rows:
        r["customer"], r["project"] = info.get(r["note_path"], (None, None))
        r["note_brands"] = sorted(set(note_brands.get(r["note_path"], [])))
        r["manual_name"], r["manual_brand"] = manuals.get(r.get("manual_id"), (None, None))
    return rows


# ---- 命令名精确匹配路（手册问答） ------------------------------------------------

# 纯目录行：整块内容只有「编号 + 名字」（如 "3.8.46 RSNAP"），没有任何正文。
# 旧索引里这类块有几百个，关键词命中率极高却毫无信息量。
_TOC_ONLY_RE = re.compile(r"^\d{1,2}(?:\.\d{1,3}){0,3}\s*[A-Za-z][\w#.+-]{0,40}$")
_TERM_BOUNDARY = r"(?<![A-Za-z0-9_]){}(?![A-Za-z0-9_])"
# 标题侧放宽一档：词条带下划线后缀时也算本体——查 `peg` 要能认到 `2.4.5 PEG_I`（p110），
# 严格边界把 `_` 当下划线标识符的一部分，整节都进不了"词条本体"那一组。
_TERM_TITLE_BOUNDARY = r"(?<![A-Za-z0-9_]){}(?:_[A-Za-z0-9]+)?(?![A-Za-z0-9_])"


_DOT_LEADER_RE = re.compile(r"[._]{4,}\s*\d{1,3}\s*$")


def is_toc_only(chunk: dict) -> bool:
    """判断是否是「目录块」：只有条目名/点引导行，没有任何正文。

    两种形态，索引里各有几百块，关键词密度极高但信息量为零，
    短指令查询时最容易被顶进 top3（实测查 `mfbdir` 时第 4 条是 p10 的目录页）：
    1. 整块只有 1–2 行「编号 + 名字」（如 `3.8.46 RSNAP`）；
    2. 点引导目录页（如 `MEMW .................... 371`），大部分行都是「名字 + 点 + 页码」。
    入库侧只滤了第 1 种，第 2 种靠这里兜（13633 块里有 357 块属于此类）。
    """
    text = (chunk.get("content") or "").strip()
    if not text:
        return False
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False
    if len(text) <= 80 and len(lines) <= 2 and all(_TOC_ONLY_RE.match(ln) for ln in lines):
        return True
    # 3. 纯标题块：整块正文就是标题末段本身（PDF 解析把章节标题单独切了一块出来）。
    # 例：`2.2 Predefined Homing Methods` 只有 29 字、标题与正文一模一样，信息量为零，
    # 却会挤占进 prompt 的名额（实测「回零方式」时它进了最终 5 条，模型拿到手无内容可讲）；
    # 上面那条 _TOC_ONLY_RE 只认「编号 + 单个标识符」，带空格的章节标题从它眼皮下溜走了。
    last = (chunk.get("title_path") or "").split("/")[-1].strip()
    if last and len(text) <= 120:
        if " ".join(text.split()).lower() == " ".join(last.split()).lower():
            return True
    if len(lines) < 3:
        return False
    leaders = sum(1 for ln in lines if _DOT_LEADER_RE.search(ln))
    return leaders / len(lines) >= 0.6


# ---- 跨产品覆盖：多手册问答的名额分配 -----------------------------------------

def _doc_key(chunk: dict) -> tuple:
    """片段所属的「文档」：手册按 manual_id，笔记按路径。"""
    if chunk.get("manual_id"):
        return ("manual", chunk["manual_id"])
    return ("note", chunk.get("note_path") or "")


def _per_doc_quota(pool: list[dict], limit: int, base: int = 6) -> int:
    """送精排时单本文档的配额：至少 base，且不小于「公平份额」limit/文档数。

    固定 6 条在「范围收窄到一本手册」时会误伤：候选几乎全来自同一本，配额 6 会把
    剩下的名额让给范围外的其它手册，本手册相邻的词条反而进不了精排（实测品牌=ACS
    问「反馈类型」，E2_TYPE 那两节只送进去 1 块，正确答案在精排前就被名额分配挤掉了）。
    """
    docs = {_doc_key(c) for c in pool}
    if not docs:
        return base
    return max(base, -(-limit // len(docs)))


def _concept_entry(chunk: dict, terms: list[str]) -> bool:
    """是否「把这个概念定义成命令/变量」的词条本体。

    例：查 jog 时，STX 手册里的词条标题只有一个字母 J，正文却写着
    "Definition: Jog Command"，标题匹配不上、向量也弱，靠这条规则把它认出来。

    只看 Definition 紧跟的那一行（`Definition` 下一行以「概念词 + 命令/变量」开头）。
    不这样收紧的话，参数块的正文里常有一句 "a JOG command triggered by…"，
    会被误判成词条本体（实测 JOGSPD2 就是这种情况）。
    """
    if not terms:
        return False
    text = (chunk.get("content") or "")[:600]
    m = re.search(r"(?:definition|定义)\s*[\n:：]+", text, re.IGNORECASE)
    if not m:
        return False
    head = text[m.end():m.end() + 60]
    return any(re.match(re.escape(t) + CONCEPT_TAIL, head, re.IGNORECASE) for t in terms)


_ENTRY_TITLE_PREFIX = r"[\s0-9.\-–—·]*"   # 词条标题允许的编号前缀："2.6.3 MASTER" / "1 - Master"


def _is_entry_name(conn, word: str) -> bool:
    """这个（小写）词是否真是手册里的词条名——按标题形态确认，不靠词表硬编码。

    为什么需要（2026-11-29 实测）：「ACS中的master」里 `master` 是小写，
    `command_terms()` 只认全大写，命令通道直接空转；同时 `ACS` 作为全手册高频词
    留在检索焦点里，把 "may be used with ACS DS402 products" 那段 PDOEXT 顶到第一，
    最终只返回 1 条第 691 页的 PDOEXT，答案讲成 DS402 主站概念——而 2.6.3 MASTER
    运动指令那一节（第 149 页）根本没进候选池。用户看到的就是"搜出来的和文档对不上"。

    判据取标题末段是否为「编号 + 该词」：`2.6.3 MASTER`、`运动指令 / MASTER`、
    `1 - Master` 都算；`Axis Parameters`、`4.5.32 PDOEXT` 不算。至少 2 条才算数，
    避免正文顺带出现的普通名词被误当成词条。
    """
    if len(word) < 2:
        return False
    try:
        rows = conn.execute(
            "SELECT c.title_path FROM chunk_fts f JOIN chunk c ON c.id=f.chunk_id"
            " WHERE chunk_fts MATCH ? ORDER BY rank LIMIT 40",
            (f'"{word}"',),
        ).fetchall()
    except Exception as e:  # noqa: BLE001 —— 校验失败就退回保守行为
        logger.warning("词条名校验失败（%s）：%s", word, e)
        return False
    pat = re.compile(_ENTRY_TITLE_PREFIX + re.escape(word) + r"\s*", re.IGNORECASE)
    # 词条名常带后缀：`PEG_I`、`JOGSPD2`、`SETTLEA`。用户只敲词根（`peg`）时严格全匹配
    # 会判定"不是词条"，命令通道直接空转——实测「peg」拿不到 2.4.5 PEG_I（p110）。
    # 后缀匹配加长度闸：标题末段只比词根长 12 字以内才算词条，避免 "Set of ..." 这类
    # 正文小标题被当成命令名，把整库沾边的块都拉进候选池。
    loose = re.compile(_ENTRY_TITLE_PREFIX + re.escape(word) + r"(?:[^A-Za-z0-9].*)?", re.IGNORECASE)
    hit = 0
    near = 0
    for r in rows:
        last = (r["title_path"] or "").split("/")[-1].strip()
        if not last:
            continue
        if pat.fullmatch(last):
            hit += 1
        elif len(last) <= len(word) + 12 and loose.fullmatch(last):
            near += 1
    return hit + near >= 2


# 省略式追问：整句只有「详细介绍一下 / 继续说 / 展开下」这类指令词（可能带品牌词），
# 没有给出主题。这类句子拿去检索全是噪声（「详细」「介绍」的 bigram 会命中一堆无关笔记），
# 必须从上一轮提问继承主题——实测「jog」→「详细介绍下acs的」原地退化成讲 ACS 架构。
# 词表本身挪到 textutil（query_expand 做术语表归一化要用同一份），这里只是别名。
_INSTRUCTION_RE = textutil.INSTRUCTION_RE


def _is_topicless(question: str) -> bool:
    """整句去掉品牌词和指令词后，是否已经没有实际主题（纯省略式追问）。"""
    text = branding.strip_brand_names(question or "")
    if not text:
        return True
    rest = _INSTRUCTION_RE.sub(" ", text)
    rest = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", " ", rest)
    rest = "".join(rest.split())
    return len(rest) <= 1


# 第二类省略式追问：带限定词、但限定词不是手册里的命令名——「增量式介绍下」「说说增量式的」。
# 这类句子只比纯省略句多三五个字，检索时同样立不住：查询「增量式介绍下」在英文手册里
# 一个字都匹配不上，FTS 退化成「增量/量式/介绍」的 bigram，捞回一堆 EtherCAT 介绍、
# 换相笔记（实测这轮只拿到 1 条 ASSIGNMARK 例子，ACS 手册 2.4.5 PEG_I 整节没进候选池）。
# 判据：有追问动词、没有疑问词、剩下的限定语很短 → 视为「上一轮主题 + 这个限定语」。
_FOLLOWUP_RE = re.compile(r"介绍|详细|说明|解释|讲解|讲讲|说说|展开|继续|补充|具体|完整|系统")
_QUESTION_WORD_RE = re.compile(r"怎么|怎样|如何|为什么|为何|什么|哪|是否|能不能|可不可以|多少|几个")
_QUALIFIER_MAX = 8


def _needs_history_topic(question: str) -> bool:
    """这轮问句是否要拼上上一轮主题再检索（纯省略句 / 带限定词的追问）。"""
    if _is_topicless(question):
        return True
    text = question or ""
    if not _FOLLOWUP_RE.search(text):
        return False
    if _QUESTION_WORD_RE.search(text):
        return False   # 「换相怎么调」是新问题，不是追问上一轮
    return 1 <= len(_qualifier(question)) <= _QUALIFIER_MAX


def _qualifier(question: str) -> str:
    """追问句里除了指令词之外剩下的限定语（「增量式介绍下」→「增量式」）。"""
    rest = branding.strip_brand_names(question or "")
    rest = _INSTRUCTION_RE.sub(" ", rest)
    rest = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", " ", rest)
    return "".join(rest.split())


def _resolve_command_terms(conn, question: str) -> list[str]:
    """问题里的命令/变量名：全大写的直接认；小写词要能在手册标题里找到词条本体才认。

    分两级是为了不把英文普通单词（motion/axis/how）当成命令名——那会让命令通道
    把整库沾这个词的块都拉进候选，反而稀释排序。
    """
    terms = textutil.command_terms(question)
    seen = {t.upper() for t in terms}
    for word in textutil.ascii_terms(question, limit=5):
        if len(terms) >= 3:
            break
        if word.upper() in seen:
            continue
        if _is_entry_name(conn, word):
            seen.add(word.upper())
            terms.append(word)
    return terms


def _focus_query(question: str, conn=None) -> str:
    """检索用查询：从问句里抽出命令/变量名，剥掉「怎么用 / 不同手册分别怎么写」这类指令文字。

    实测依据：同一段 "Table 3-22. Jog Methods"，用 `jog` 重排得 0.90，用整句
    「jog 指令是怎么用的，不同产品手册里分别怎么写」只有 0.08——cross-encoder 会把
    整句当成另一个问题，全库的分数被整体压低，最后只剩恰好同义的那条笔记能进榜。
    抽不出命令名（纯中文问句）时原样返回，行为不变。
    """
    terms = (_resolve_command_terms(conn, question) if conn is not None
             else textutil.command_terms(question))
    if not terms:
        # 没有命令/型号焦点时，剥掉「高创 / ACS / 正运动」这类品牌词再走 bigram：
        # 这些词在手册正文里往往不存在，留在查询里会把 FTS 命中率压到 0。
        cleaned = branding.strip_brand_names(question)
        terms = textutil.ascii_terms(cleaned, limit=3)
        return " ".join(terms) if terms else (cleaned or question or "")
    return " ".join(terms)


def _rerank_query(question: str, focus: str, qualifier: str = "") -> str:
    """精排用的查询：命令名问题用 focus，其余用「剥掉疑问词的原句」（保留品牌词）。

    为什么要区别对待（2026-12-02 实测，bge-reranker-v2-m3 中文问英文手册）：
    - 纯中文问题如果只拿剥了品牌的焦点去精排（「的反馈类型有哪些」），正确块 0.71、
      紧邻的干扰块 0.12，区分度差；换成「ACS 反馈类型」→ 0.98 / 0.90，好得不是一点；
    - 「ACS 的 回零方式」→ 0.97 / 0.92，而「中的回零方式」只有 0.50 / 0.63。
      品牌词在英文手册里到处是（页眉 "ACSPL+ Version 4.10"），cross-encoder 靠它判断
      「这段到底是不是这本手册的内容」，剥掉反而丢了一个强信号。
    - 有命令名的长问句仍是 focus 更准（「jog 指令是怎么用的，不同产品手册分别怎么写」
      整句精排只有 0.08，见 _focus_query）。
    """
    if textutil.command_terms(question) or textutil.ascii_terms(question):
        return f"{focus} {qualifier}".strip() if qualifier else focus
    text = textutil.INSTRUCTION_RE.sub(" ", question or "")
    text = " ".join(text.split())
    return text or focus


def _diversify(ranked: list[dict], limit: int, per_doc: int = 6) -> list[dict]:
    """入池配比：送入 reranker 的候选里，单本文档最多 per_doc 条。

    为什么需要：长问句（"jog 指令怎么用，不同产品手册分别怎么写"）里，笔记会命中一堆
    通用 bigram（指令/手册/怎么），RRF 前 30 名可能全是笔记——手册连重排的机会都没有，
    后面的「按文档覆盖」也就无从谈起。这里在截断前先按文档限流，保证每本都能进池。
    """
    if limit <= 0 or not ranked:
        return []
    out: list[dict] = []
    used: dict[tuple, int] = {}
    for c in ranked:
        key = _doc_key(c)
        # 目录命中的块不受单文档配额限制：它们本来就是「LLM 指向同一本手册的某一节」，
        # 按文档分摊时会被整段砍掉（实测全库范围问「位置触发」，m4 只分到 2 条，
        # 选中的 PEG 三节一条都没进候选池）。
        if used.get(key, 0) >= per_doc and not c.get("catalog_hit"):
            continue
        out.append(c)
        used[key] = used.get(key, 0) + 1
        if len(out) >= limit:
            return out
    # 文档数量少、配额没用完时，按原顺序补齐剩余名额
    ids = {c["id"] for c in out}
    for c in ranked:
        if c["id"] in ids:
            continue
        out.append(c)
        if len(out) >= limit:
            break
    return out


def _catalog_first(ranked: list[dict], per_section: int = 2,
                   limit: int = CATALOG_PRIORITY) -> list[dict]:
    """把目录映射命中的块前置，**每个选中章节先取代表块**（保持相对顺序）。

    为什么按节取而不是按全局顺序取前 N：目录路的块是按章节顺序排的，
    选中三节时前面第一节就有 8 块，全局取前 6 全是它——而真正的答案可能在第
    三节（实测「位置触发」选中 PEG 三节，第一名 3.36 在第三节，前置的却是
    第一节里精排 0.000x 的普通块，最后一条都没进 prompt）。

    目录映射是「LLM 从手册目录里按功能语义挑章节」，对「位置触发 / 飞拍」这类
    没有稳定中英对照的黑话是唯一有效的定位手段；但它的 rrf 分数天然偏低
    （一路召回、候选少），不前置就会被 DOC_CAP「一本文档最多 3 条」挤掉。
    """
    head: list[dict] = []
    per: dict[int, int] = {}
    for c in ranked:
        if not c.get("catalog_hit"):
            continue
        key = c.get("catalog_section") or 0
        if per.get(key, 0) >= per_section:
            continue
        per[key] = per.get(key, 0) + 1
        head.append(c)
        if len(head) >= limit:
            break
    if not head:
        return ranked
    ids = {c["id"] for c in head}
    return head + [c for c in ranked if c["id"] not in ids]


def _select_with_coverage(ranked: list[dict], keep: int, question: str = "",
                          per_doc_cap: int = DOC_CAP,
                          rel_floor: float = DOC_REL_FLOOR) -> list[dict]:
    """按文档轮转取样：每本手册先派 1 条代表片段，再按分数补满，单本不超过 cap。

    目的（跨产品问答）：同一功能在不同产品手册里叫法不同，只按分数截断时，
    相似度最高的那一本会吃掉全部名额，其它产品的手册永远进不了 prompt。
    这里保证「凡是有像样候选的文档，至少进 1 条」。

    两道闸门，防止"为了覆盖把噪声塞给模型"：
    1. 分数闸：该文档最佳块 ≥ 全局最佳 × rel_floor；
    2. 词闸：问题里出现了命令/变量名时，进榜片段必须真的含这个词
       （按词首匹配，`jog` 能命中的 `JOGSPD1` 也算，`SETTLEA` 不会拉进 `0 to 3`）。
       纯中文问题没有这种词，闸门不生效，退回按分数排名。

    代表片段的挑选：先找「概念定义块」（_concept_entry），再退回分数最高的块。
    补位顺序：标题命中命令名的词条块优先，章节清单块靠后（避免整章变量表占满名额）。
    """
    if keep <= 0 or not ranked:
        return []
    if len({_doc_key(c) for c in ranked}) <= 1:
        return ranked[:keep]

    terms = textutil.command_terms(question) or textutil.ascii_terms(question)
    terms = [t for t in terms if len(t) >= 2][:4]

    def _squash(s: str) -> str:
        """把非字母数字压成单个空格：`__main__` → `main`，`MST.#INTARGA` → `mst intarga`。

        用它做词闸比较，才能兼顾 `JOGSPD1`（词首命中）与 `__main__`（前后有下划线）——
        直接拿 `(?<![A-Za-z0-9_])` 做前置断言时，带下划线的标识符永远匹配不上。
        """
        return " " + re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip() + " "

    def has_term(chunk: dict) -> bool:
        """片段里是否出现问题中的命令名（词首匹配，兼容 JOGSPD1 / __main__ 这类写法）。"""
        if not terms:
            return True
        text = _squash((chunk.get("title_path") or "") + "\n" + (chunk.get("content") or ""))
        return any((" " + _squash(t).strip()) in text for t in terms if _squash(t).strip())

    def _title_hits(chunk: dict) -> bool:
        """标题末段里是否直接出现该命令名——命中说明这多半是词条本体本身。

        为什么单独看标题：查 `RSNAP` 时，`3.8.46 RSNAP`（词条本体，205 字）会和
        `3. ACSPL+ Variables`（整章变量清单，几百字、列了 RPOS/PPOS/PE… 顺便含 RSNAP）
        一起进候选。清单块正文更长、又与章节标签高度同形，补位时更容易被选中，
        最终 3 个名额里 2 个讲的是别的变量（2026-11-30 实测）。
        """
        if not terms:
            return True
        last = _squash((chunk.get("title_path") or "").split("/")[-1])
        return any((" " + _squash(t).strip()) in last for t in terms if _squash(t).strip())

    best_score = float(ranked[0].get("rerank_score") or 0.0)

    # 各文档的代表片段（保持全局分数顺序）
    reps: dict[tuple, dict] = {}
    for c in ranked:
        key = _doc_key(c)
        if key not in reps:
            reps[key] = c
        elif _concept_entry(c, terms) and not _concept_entry(reps[key], terms):
            reps[key] = c   # 找到更像「词条本体」的块，换掉代表

    picked: list[dict] = []
    picked_ids: set[int] = set()
    used: dict[tuple, int] = {}

    # 第一轮：合格文档各 1 条（分数闸 + 词闸）
    for key, c in reps.items():
        # 目录命中的块不看分数闸：跨语言精排分整体偏低（中文问英文手册），
        # 用相对门槛去剪，会把「LLM 从目录里选中、精排也认可」的块一起剪掉
        # （实测「位置触发怎么配置」最佳分只有 0.23，门槛 0.10，最后只剩 1 条）。
        if best_score > 0 and not c.get("catalog_hit") \
                and float(c.get("rerank_score") or 0.0) < best_score * rel_floor:
            continue  # 只沾到边
        if not has_term(c):
            continue  # 这本手册的候选里没有这个问题词
        picked.append(c)
        picked_ids.add(c["id"])
        used[key] = 1
        if len(picked) >= keep:
            break

    # 第二轮：按分数补满，单文档不超过 cap（同样受词闸约束）
    # 补位顺序：标题里就写着这个命令名的块优先（词条本体），章节清单块排后面。
    # 用稳定排序，组内仍保持分数从高到低；没有命令词时两组同级，顺序不变。
    if len(picked) < keep:
        best_key = _doc_key(ranked[0])
        ordered = sorted(ranked, key=lambda c: 0 if _title_hits(c) else 1)
        for c in ordered:
            if c["id"] in picked_ids:
                continue
            key = _doc_key(c)
            # 目录映射命中的块豁免单文档配额：否则同一本手册里选中的第二个章节
            # 会被「一本文档最多 DOC_CAP 条」挡掉，前面那一路就白做了。
            if used.get(key, 0) >= per_doc_cap and not c.get("catalog_hit"):
                continue
            if not has_term(c):
                continue
            # 同一本文档内部放宽一档：跨语言检索的绝对分整体偏低（中文问英文手册，
            # 正确块常见 0.6~0.8 而不是 0.95），死守「全局最佳 × rel_floor」会把同一章
            # 的正确片段全剪掉（实测「回零方式」只留下 Table 4-2 一块，2.2 各方法小节全丢）。
            # 只在「本就有像样命中」（best ≥ _SAME_DOC_MIN）时放宽，避免把整本无关手册塞进来。
            floor = rel_floor
            if key == best_key and best_score >= _SAME_DOC_MIN:
                floor = rel_floor * _SAME_DOC_RELAX
            if best_score > 0 and not c.get("catalog_hit") \
                    and float(c.get("rerank_score") or 0.0) < best_score * floor:
                continue  # 补位也不收弱相关块（目录命中的块除外，理由同上）
            picked.append(c)
            picked_ids.add(c["id"])
            used[key] = used.get(key, 0) + 1
            if len(picked) >= keep:
                break

    # 按分数排序返回：角标编号 [1][2] 与「最相关在前」一致
    picked.sort(key=lambda c: -float(c.get("rerank_score") or 0.0))
    return picked


def _command_rows(conn, question: str, limit: int = CMD_FETCH) -> list[dict]:
    """命令/变量名精确匹配：先用 FTS 取候选，再用词边界正则复核。

    为什么单开一路：中文问题里的 bigram（"指令""怎么"）会把两三个字母的命令名
    彻底淹没（实测「SD 指令怎么用」top3 全是无关内容）。这里只按命令名匹配，
    并把「标题路径里就有这个词条名」的块排在前面——那通常就是手册里的词条本体。
    """
    terms = _resolve_command_terms(conn, question)
    if not terms:
        return []
    picked: list[dict] = []
    seen: set[int] = set()
    for term in terms[:3]:
        # IGNORECASE：小写输入的 `master` 要能命中正文的 "MASTER defines master-slave motion"
        pat = re.compile(_TERM_BOUNDARY.format(re.escape(term)), re.IGNORECASE)
        title_pat = re.compile(_TERM_TITLE_BOUNDARY.format(re.escape(term)), re.IGNORECASE)
        try:
            cand = conn.execute(
                "SELECT c.id, c.note_path, c.title_path, c.content, c.source_type, c.manual_id, c.page"
                " FROM chunk_fts f JOIN chunk c ON c.id=f.chunk_id"
                " WHERE chunk_fts MATCH ? ORDER BY rank LIMIT 200",
                (f'"{term}"',),
            ).fetchall()
        except Exception as e:  # noqa: BLE001 —— 命令路失败不影响常规两路
            logger.warning("命令名检索失败（%s）：%s", term, e)
            continue
        head: list[dict] = []   # 标题路径命中 = 就是这个词条本身
        tail: list[dict] = []
        for r in cand:
            d = dict(r)
            if d["id"] in seen or is_toc_only(d):
                continue
            in_title = bool(d["title_path"] and title_pat.search(d["title_path"]))
            if not in_title and not pat.search(d["content"] or ""):
                continue
            (head if in_title else tail).append(d)
        for d in (head + tail)[:limit]:
            seen.add(d["id"])
            picked.append(d)
    return _enrich(conn, picked)


_ENTRY_ONLY_TITLE_RE = re.compile(r"[\s0-9.\-–—·]*[A-Za-z][A-Za-z0-9_+#.]*")


def _is_entry_title(title_path: str) -> bool:
    """标题末段是否是「词条级」标题（编号 + 单个标识符），如 `2.6.3 MASTER`、`3.8.46 RSNAP`。

    补块只对词条级标题做。章节级标题（`3. ACSPL+ Variables`、`3.17 Jog Methods`）
    下面挂着几十个互不相关的词条，按 seq 补下一条会补进毫不相干的变量
    （实测查 RSNAP 时补出同章节的其它变量，2026-11-29）。
    """
    last = (title_path or "").split("/")[-1].strip()
    return bool(last) and _ENTRY_ONLY_TITLE_RE.fullmatch(last) is not None


def _looks_like_table(text: str) -> bool:
    """粗判一块正文是不是「表格被拍平」的结果（多行短单元格）。

    PDF 里的参数表被解析成一行一个单元格（`Swap` / `U-V` / `No`…），行数多且都很短。
    用它做兜底补块的门槛，才不会把相邻的另一个词条正文（成句的长行）拖进来。
    """
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if len(lines) < 6:
        return False
    short = sum(1 for ln in lines if len(ln) <= 12)
    return short / len(lines) >= 0.6


def _seq_neighbours(conn, c: dict, span: int = 2) -> list[dict]:
    """取同一手册里 seq 紧随其后、且像表格的块（标题可能完全不同）。

    为什么需要（2026-11-30 实测）：MFBDIR 的定义块 18827 只有 279 字，0-15 取值表
    是下一块 18828，但 PDF 解析把它的标题写成了 `1.0.6 / Drive status`——按 title_path
    找兄弟块永远找不到，于是问 `mfbdir` 时模型只能答"本页未给出取值范围"。
    同页（或下一页）的相邻块属于同一张参数表，按 seq 兜底补齐最可靠。
    """
    page = c.get("page")
    try:
        rows = conn.execute(
            "SELECT id, note_path, title_path, content, source_type, manual_id, page, seq FROM chunk"
            " WHERE manual_id=? AND seq > (SELECT seq FROM chunk WHERE id=?)"
            " AND seq <= (SELECT seq FROM chunk WHERE id=?)+? ORDER BY seq",
            (c["manual_id"], c["id"], c["id"], span),
        ).fetchall()
    except Exception as e:  # noqa: BLE001 —— 兜底补块失败不影响主结果
        logger.warning("同页补块失败：%s", e)
        return []
    out: list[dict] = []
    for r in rows:
        nxt = dict(r)
        # 只信任同页或紧接的下一页：再远就是别的词条/别的表了
        if page and nxt.get("page") and not 0 <= (nxt["page"] - page) <= 1:
            continue
        if not _looks_like_table(nxt.get("content") or ""):
            continue
        out.append(nxt)
    return out


def _expand_siblings(conn, chunks: list[dict], max_extra: int = 3,
                     max_chars: int = 2400) -> list[dict]:
    """同一词条被切成多块时，补齐紧随其后的块（通常正是 Syntax / Arguments / 取值表）。

    为什么需要（2026-11-29 实测）：2.6.3 MASTER 被切成 3 块——11205 是 Description，
    11206 才是 Syntax + Arguments 表格。只取到 11205 时，模型只能如实说
    "本次片段没有给出语法模板、参数定义"，用户对照左边 PDF 就会觉得"答得比文档少"。
    相邻块属于同一节、内容连续，补进来代价小、收益直接。

    两条补法（按可靠性排序）：
    1. 同 title_path 的下一块——词条被切成 Description / Syntax 多块；
    2. 同手册 seq 相邻 + 同页或下一页——表格续块被解析成别的标题时（MFBDIR 取值表）。

    只在「本手册自己的词条块」上补，且全局最多 max_extra 条，避免 prompt 膨胀。
    """
    if not chunks:
        return chunks
    ids = {c["id"] for c in chunks}
    out: list[dict] = []
    extra = 0
    added = 0
    for c in chunks:
        out.append(c)
        if extra >= max_extra or not c.get("manual_id") or c.get("source_type") != "manual":
            continue
        if not _is_entry_title(c.get("title_path") or ""):
            continue   # 章节级标题不补：同节下是一条条互不相关的词条

        candidates: list[dict] = []
        # 补法一：同节下一块
        try:
            rows = conn.execute(
                "SELECT id, note_path, title_path, content, source_type, manual_id, page"
                " FROM chunk WHERE manual_id=? AND title_path=? ORDER BY seq",
                (c["manual_id"], c["title_path"] or ""),
            ).fetchall()
        except Exception as e:  # noqa: BLE001 —— 补块失败不影响主结果
            logger.warning("同节补块失败：%s", e)
            rows = []
        pos = next((i for i, r in enumerate(rows) if r["id"] == c["id"]), None)
        if pos is not None:
            # 同节后续块全部纳入（由下面的 max_extra / max_chars 截断）：词条常被切成
            # Description / Syntax / Arguments / Example 四块，只补 1 块时用户看到的就是
            # "语法有、参数没有"。实测 2.4.5 PEG_I 是 5 块（11034–11038），只补到第 2 块时
            # 模型答"last_point 未给出说明"。
            candidates.extend(dict(r) for r in rows[pos + 1:])
        # 补法二：表格续块（标题不同，只能靠 seq + 页码认亲）。只在定义块本身很短
        # （说明语法/取值表被切到别处）时兜底，避免把相邻的另一个词条拖进来。
        if len(c.get("content") or "") <= 600:
            candidates.extend(_seq_neighbours(conn, c))

        for nxt in candidates:
            if extra >= max_extra or added >= max_chars:
                break
            if nxt["id"] in ids or is_toc_only(nxt):
                continue
            # 继承展示字段：补的块是直查出来的，没走 _enrich，不继承就会在 prompt 和引用里
            # 退化成「手册《4》」「手册#4」，模型看不到手册名也就没法按手册分组。
            nxt["manual_name"] = c.get("manual_name")
            nxt["manual_brand"] = c.get("manual_brand")
            nxt["customer"], nxt["project"] = c.get("customer"), c.get("project")
            ids.add(nxt["id"])
            out.append(nxt)
            extra += 1
            added += len(nxt.get("content") or "")
    return out


def retrieve(conn, question: str, scope: dict, top_k: int | None = None,
             min_similarity: float | None = None, rerank: dict | None = None,
             history_hint: str | None = None) -> dict:
    """混合检索：FTS + 向量双路 → RRF 融合 → scope 过滤 →（可选）reranker 精排。

    top_k / min_similarity 传 None 时读设置页配置（config.retrieval）。
    min_similarity 作用于**向量路**：余弦相似度低于阈值的候选在进 RRF 前就被丢掉，
    避免"沾边就进 prompt"；阈值 0 = 不设限（默认）。
    rerank：启用时先多召回一批（rerank_top_n），用本地 reranker 精排后取 rerank_keep 条。
    history_hint：上一轮用户提问。本轮是省略式追问（「详细介绍下 ACS 的」）时，
    把它拼回检索查询，主题才不会丢（实测不拼时这轮退化成讲 ACS 架构、完全没提 JOG）。

    跨语言（2026-12-02）：中文假设手册是英文——索引里没有中文对照，中文 bigram 在英文
    正文 0 命中。这里在召回前把中文概念扩成英文术语（query_expand），关键词/向量各多一路，
    使「回零方式」能命中 `Homing Methods`、「反馈类型」能命中 `E_TYPE`。纯查询侧改写，
    不需要重建索引；config.retrieval.cross_lingual_expand / expand_llm_fallback 可关。
    """
    params = config_service.retrieval_params(conn)
    top_k = params["top_k"] if top_k is None else top_k
    min_similarity = params["min_similarity"] if min_similarity is None else min_similarity
    if rerank is None:
        rerank = {
            "enabled": params["rerank_enabled"],
            "model_path": params["rerank_model_path"],
            "top_n": params["rerank_top_n"],
            "keep": params["rerank_keep"],
        }
    pred = _scope_predicate(conn, scope)
    # 省略式追问（「详细介绍下 ACS 的」「增量式介绍下」）本身立不住主题：把上一轮提问
    # 拼回来再检索。本轮自己带命令名（`PEG_I`）时不拼——用户明确换了对象，以本轮为准。
    search_q = question
    qualifier = ""
    if history_hint and not _resolve_command_terms(conn, question) \
            and _needs_history_topic(question):
        search_q = f"{history_hint.strip()} {question.strip()}"
        qualifier = _qualifier(question)
        logger.info("省略式追问，继承上一轮主题：%r → %r", question, search_q)
    focus = _focus_query(search_q, conn)   # 检索用查询：命令名优先，剥掉「怎么用」这类指令文字
    # 精排查询保留限定语：「peg」→「peg 增量式」。只拿 `peg` 去精排时，任何含 PEG 的段落
    # 分数都很高，5.7.2.3 EnablePEG（C# 结构函数）会压过 2.4.5 PEG_I（增量 PEG 参数）——
    # 实测 `peg` 精排 p908 得 0.94、p110 只有 0.80 落榜；带上限定语后 p110 与笔记 PEG_I 一起进前 3。
    rerank_q = _rerank_query(search_q, focus, qualifier)

    # 跨语言扩展（2026-12-02）：中文概念 → 英文术语。
    # 手册是英文 PDF、索引里没有中文对照，`回零方式` 的 bigram 在英文正文里 0 命中
    # （实测 ACS 手册前 60 条 0 条），只剩向量一路，答案常常落在章节概览块上。
    # 把概念翻成 homing / E_TYPE 后 FTS 立刻能命中词条本体，且不需要重建索引。
    xq = (
        query_expand.expand(conn, search_q, allow_llm=params.get("expand_llm_fallback", True))
        if params.get("cross_lingual_expand", True)
        else {"terms": [], "queries": [], "vec_text": "", "source": ""}
    )
    if xq["terms"]:
        logger.info("查询扩展（%s）：%r → %s", xq["source"], search_q, xq["terms"])

    # 目录映射路（第二层，2026-12-02）：中文黑话 → 手册章节标题。
    # 「位置触发」「飞拍」这类说法没有稳定的中英对照——手册里叫 Position Event Generation，
    # 直译成 position trigger 反而 0 命中。这条路不打字面，而是把手册目录摊给 LLM，
    # 让它按功能语义挑最相关的 1~3 个章节，再回表取块，作为独立一路进 RRF。
    # 术语表已经认出来的概念不再走这条路（多花 2~4s 选章节，边际收益很低）。
    cq = {"sections": [], "source": "", "candidates": 0}
    if params.get("catalog_expand", True) and not xq.get("glossary_hit"):
        try:
            cq = catalog.select(conn, search_q, scope, allow_llm=params.get("catalog_llm", True))
        except Exception as e:  # noqa: BLE001 —— 目录映射失败绝不能阻断检索
            logger.warning("目录映射失败（跳过该路）：%s", str(e)[:160])
    cat_rows: list[dict] = []
    if cq["sections"]:
        logger.info("目录映射（%s）：%r → %s", cq["source"], search_q,
                    [s.title for s in cq["sections"]])
        try:
            cat_rows = _enrich(conn, catalog.chunks_of(conn, cq["sections"]))
        except Exception as e:  # noqa: BLE001
            logger.warning("目录召回取块失败（跳过该路）：%s", str(e)[:160])

    # 检索轨迹（诊断用）：调用方（_generate_worker）把它落进 rag_retrieval_log，
    # 事后才能回答「这个问题当时扩展成了什么、命中了哪些块」。放在这里而不是返回值
    # 里临时拼，是为了两处 return（精排/未精排）共用同一份快照。
    trace = {
        "search_q": search_q,
        "focus": focus,
        "expanded": list(xq["terms"]),
        "expanded_source": xq["source"],
        "catalog": [s.as_dict() for s in cq["sections"]],
        "catalog_source": cq["source"],
    }

    # 非全库范围时两路都要过取：scope 过滤发生在召回之后，先截断会让范围内的块
    # 根本进不了候选池（实测品牌=ACS 时，全局 top50 里只有 4 条属于 ACS）。
    wide = not _scope_is_all(scope)
    fts_fetch = FTS_FETCH * 4 if wide else FTS_FETCH
    vec_fetch = VEC_FETCH * 4 if wide else VEC_FETCH

    # 关键词路（FTS5，V2 spike phrase_expr：短语邻接 + token 精确）
    # 主路用聚焦后的查询：长问句按整句切 bigram 时，笔记里的「指令/手册/怎么」会把名额占满，
    # 手册里的词条反而进不了候选池（实测 ACSPL 的 2.6.2 JOG 就是这样丢的）。
    # 扩展词各占一路（一路一个概念），命中词条本体的能力比中文 bigram 强得多。
    fts_lists: list[list[dict]] = []
    for one in [focus or search_q, *xq["queries"]]:
        expr = textutil.phrase_expr(one or "")
        if not expr:
            continue
        try:
            rows = conn.execute(
                "SELECT c.id, c.note_path, c.title_path, c.content, c.source_type, c.manual_id, c.page"
                " FROM chunk_fts f JOIN chunk c ON c.id=f.chunk_id"
                " WHERE chunk_fts MATCH ? ORDER BY rank LIMIT ?",
                (expr, fts_fetch),
            ).fetchall()
        except sqlite3.OperationalError as e:  # 扩展词带 MATCH 特殊字符时：单路失败不拖垮整体
            logger.warning("关键词检索失败（%r）：%s", one, str(e)[:120])
            continue
        if rows:
            fts_lists.append(_enrich(conn, [dict(r) for r in rows]))

    # 向量路（embedding 已配置且库中存在向量时启用；R4 维度一致性由 model_id 保证）
    # 中文原句 + 英文扩展各查一次 KNN：前者管语义，后者管术语对齐（跨语言手册必需）。
    vec_lists: list[list[dict]] = []
    vector_used = False
    has_vec = conn.execute("SELECT 1 FROM chunk_vec LIMIT 1").fetchone() is not None
    if has_vec:
        qtexts = [search_q] + ([xq["vec_text"]] if xq["vec_text"] else [])
        try:
            qvecs = indexer._embed_texts(conn, qtexts)  # 未配置返回 None（FTS-only 降级）
        except Exception as e:  # noqa: BLE001 —— 向量化失败降级为纯关键词（不阻断问答）
            logger.warning("查询向量化失败，降级纯关键词：%s", str(e)[:160])
            qvecs = None
        if qvecs and len(qvecs) == len(qtexts):
            for qvec in qvecs:
                qjson = json.dumps(qvec)
                try:
                    # 相似度阈值用 vec_distance_cosine 实测（不依赖向量是否归一化），
                    # 低于阈值的候选直接不参与 RRF：宁可少给几块，也别把不相关内容喂给模型
                    rows = conn.execute(
                        "SELECT c.id, c.note_path, c.title_path, c.content, c.source_type, c.manual_id, c.page,"
                        " vec_distance_cosine(v.embedding, ?) AS cos_dist"
                        " FROM chunk_vec v JOIN chunk c ON c.id=v.rowid"
                        " WHERE v.embedding MATCH ? AND k=?",
                        (qjson, qjson, vec_fetch),
                    ).fetchall()
                except sqlite3.OperationalError as e:
                    logger.warning("向量检索失败，跳过该路：%s", str(e)[:160])
                    continue
                kept = []
                for r in rows:
                    item = dict(r)
                    item["similarity"] = round(1.0 - float(item["cos_dist"]), 4)
                    kept.append(item)
                if min_similarity and min_similarity > 0:
                    kept = [r for r in kept if r["similarity"] >= min_similarity]
                if kept:
                    vec_lists.append(_enrich(conn, kept))
            vector_used = bool(vec_lists)

    # 命令/变量名精确匹配路（手册问答）：中文 bigram 会把 RSNAP / SD 这类短命令名淹没，
    # 单开一路按词边界匹配，权重更高，命中词条本体时能直接顶到前面。
    cmd_rows = _command_rows(conn, search_q)

    # RRF 融合（去重：同一 chunk 取各路较优排名叠加）
    # 权重口径：主关键词路 1.0；扩展关键词路 0.9（英文术语是「借来」的，略低于用户原话）；
    # 主向量路 1.0、扩展语义路 0.8（术语对齐是助攻）；命令路 1.8（精确命中词条最值钱）。
    weighted: list[tuple[list[dict], float]] = []
    if fts_lists:
        weighted.append((fts_lists[0], 1.0))
        weighted.extend((lst, 0.9) for lst in fts_lists[1:])
    weighted.extend((lst, 1.0 if i == 0 else 0.8) for i, lst in enumerate(vec_lists))
    weighted.append((cmd_rows, CMD_WEIGHT))
    # 目录路：LLM 按语义挑出的章节，比关键词更接近用户真正想问的功能。
    # 但它带推测成分（选错就会引入噪声），所以不压过命令名精确匹配，交给精排裁决。
    if cat_rows:
        weighted.append((cat_rows, CATALOG_WEIGHT))

    scores: dict[int, float] = {}
    first: dict[int, dict] = {}
    # 排名按「范围内的名次」算，而不是全局名次：范围过滤发生在召回之后，若用全局名次
    # 融合，范围外的行会挤占名次（品牌=ACS 时前 200 名里 196 条是别人的内容），
    # 范围内的正确块拿到的分数被系统性压低（实测「回零方式」的 Homing Methods 表进不了前 15）。
    for ranked, weight in weighted:
        rank = 0
        for chunk in ranked:
            if not pred(chunk):
                continue
            cid = chunk["id"]
            scores[cid] = scores.get(cid, 0.0) + weight / (RRF_K + rank + 1)
            first.setdefault(cid, chunk)
            rank += 1

    merged = []
    # 启用 rerank 时先多召回一批候选，供 reranker 精排；否则直接按 top_k 截
    fetch_limit = max(top_k, rerank["top_n"]) if rerank.get("enabled") else top_k
    # 多收 4 倍：先按分数截断再谈"按文档配比"就晚了——长问句的前 30 名可能全是同一文档。
    # 配比在下面的 _diversify / _select_with_coverage 里做。
    collect_limit = fetch_limit * 4 if rerank.get("enabled") else fetch_limit
    # 内容去重：同一份 PDF 被重复入库（如 STX 与其改名副本 CASD）时，
    # 同一段内容会成对出现、白占名额，模型还会误当成两个产品分别说明。
    # 按正文哈希去重，保留排名靠前的那一条（名字更准确的那本通常分更高）。
    seen_text: set[str] = set()
    cat_meta = {c["id"]: c.get("catalog_section") or 0 for c in cat_rows}
    for cid, score in sorted(scores.items(), key=lambda kv: -kv[1]):
        chunk = first[cid]
        chunk["rrf_score"] = round(score, 6)
        if cid in cat_meta:
            chunk["catalog_hit"] = True   # 目录映射命中（供 _select_with_coverage 放宽配额）
            chunk["catalog_section"] = cat_meta[cid]
        if is_toc_only(chunk):
            continue  # 只有标题的目录块：不占 top_k，也别喂给模型
        # 范围判定已经在融合阶段做过（见上面的 in-scope 名次），这里不再重复
        digest = textutil.content_hash_text(chunk.get("content") or "")
        if digest in seen_text:
            continue  # 其它手册里的同一段内容（重复入库的副本）
        seen_text.add(digest)
        merged.append(chunk)
        if len(merged) >= collect_limit:
            break

    # 目录命中的块保底进候选池：目录路只有一到几次召回、排名还靠后，
    # rrf 分数天然低于多路叠加的块，按分数截断时会被整段切掉
    # （实测「位置触发」的真正答案 3.36 Position Event Generation 排在第 60 名开外）。
    # 这一路是「行业黑话定位」的唯一手段，丢了就等于没做。
    if cat_meta:
        present = {c["id"] for c in merged}
        extra: list[dict] = []
        for cid, sec_idx in cat_meta.items():
            if cid in present:
                continue
            chunk = first.get(cid)
            if chunk is None or is_toc_only(chunk):
                continue
            chunk["catalog_hit"] = True
            chunk["catalog_section"] = sec_idx
            extra.append(chunk)
            if len(extra) >= CATALOG_PRIORITY * 2:
                break
        merged.extend(extra)

    # 目录命中的块前置，目的是**保证进候选池**（送精排的那批），不是决定最终顺序——
    # 最终顺序仍由精排分排。目录块 rrf 分天然偏低，不前置会在 _diversify 的 15 条里
    # 只剩一条（实测「位置触发怎么配置」选中三节，候选池里只留下 1 块）。
    merged = _catalog_first(merged)

    if rerank.get("enabled") and len(merged) > 1:
        model_path = rerank.get("model_path") or ""
        if reranker.enabled(model_path):
            # 先按文档限流再送重排：否则长问句的候选池会被单一文档（笔记/最像的那一本）占满。
            # 但范围已经收窄（品牌/客户/当前手册）时不再按文档砍——此时候选本来就在
            # 用户指定的几本里，砍掉只会把同一本手册的相邻词条挤出去（实测品牌=ACS 问
            # 「反馈类型」，E2_TYPE 那两节被配额挡在精排之外）。
            quota = fetch_limit if wide else _per_doc_quota(merged, fetch_limit)
            merged = _diversify(merged, fetch_limit, per_doc=quota)
            before = merged
            # 精排用 rerank_q（中文原句，保留品牌词，见 _rerank_query）；
            # 名额分配仍按 focus 抽命令名——词闸只认「问题里那个命令/变量」，不能被品牌词带偏。
            scored = reranker.rerank_scored(rerank_q, merged, model_path)
            if scored is not None:
                # 精排后不直接截断，再按文档分配最终名额（跨产品覆盖）
                merged = _select_with_coverage(scored, rerank["keep"], focus or rerank_q)
                merged = _expand_siblings(conn, merged)
                return {"chunks": merged, "vector_used": vector_used, "reranked": True,
                        "rerank_candidates": len(before), **trace}
    merged = _select_with_coverage(merged, top_k, focus or rerank_q or search_q)
    merged = _expand_siblings(conn, merged)
    return {"chunks": merged, "vector_used": vector_used, "reranked": False, **trace}


# ---- Prompt 组装 --------------------------------------------------------------

SYSTEM_PROMPT = (
    "你是售后知识库助手。回答规则：\n"
    "1. 结合下方对话历史理解用户的追问（如\"建议如何做\"指上一轮讨论的问题）；\n"
    "1a. 省略式追问：本轮只说了\"详细介绍下 ACS 的\"\"继续说\"\"展开讲讲\"这类话、"
    "没给出主题时，主题一律沿用上一轮的问题——上一轮问 JOG，本轮就是\"ACS 手册里的 JOG\"，"
    "要直接讲这个主题在指定范围内的细节，不要重新理解成\"介绍这个品牌/这条产品线\"；"
    "只加了一个限定词的追问（上一轮问 PEG，本轮说\"增量式介绍下\"）同理："
    "讲的是\"上一轮主题里的这个限定部分\"（PEG 里的增量式 PEG_I），"
    "要把该子项的语法、参数、取值、例子讲全，不要只泛泛提一句；\n"
    "1b. 品牌沿用：会话里已经明确过品牌（用户说过\"ACS 的…\"、或选了品牌范围）时，"
    "后续回答默认仍限这个品牌；只有本轮点名了别的品牌、或要求\"对比/各品牌/区别\"才切换；\n"
    "1c. 设备沿用：上一轮问的是某台具体设备/型号（如\"松下 A6L\"），本轮只说问题、"
    "没点名设备时（如\"检测编码器位置反了，报警是什么\"），默认仍是那台设备；"
    "本轮资料若只有其它品牌的内容（如 ACS 手册讲 #ENC），不得把它当作该设备的依据，"
    "要说明\"资料里没有该设备的信息\"，有网络来源则以网络来源为准；\n"
    "2. 事实依据仅来自本次提供的编号资料或对话历史中已检索过的资料；"
    "引用本次资料时在句末标注来源角标如 [1][2]（编号即资料编号）；\n"
    "2a. 资料中标「网络」的条目来自互联网（非本机手册/笔记）：引用时除角标外，"
    "还要在句中点明来源网站（如\"据 XXX 站介绍\"）；它与手册/笔记冲突时以手册/笔记为准，"
    "也不要用网络资料补充资料里没有的具体参数、型号或数值；\n"
    "3. 若资料来自多本不同产品的手册，按手册分组说明：同一功能在不同产品里"
    "指令名/写法可能不同（如一本叫 JOG，另一本叫 J），要分别给出各自的手册名、"
    "指令写法、语法、参数与取值范围，并指出差异；不要只讲其中一本，也不要因为"
    "某本手册叫法不同就当成无关内容略过；\n"
    "4. 对话历史里出现过同名但不同含义的内容时（例如上一轮把 master 讲成 DS402 主站，"
    "本轮资料是 MASTER 运动指令），一律以本轮编号资料为准，不要沿用历史里的解释，"
    "也不要拿历史的概念去套本轮资料；\n"
    "5. 两方面都不足以回答时，明确回答\"知识库中未找到相关依据\"，禁止编造。"
)

HISTORY_TURNS = 10  # 默认携带的最近消息条数（约 5 轮；设置页 config.retrieval 可调，0 = 不记忆）


def _load_history(conn, session_id: int, before_id: int, limit: int | None = None) -> list[dict]:
    """会话历史（当前提问之前的消息；跳过空的 assistant 占位）。limit<=0 即完全不带历史。"""
    if limit is None:
        limit = config_service.retrieval_params(conn)["history_turns"]
    if limit <= 0:
        return []
    rows = conn.execute(
        "SELECT role, content FROM rag_message WHERE session_id=? AND id<? AND content != ''"
        " ORDER BY id DESC LIMIT ?",
        (session_id, before_id, limit),
    ).fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


def _weak_hit(chunks: list[dict], result: dict) -> bool:
    """本地命中了、但精排分低到说明不了问题（库里有这个品牌，只是没这条内容）。

    目录映射（catalog）命中的块分数天然偏低（跨语言 0.2~0.6），它们是「按语义猜到的
    章节」，不能因为分数低就判成未命中——那会把「位置触发 → PEG」这类最好的召回也丢掉。
    """
    if not chunks or not result.get("reranked") or result.get("catalog"):
        return False
    top = max((float(c.get("rerank_score") or 0) for c in chunks), default=0.0)
    return top < WEAK_HIT_RERANK


def _concept_missing(chunks: list[dict], groups: list[list[str]]) -> bool:
    """问题里的概念有没有一组在本地片段里**完全找不到**。

    精排只对「大词」敏感，看不出「命中大词但没答到点上」：
    用户问「plc 的探针回零怎么使用」，本地 6 条全是 PLC 章节概览（6.4.12 PLC / PLC 调用
    BASIC），top rerank **0.818**，可 probe/latch/REGIST/探针/回零 一个都没出现——
    模型只能照着 PLC 章节讲，答不了探针回零。
    这种「分数很高但概念没覆盖」是 `_weak_hit` 的盲区（它只看分数阈值）。

    groups 来自 `query_expand.glossary_groups()`（内置术语表，分组可靠）；
    组内任一词（中文键或英文词）出现在片段里就算覆盖。
    """
    if not chunks or not groups:
        return False
    blob = " ".join(
        f"{c.get('content') or ''} {c.get('title_path') or ''} {c.get('manual_name') or ''}"
        for c in chunks
    ).lower()
    return any(not any(str(w).lower() in blob for w in g) for g in groups)


def _drop_uncovered(chunks: list[dict], groups: list[list[str]]) -> list[dict]:
    """丢掉「一个概念词都没有」的片段——它们只是命中了大词（PLC），答不到点上。

    概念缺失时不能只联网不清理本地：那 6 条 PLC 章节概览会跟着网络结果一起进 prompt，
    模型照样照着它们讲 PLC，用户看到的还是同一份错答案。
    """
    if not groups:
        return chunks
    kept = []
    for c in chunks:
        blob = " ".join(str(c.get(k) or "") for k in
                        ("content", "title_path", "manual_name")).lower()
        if any(any(str(w).lower() in blob for w in g) for g in groups):
            kept.append(c)
    return kept


def _device_missing(conn, tokens: list[str]) -> bool:
    """知识库里有没有这台设备的资料（手册名/品牌、笔记品牌/路径/标题）。

    只在「本地片段顺带提到了它」时才来问这个问题：库里连一本手册、一条笔记都没有，
    那片段里出现的设备名多半是别的品牌手册在举例（正运动手册拿松下伺服讲限位电平）。
    """
    if not tokens:
        return False
    for tok in tokens:
        for form in topic_carry.alt_forms(tok):
            pat = f"%{form.lower()}%"
            row = conn.execute(
                "SELECT 1 FROM manual WHERE lower(name) LIKE ? OR lower(coalesce(brand,'')) LIKE ? "
                "UNION ALL SELECT 1 FROM note_brand WHERE lower(brand) LIKE ? "
                "UNION ALL SELECT 1 FROM note_file "
                "WHERE lower(path) LIKE ? OR lower(coalesce(note_title,'')) LIKE ? "
                "LIMIT 1", (pat,) * 5,
            ).fetchone()
            if row:
                return False
    return True


def _compose_user(question: str, chunks: list[dict], subject: list[str] | None = None,
                  off_device: list[str] | None = None) -> str:
    parts = []
    if subject:
        # 跨轮承接（2026-12-05）：本轮没点名设备，但上一轮明确过（松下 A6L）。
        # 有这句模型才知道「这是同一台设备的追问」，否则只看到一堆别的品牌的手册段落。
        parts.append(
            f"（本轮承接上一轮讨论的设备：{'、'.join(subject)}。"
            f"下方资料若属于其它设备，不得当作该设备的依据。）\n"
        )
    if off_device:
        # 本地捞到的片段一条都没提到本轮设备（2026-12-05）：先明确告诉模型，
        # 否则它会照着手册里别的品牌讲得头头是道（实测：问松下答 ACS 的报警码）。
        parts.append(
            f"（注意：本次检索到的片段没有一条提到「{'、'.join(off_device)}」，"
            f"它们属于其它设备，不得当作该设备的依据。若网络条目为空或同样无关，"
            f"就直接说明知识库中没有该设备的资料，不要用这些片段作答。）\n"
        )
    if chunks:
        has_web = any(c.get("source_type") == "web" for c in chunks)
        parts.append(
            "以下是本次检索到的资料片段（标「网络」的条目来自互联网，不是本机知识库）：\n"
            if has_web else "以下是本次知识库检索到的资料片段：\n"
        )
        for i, c in enumerate(chunks, 1):
            if c.get("source_type") == "web":
                # 网页来源：站点名 + 发布时间 + 原文地址（模型被要求点名网站）
                site = c.get("site_name") or "网络"
                pub = f"（{c['published']}）" if c.get("published") else ""
                parts.append(f"[{i}] 来源：网络 · {site}{pub} {c.get('url') or ''}\n{c['content']}\n")
                continue
            if c.get("manual_id"):
                src = f"手册《{c.get('manual_name') or c['manual_id']}》"
                if c.get("page"):
                    src += f" 第 {c['page']} 页"
            else:
                src = c["note_path"] or "未知"
            title = f" · {c['title_path']}" if c["title_path"] else ""
            parts.append(f"[{i}] 来源：{src}{title}\n{c['content']}\n")
    else:
        parts.append("（本次检索未命中新资料，请结合对话历史回答；历史中的资料不足以回答时，"
                     "明确说明\"知识库中未找到相关依据\"。）")
    parts.append(f"\n用户问题：{question}")
    return "\n".join(parts)


def _build_prompt(question: str, chunks: list[dict], history: list[dict] | None = None,
                  subject: list[str] | None = None,
                  off_device: list[str] | None = None) -> list[dict]:
    """多轮 prompt：system（溯源规则）+ 会话历史（上下文记忆）+ 本次资料与问题。"""
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    messages.extend(history or [])
    messages.append({"role": "user",
                     "content": _compose_user(question, chunks, subject, off_device)})
    return messages


# ---- 提问与流式生成（Q-14） -----------------------------------------------------

def _llm_stream(conn, messages: list[dict]):
    """OpenAI 兼容流式调用；未配置抛 ValueError。

    产出 `(kind, text)`：`("reasoning", ...)` 是思考型模型的思维链，`("content", ...)`
    是正文。思考模型（deepseek-v4.1-flash / glm 等）常常先思考 30-60s 才出正文，
    期间只推正文会让界面空等（用户以为卡死），所以把思维链也带出来给前端滚动展示。
    落库只存正文，思维链不持久化。

    思考默认关闭（2026-12-03 实测）：deepseek-v4.1-flash 开着思考时，一句话的问答
    也要先吐 34k 字思维链（首字 105s）；关掉后首字 0.8s、整轮 1.3s。检索本身只要 2s，
    「搜一次一分多钟」几乎全耗在这里。设置页可临时打开（llm.thinking=true）。
    """
    cfg = config_service.get_raw(conn, "llm")
    if not cfg.get("base_url") or not cfg.get("model"):
        raise ValueError("未配置 LLM 服务，请在设置页填写 base_url 与模型名")
    from openai import OpenAI

    client = OpenAI(base_url=cfg["base_url"], api_key=cfg.get("api_key") or "sk-empty")
    kwargs = dict(
        model=cfg["model"],
        messages=messages,
        temperature=cfg.get("temperature", 0.7),
        stream=True,
    )
    # 只有显式设为 true 才开思考；未配置（老库）按关闭处理，保证升级后立刻变快
    if cfg.get("thinking") is not True:
        try:
            stream = client.chat.completions.create(**kwargs, extra_body={"thinking": {"type": "disabled"}})
        except Exception as e:  # noqa: BLE001 —— 非思考模型/网关不认该字段时退回原样调用
            logger.info("模型不接受 thinking 开关，按默认方式调用：%s", str(e)[:120])
            stream = client.chat.completions.create(**kwargs)
    else:
        stream = client.chat.completions.create(**kwargs)
    for event in stream:
        if not event.choices or not event.choices[0].delta:
            continue
        delta = event.choices[0].delta
        # reasoning_content 是非 OpenAI 标准字段，不同客户端 SDK 暴露方式不同，兜底取属性
        reasoning = getattr(delta, "reasoning_content", None)
        if reasoning:
            yield ("reasoning", reasoning)
        if delta.content:
            yield ("content", delta.content)


def _insert_citations(conn, message_id: int, chunks: list[dict]) -> None:
    """写入引用明细；遇到写锁重试，仍失败则抛出（由调用方降级保留答案）。

    背景（2026-11-29）：手册入库是长事务，其间后台问答要写 rag_citation 会撞
    `database is locked`，整轮回答被兜底成「生成失败」，答案白丢。这里重试几次，
    调用方再把「引用失败」降级为无引用，别让已生成的正文蒸发。
    """
    for seq, c in enumerate(chunks, 1):
        params = (
            message_id, seq, c["source_type"],
            c["note_path"] or ((c.get("manual_name") or f"手册#{c['manual_id']}") if c["manual_id"] else "未知"),
            c["title_path"], c["page"], c["content"][:200],
            c["note_path"], c["manual_id"], c["id"],
        )
        for attempt in range(3):
            try:
                conn.execute(
                    "INSERT INTO rag_citation (message_id, seq, source_type, source_name, chapter, page,"
                    " snippet, note_path, manual_id, chunk_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    params,
                )
                break
            except sqlite3.OperationalError as e:
                if "locked" not in str(e).lower() and "busy" not in str(e).lower():
                    raise
                if attempt == 2:
                    raise
                time.sleep(0.4 * (attempt + 1))


def _insert_web_citations(conn, message_id: int, chunks: list[dict], start_seq: int) -> None:
    """网页来源落库（v13 的 rag_web_citation）。

    seq 接着本地片段往下排（本地 1..n，网页 n+1..），与 prompt 里的 [i] 编号一一对应，
    前端把两张表按 seq 合并就能还原角标顺序。
    """
    now = _now()
    for seq, c in enumerate(chunks, start_seq):
        conn.execute(
            "INSERT INTO rag_web_citation (message_id, seq, site_name, url, title, snippet,"
            " published_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                message_id, seq,
                (c.get("site_name") or "网络")[:80],
                (c.get("url") or "")[:500],
                (c.get("title") or "")[:200],
                (c.get("content") or "")[:200],
                c.get("published") or None,
                now,
            ),
        )


def _finish_message(conn, message_id: int, session_id: int, content: str, model_id: str) -> None:
    conn.execute(
        "UPDATE rag_message SET content=?, model_id=? WHERE id=?", (content, model_id, message_id)
    )
    conn.execute("UPDATE rag_session SET updated_at=? WHERE id=?", (_now(), session_id))
    conn.commit()


def log_retrieval(conn, message_id: int, session_id: int, question: str,
                  scope: dict, result: dict, elapsed_ms: int) -> bool:
    """记录一次检索的输入 / 改写 / 命中（诊断样本，best-effort）。

    背景（2026-12-02）：跨语言检索的缺口只能靠「用户说没查到」发现，事后无法复盘。
    这张表把每次检索的原始问题、实际查询、扩展词、命中的块一次记全，之后用
    retrieval_report.py 反查差评样本，按真实需求补别名表（方案 B），而不是预先猜覆盖率。

    写失败只记 warning、返回 False：诊断数据绝不能影响问答主链路（database is locked 时尤甚）。
    """
    chunks = result.get("chunks") or []
    top = chunks[0].get("rerank_score") if chunks else None
    try:
        conn.execute(
            "INSERT INTO rag_retrieval_log (message_id, session_id, question, search_q,"
            " expanded, expanded_src, scope_json, chunk_ids, chunk_count, top_score,"
            " reranked, vector_used, elapsed_ms, catalog, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(message_id) DO UPDATE SET question=excluded.question,"
            " search_q=excluded.search_q, expanded=excluded.expanded,"
            " expanded_src=excluded.expanded_src, scope_json=excluded.scope_json,"
            " chunk_ids=excluded.chunk_ids, chunk_count=excluded.chunk_count,"
            " top_score=excluded.top_score, reranked=excluded.reranked,"
            " vector_used=excluded.vector_used, elapsed_ms=excluded.elapsed_ms,"
            " catalog=excluded.catalog",
            (
                message_id, session_id, question,
                result.get("search_q") or "",
                json.dumps(result.get("expanded") or [], ensure_ascii=False),
                result.get("expanded_source") or "",
                json.dumps(scope or {}, ensure_ascii=False),
                json.dumps([c.get("id") for c in chunks]),
                len(chunks),
                float(top) if top is not None else None,
                1 if result.get("reranked") else 0,
                1 if result.get("vector_used") else 0,
                elapsed_ms,
                json.dumps({
                    "source": result.get("catalog_source") or "",
                    "sections": [s.get("title") for s in (result.get("catalog") or [])],
                }, ensure_ascii=False),
                _now(),
            ),
        )
        conn.commit()
        return True
    except sqlite3.Error as e:  # noqa: BLE001 —— 含 database is locked
        logger.warning("检索日志写入失败（不影响回答）：%s", str(e)[:140])
        return False


FEEDBACK_VALUES = ("up", "down")


def set_feedback(conn, message_id: int, feedback: str | None) -> dict | None:
    """给一条回答打标：up / down / None（取消评价）。消息不存在返回 None。

    log 行不存在（升级前的老消息）时 logged=False，但请求算成功——前端不该因为
    「这条没赶上记日志」而弹错误。
    """
    if feedback is not None and feedback not in FEEDBACK_VALUES:
        raise ValueError("bad_feedback")
    row = conn.execute(
        "SELECT 1 FROM rag_message WHERE id=? AND role='assistant'", (message_id,)
    ).fetchone()
    if row is None:
        return None
    cur = conn.execute(
        "UPDATE rag_retrieval_log SET feedback=?, feedback_at=? WHERE message_id=?",
        (feedback, _now() if feedback else None, message_id),
    )
    conn.commit()
    return {"message_id": message_id, "feedback": feedback, "logged": cur.rowcount > 0}


def _last_session_brand(conn, session_id: int) -> list[str]:
    """本会话最近一次明确指定的品牌（提问里点名，或前端选了品牌范围）。

    品牌粘性用：用户说过「高创的换相怎么调」之后，下一句「详细介绍下」不该掉回全库。
    只看本会话的用户消息、从近到远找第一条 mode=brand 的。
    """
    try:
        rows = conn.execute(
            "SELECT scope_json FROM rag_message WHERE session_id=? AND role='user'"
            " ORDER BY id DESC LIMIT 20",
            (session_id,),
        ).fetchall()
    except sqlite3.Error:
        return []
    for r in rows:
        try:
            sc = json.loads(r["scope_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if sc.get("mode") == "brand" and sc.get("brands"):
            return [b for b in sc["brands"] if isinstance(b, str)][:4]
    return []


def ask(conn, session_id: int, question: str, scope: dict, conn_factory) -> dict:
    """提问入口：落 user+assistant 消息，后台线程流式生成。返回 {message_id, title}。

    - 同会话并发 → ValueError('state_conflict')（API 层转 409）；
    - 会话不存在 → KeyError（API 层转 404）；
    - title：本次自动命名后的会话标题；未改动（已有标题）时为 None。
    """
    if conn.execute("SELECT 1 FROM rag_session WHERE id=?", (session_id,)).fetchone() is None:
        raise KeyError(session_id)
    with _gen_lock:
        if session_id in _generating:
            raise ValueError("state_conflict")
        _generating.add(session_id)

    now = _now()
    ctx_snap = current_context()
    # 问题里出现「ACS 的… / CDHD 参数 / 正运动 AGE900」时自动收窄到对应品牌；
    # 对比类问题保持全库，避免把跨品牌比较限成单品牌（FR-RAG-17）。
    # carry：本会话此前指定过的品牌。用户说过「ACS 的…」之后，后续追问不重复品牌
    # 也留在 ACS 里，直到本轮点名别的品牌（用户口径 2026-11-30）。
    resolved_scope = branding.resolve_scope(
        scope, question, known=branding.known_brands(conn), context=ctx_snap,
        carry=_last_session_brand(conn, session_id),
    )
    cur = conn.execute(
        "INSERT INTO rag_message (session_id, role, content, scope_json, context_json, created_at)"
        " VALUES (?, 'user', ?, ?, ?, ?)",
        (session_id, question, json.dumps(resolved_scope, ensure_ascii=False), json.dumps(ctx_snap, ensure_ascii=False), now),
    )
    a_cur = conn.execute(
        "INSERT INTO rag_message (session_id, role, content, scope_json, context_json, created_at)"
        " VALUES (?, 'assistant', '', ?, ?, ?)",
        (session_id, json.dumps(resolved_scope, ensure_ascii=False), json.dumps(ctx_snap, ensure_ascii=False), now),
    )
    message_id = a_cur.lastrowid
    user_message_id = cur.lastrowid

    # 会话标题自动命名：仍是默认标题时，用会话里的第一条提问命名（用户手动改过的标题不动）。
    # 取"第一条"而非本次问题：清空消息后重建、或历史会话一直是默认标题时，口径仍是首次输入。
    auto_title = None
    row = conn.execute("SELECT title FROM rag_session WHERE id=?", (session_id,)).fetchone()
    if row is not None and row["title"] == DEFAULT_SESSION_TITLE:
        first = conn.execute(
            "SELECT content FROM rag_message WHERE session_id=? AND role='user' ORDER BY id LIMIT 1",
            (session_id,),
        ).fetchone()
        auto_title = derive_session_title(first["content"] if first is not None else question)
        conn.execute("UPDATE rag_session SET title=? WHERE id=?", (auto_title, session_id))

    conn.commit()

    threading.Thread(
        target=_generate_worker, daemon=True, name=f"rag-gen-{message_id}",
        args=(conn_factory, session_id, message_id, user_message_id, question, resolved_scope, ctx_snap),
    ).start()
    return {"message_id": message_id, "title": auto_title}


def _generate_worker(conn_factory, session_id: int, message_id: int, user_message_id: int,
                     question: str, scope: dict, ctx_snap: dict) -> None:
    """后台生成（Q-14）：检索 → 会话历史组装 → LLM 流式 → rag.stream 帧推送 → 落库。"""
    try:
        conn = conn_factory()
        try:
            params = config_service.retrieval_params(conn)
            # 历史先取：省略式追问（「详细介绍下 ACS 的」「增量式介绍下」）要靠上一轮提问补主题再检索。
            # 取最近两条 user 提问：追问可能连续两轮都是省略句（"peg" → "增量式介绍下" → "再详细点"），
            # 只取最后一条时后两轮都没有命令名，主题链会断。
            history = _load_history(conn, session_id, user_message_id, params["history_turns"])
            prevs = [m["content"] for m in history if m.get("role") == "user"][-2:]
            prev_question = " ".join(p.strip() for p in prevs if p and p.strip()) or None
            # 跨轮主题承接（2026-12-05）：「松下 A6L…」→「检测编码器位置反了，报警是什么」。
            # 本轮没点名设备时把上一轮的品牌/型号带进来，用于判断「本地捞到的是不是同一台设备」，
            # 以及联网查询要搜什么。纯规则，不额外调模型。
            prev_context = "\n".join(m["content"] for m in history[-4:] if m.get("content"))
            subject = topic_carry.inherit(question, prevs, prev_context,
                                          force=_needs_history_topic(question))
            if subject:
                logger.info("承接上一轮主题：%r → 设备 %s", question, "、".join(subject))
            # 本轮自己点名的设备也要算进来（2026-12-05 修）：以前只看承接，
            # 首问「松下驱动器过载报警代码是什么」自带线索却不是承接 → 判不出跑题，
            # 本地捞到 ACS 手册照样作答、联网也不触发。型号/厂商词同样适用。
            focus = topic_carry.subject_tokens(question) or subject
            if focus and not subject:
                logger.info("本轮自带设备线索：%r → %s", question, "、".join(focus))
            t_ret = time.perf_counter()
            result = retrieve(conn, question, scope, top_k=params["top_k"],
                              min_similarity=params["min_similarity"],
                              history_hint=prev_question)
            elapsed_ms = int((time.perf_counter() - t_ret) * 1000)
            chunks = result["chunks"]
            # 检索样本先落库（best-effort）：无命中分支下面会直接 return，
            # 而「一条都没捞到」恰恰是最该留证的那类情况。
            log_retrieval(conn, message_id, session_id, question, scope, result, elapsed_ms)
            if result.get("reranked"):
                logger.info("reranker 精排：%d 候选 → 取 %d 条", result.get("rerank_candidates", 0), len(chunks))

            # 本地片段一条都没提到这台设备 → 捞到的是别的设备（实测：
            # 松下问题捞回 ACS 手册的 #ENC），这属于「知识库搜不到」，同样要联网。
            off_topic = bool(focus) and not topic_carry.covers(
                topic_carry.chunk_texts(chunks), focus)
            if not off_topic and focus and _device_missing(conn, focus):
                # 片段里「提到了松下」不等于库里有松下资料（实测：正运动手册讲
                # 松下伺服 Pr4.01 限位，品牌对上了、内容与过载报警毫无关系）。
                # 库里根本没有这家厂商的手册/笔记时，一律按未命中处理。
                off_topic = True
                logger.info("知识库没有 %s 的资料（仅片段顺带提及），按未命中处理",
                            "、".join(focus))
            if off_topic:
                logger.info("本地 %d 条片段与设备（%s）无关，按未命中处理",
                            len(chunks), "、".join(focus))

            # 问题里的具体概念没被覆盖（2026-12-06）：问「plc 的探针回零」，6 条命中块
            # 全是 PLC 章节概览、top rerank 0.818，可 probe/latch/探针/回零 一个都没有。
            # 分数高不代表答得上，这里补上 `_weak_hit` 看不出的那一类。
            # catalog 命中时豁免：目录映射本来就是「按语义猜章节」，术语未必出现。
            concept_groups = query_expand.glossary_groups(query_expand.normalize(question))
            concept_missing = bool(chunks) and not result.get("catalog") \
                and _concept_missing(chunks, concept_groups)
            if concept_missing:
                logger.info("本地 %d 条片段未覆盖问题概念（%s），按未命中处理",
                            len(chunks), " / ".join("|".join(g[:2]) for g in concept_groups))

            # 联网兜底（2026-12-05）：本地搜不到 / 捞错了设备 / 命中太弱，才花这次钱。
            # search() 在开关关闭/未配 Key 时直接返回 []，异常也吞在里面，不阻断问答。
            weak_hit = _weak_hit(chunks, result)
            if weak_hit:
                logger.info("本地命中分数过低（top rerank %.3f），按未命中处理",
                            max((float(c.get("rerank_score") or 0) for c in chunks), default=0))
            web_chunks: list[dict] = []
            if not chunks or off_topic or weak_hit or concept_missing:
                t_web = time.perf_counter()
                web_q = topic_carry.build_query(question, focus, result.get("search_q"),
                                                result.get("expanded"))
                try:
                    web_chunks = search_service.search(conn, web_q)
                except Exception as e:  # noqa: BLE001 —— 兜底失败按没有处理
                    logger.warning("联网兜底异常（忽略）：%s", str(e)[:160])
                if web_chunks:
                    logger.info("联网兜底 %r → %d 条（%.1fs）", web_q, len(web_chunks),
                                time.perf_counter() - t_web)
                # 联网也有「搜到一堆不相干的」：缩写歧义时博查会返回完全另一个领域的结果
                # （松下 CS 信号 → Oracle RAC crs_stat / 华为交换机 CSS）。
                # 一条都没提到目标设备，就当这次没搜到——喂给模型只会让它逐条否定，
                # 最后输出「检索到 8 条但全不相干」，比直接说没找到更糟。
                if web_chunks and focus and not topic_carry.covers(
                        topic_carry.chunk_texts(web_chunks), focus):
                    logger.info("联网 %d 条没有一条提到设备（%s），按未搜到处理",
                                len(web_chunks), "、".join(focus))
                    web_chunks = []
            if off_topic and web_chunks:
                # 别的设备的段落留着只会把回答带偏（模型会照着它编），有网络来源时丢掉它们；
                # 「明确属于其它品牌」才丢，没写品牌的通用笔记（讲接线怎么查）保留下来。
                kept = [c for c in chunks
                        if not topic_carry.wrong_device(topic_carry.chunk_text(c), focus)]
                if len(kept) != len(chunks):
                    logger.info("丢掉 %d 条属于其它设备的片段，改用联网结果",
                                len(chunks) - len(kept))
                chunks = kept
            if concept_missing and web_chunks:
                # 概念缺失时同理：只命中大词的块不能跟着网络结果一起进 prompt。
                kept = _drop_uncovered(chunks, concept_groups)
                if len(kept) != len(chunks):
                    logger.info("丢掉 %d 条只命中大词的片段（未覆盖问题概念）",
                                len(chunks) - len(kept))
                chunks = kept

            if (not chunks or off_topic or concept_missing) and not web_chunks and not history:
                # 首问且本地+联网都没命中：明确未找到（不浪费 LLM 调用）。
                # off_topic / concept_missing 也走这里——本地那几条要么是别的设备，
                # 要么只命中了大词（PLC）没答到具体概念（探针回零），拿来回答只会更误导。
                web_tried = search_service.enabled(conn)
                _finish_message(
                    conn, message_id, session_id,
                    "知识库中未找到相关依据" + ("，联网搜索也没有返回可用结果" if web_tried else "")
                    + "。请尝试调整提问范围或换用其他关键词。",
                    "(no-hit)",
                )
                broker.publish("rag.stream", {"message_id": message_id, "delta": "", "done": True})
                return

            # 网页条目的编号接在本地片段之后（[1..n] 本地，[n+1..] 网络），
            # 与 _insert_web_citations 的 seq 口径一致
            materials = chunks + web_chunks
            # 只有「本地捞错了设备、联网也没有结果」时才提醒模型：剩下的片段跟本轮设备无关。
            # 有网页结果时已经换成了正确的来源，不用再打这个补丁。
            messages = _build_prompt(question, materials, history, subject,
                                     off_device=focus if (off_topic and not web_chunks) else None)
            model_id = config_service.get_raw(conn, "llm").get("model") or "(unknown)"
            t_llm = time.perf_counter()
            acc: list[str] = []
            try:
                for item in _llm_stream(conn, messages):
                    # 兼容两种产出：旧式纯文本（测试桩）与 (kind, text)；纯文本按正文处理
                    kind, text = item if isinstance(item, tuple) else ("content", item)
                    if not text:
                        continue
                    if kind == "reasoning":
                        # 思维链只走 WS，不落库：它属于过程信息，不是答案内容
                        broker.publish("rag.stream", {"message_id": message_id,
                                                      "reasoning": text, "done": False})
                        continue
                    acc.append(text)
                    broker.publish("rag.stream", {"message_id": message_id, "delta": text, "done": False})
            except ValueError as e:
                _finish_message(conn, message_id, session_id, f"生成失败：{e}", "(config-error)")
                broker.publish("rag.stream", {"message_id": message_id, "delta": "", "done": True})
                return
            except Exception as e:  # noqa: BLE001 —— 模型调用失败（04：model_error 落库可见）
                logger.exception("RAG 生成失败")
                _finish_message(conn, message_id, session_id, f"生成失败（model_error）：{e}", model_id)
                broker.publish("rag.stream", {"message_id": message_id, "delta": "", "done": True})
                return

            content = "".join(acc)
            t_gen = time.perf_counter()
            # 引用落库是「增强」不是「前提」：写不进去也要保住正文，最多这次没来源标签
            try:
                conn.execute("BEGIN")
                _insert_citations(conn, message_id, chunks)
                conn.commit()
            except sqlite3.Error as e:  # noqa: BLE001 —— 含 database is locked
                logger.warning("引用落库失败，本次回答保留正文、无来源标签：%s", str(e)[:160])
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
            # 网页来源单独一个事务：v14 表缺失/写入失败时，不能连带把本地引用一起回滚掉
            if web_chunks:
                try:
                    conn.execute("BEGIN")
                    _insert_web_citations(conn, message_id, web_chunks, len(chunks) + 1)
                    conn.commit()
                except sqlite3.Error as e:  # noqa: BLE001
                    logger.warning("网页来源落库失败（正文与本地引用保留）：%s", str(e)[:160])
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        pass
            _finish_message(conn, message_id, session_id, content, model_id)
            # 分段耗时：检索 / 生成 / 落库各占多少，出「怎么这么慢」时先看这行
            logger.info("问答耗时：检索 %.1fs + 生成 %.1fs + 落库 %.1fs",
                        elapsed_ms / 1000, t_gen - t_llm, time.perf_counter() - t_gen)
            broker.publish("rag.stream", {"message_id": message_id, "delta": "", "done": True,
                                          "chunk_count": len(chunks), "web_count": len(web_chunks)})
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 —— 兜底：任何后台异常都要释放并发标记并收尾
        logger.exception("RAG 后台生成任务异常")
        try:
            conn = conn_factory()
            try:
                _finish_message(conn, message_id, session_id, "生成失败（model_error）：内部错误", "(error)")
            finally:
                conn.close()
        except Exception:  # noqa: BLE001
            logger.exception("RAG 失败兜底落库也失败")
        broker.publish("rag.stream", {"message_id": message_id, "delta": "", "done": True})
    finally:
        with _gen_lock:
            _generating.discard(session_id)


def get_message(conn, message_id: int) -> dict | None:
    m = conn.execute(
        "SELECT id, session_id, role, content, scope_json, context_json, model_id, created_at"
        " FROM rag_message WHERE id=?",
        (message_id,),
    ).fetchone()
    if m is None:
        return None
    d = dict(m)
    d["scope"] = json.loads(d.pop("scope_json")) if d["scope_json"] else None
    d["context"] = json.loads(d.pop("context_json")) if d["context_json"] else None
    if d["role"] == "assistant":
        d["citations"] = citations_of_message(conn, d["id"])
    return d
