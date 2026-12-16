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
from datetime import date, datetime, timezone

from app.services import (
    branding, catalog, config_service, indexer, page_index, query_expand, reranker,
    search_service, section_index, textutil, toc_index, topic_carry,
)
from app.ws.events import broker

logger = logging.getLogger(__name__)

RRF_K = 60          # RRF 常数（业界默认）
FTS_FETCH = 50      # 每路候选过取量（先过取再过滤 scope，避免 SQL 复杂化）
VEC_FETCH = 50
CMD_FETCH = 12      # 命令名精确匹配路：每个命令名最多补多少条候选
CMD_WEIGHT = 1.8    # 命令路在 RRF 里的权重：词条命中要比 bigram 沾边更值钱
# 客户名/项目名 → 整篇笔记（2026-12-08）。客户名只写在 note_file.customer 里，
# 正文一次都不出现（实测「易高-玻璃切割.md」9 个块，含「易高」的 0 个），
# 按正文检索必然 0 命中，于是「易高」被送出去联网、答成德国 ELGO 编码器。
# 权重与命令路同档：命中客户名等于「这一整篇就是答案」，不是沾边。
NOTE_NAME_FETCH = 14   # 单次最多取多少块（一篇笔记通常 6~12 块）
NOTE_NAME_WEIGHT = 1.8
# 命中客户名时「整篇给全」（2026-12-08）：「安图生物 有哪些记录」这类问法是要清单，
# 实测两篇 16 块合计才 2882 字，按 14//2=7 块截断反而丢掉「方案对比」后半和「后续」。
# 用字数兜底而不是放开块数：超长笔记仍会被截到 NOTE_NAME_WHOLE_CHARS。
NOTE_NAME_WHOLE_CHARS = 6000
NOTE_NAME_KEEP = 24    # 名额上限：命中笔记整篇进来后，`_select_with_notes` 不再按 14 块截
# 笔记小节路（2026-12-08）：手册有目录索引（章节 → 页码范围），笔记没有——
# 2005 个笔记块全带 title_path（`20260825 / 现象 / 客户的追焦程序：`），却被
# catalog 与 toc_index 双双排除（manual_id 为 NULL + 标题无编号）。后果是「按小节名问」
# 只能靠字面命中原文字：问「问题描述」，而这篇的表头叫「现象」→ 0 命中 → 联网搜网页。
# 这一路把「当前笔记 / 当前项目」范围内的标题层级当目录用，命中就把整节块取出来。
# 权重高于整篇笔记（1.8）：小节命中是结构证据，比「问到了客户名」更精确。
NOTE_SECTION_WEIGHT = 2.0
NOTE_SECTION_MAX = 2       # 最多认两节：再多就不是「问某一节」了
NOTE_SECTION_NOTES = 6     # 参与建目录的笔记篇数上限（只防御，正常项目 1~2 篇）
NOTE_SECTION_MAX_CHARS = 20  # 节名过长（整句小标题）不参与匹配，避免误命中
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
# 专题型问题（短问句 + 单一实体 + 命中集中）的阈值另算（2026-12-06 实测标定）：
# 这类问题问的是「怎么用/怎么调」，答案分散在讲义和表格里，精排分天然比词条型低——
# 「ACS 回零」0.421、「ACS 限位开关怎么接」0.372、「ACS 电子换相怎么调」0.278 都是
# 真命中却低于 0.5，套用词条阈值会白联网，把网页综述混进手册答案（用户实测反馈）。
# 而真缺内容时分数会掉到另一档：「ACS 编码器电池怎么更换」0.004、「直线电机温升」0.101。
# 取 0.22 落在两档之间；样本只有 7 条，后续有评估集再调。
TOPICAL_WEAK_RERANK = 0.22

# reranker 关掉时的弱命中判据（2026-12-07 实测标定）。
# 起因：以前 `_weak_hit` 头一行就 `not result["reranked"] → False`，等于把「弱命中」这一档
# 完全绑在 reranker 上。库外问题（「郑州美食推荐」这类，focus 为空、术语表也没有对应组）
# 前几档判据全不成立，唯一的出口就是这个弱命中闸——reranker 一关，联网就再也触发不了，
# 模型只能拿一堆编程笔记硬答「知识库中未找到」。
# 没有精排分时改用「向量余弦 + 问题实词覆盖率」双闸：
#   分数闸 0.42：库外问题 top 余弦实测 0.3616（22 条 C#/Markdown 笔记），
#                库内真命中 0.4882（「本地部署千问模型怎么配置」）。
#   覆盖闸 0.34：库外问题时问题实词（含 2-gram）在片段里基本不出现，覆盖率 <0.1。
# 两闸同时成立才判弱：宁可漏判（少一次联网），也不要误判把库内问答赶去搜网页。
VECTOR_WEAK_SIM = 0.42
WEAK_COVER_RATIO = 0.34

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

# 专题型问题（2026-12-06）：问「ACS 回零」这类「短问句 + 单一对象」时，用户要的是把一件事
# 讲透，而不是多品牌对照。默认名额（keep）和单文档配额（DOC_CAP=3）是按「一句话问答」调的：
# 候选本来全来自同一本手册，配额 3 会把同节的块互相挤掉（实测「ACS 回零」只进 5 块 2428 字，
# 其中真正的 ACS 内容只有一张 Table 4-2），模型没有料只能写两三段。
# 这里对专题问题放宽名额/配额，并允许按节回填（见 _section_expand）。
TOPICAL_KEEP = 10          # 专题问题的精排名额（默认 rerank_keep 由设置页决定）
TOPICAL_DOC_CAP = 10       # 专题问题不受「单本手册最多 DOC_CAP 条」限制
TOPICAL_MAX_LEN = 18       # 「短问句」上限（去掉品牌词与标点后的字数）
TOPICAL_MAX_EXTRA = 6      # 按节回填最多补几块
TOPICAL_MAX_CHARS = 2600   # 按节回填的字数上限（块数优先，字数兜底）

# 页级回填（2026-12-07）：对应 vault 四层检索链的 L1（术语→页码）+ L4（整页读取）。
# 块是 900 字切出来的，参数表/代码段被切碎后既赢不了精排也拼不回完整结论
# （实测【2-6】回零讲义 24 页切成 51 块，"ACSPL+ Code" 单独成块），
# 而页级索引能直接定位「哪本手册第几页讲这个」，再把整页交给模型。
PAGE_BACKFILL_MAX = 5          # 最多补几整页
PAGE_BACKFILL_PER_MANUAL = 3   # 同一本手册最多补几页（防止单一文档占满；取 3 是为了
                               # 让「讲义 2 页 + 手册方法表 2 页」这类组合都进得来）
PAGE_BACKFILL_CHARS = 6000     # 补页总字数上限
PAGE_BACKFILL_PAGE_CHARS = 0   # 单页截断长度：0 = 整页（示例代码常排在一节末尾，
                               # 2000 字切法正好把它切掉——实测 ACS `HOME 0,34` 就在 p75 末尾）
PAGE_BACKFILL_MIN_SCORE = 0.9  # 页定位分下限：0.9 ≈ 命中一个标题词

# 目录路（2026-12-07，L3→L4）：问题 → 章节（manual_toc）→ 页码范围 → 整页（manual_page）。
# 与 catalog 的分工：catalog 让 LLM 猜章节（治术语体系不同的黑话，2~4s、可能猜错）；
# 这条路按标题字面匹配 + 术语表扩展，不走 LLM、页码精确，成本约 5ms。
TOC_WEIGHT = 1.2               # RRF 权重与目录映射同档：仍是「定位」而非「答案」
TOC_MAX_SECTIONS = 6           # 最多采纳几节（回零这类问题要凑齐「方法表 + 指令本体 + 变量族 + 讲义」）
TOC_PAGES_PER_SECTION = 2      # 每节保底页数（实际页数按页密度在 _toc_rows 里自适应，2~6）
TOC_MAX_CHARS = 16000          # 目录路总字数上限（整页**不截断**，示例代码多在一节末尾）
TOC_WHOLE_CHARS = 5200         # 薄讲义整本给的封顶（【2-6】整本 4122 字，一本就够回答「八种方式」）

# 章节向量路（2026-12-08，08 文档 4.5 / P1-5）：目录路只认标题字面，认不出「飞拍 / 位置触发」
# 这类中文黑话；catalog 让 LLM 从章节清单里猜（2~4s，同一问题两次能选不同节）。这条路把
# 章节标题做成小向量索引做语义定位，命中后仍交给 _toc_rows 取整页，不另造取页逻辑。
# 只在「目录字面路没强命中」时跑：省一次 embedding，也避免与目录路重复取同一节。
SECTION_VECTOR_WEIGHT = 1.2    # 与字面目录路同档：实测降到 0.9 会把 q24 的整本讲义挤掉
SECTION_VECTOR_MAX = 6         # 最多采纳几节（每本 1 节，靠 _slim_toc 按精排删无关页）
SECTION_VECTOR_PER_MANUAL = 1  # 同一本手册只取 1 节：定位用，多节只会占整页名额
# 章节向量「够近」的余弦线：≥ 此值才算「明显相关」，可在 _weak_hit 里当证据
# （无关问题实测 0.37~0.39，正常相关的黑话命中 0.42~0.48）
SECV_WEAK_COS = 0.45

# _rescue_toc 的前置门槛：精排低于此值的整页不插到最前（已送过精排且被判无关）。
# 目录分高只说明标题像，必须再经精排确认一次才配抢排序；跨语言整页的底分约 0.05，
# 所以取 0.05 作线（见 _rescue_toc docstring 的 q26 实例）。
RESCUE_MIN_RERANK = 0.05

# 讲义（培训教材）识别：名称为「【1-1】ACS单轴调试」这类编号教材，32 本全部以此开头。
# 讲义讲的是通用方法论（回零方式、PEG、电子换相、Errors…），跨品牌提问同样适用，
# 所以品牌回退时与未分类手册一起纳入（2026-12-08：讲义打上 ACS 品牌后，
# 「Agito 飞拍怎么配置」再也够不着 #110/#111，品牌回退集 bf03 从 @5✓ 掉成 ✗）。
LECTURE_SQL = "name LIKE '【%'"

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
    # 品牌范围回退：零/弱命中时允许把 brand=NULL 的未分类手册纳入一次。
    # 默认 False，保持“品牌范围优先精度”的语义；由 retrieve 的兜底逻辑置 True。
    include_unclassified = bool(scope.get("include_unclassified"))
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
                brand = chunk.get("manual_brand")
                if brand in brands:
                    return True
                # 未分类手册 + 讲义：只有回退时才纳入；已打标品牌仍按精确匹配。
                # 讲义（名称以「【」开头的编号教材）虽然已归 ACS，讲的却是通用方法论，
                # 「Agito 问飞拍」这种品牌内没有的问题只能靠它回答（bf03 实测）。
                if include_unclassified and (
                    not brand or (chunk.get("manual_name") or "").startswith("【")
                ):
                    return True
                return False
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


def _exclude_archived(conn, pred):
    """把「已归档手册」的块从所有检索路上一律排除。

    为什么包在谓词外面，而不是改 `_scope_predicate` 的六个返回分支、也不在六条 SQL 里
    各加一个 JOIN：融合阶段（`retrieve` 里 `for chunk in ranked: if not pred(chunk)`）
    对**每一路**候选都调这个谓词——FTS 主路/扩展、向量主路/扩展、命令名、catalog、
    目录字面、章节向量，全部经过它。包一层就一次做全，以后新加的路也自动被排除，
    不会像品牌回退那样出现「`_scope_manuals` 改了、块级谓词没改」的漏改。
    笔记块 `manual_id` 为 NULL，不受影响。

    归档语义（2026-12-09 与用户确认）：归档 = 下架，**任何范围都不再参与问答**。
    要比对旧版内容就先解除归档，不做「显式打开某本时例外」的特例——那会让
    「已归档」在不同入口表现不一致。归档记在 `manual.archived_at`（迁移 v20），
    不占用 `status`：那是解析生命周期，两者互不覆盖。
    """
    ids = {
        r["id"]
        for r in conn.execute(
            "SELECT id FROM manual WHERE archived_at IS NOT NULL"
        ).fetchall()
    }
    if not ids:
        return pred   # 常态：一本都没归档，原样返回，零额外开销

    def wrapped(chunk: dict) -> bool:
        manual_id = chunk.get("manual_id")
        if manual_id is not None and manual_id in ids:
            return False
        return pred(chunk)

    return wrapped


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


def _plain_title(s: str) -> str:
    """标题/正文归一：去掉 PDF 解析残留的换行标记 `>`、点线符号与多余空白。

    ACS 手册的目录条目常被解析成 `1 - Master >`（行尾的 `>` 是表格换行标记），
    而 title_path 是 `1 - Master`——差这一个符号就躲过了 is_toc_only 的「纯标题块」判定。
    """
    return " ".join(re.sub(r"[>\u00b7\u2022\s]+", " ", s or "").split()).lower()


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
        if _plain_title(text) == _plain_title(last):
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


def _is_topical(question: str, chunks: list[dict] | None = None) -> bool:
    """是否「专题型问题」：短问句 + 单一对象，用户想把一件事讲透（而不是对比）。

    判据（2026-12-06 实测「ACS 回零」）：
    1. 有跨品牌意图（不同品牌/对比/区别/各自）→ 不是专题，跨文档覆盖必须保留；
    2. 去掉品牌名后还含全大写标识符（`E_TYPE`/`RSNAP`）→ 是词条型查询，按原来的
       命令路+精排即可，放宽名额只会塞进同章无关词条；
    3. 正文长度 ≤ TOPICAL_MAX_LEN —— 长问句往往带多个子问题，名额放宽反而稀释；
    4. 候选确实集中（≤2 本文档）。候选都跨了三本手册，说明话题本来就跨产品。
    """
    q = (question or "").strip()
    if not q or branding.has_cross_brand_intent(q):
        return False
    body = branding.strip_brand_names(q)
    if textutil.command_terms(body):
        return False
    plain = "".join(re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "", body))
    if len(plain) > TOPICAL_MAX_LEN:
        return False
    # 4. 候选是否真的集中：看按 RRF 排序的前 8 条里，同一本文档是否占 5 条以上。
    #    用「集中度」而不是「文档数 ≤2」——诊断时发现候选池里常混进几篇日志笔记，
    #    按文档数一刀切会把「ACS Autofocus 怎么标定」这种标准专题误判成跨产品问题。
    #    目录路的整页块不参与统计：它们是被前置的「定位结果」，一本讲义命中 3 节就
    #    占掉 3 个名额，会把「这本手册自己就占了 5 条」的真实集中度算散
    #    （实测「ACS 回零」加目录路后 topical 从 True 翻成 False，keep 从 10 掉回 8）。
    head = [c for c in (chunks or []) if not c.get("toc_hit")][:8]
    if not head:
        return True
    counts: dict[tuple, int] = {}
    for c in head:
        key = _doc_key(c)
        counts[key] = counts.get(key, 0) + 1
    return max(counts.values()) >= min(5, len(head))


# 第二类省略式追问：带限定词、但限定词不是手册里的命令名——「增量式介绍下」「说说增量式的」。
# 这类句子只比纯省略句多三五个字，检索时同样立不住：查询「增量式介绍下」在英文手册里
# 一个字都匹配不上，FTS 退化成「增量/量式/介绍」的 bigram，捞回一堆 EtherCAT 介绍、
# 换相笔记（实测这轮只拿到 1 条 ASSIGNMARK 例子，ACS 手册 2.4.5 PEG_I 整节没进候选池）。
# 判据：有追问动词、没有疑问词、剩下的限定语很短 → 视为「上一轮主题 + 这个限定语」。
_FOLLOWUP_RE = re.compile(r"介绍|详细|说明|解释|讲解|讲讲|说说|展开|继续|补充|具体|完整|系统")
_QUESTION_WORD_RE = re.compile(r"怎么|怎样|如何|为什么|为何|什么|哪|是否|能不能|可不可以|多少|几个")
_QUALIFIER_MAX = 8


# 第三类省略式追问：极短指代句（2026-12-08）。「聚康」答完接着问「有什么问题」，去疑问词
# 后只剩「问题」两个字，本身立不住主题；以前这里直接 return False，检索只拿这四个字去搜，
# 命中「19.1 常见问题列表」「ACS 连接第三方驱动器的问题汇总」，答成与聚康完全无关的内容。
# 判据：含疑问词 + 去疑问词/虚词后残余 ≤2 字。残余 3 字以上仍按新问题处理
# （「换相怎么调」→「换相调」3 字，不能把上一轮的 ACS 回零拖进来）。
_FILLER_RE = re.compile(r"有|的|了|呢|吗|啊|呀|吧|这|那|个|些|还|也|都|是|在|会|能|要|该|给|把|它|其|就|再|又")


def _ellipsis_residue(question: str) -> str:
    """极短追问留下的残余词：去掉品牌词、疑问词、虚词与标点。"""
    text = branding.strip_brand_names(question or "")
    text = _QUESTION_WORD_RE.sub(" ", text)
    text = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", " ", text)
    return _FILLER_RE.sub("", "".join(text.split()))


def _needs_history_topic(question: str) -> bool:
    """这轮问句是否要拼上上一轮主题再检索（纯省略句 / 带限定词的追问 / 极短指代追问）。"""
    if _is_topicless(question):
        return True
    text = question or ""
    if _QUESTION_WORD_RE.search(text):
        # 含疑问词的极短指代句：「有什么问题」「怎么处理」「为什么」。
        return len(_ellipsis_residue(question)) <= 2
    if not _FOLLOWUP_RE.search(text):
        return False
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
        # 选中的 PEG 三节一条都没进候选池）。客户名命中的笔记同理——那一篇就是要答的内容。
        if used.get(key, 0) >= per_doc and not c.get("catalog_hit") \
                and not c.get("note_title_hit"):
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


def _select_with_notes(ranked: list[dict], keep: int, question: str = "",
                       per_doc_cap: int = DOC_CAP) -> list[dict]:
    """客户名/项目名命中的笔记优先占名额，其余块只做补充。

    为什么不能只靠 RRF 权重（2026-12-08 实测）：笔记整篇 9 块作为一个通道进来，
    每块的分数只有 1.8/(60+名次)≈0.029，而无关手册块靠 FTS+向量两路叠加能到 0.033，
    于是「易高」在关精排时 10 个名额只进了 3 块笔记，剩下全是 STX 参数表、增益规划讲义
    ——答案根本落不到笔记上。命中客户名时那整篇就是要答的内容，应该先占位，
    再拿剩余名额给别的块做补充（通常 1~2 块足够）。
    """
    # 命中 ≤2 篇时 _note_rows 已整篇取全（最多两篇 × 单篇 3000 字），这里别再按 14 块截断，
    # 否则「都罗列出来」永远差几块。
    notes = [c for c in ranked if c.get("note_title_hit")][:NOTE_NAME_KEEP]
    if not notes:
        return _select_with_coverage(ranked, keep, question, per_doc_cap=per_doc_cap)
    # 补充块要求有正文：小于 40 字的碎片（「1.16」这种目录残渣）只会占引用编号
    rest = [c for c in ranked
            if not c.get("note_title_hit") and len(c.get("content") or "") >= 40]
    # 笔记本身块数够多时不再配补充块：实测「易高」整篇 9 块配上 2 条补充，
    # 补进来的是 STX 参数表 p435 的 MTPST 字段，纯噪声（也白占引用编号）。
    room = 0 if len(notes) >= 6 else max(2, keep - len(notes))
    extra = _select_with_coverage(rest, room, question, per_doc_cap=per_doc_cap) if room else []
    return notes + extra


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
        if best_score > 0 and not c.get("catalog_hit") and not c.get("note_title_hit") \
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
            # 客户名命中的笔记同理：整篇 9 块只留 3 块就只剩报警描述、没有排查步骤。
            if used.get(key, 0) >= per_doc_cap and not c.get("catalog_hit") \
                    and not c.get("note_title_hit"):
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
            if best_score > 0 and not c.get("catalog_hit") and not c.get("note_title_hit") \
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


def _note_rows(conn, question: str) -> tuple[list[dict], list[str]]:
    """客户名/项目名命中笔记：把那一篇笔记的块整篇取出来。

    为什么单开一路（2026-12-08 实测）：客户名是**元数据**，不在正文里。
    `易高-玻璃切割.md` 的 customer=易高、project=玻璃切割，9 个块里含「易高」的 0 个
    ——正文只写现象/配置/排查步骤。FTS 与向量都按正文搜，于是「易高」本地 0 命中、
    被送去联网，答案变成德国 ELGO 编码器 + 英国 Elcometer + 易高家居三家并列。
    聚康、炬光、中特微这些客户名同理。

    返回 (块列表, 命中的笔记路径)。块上带 note_title_hit 标记，供配额/清噪/联网判定豁免。
    """
    q = (question or "").strip()
    if len(q) < 2:
        return [], []
    try:
        rows = conn.execute(
            "SELECT path, customer, project_name FROM note_file"
            " WHERE indexed_status='ready'").fetchall()
    except sqlite3.OperationalError:
        return [], []
    hits: list[tuple[int, str]] = []
    for r in rows:
        customer = (r["customer"] or "").strip()
        project = (r["project_name"] or "").strip()
        # 客户名优先：问客户等于问「这家所有事」，项目名往往是更窄的一个话题。
        # 双向匹配（2026-12-08）：原来只判 `customer in q`，要求全名出现，于是「安图」问不到
        # `customer='安图生物'` 的两篇笔记 → 0 命中 → 被判证据过弱 → 联网成「郑州安图生物公司」。
        # 反向**只允许前缀**（且 2 字起），不做任意子串：「长峰」→「长峰机电210」要通，
        # 但「机电」这种中间片段不收，否则泛词会把整篇笔记吸进来并掐掉联网。
        # 项目名**不加**反向：「怎么检测编码器」会被 `AIO检测`/`晶圆检测` 误吸，代价太大。
        if len(customer) >= 2 and (
                customer in q
                or (len(q) >= 2 and q in customer and customer.startswith(q))):
            hits.append((10 + len(customer), r["path"]))
        elif len(project) >= 2 and project in q:
            hits.append((5 + len(project), r["path"]))
    if not hits:
        return [], []
    hits.sort(key=lambda x: -x[0])
    picked: list[str] = []
    for _, path in hits:
        if path in picked:
            continue
        picked.append(path)
        if len(picked) >= 2:   # 最多两篇：再多会把名额挤满，反而讲不清
            break
    # 整篇给全（2026-12-08）：命中 ≤2 篇时，问客户名就是在要「这家全部记录」的清单。
    # 实测「安图生物」两篇 16 块合计 2882 字，按 14//2=7 块截断会丢掉「方案对比」后半
    # 与「后续」。所以块数放开、改按**每篇字数**兜底（超长笔记仍会被截）。
    whole = len(picked) <= 2
    per = 40 if whole else max(4, NOTE_NAME_FETCH // len(picked))
    per_chars = NOTE_NAME_WHOLE_CHARS // max(1, len(picked)) if whole else 0
    out: list[dict] = []
    for path in picked:
        chunks = conn.execute(
            "SELECT c.id, c.note_path, c.title_path, c.content, c.source_type,"
            " c.manual_id, c.page, c.seq FROM chunk c"
            " WHERE c.note_path=? AND c.status='ready' ORDER BY c.seq LIMIT ?",
            (path, per)).fetchall()
        used = 0
        for r in chunks:
            d = dict(r)
            d["note_title_hit"] = True
            out.append(d)
            used += len(d.get("content") or "")
            if per_chars and used >= per_chars:
                break
    return _enrich(conn, out), picked


def _note_scope_paths(conn, scope: dict) -> list[str]:
    """当前检索范围涉及哪些笔记（「当前笔记 / 当前项目」才有；手册范围与全库返回空）。"""
    mode = scope.get("mode") or "all"
    if mode not in ("current", "project"):
        return []
    if scope.get("manualId") is not None:
        return []          # PDF 手册页：范围是那一本手册，没有笔记
    note_path = scope.get("notePath")
    if mode == "current" and note_path:
        return [note_path]
    customer = scope.get("customer")
    project = scope.get("project")
    if not ("customer" in scope or "project" in scope):
        ctx = current_context()
        customer, project = ctx.get("customer"), ctx.get("project")
    cond, args = [], []
    if customer:
        cond.append("customer=?")
        args.append(customer)
    if project:
        cond.append("project_name=?")
        args.append(project)
    if not cond:
        return []
    try:
        rows = conn.execute(
            "SELECT path FROM note_file WHERE indexed_status='ready'"
            "  AND (" + " OR ".join(cond) + ")"
            " ORDER BY coalesce(updated_date, '') DESC, path LIMIT ?",
            (*args, NOTE_SECTION_NOTES)).fetchall()
    except sqlite3.OperationalError:
        return []
    return [r["path"] for r in rows if r["path"]]


def _section_match_score(question_norm: str, name: str) -> float:
    """问题与节名的匹配度。只认三种硬关系，2-gram 部分重叠一律不收（误命中代价太高）。"""
    n = re.sub(r"[\s\W_]+", "", name or "")
    if not n or len(n) < 2 or len(n) > NOTE_SECTION_MAX_CHARS:
        return 0.0
    if not question_norm:
        return 0.0
    if n in question_norm:
        return 2.0 + min(len(n), 6) / 10   # 「问题里有这个节名」：最硬
    if len(question_norm) >= 2 and question_norm in n:
        return 1.5                          # 问题比节名短（「配置」对上「配置与调试」）
    if len(question_norm) >= 2:
        qg = {question_norm[i:i + 2] for i in range(len(question_norm) - 1)}
        ng = {n[i:i + 2] for i in range(len(n) - 1)}
        if qg and qg <= ng:
            return 1.0                      # 问题的每个两字词都在节名里（「排查」→「排查步骤」）
    return 0.0


def _note_section_rows(conn, question: str, scope: dict) -> tuple[list[dict], list[str]]:
    """按笔记小节名定位：把范围笔记的标题层级当目录，命中就取整节。

    手册那套「章节 → 页码范围」在笔记上不存在（catalog 要求 manual_id 非空，
    toc_index 也要手册；笔记 2005 块虽全带 title_path，一条都进不去）。
    所以这里直接在范围内现算一张小目录：一篇笔记通常 6~15 块、2~4 个小节，成本可忽略。

    返回 (块列表, 命中的「笔记 / 小节」)。块上带 note_title_hit + note_section_hit，
    这样配额、`_weak_hit`、库外清噪、联网闸全部按「这一节就是答案」处理。
    """
    q = re.sub(r"[\s\W_]+", "", question or "")
    if len(q) < 2:
        return [], []
    paths = _note_scope_paths(conn, scope)
    if not paths:
        return [], []
    placeholders = ",".join("?" * len(paths))
    try:
        rows = conn.execute(
            "SELECT c.id, c.note_path, c.title_path, c.content, c.source_type,"
            " c.manual_id, c.page, c.seq FROM chunk c"
            f" WHERE c.note_path IN ({placeholders}) AND c.status='ready'"
            " ORDER BY c.seq", tuple(paths)).fetchall()
    except sqlite3.OperationalError:
        return [], []
    if not rows:
        return [], []

    # 每个块登记到它的每一级上级标题下（路径第 0 段是笔记标题，从第 1 段起算小节）
    sections: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        d = dict(r)
        segs = [s.strip() for s in (d.get("title_path") or "").split(" / ") if s.strip()]
        for seg in segs[1:]:
            sections.setdefault((d["note_path"], seg), []).append(d)
    if not sections:
        return [], []

    scored: list[tuple[float, int, str, str]] = []
    for (path, name), blocks in sections.items():
        s = _section_match_score(q, name)
        if s > 0:
            scored.append((s, len(blocks), path, name))
    if not scored:
        return [], []
    # 分高的先取；同分取块多的（概括性小节通常更完整）
    scored.sort(key=lambda x: (-x[0], -x[1], x[3]))
    picked: list[tuple[str, str]] = []
    for _, _, path, name in scored:
        if (path, name) in picked:
            continue
        picked.append((path, name))
        if len(picked) >= NOTE_SECTION_MAX:
            break

    out: list[dict] = []
    seen: set[int] = set()
    for path, name in sorted(picked, key=lambda pn: -len(sections[pn])):
        for d in sections[(path, name)]:
            if d["id"] in seen:
                continue
            seen.add(d["id"])
            d["note_title_hit"] = True
            d["note_section_hit"] = True
            d["note_section"] = name
            out.append(d)
    if not out:
        return [], []
    return _enrich(conn, out), [f"{p} / {n}" for p, n in picked]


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


_SECTION_SEP = " / "
_NUM_HEAD_RE = re.compile(r"^\s*(\d+(?:[.．]\d+)*)")


def _title_depth(path: str) -> int | None:
    """标题末段的编号层级：`2.1.17 HOME` → 3；`Table 4-2. Homing Methods` → None。"""
    last = (path or "").split(_SECTION_SEP)[-1].strip()
    m = _NUM_HEAD_RE.match(last)
    if not m:
        return None
    return len(re.split(r"[.．]", m.group(1)))


def _section_expand(conn, chunks: list[dict], max_extra: int | None = None,
                    max_chars: int = TOPICAL_MAX_CHARS) -> list[dict]:
    """按「节」回填：命中块之后同一节的连续块一并给模型，直到下一节标题开始。

    为什么需要（2026-12-06 实测）：问「ACS 回零」，命中块标题是
    `0 (default) - only one limit is detected / Table 4-2. Homing Methods`，
    `_is_entry_title()` 把它当章节级/表名 → `_expand_siblings` 一块都没补，
    于是 2.1.17 HOME 的 Syntax / Arguments / Example 全在 prompt 外面，
    模型手里只剩一张方法表，只能写出两三段。

    为什么用 seq 而不是标题前缀：PDF 解析出的 title_path 不可靠（`MFBDIR` 的取值表
    被写成 `1.0.6 / Drive status`），按前缀 LIKE 要么漏、要么把整章几百块捞进来。
    这里沿 seq 向后走，遇到「同级或更浅的新编号标题」即停，再叠页码/块数/字数上限。
    """
    if not chunks:
        return chunks
    extra_max = TOPICAL_MAX_EXTRA if max_extra is None else max_extra
    ids = {c["id"] for c in chunks}
    out: list[dict] = []
    extra = 0
    added_chars = 0
    for c in chunks:
        out.append(c)
        if extra >= extra_max or added_chars >= max_chars:
            continue
        if c.get("source_type") != "manual" or not c.get("manual_id"):
            continue
        try:
            rows = conn.execute(
                "SELECT id, note_path, title_path, content, source_type, manual_id, page, seq"
                " FROM chunk WHERE manual_id=? AND seq > (SELECT seq FROM chunk WHERE id=?)"
                " ORDER BY seq LIMIT ?",
                (c["manual_id"], c["id"], extra_max * 3),
            ).fetchall()
        except Exception as e:  # noqa: BLE001 —— 回填失败不影响主结果
            logger.warning("按节回填失败：%s", str(e)[:120])
            continue
        anchor_title = (c.get("title_path") or "").split(_SECTION_SEP)[-1].strip()
        anchor_depth = _title_depth(c.get("title_path") or "")
        if anchor_depth == 1:
            continue   # 章级标题下面是几十条互不相关的词条，按 seq 走只会补进噪声
        page = c.get("page")
        for r in rows:
            if extra >= extra_max or added_chars >= max_chars:
                break
            nxt = dict(r)
            if nxt["id"] in ids or is_toc_only(nxt):
                continue
            nxt_page = nxt.get("page")
            if page and nxt_page and not 0 <= (nxt_page - page) <= 1:
                break      # 跨两页以上：已经是别的内容
            title = (nxt.get("title_path") or "").split(_SECTION_SEP)[-1].strip()
            if title and title != anchor_title:
                depth = _title_depth(nxt.get("title_path") or "")
                if anchor_depth is None:
                    # 锚点是表名/无编号（`Table 4-2. Homing Methods`）：遇到任何新的编号标题
                    # 都算下一节。实测放宽成「depth ≤2」时，Table 4-2 后面会把 2.1.18 IMM
                    # 整条命令补进来（与回零毫无关系）。
                    if depth is not None:
                        break
                elif depth is not None and depth <= anchor_depth:
                    break  # 新的同级/更浅标题：本节结束
            text = nxt.get("content") or ""
            if len(text) < 30:
                continue   # 页眉页脚、表格线残渣
            # 继承展示字段（直查出来的行没走 _enrich），否则 prompt 里会退化成「手册《4》」
            nxt["manual_name"] = c.get("manual_name")
            nxt["manual_brand"] = c.get("manual_brand")
            nxt["customer"], nxt["project"] = c.get("customer"), c.get("project")
            nxt["section_backfill"] = True
            ids.add(nxt["id"])
            out.append(nxt)
            extra += 1
            added_chars += len(text)
    if extra:
        logger.info("按节回填：补进 %d 块（%d 字）", extra, added_chars)
    return out


def _scope_manuals(conn, scope: dict) -> list[int] | None:
    """范围里能落到哪些手册（页级索引只服务手册，笔记没有页码）。None = 不限。"""
    mid = scope.get("manualId")
    if mid:
        try:
            return [int(mid)]
        except (TypeError, ValueError):
            pass
    if (scope.get("mode") or "") == "brand":
        brands = scope.get("brands") or []
        if not brands:
            return None
        include_unclassified = bool(scope.get("include_unclassified"))
        sql = "SELECT id FROM manual WHERE brand IN (%s)" % ",".join("?" * len(brands))
        if include_unclassified:
            # 讲义一起纳入：它们是有品牌的通用教材，不是“未分类残留”
            sql += " OR brand IS NULL OR " + LECTURE_SQL
        rows = conn.execute(sql, list(brands)).fetchall()
        return [r[0] for r in rows] or None
    return None


def _page_backfill(conn, chunks: list[dict], question: str, scope: dict,
                   groups: list[list[str]] | None = None) -> list[dict]:
    """页级回填：术语定位到页 → 把整页补进资料。

    与 `_section_expand` 的分工：那个沿 seq 往后拼**块**（不知道整页长什么样），
    这个按 `manual_page` 给**整页**（表格、代码段完整），并且能命中精排盲区——
    实测「ACS 回零」对【2-6】回零讲义 p2 精排只有 0.003，而页索引按「Homing」标题
    直接把它排到第一。
    """
    if not chunks and not groups:
        return []
    terms = page_index.terms_of(question, [t for g in (groups or []) for t in g])
    if not terms:
        return []

    # 只在「本次召回涉及的手册 + 范围手册」里补页：页回填的职责是补完整被切碎的
    # 表/代码，不是替检索决定该看哪家品牌。不这么限的话，全库问「回零方式」时
    # ZBasic 的 DATUM 三页会挤进来（它标题里有「回零」，term_score 还比 ACS 讲义高）。
    # 非命中手册要求「标题命中」才收：ACSPL 的 `2.2.2 Homing Method 2` 该进，
    # 只是正文顺带提 homing 的 p75 不该进。
    anchor = []
    for c in chunks:
        mid = c.get("manual_id")
        if mid and mid not in anchor:
            anchor.append(mid)
    anchor_set = set(anchor)
    scope_ids = _scope_manuals(conn, scope)
    ids = scope_ids or anchor
    if not ids:
        return []
    hits = page_index.lookup(conn, terms, manual_ids=ids[:40], limit=12)
    if not hits:
        return []

    covered = {(c.get("manual_id"), c.get("page")) for c in chunks if c.get("manual_id")}
    out: list[dict] = []
    used = 0
    per_manual: dict[int, int] = {}
    for h in hits:
        if h["term_score"] < PAGE_BACKFILL_MIN_SCORE:
            continue
        if h["manual_id"] not in anchor_set and not h["title_hit"]:
            continue
        key = (h["manual_id"], h["page"])
        if key in covered or not h["content"].strip():
            continue
        if per_manual.get(h["manual_id"], 0) >= PAGE_BACKFILL_PER_MANUAL:
            continue
        raw = h["content"].strip()
        text = raw[:PAGE_BACKFILL_PAGE_CHARS] if PAGE_BACKFILL_PAGE_CHARS else raw
        if used + len(text) > PAGE_BACKFILL_CHARS:
            continue
        out.append({
            "id": -int(h["manual_id"] * 10000 + h["page"]),
            "source_type": "manual",
            "manual_id": h["manual_id"],
            "manual_name": h["manual_name"],
            "note_path": None,
            "title_path": h["title"] or "",
            "page": h["page"],
            "content": text,
            "rerank_score": None,
            "page_hit": True,
            "page_term_score": h["term_score"],
        })
        covered.add(key)
        per_manual[h["manual_id"]] = per_manual.get(h["manual_id"], 0) + 1
        used += len(text)
        if len(out) >= PAGE_BACKFILL_MAX:
            break
    if out:
        logger.info("页级回填：补进 %d 页（%d 字）", len(out), used)
    return out


EXAMPLE_MAX_PAGES = 2          # 示例补齐最多补几页
EXAMPLE_MAX_CHARS = 4500       # 示例补齐总字数上限（示例页大多 1~2k 字）


def _example_rows(conn, question: str, chunks: list[dict],
                  groups: list[list[str]] | None = None) -> list[dict]:
    """示例补齐：资料里一个示例都没有时，从**同一本手册**里捞含 Example 的那一页。

    为什么单开一路（2026-12-07，用户要求「库里有示例就要给出来」）：
    手册的示例块几乎都排在一节末尾——`2.1.17 HOME` 的示例就在 p75 最后 105 字里。
    这类位置最容易被两种切法丢掉：块按 900 字切、取页按 2000 字截。截断问题已在
    `pages_of` / `PAGE_BACKFILL_PAGE_CHARS` 里改成整页；这一路兜的是「示例页压根没被
    召回」（问「限位怎么接」时 p77/p78 那几页 LIMIT 示例就没进候选）。

    三个约束防止变成噪声源：
    1. 只在现有资料**完全没有** Example 时触发；
    2. 只在已命中手册内找（不跨品牌）；
    3. 页内必须出现问题里的术语（至少 2 个，术语只取 ASCII 词，中文匹配不了英文手册）。
    """
    if not chunks:
        return []
    if any("example" in (c.get("content") or "").lower() for c in chunks):
        return []                       # 已有示例，这一路没有增量
    terms = page_index.terms_of(question, [t for g in (groups or []) for t in g])
    terms = [t for t in terms
             if re.fullmatch(r"[A-Za-z][A-Za-z0-9_.#/+\-]{2,}", t or "")][:3]
    # 品牌词不算「页内必须出现」：XSEG 的示例页上压根不会写 ACS，
    # 要求 `ACS` + `XSEG` 同时出现等于把整本讲义筛掉（实测 0 条）。
    try:
        brand_words = {b.upper() for b in branding.brands_in_text(question)}
    except Exception:  # noqa: BLE001
        brand_words = set()
    terms = [t for t in terms if t.upper() not in brand_words]
    if not terms:
        return []
    ids: list[int] = []
    for c in chunks:
        mid = c.get("manual_id")
        if mid and mid not in ids:
            ids.append(mid)
    if not ids:
        return []
    covered = {(c.get("manual_id"), c.get("page")) for c in chunks if c.get("manual_id")}
    marks = ",".join("?" * len(ids))
    ors = " OR ".join("lower(p.content) LIKE ?" for _ in terms)
    try:
        rows = conn.execute(
            "SELECT p.manual_id, p.page, p.title, p.content, m.name FROM manual_page p"
            " LEFT JOIN manual m ON m.id = p.manual_id"
            f" WHERE p.manual_id IN ({marks}) AND lower(p.content) LIKE '%example%'"
            f" AND ({ors})",
            list(ids) + [f"%{t.lower()}%" for t in terms],
        ).fetchall()
    except Exception as e:  # noqa: BLE001 —— 补示例失败不能阻断检索
        logger.warning("示例补齐查询失败（跳过）：%s", str(e)[:120])
        return []
    scored: list[tuple[int, int, object]] = []
    owned = {t.upper() for t in terms}
    # 已命中页的位置：示例页离它近，才更可能是「这一节的示例」，而不是别的章节在举例。
    hit_pages: dict[int, list[int]] = {}
    for c in chunks:
        mid, pg = c.get("manual_id"), c.get("page")
        if mid and pg:
            hit_pages.setdefault(int(mid), []).append(int(pg))
    for r in rows:
        if (int(r["manual_id"]), int(r["page"])) in covered:
            continue
        low = (r["content"] or "").lower()
        hit = sum(1 for t in terms if t.lower() in low)
        if hit < min(2, len(terms)):
            continue
        # 标题里出现了「别的命令名」就跳过：`2.1.19 KILL/KILLALL` 那页也有 Example
        # 和 limit 字样，但它的示例讲的是 KILL，补进来只会让模型答偏。
        caps = re.findall(r"(?<![A-Za-z])[A-Z][A-Z0-9_]{2,}(?![A-Za-z])", r["title"] or "")
        if any(c not in owned for c in caps):
            continue
        title_low = (r["title"] or "").lower()
        if "revision" in title_low or "history" in title_low:
            continue        # 修订历史整页都是「xxx example」这种变更记录，不是示例
        title_hit = sum(1 for t in terms if t.lower() in title_low)
        near = any(abs(int(r["page"]) - q) <= 5
                   for q in hit_pages.get(int(r["manual_id"]), []))
        if not title_hit and not near:
            continue        # 既不沾标题、也不挨着已命中页：基本是别处在举例
        scored.append((title_hit, hit, r))
    # 标题命中的优先（「7.4 Home Switch」这种就是本节示例），再看正文命中数
    scored.sort(key=lambda x: (-x[0], -x[1], int(x[2]["page"])))
    out: list[dict] = []
    used = 0
    for _th, _hit_n, r in scored:
        if len(out) >= EXAMPLE_MAX_PAGES:
            break
        text = (r["content"] or "").strip()
        if not text or toc_index._toc_like(text):  # noqa: SLF001
            continue
        if used + len(text) > EXAMPLE_MAX_CHARS:
            continue
        mid, pg = int(r["manual_id"]), int(r["page"])
        out.append({
            "id": -int(mid * 10000 + pg),
            "source_type": "manual",
            "manual_id": mid,
            "manual_name": r["name"] or "",
            # 手册片段没有笔记路径，但与页级回填/目录补页保持一致必须给键：
            # 2026-12-15 缺这个键时 _insert_citations 下标取值 KeyError，
            # 把已生成好的正文连带兜底成「生成失败（model_error）：内部错误」。
            "note_path": None,
            "page": pg,
            "title_path": (r["title"] or "") + "（含示例）",
            "content": text,
            "example_hit": True,
        })
        used += len(text)
    if out:
        logger.info("示例补齐：补进 %d 页（%d 字）", len(out), used)
    return out


def _toc_rows(conn, sections: list[dict], pred=None) -> list[dict]:
    """目录路取页（L3 → L4）：命中章节的起始页，整页作为候选。

    为什么给整页而不是「该节的块」：目录只负责定位（这一节从第几页起），
    答案往往是这页上的一张表、一段代码或一条命令示例——块是 900 字切的，
    取块就退回到老的碎块问题。整页有字数封顶（TOC_MAX_CHARS）兜住。

    每节取几页**按页密度自适应**（2026-12-07）：培训讲义一页只有 200 字左右
    （【2-6】回零 19 页共 4122 字），固定 2 页会把「八种方式」这一节砍掉一半；
    手册一页 1300 字，取 2 页已经够。按 1100 字/节折算，夹在 2~6 页之间。
    """
    out: list[dict] = []
    used = 0
    density: dict[int, int] = {}
    for sec in sections:
        mid = int(sec.get("manual_id") or 0)
        if mid not in density:
            try:
                row = conn.execute(
                    "SELECT avg(length(content)) a FROM manual_page WHERE manual_id=?",
                    (mid,),
                ).fetchone()
                density[mid] = int(row["a"] or 0) if row else 0
            except Exception:  # noqa: BLE001
                density[mid] = 0

    # 薄讲义整本给（2026-12-07）：培训 PPT 一页只有 200 字上下，一本 24 页总共四千字，
    # 但目录里被拆成八个一级节（八种回零方式各一节）。按节只能挑到 2~3 节，
    # 而答案恰恰要「八种方式并列 + 各自代码」。整本拼成一条，既省名额又不漏节。
    whole: dict[int, dict] = {}
    for sec in sections:
        mid = int(sec.get("manual_id") or 0)
        if not (0 < density.get(mid, 0) < 420) or mid in whole:
            continue
        try:
            rows = conn.execute(
                "SELECT page, title, content FROM manual_page WHERE manual_id=?"
                " AND page > 1 ORDER BY page",
                (mid,),
            ).fetchall()
        except Exception:  # noqa: BLE001
            continue
        parts: list[str] = []
        pages_used: list[int] = []
        acc = 0
        for r in rows:
            body = (r["content"] or "").strip()
            if not body or toc_index._toc_like(body):  # noqa: SLF001
                continue            # 封面/目录页不算正文
            if acc + len(body) > TOC_WHOLE_CHARS:
                break
            parts.append(f"【p{r['page']}】{body}")
            pages_used.append(int(r["page"]))
            acc += len(body)
        text = "\n".join(parts).strip()
        if len(text) < 400:
            continue
        name = sec.get("manual_name") or ""
        item = {
            "id": -int(3_000_000_000 + mid),
            "note_path": None,
            "source_type": "manual",
            "manual_id": mid,
            "manual_brand": sec.get("brand") or "",
            "manual_name": name,
            "title_path": f"{name}（整本讲义 p{rows[0]['page'] if rows else 2}-{rows[-1]['page'] if rows else 0}）",
            "page": int(pages_used[0]) if pages_used else 2,
            "content": text,
            "toc_hit": True,
            "page_hit": True,
            "toc_score": float(sec.get("score") or 0),
            "rerank_text": text[:700],
            "catalog_hit": True,
            "catalog_section": 200 + len(whole),
            "rerank_score": None,
        }
        if pred is not None and not pred(item):
            continue
        whole[mid] = item
        out.append(item)
        used += len(text)

    for idx, sec in enumerate(sections):
        mid = int(sec.get("manual_id") or 0)
        if mid in whole:
            continue            # 这本讲义已经整本给了，不再按节重复取页
        avg = density.get(mid) or 1300
        span = max(1, int(sec.get("page_end") or 0) - int(sec.get("page") or 0) + 1)
        n_pages = min(span, max(2, min(6, -(-1100 // max(120, avg)))))
        try:
            pages = toc_index.pages_of(conn, sec, max_pages=n_pages)
        except Exception:  # noqa: BLE001
            continue
        for p in pages:
            text = p["content"]
            if out and used + len(text) > TOC_MAX_CHARS:
                break
            item = {
                # 负数 id：这些页不是 chunk 表里的行，引用落库时按 NULL 处理。
                # 前缀 2e9 与页级回填（1e4 量级）隔开，避免两条路撞同一个合成 id。
                "id": -int(2_000_000_000 + sec["manual_id"] * 10000 + p["page"]),
                "note_path": None,
                "source_type": "manual",
                "manual_id": sec["manual_id"],
                "manual_brand": sec.get("brand") or "",
                "manual_name": p["manual_name"] or sec.get("manual_name") or "",
                "title_path": sec["title"],
                "page": p["page"],
                "content": text,
                "toc_hit": True,
                "page_hit": True,
                # 目录节的匹配分：收尾时用它判断「这页该不该留」——标题硬命中（≥1.5）
                # 的整页即使精排分低也是答案本身，不能按精排分丢（见 _slim_toc）。
                "toc_score": float(sec.get("score") or 0),
                # 精排只看页首：整页 2000 字里大半是邻节内容，会被 reranker 压到 0.00x。
                "rerank_text": text[:700],
                # 复用目录映射的两条通道（配额豁免 / 前置），但用 100+ 偏移把
                # 「toc 第 0 节」和「catalog 第 0 节」分开，前置时各占各的名额。
                "catalog_hit": True,
                "catalog_section": 100 + idx,
                "rerank_score": None,
            }
            if pred is not None and not pred(item):
                continue
            out.append(item)
            used += len(text)
    if out:
        logger.info("目录路：%s → %d 页（%d 字）",
                    [s["title"][:32] for s in sections], len(out), used)
    return out


def _slim_toc(chunks: list[dict]) -> list[dict]:
    """收拾目录路的整页块：同页去重 + 丢掉精排明显不认的整页。

    两个坑（2026-12-07 实测）：
    1. 整页覆盖了该页所有块，原块的正文能在这页里原样找到 → 白占一个名额，
       模型还会把同一段讲两遍（「Home to Limit Switch and」p18 就是这样出现两次）；
    2. 目录匹配按标题字面，可能选中「3.4 Commutation Variables」这种泛章节，
       整页 1300 字精排只有 0.083 —— 留下它只会稀释真正命中的那节。
    """
    toc_text = {(c.get("manual_id"), c.get("page")): (c.get("content") or "")
                for c in chunks if c.get("toc_hit")}
    # 「整本讲义」那一块（3e9 前缀）已经把该手册的每一页都拼进去了：同手册的
    # 碎块和单页再留着只会让模型把同一段讲两遍，还白占名额。
    whole_manuals = {
        c.get("manual_id") for c in chunks
        if c.get("toc_hit") and int(c.get("id") or 0) <= -3_000_000_000
    }
    out: list[dict] = []
    for c in chunks:
        if not c.get("toc_hit") and c.get("manual_id") in whole_manuals:
            continue
        if c.get("toc_hit"):
            rs = c.get("rerank_score")
            # 只删「又长又低分」的整页：泛章节（3.4 Commutation Variables，1300 字 / 0.083）
            # 该删；接线图那种短页（Home to Limit Switch，131 字）精排天然低分但正是答案。
            # 但「标题硬命中」的整页（toc_score ≥1.5，如 §2.1.17 HOME）不受精排分影响：
            # 整页越长精排越吃亏，按分数丢掉的恰恰是参数表、代码示例所在的那几页。
            if (len(chunks) > 1 and rs is not None and float(rs) < 0.15
                    and len(c.get("content") or "") > 600
                    and float(c.get("toc_score") or 0) < 1.5):
                continue
            out.append(c)
            continue
        whole = toc_text.get((c.get("manual_id"), c.get("page")))
        if whole:
            body = (c.get("content") or "").strip()
            if body and body[:120] in whole:
                continue        # 这一页已经整页给了，块不必再占位
        out.append(c)
    return out


def _rescue_toc(chunks: list[dict], pool: list[dict], limit: int = 3) -> list[dict]:
    """把「标题硬命中」的整页补回结果，插在最前面。

    为什么必须补（2026-12-07 实测）：跨语言精排天然给整页打低分——中文问句 ×
    英文整页 2000 字，`§2.6.3 MASTER` 只有 0.05，而 p130 那个 12 字的碎片块
    「1 - Master >」（其实是 SPICFG 的 Mode 取值）能拿 0.82。名额分配按精排分走，
    整页第一个出局，只剩碎片块进 prompt，模型只能答「只检索到标题，无法展开」。
    toc_score ≥1.5 表示标题按字面硬命中了这一节（见 toc_index.lookup 的 bare_hit），
    它是比精排更强的「这一节就是答案」的证据，不受精排分裁剪。

    但「不受精排裁剪」只对**精排也认为相关**的整页成立（2026-12-08 修）：目录分只证明
    「标题像」，证明不了「这一页有答案」。实测 q26「Buffer 程序如何执行」，目录路挑出
    m89「程序执行」(目录 7.89 / 精排 0.0002)、m89「BuffPos」两页——三页精排都在 0.01 以下，
    却整批插到 0.809 的正文块前面，Top1 变成一页精排判「无关」的内容；同一个问题里
    真正标题就对上的 m106「Buffer程序如何开始执行？」被挤到第 7。
    所以按 `RESCUE_MIN_RERANK` 分两档：达标的照旧插最前；不达标的只留 1 页垫在末尾
    （保住召回@10，不让它抢排序）。阈值取 0.05 而不是更高——跨语言整页本来就落在
    0.05~0.2（docstring 上面那个 `§2.6.3 MASTER` 正是 0.05），门槛抬高会把这条路废掉。
    """
    have = {c.get("id") for c in chunks}
    cands = [
        c for c in pool
        if c.get("id") not in have and c.get("toc_hit")
        and float(c.get("toc_score") or 0) >= 1.5 and len(c.get("content") or "") >= 300
    ]
    # 按目录匹配分挑，不按精排分：这一路的意义就是绕开精排对整页的低估。
    cands.sort(key=lambda c: -float(c.get("toc_score") or 0))

    def _rerank_ok(c: dict) -> bool:
        s = c.get("rerank_score")
        return s is None or float(s) >= RESCUE_MIN_RERANK

    strong = [c for c in cands if _rerank_ok(c)][:limit]
    weak = [c for c in cands if not _rerank_ok(c)][:1]
    if not strong and not weak:
        return chunks
    # 客户名命中的笔记块仍排最前：用户问的是「这家客户上次什么情况」，
    # 手册章节页是补充材料，不该把它挤到笔记前面去。
    head = [c for c in chunks if c.get("note_title_hit")]
    tail = [c for c in chunks if not c.get("note_title_hit")]
    return head + strong + tail + weak


def _brand_term_missing(conn, question: str, chunks: list[dict],
                        brands: list[str] | None = None) -> bool:
    """品牌范围内，问题的“具体术语”在已打标片段里完全没出现，但未分类手册里有。

    为什么需要（2026-12-08 实测）：仅用 _weak_hit 的覆盖率闸，品牌手册里的泛词
    （“配置/设置/说明”）会把覆盖率撑上去，于是“Agito PEG 配置”这种问题被判成
    “有命中”，永远不触发未分类回退；而 PEG 实际只写在 brand=NULL 的讲义里。
    这里只认 _literal_term 抽出的具体术语（飞拍/回零/PEG…），泛词不算；且要求
    未分类手册里真的能搜到该术语，避免为了回退而回退。

    `brands`（2026-12-09 修）：只算「回退才会新纳入的手册」。讲义打上 ACS 品牌之后，
    这个探测还在 `brand IS NULL OR 讲义` 里找——而那些讲义本来就在 ACS 的范围里，
    找到了也说明不了「范围外有答案」。实测「ACS 回零方式有哪些」每问必回退一次，
    两轮各 14 条、结果一模一样，白多跑一整轮检索（8~10s，冷启动时更久）。
    """
    term = _literal_term(question)
    if not term:
        return False
    low = term.lower()
    blob = " ".join(
        f"{c.get('content') or ''} {c.get('title_path') or ''}" for c in chunks
    ).lower()
    if low in blob:
        return False
    expr = textutil.phrase_expr(term)
    if not expr:
        return False
    sql = ("SELECT 1 FROM chunk_fts f JOIN chunk c ON c.id=f.chunk_id"
           " JOIN manual m ON m.id=c.manual_id"
           " WHERE (m.brand IS NULL OR m." + LECTURE_SQL + ")")
    args: list = []
    if brands:
        # 已经被当前品牌范围覆盖的手册要排除：它们在回退里不会带来新内容
        sql += " AND (m.brand IS NULL OR m.brand NOT IN (%s))" % ",".join("?" * len(brands))
        args.extend(brands)
    sql += " AND chunk_fts MATCH ? LIMIT 1"
    args.append(expr)
    try:
        row = conn.execute(sql, args).fetchone()
    except Exception:  # noqa: BLE001 —— 探测失败按“不回退”处理
        return False
    return row is not None


def _maybe_brand_fallback(conn, question: str, scope: dict, result: dict, *,
                          top_k, min_similarity, rerank, history_hint) -> dict:
    """品牌范围零/弱命中时，自动把 brand=NULL 的未分类手册纳入一次（P0-4）。

    为什么只在这种情况下回退：品牌范围默认要保证精度，直接全量纳入未分类手册会把
    通用资料/别的品牌内容混进 ACS/高创的答案；只有已打标手册给不出像样证据时，
    才值得用“含未分类”换召回。回退只做一次，用 include_unclassified 标记防止递归。
    """
    if scope.get("mode") != "brand" or scope.get("include_unclassified"):
        result.setdefault("brand_fallback", False)
        return result
    brands = scope.get("brands") or []
    if not brands:
        result.setdefault("brand_fallback", False)
        return result
    chunks = result.get("chunks") or []
    # 客户/项目名命中的笔记是“这整篇就是答案”，不因品牌范围回退去掺手册
    if any(c.get("note_title_hit") for c in chunks):
        result.setdefault("brand_fallback", False)
        return result
    # 已有像样证据就不回退：回退的代价是精度，不是默认行为。
    # 例外：证据只是“泛词覆盖”，问题的具体术语只存在于未分类手册里（见 _brand_term_missing）。
    # 触发原因要一起记（trace）：回退会多跑一整轮检索，事后必须能看出是哪一档判据放行的——
    # 实测「回零方式有哪些」两轮各取 16 条、结果一模一样，白花一倍时间。
    weak = bool(chunks) and _weak_hit(chunks, result, question)
    if chunks and not weak and not _brand_term_missing(conn, question, chunks, brands):
        result.setdefault("brand_fallback", False)
        return result
    fb_reason = "empty_chunks" if not chunks else ("weak_hit" if weak else "term_missing")
    try:
        has_unclassified = conn.execute(
            "SELECT 1 FROM manual WHERE brand IS NULL OR " + LECTURE_SQL + " LIMIT 1"
        ).fetchone() is not None
    except Exception:  # noqa: BLE001 —— 表缺失/锁冲突时保守不回退
        has_unclassified = False
    if not has_unclassified:
        result.setdefault("brand_fallback", False)
        return result

    new_scope = dict(scope, include_unclassified=True)
    try:
        fb = retrieve(conn, question, new_scope, top_k=top_k,
                      min_similarity=min_similarity, rerank=rerank,
                      history_hint=history_hint)
    except Exception as e:  # noqa: BLE001 —— 回退失败保留原结果，不阻断问答
        logger.warning("品牌未分类回退失败（保留原结果）：%s", str(e)[:160])
        result.setdefault("brand_fallback", False)
        return result
    if not fb.get("chunks"):
        result.setdefault("brand_fallback", False)
        return result
    fb["brand_fallback"] = True
    # 回退把第一轮的轨迹一起带上：回退本身就说明「第一轮漏了什么」，
    # 只看回退那轮的话，事后会以为一开始就把讲义算进来了。
    if isinstance(fb.get("trace"), dict):
        fb["trace"]["brand_fallback"] = {"triggered": True, "reason": fb_reason,
                                        "before_chunks": len(chunks),
                                        "after_chunks": len(fb["chunks"]),
                                        "first_round": result.get("trace")}
    logger.info("品牌范围回退：纳入未分类手册后命中 %d 条（原 %d 条）",
                len(fb["chunks"]), len(chunks))
    return fb


_EMPTY_XQ = {"terms": [], "queries": [], "vec_text": "", "source": "", "glossary_hit": False}
_EMPTY_CQ = {"sections": [], "source": "", "candidates": 0}


def _expand_and_catalog_parallel(conn_factory, search_q: str, scope: dict, *,
                                 allow_llm_expand: bool = True,
                                 allow_llm_catalog: bool = True) -> tuple[dict, dict]:
    """并行跑「术语表未命中时的 LLM 扩展」与「目录映射选章节」。

    这两处各要 2~4s（query_expand 的 LLM 兜底、catalog 的选章节），串行时一轮检索
    光这两步就要 4~8s。它们互不依赖：目录映射用的是原始问题（不带扩展词），只是
    都在水落石出之后才决定要做——并行把等待压成较长的那一次。

    只在调用方传了 conn_factory 时才进这里（真实问答链路）；评测脚本 / 单测传单连接，
    保持串行，行为与基线完全一致。两个线程各开一条独立连接：sqlite3 虽允许
    check_same_thread=False 跨线程共用连接，但并发访问仍会被内部锁串行，隔离更干净。

    任一分支连库失败（Windows 下偶见文件锁）就整体退回串行：宁慢不炸。
    """
    from concurrent.futures import ThreadPoolExecutor

    def _run(fn):
        try:
            c = conn_factory()
        except Exception as e:  # noqa: BLE001 —— 连库失败：让调用方退回串行
            logger.warning("并行预取连库失败（退回串行）：%s", str(e)[:160])
            return None
        try:
            return fn(c)
        except Exception as e:  # noqa: BLE001 —— 与串行分支一致：单路失败只降级该路
            logger.warning("并行预取失败（按该路无结果继续）：%s", str(e)[:160])
            return None
        finally:
            c.close()

    def _expand(c):
        return query_expand.expand(c, search_q, allow_llm=allow_llm_expand)

    def _catalog(c):
        return catalog.select(c, search_q, scope, allow_llm=allow_llm_catalog)

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="rag-pre") as pool:
        fx = pool.submit(_run, _expand)
        fc = pool.submit(_run, _catalog)
        xq, cq = fx.result(), fc.result()
    if xq is None:
        return None, None            # 扩展拿不到 ⇒ 退回串行（catalog 也一起重算）
    return xq, (cq if cq is not None else _EMPTY_CQ)


def retrieve(conn, question: str, scope: dict, top_k: int | None = None,
             min_similarity: float | None = None, rerank: dict | None = None,
             history_hint: str | None = None, conn_factory=None) -> dict:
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
    不需要重建索引；该路恒开，不提供关闭开关。
    """
    # 阶段打点（trace v1）：调检索时最先要回答的两个问题是「时间花在哪」和
    # 「这一路给了几个候选、几个落在范围内」。以前只能临时打桩改代码去抓，
    # 现在固定写进 rag_retrieval_log.trace_json，事后直接查库。
    t_start = time.perf_counter()

    def _elapsed(t0: float) -> int:
        return int((time.perf_counter() - t0) * 1000)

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
    # 已归档手册（下架的旧手册、导入残片）不参与任何范围的问答：见 _exclude_archived
    pred = _exclude_archived(conn, _scope_predicate(conn, scope))
    # 省略式追问（「详细介绍下 ACS 的」「增量式介绍下」）本身立不住主题：把上一轮提问
    # 拼回来再检索。本轮自己带命令名（`PEG_I`）时不拼——用户明确换了对象，以本轮为准。
    search_q = question
    qualifier = ""
    if history_hint and not _resolve_command_terms(conn, question) \
            and _needs_history_topic(question):
        search_q = f"{history_hint.strip()} {question.strip()}"
        qualifier = _qualifier(question)
        logger.info("省略式追问，继承上一轮主题：%r → %r", question, search_q)
    # 售后笔记的表头同义词（2026-12-09）：用户照着自己写的表头问「问题描述」，
    # 而笔记小节名是「现象」；「解决」对应的是「排查步骤」。表头是用户自己的叫法，
    # 库里存的是另一个词，字面查必 0 命中（笔记小节路只在「当前笔记/项目」范围里现算，
    # 全库问「问题描述」时没有任何一路能撞上）。这里只做**追加**、不改原句：
    # 原词命中什么照旧，同义词多给一次机会。
    alias = _header_alias(question)
    if alias:
        search_q = f"{search_q} {alias}"
        logger.info("表头同义词：%r → 追加 %r", question, alias)
    focus = _focus_query(search_q, conn)   # 检索用查询：命令名优先，剥掉「怎么用」这类指令文字
    # 精排查询保留限定语：「peg」→「peg 增量式」。只拿 `peg` 去精排时，任何含 PEG 的段落
    # 分数都很高，5.7.2.3 EnablePEG（C# 结构函数）会压过 2.4.5 PEG_I（增量 PEG 参数）——
    # 实测 `peg` 精排 p908 得 0.94、p110 只有 0.80 落榜；带上限定语后 p110 与笔记 PEG_I 一起进前 3。
    rerank_q = _rerank_query(search_q, focus, qualifier)

    # 跨语言扩展（2026-12-02）：中文概念 → 英文术语。
    # 手册是英文 PDF、索引里没有中文对照，`回零方式` 的 bigram 在英文正文里 0 命中
    # （实测 ACS 手册前 60 条 0 条），只剩向量一路，答案常常落在章节概览块上。
    # 把概念翻成 homing / E_TYPE 后 FTS 立刻能命中词条本体，且不需要重建索引。
    # 客户名/项目名问句不走 LLM 兜底（2026-12-09）：「科瑞」「安图」是要在 note_file 元数据里
    # 查的名字，翻成英文毫无意义，实测单题白等 17.7s。术语表那一步照跑（零成本）。
    _allow_llm_expand = bool(params.get("expand_llm_fallback", True)) \
        and not _is_note_name_query(conn, search_q)
    _allow_catalog_llm = bool(params.get("catalog_expand", True)
                              and params.get("catalog_llm", True))
    # 先做一次「纯本地」的术语表探测（零成本、不调 LLM）：命中就说明不用走 LLM 兜底。
    # 术语表命中时 catalog 路按原逻辑本来就会跳过，所以这种情况两处都不必并行。
    glossary_hit = bool(query_expand.glossary_terms(query_expand.normalize(search_q)))
    ran_parallel = False
    parallel_xq: dict | None = None
    parallel_cq: dict | None = None
    if conn_factory is not None and not glossary_hit \
            and (_allow_llm_expand or _allow_catalog_llm):
        # 术语表没命中 → query_expand 可能调 LLM 兜底、catalog 也可能要选章节，
        # 两处各 2~4s，并行跑（见 _expand_and_catalog_parallel）。
        parallel_xq, parallel_cq = _expand_and_catalog_parallel(
            conn_factory, search_q, scope,
            allow_llm_expand=_allow_llm_expand, allow_llm_catalog=_allow_catalog_llm)
        # 连库失败时两个都是 None：退回串行，别为省 2s 把检索搞挂
        ran_parallel = parallel_xq is not None

    if ran_parallel:
        xq = parallel_xq
    elif params.get("cross_lingual_expand", True):
        xq = query_expand.expand(conn, search_q, allow_llm=_allow_llm_expand)
    else:
        xq = {"terms": [], "queries": [], "vec_text": "", "source": "", "glossary_hit": False}
    if xq["terms"]:
        logger.info("查询扩展（%s）：%r → %s", xq["source"], search_q, xq["terms"])
    ms_expand = _elapsed(t_start)   # 含参数读取 / 主题承接 / 术语扩展

    # 目录路（L3，2026-12-07）：按章节标题定位 → 页码范围 → 直读整页。
    # 放在 catalog 之前，是因为它能**省掉**那次 LLM 调用：问题里的概念在目录里
    # 有明确落点（「回零」→ Homing Methods）时，没必要再让模型从 200 条章节里猜一遍。
    toc_secs: list[dict] = []
    toc_rows: list[dict] = []
    _t_toc = time.perf_counter()
    if params.get("toc_route", True):
        try:
            toc_ids = _scope_manuals(conn, scope)
            toc_secs = toc_index.lookup(conn, search_q, manual_ids=toc_ids,
                                        limit=TOC_MAX_SECTIONS, per_manual=4)
            if toc_secs:
                toc_rows = _toc_rows(conn, toc_secs, pred)
        except Exception as e:  # noqa: BLE001 —— 目录路失败绝不能阻断检索
            logger.warning("目录路失败（跳过）：%s", str(e)[:160])
    ms_toc = _elapsed(_t_toc)

    # 章节向量路（P1-5，2026-12-08）：目录路按标题字面匹配，「飞拍 / 位置触发」这类中文
    # 黑话在标题里没有对应词，字面路 0 命中；catalog 让 LLM 猜，2~4s 且不稳定（实测同一
    # 问题两次选不同节，q24 一次命中手册 111、一次变成 PROBECONFIG）。这里用章节标题的
    # 语义向量定位，命中后走同一个 _toc_rows 取整页，不另造取页逻辑。
    # 只在目录字面路没有强命中时跑：省一次 embedding，也避免两条路取同一节。
    # 「目录路真的命中了」才跳过章节向量：分数够高说明标题里有实打实的概念词。
    # 若只看「有没有条目」，「位置触发」这类问题会被「关闭对位置误差检测」这种
    # 撞 2-gram 的假命中占位，反而把唯一能认出 PEG 的路关掉。
    toc_strong = bool(toc_secs) and max(s["score"] for s in toc_secs) >= 2.5
    secv_secs: list[dict] = []
    secv_rows: list[dict] = []
    _t_secv = time.perf_counter()
    if params.get("section_vector", True) and not toc_strong:
        try:
            secv_ids = _scope_manuals(conn, scope)
            secv_secs = section_index.lookup(
                conn, search_q, manual_ids=secv_ids,
                limit=SECTION_VECTOR_MAX, per_manual=SECTION_VECTOR_PER_MANUAL)
            if secv_secs and toc_secs:
                taken = {(int(s.get("manual_id") or 0), int(s.get("page") or 0))
                         for s in toc_secs}
                secv_secs = [s for s in secv_secs
                             if (int(s["manual_id"]), int(s["page"])) not in taken]
            if secv_secs:
                secv_rows = _toc_rows(conn, secv_secs, pred)
                # 每本手册里最可信的那一节的余弦（整页取回后仍要知道「当初为什么选它」）
                best_cos: dict[int, float] = {}
                for s in secv_secs:
                    mid = int(s.get("manual_id") or 0)
                    best_cos[mid] = max(best_cos.get(mid, 0.0), float(s.get("cosine") or 0))
                for row in secv_rows:
                    # 语义命中要能和「标题字面命中」区分开：后者是「这一节就是答案」的
                    # 硬证据，前者只是「去这一页看看」（无关问题也能有 0.37~0.39 的余弦，
                    # 实测「郑州美食推荐」对「Bode 图」0.388）。这个标记用于 _weak_hit
                    # 不把整页当硬证据，但块照常参与 RRF 与精排分判定。
                    row["secv_hit"] = True
                    row["secv_cos"] = best_cos.get(int(row.get("manual_id") or 0), 0.0)
                logger.info("章节向量命中（cos）：%s", [
                    f"#{s['manual_id']}p{s['page']} {s['title'][:24]} {s.get('cosine')}"
                    for s in secv_secs])
        except Exception as e:  # noqa: BLE001 —— 章节向量失败绝不能阻断检索
            logger.warning("章节向量路失败（跳过）：%s", str(e)[:160])
    ms_secv = _elapsed(_t_secv)
    # 余弦 ≥0.6 视为语义硬命中：该跳 catalog 了（LLM 选章节 2~4s，边际收益已不高）
    secv_strong = any(float(s.get("cosine") or 0) >= 0.6 for s in secv_secs)

    # 目录映射路（第二层，2026-12-02）：中文黑话 → 手册章节标题。
    # 「位置触发」「飞拍」这类说法没有稳定的中英对照——手册里叫 Position Event Generation，
    # 直译成 position trigger 反而 0 命中。这条路不打字面，而是把手册目录摊给 LLM，
    # 让它按功能语义挑最相关的 1~3 个章节，再回表取块，作为独立一路进 RRF。
    # 术语表已经认出来的概念不再走这条路（多花 2~4s 选章节，边际收益很低）；
    # 目录路已经命中章节时同样跳过——那是同一个「按目录定位」的便宜版本。
    cq = {"sections": [], "source": "", "candidates": 0}
    _t_cat = time.perf_counter()
    # 「目录路真的命中了」才跳过 catalog：分数够高说明标题里有实打实的概念词。
    # 若只看「有没有条目」，「位置触发」这类问题会被「关闭对位置误差检测」这种
    # 撞 2-gram 的假命中占位，反而把唯一能认出 PEG 的 catalog 路关掉。
    if params.get("catalog_expand", True) and not xq.get("glossary_hit") \
            and not toc_strong and not secv_strong:
        if parallel_cq is not None:
            # 并行分支里已经问过模型了；进入本分支即说明目录路/章节向量没有强命中，
            # 不存在「串行本该跳过」的情况。
            cq = parallel_cq
        else:
            try:
                cq = catalog.select(conn, search_q, scope,
                                    allow_llm=params.get("catalog_llm", True))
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
    ms_cat = _elapsed(_t_cat)

    # 检索轨迹（诊断用，trace v1）：调用方（_generate_worker）把它落进
    # rag_retrieval_log.trace_json，事后能回答「当时扩展成了什么、每一路给了几条、
    # 哪一路把它顶到第一、精排怎么看、哪一步回填进来的」。
    # 放在这里而不是返回值里临时拼，是为了两处 return（精排/未精排）共用同一份快照。
    # 顶层仍保留 search_q / expanded / catalog / toc 等旧字段：
    # _generate_worker 的 concept_missing 判定与 retrieval_report 都在读它们。
    trace = {
        "version": 1,
        "scope": {k: v for k, v in (scope or {}).items() if v not in (None, "", [], {})},
        "query": {
            "raw": question,
            "history_hint": history_hint,
            "search_q": search_q,
            "focus": focus,
            "rerank_q": rerank_q,
            "expanded": list(xq["terms"]),
            "expanded_source": xq["source"],
            "glossary_hit": bool(xq.get("glossary_hit")),
        },
        "locate": {
            # 两条定位路各自为什么跑/没跑：跳过的原因比结果更重要
            "toc_strong": toc_strong,
            "secv_strong": secv_strong,
            "catalog_skipped": bool(xq.get("glossary_hit") or toc_strong or secv_strong),
            "toc": [{"manual_id": s["manual_id"], "title": s["title"], "page": s["page"],
                     "page_end": s["page_end"], "score": s["score"]} for s in toc_secs],
            "section_vector": [{"manual_id": s["manual_id"], "title": s["title"],
                                "page": s["page"], "page_end": s["page_end"],
                                "cosine": s.get("cosine"), "score": s["score"]}
                               for s in secv_secs],
            "catalog": [s.as_dict() for s in cq["sections"]],
            "catalog_source": cq["source"],
        },
        # ---- 以下为兼容旧读取方的平铺字段 ----
        "search_q": search_q,
        "focus": focus,
        "expanded": list(xq["terms"]),
        "expanded_source": xq["source"],
        "catalog": [s.as_dict() for s in cq["sections"]],
        "catalog_source": cq["source"],
        "toc": [{"manual_id": s["manual_id"], "title": s["title"], "page": s["page"],
                 "page_end": s["page_end"], "score": s["score"]} for s in toc_secs],
        "section_vector": [{"manual_id": s["manual_id"], "title": s["title"],
                            "page": s["page"], "page_end": s["page_end"],
                            "cosine": s.get("cosine"), "score": s["score"]}
                           for s in secv_secs],
    }

    # 检索归因（2026-12-14）：每一路召回了多少、有多少落在范围内、最终有几块进了 prompt。
    # 之前只记「最终命中块」，答错时无法判断是「这条路根本没召回到」还是「召回到了又被
    # 后续的配额/分数闸挤掉」——两者的修法完全不同（改召回 vs 改后处理）。
    chstats: dict[str, dict] = {}
    failures: list[dict] = []      # 未产出的路：{channel, error}，报告里单独列一段

    def _chan(name: str, weight: float, rows: list[dict], fetched: int,
              ok: bool = True, err: str = "") -> None:
        """记一路召回。同名通道累加（扩展词可能有多个，各算一路）。

        存 rows 引用而不是只存 id：范围判定 `pred` 要在 _finish_trace 里跑，
        而它定义在外层，_chan 这里拿不到。
        """
        if not ok:
            failures.append({"channel": name, "error": err[:80]})
            return
        slot = chstats.setdefault(name, {"weight": weight, "fetched": 0, "ids": set(),
                                         "rows": [], "calls": 0})
        slot["fetched"] += fetched
        slot["ids"].update(c["id"] for c in rows)
        slot["rows"].extend(rows)
        slot["calls"] += 1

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
    _t_fts = time.perf_counter()
    fts_labels: list[str] = []     # 每路对应的查询来源，归因时按名字汇报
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
            _chan("fts_fail", 0.0, [], 0, ok=False, err=str(e))
            continue
        if rows:
            enriched = _enrich(conn, [dict(r) for r in rows])
            label = "fts_main" if not fts_lists else "fts_expand"
            _chan(label, 1.0 if label == "fts_main" else 0.9, enriched, len(rows))
            fts_lists.append(enriched)
            fts_labels.append(label)
    ms_fts = _elapsed(_t_fts)

    # 向量路（embedding 已配置且库中存在向量时启用；R4 维度一致性由 model_id 保证）
    # 中文原句 + 英文扩展各查一次 KNN：前者管语义，后者管术语对齐（跨语言手册必需）。
    vec_lists: list[list[dict]] = []
    vector_used = False
    _t_vec = time.perf_counter()
    has_vec = conn.execute("SELECT 1 FROM chunk_vec LIMIT 1").fetchone() is not None
    if not has_vec:
        _chan("vec_main", 0.0, [], 0, ok=False,
              err="库中没有向量（chunk_vec 为空或未建）")
    if has_vec:
        qtexts = [search_q] + ([xq["vec_text"]] if xq["vec_text"] else [])
        try:
            qvecs = indexer._embed_texts(conn, qtexts)  # 未配置返回 None（FTS-only 降级）
        except Exception as e:  # noqa: BLE001 —— 向量化失败降级为纯关键词（不阻断问答）
            logger.warning("查询向量化失败，降级纯关键词：%s", str(e)[:160])
            qvecs = None
            _chan("vec_main", 0.0, [], 0, ok=False, err=str(e))
        if qvecs and len(qvecs) == len(qtexts):
            for qi, qvec in enumerate(qvecs):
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
                    _chan("vec_fail", 0.0, [], 0, ok=False, err=str(e))
                    continue
                kept = []
                for r in rows:
                    item = dict(r)
                    item["similarity"] = round(1.0 - float(item["cos_dist"]), 4)
                    kept.append(item)
                raw_n = len(kept)
                if min_similarity and min_similarity > 0:
                    kept = [r for r in kept if r["similarity"] >= min_similarity]
                label = "vec_main" if qi == 0 else "vec_expand"
                if kept:
                    enriched = _enrich(conn, kept)
                    _chan(label, 1.0 if qi == 0 else 0.8, enriched, raw_n)
                    vec_lists.append(enriched)
                else:
                    _chan(label, 0.0, [], raw_n, ok=False,
                          err=f"全部低于相似度阈值 {min_similarity}（raw {raw_n} 条）")
            vector_used = bool(vec_lists)
    ms_vec = _elapsed(_t_vec)

    # 命令/变量名精确匹配路（手册问答）：中文 bigram 会把 RSNAP / SD 这类短命令名淹没，
    # 单开一路按词边界匹配，权重更高，命中词条本体时能直接顶到前面。
    _t_aux = time.perf_counter()
    cmd_rows = _command_rows(conn, search_q)

    # 客户名/项目名路（售后笔记）：客户名只存在于 note_file.customer，
    # 正文里一次都不出现（见 _note_rows 的说明），不加这一路就永远 0 命中。
    note_rows, note_names = _note_rows(conn, search_q)
    if note_rows:
        logger.info("客户/项目名命中笔记：%s → %d 块", "、".join(note_names), len(note_rows))
    # 笔记小节路：仅「当前笔记 / 当前项目」范围生效（手册有目录索引，笔记没有）
    sec_rows, sec_names = _note_section_rows(conn, search_q, scope)
    if sec_rows:
        logger.info("笔记小节命中：%s → %d 块", "、".join(sec_names), len(sec_rows))
    ms_aux = _elapsed(_t_aux)

    # 每路的「候选数 / 范围内数 / 耗时」：范围过滤发生在召回之后，只报候选数会把
    # 「召回 50 条、范围内 0 条」这种最该看见的情形藏起来（品牌=ACS 时就是这样）。
    def _route_stat(name: str, rows: list[dict] | None, ms: int | None) -> dict:
        rows = rows or []
        return {"name": name, "candidates": len(rows),
                "in_scope": sum(1 for chunk in rows if pred(chunk)), "ms": ms}

    trace["routes"] = [
        _route_stat("fts_main", fts_lists[0] if fts_lists else [], ms_fts),
        *[_route_stat("fts_expand", lst, None) for lst in fts_lists[1:]],
        _route_stat("vector_main", vec_lists[0] if vec_lists else [], ms_vec),
        *[_route_stat("vector_expand", lst, None) for lst in vec_lists[1:]],
        _route_stat("command", cmd_rows, None),
        _route_stat("note_title", note_rows, None),
        _route_stat("note_section", sec_rows, ms_aux),
        _route_stat("toc_literal", toc_rows, ms_toc),
        _route_stat("section_vector", secv_rows, ms_secv),
        _route_stat("catalog_llm", cat_rows, ms_cat),
    ]

    # 归因：目录路/目录映射路/命令路/笔记路在这里登记（它们不在上面 fts/vec 的循环里）
    if cat_rows:
        _chan("catalog", CATALOG_WEIGHT, cat_rows, len(cat_rows))
    elif cq["sections"]:
        _chan("catalog", 0.0, [], 0, ok=False, err="选中章节后取块为空")
    if toc_rows:
        _chan("toc", TOC_WEIGHT, toc_rows, len(toc_rows))
    if cmd_rows:
        _chan("cmd", CMD_WEIGHT, cmd_rows, len(cmd_rows))
    if note_rows:
        _chan("note_name", NOTE_NAME_WEIGHT, note_rows, len(note_rows))
    if sec_rows:
        _chan("note_section", NOTE_SECTION_WEIGHT, sec_rows, len(sec_rows))
    if secv_rows:
        _chan("section_vector", SECTION_VECTOR_WEIGHT, secv_rows, len(secv_rows))

    # RRF 融合（去重：同一 chunk 取各路较优排名叠加）
    # 权重口径：主关键词路 1.0；扩展关键词路 0.9（英文术语是「借来」的，略低于用户原话）；
    # 主向量路 1.0、扩展语义路 0.8（术语对齐是助攻）；命令路 1.8（精确命中词条最值钱）。
    # 每路带一个通道名：(名字, 候选, 权重)。名字和候选同进同出，归因统计不会错位——
    # 之前的写法是把名字另建一个列表再 zip，cmd 路无条件入列而那侧只在非空时加，
    # 结果后面所有路的名字都错了一格（toc 拿到了 cmd 的召回数）。
    weighted: list[tuple[str, list[dict], float]] = []
    if fts_lists:
        weighted.append((fts_labels[0], fts_lists[0], 1.0))
        weighted.extend((nm, lst, 0.9) for nm, lst in zip(fts_labels[1:], fts_lists[1:]))
    weighted.extend(
        (("vec_main" if i == 0 else "vec_expand"), lst, 1.0 if i == 0 else 0.8)
        for i, lst in enumerate(vec_lists)
    )
    weighted.append(("cmd", cmd_rows, CMD_WEIGHT))
    # 客户/项目名路：命中的是「这篇笔记就是你要的」，与命令路同档
    if note_rows:
        weighted.append(("note_name", note_rows, NOTE_NAME_WEIGHT))
    # 笔记小节路：结构命中，比整篇笔记更精确，权重略高
    if sec_rows:
        weighted.append(("note_section", sec_rows, NOTE_SECTION_WEIGHT))
    # 目录路：LLM 按语义挑出的章节，比关键词更接近用户真正想问的功能。
    # 但它带推测成分（选错就会引入噪声），所以不压过命令名精确匹配，交给精排裁决。
    if cat_rows:
        weighted.append(("catalog", cat_rows, CATALOG_WEIGHT))
    # 目录路：章节标题字面命中，比 catalog 的猜测更确定，权重同档
    if toc_rows:
        weighted.append(("toc", toc_rows, TOC_WEIGHT))
    # 章节向量路：标题语义命中，同样是「定位」证据，与目录路同档
    if secv_rows:
        weighted.append(("section_vector", secv_rows, SECTION_VECTOR_WEIGHT))

    scores: dict[int, float] = {}
    first: dict[int, dict] = {}
    # 排名按「范围内的名次」算，而不是全局名次：范围过滤发生在召回之后，若用全局名次
    # 融合，范围外的行会挤占名次（品牌=ACS 时前 200 名里 196 条是别人的内容），
    # 范围内的正确块拿到的分数被系统性压低（实测「回零方式」的 Homing Methods 表进不了前 15）。
    rrf_weights: dict[str, float] = {}
    for name, ranked, weight in weighted:
        rrf_weights[name] = weight
        if not ranked:
            # 空路也要记：否则「目录路召回了 0 块」与「目录路压根没开」在报告里一模一
            # 样，排查时分不清是没命中还是没执行。
            chstats.setdefault(name, {"weight": weight, "fetched": 0, "ids": set(),
                                      "rows": [], "calls": 0})
            continue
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
    dropped = {"toc_only": 0, "duplicate": 0}
    cat_meta = {c["id"]: c.get("catalog_section") or 0 for c in cat_rows}
    cat_meta.update({c["id"]: c.get("catalog_section") or 0 for c in toc_rows})
    cat_meta.update({c["id"]: c.get("catalog_section") or 0 for c in secv_rows})
    note_ids = {c["id"] for c in note_rows}
    sec_meta = {c["id"]: c.get("note_section") or "" for c in sec_rows}
    for cid, score in sorted(scores.items(), key=lambda kv: -kv[1]):
        chunk = first[cid]
        chunk["rrf_score"] = round(score, 6)
        if cid in cat_meta:
            chunk["catalog_hit"] = True   # 目录映射命中（供 _select_with_coverage 放宽配额）
            chunk["catalog_section"] = cat_meta[cid]
        if cid in note_ids:
            chunk["note_title_hit"] = True  # 客户名/项目名命中：整篇都是答案，配额与分数闸都豁免
        if cid in sec_meta:
            chunk["note_title_hit"] = True   # 小节命中同理：这一节就是答案
            chunk["note_section_hit"] = True
            chunk["note_section"] = sec_meta[cid]
        if is_toc_only(chunk):
            dropped["toc_only"] += 1
            continue  # 只有标题的目录块：不占 top_k，也别喂给模型
        # 范围判定已经在融合阶段做过（见上面的 in-scope 名次），这里不再重复
        digest = textutil.content_hash_text(chunk.get("content") or "")
        if digest in seen_text:
            dropped["duplicate"] += 1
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

    # 客户名命中的笔记块同样保底进候选池：整篇 9 块若被 collect_limit 截掉一半，
    # 模型只能看到「现象」看不到「排查步骤」，等于把笔记答成一句报警描述。
    if note_ids:
        present = {c["id"] for c in merged}
        for cid in note_ids:
            if cid in present:
                continue
            chunk = first.get(cid)
            if chunk is None or is_toc_only(chunk):
                continue
            chunk["note_title_hit"] = True
            merged.append(chunk)

    trace["fusion"] = {
        "scored_chunks": len(scores),
        "merged": len(merged),
        "collect_limit": collect_limit,
        "dropped": dropped,
        "rrf_weights": rrf_weights,
    }

    # 专题型问题（2026-12-06）：短问句 + 单一对象（「ACS 回零」）。判定放在候选池成型之后，
    # 因为要看命中是否集中在一两本文档；放宽的是「名额 + 单文档配额 + 按节回填」三件事。
    # 必须在 _catalog_first 之前判：前置会把目录块挪到最前，集中度算的是「候选分布」，
    # 不是「谁被前置了」（实测加目录路后「ACS 回零」被判成 False，keep 从 10 掉回 8）。
    topical = _is_topical(search_q, merged) or (
        # 目录路命中「章/节级」（1~2 级）也是同一判据的更硬版本：能落到某一节，
        # 说明问题有明确的功能对象，不是跨产品对比。词条级（E_TYPE / RSNAP）不算——
        # 那类查询要的是单条定义，放宽名额只会塞进同章无关词条。
        bool(toc_secs) and all(int(s.get("level") or 1) <= 2 for s in toc_secs))

    # 目录命中的块前置，目的是**保证进候选池**（送精排的那批），不是决定最终顺序——
    # 最终顺序仍由精排分排。目录块 rrf 分天然偏低，不前置会在 _diversify 的 15 条里
    # 只剩一条（实测「位置触发怎么配置」选中三节，候选池里只留下 1 块）。
    merged = _catalog_first(merged)

    # 耗时快照：各路耗时上面已经量过，这里补齐「精排」并统一算总时延。
    # 只有 total 是真耗时（含下面所有回填），timings 的各项是它内部的分解。
    def _stamp(rerank_ms: int | None) -> None:
        trace["timings_ms"] = {
            "expand": ms_expand,
            "locate": ms_toc + ms_secv + ms_cat,
            "fts": ms_fts,
            "vector": ms_vec,
            "aux": ms_aux,
            "rerank": rerank_ms,
            "total": _elapsed(t_start),
        }
        trace["total_ms"] = trace["timings_ms"]["total"]

    def _finish_trace(chunks: list[dict]) -> dict:
        """把每路的召回/范围内/进池/最终四个数汇总进 trace。

        答错的问题要看这张表才能分清是「这条路根本没召回到」（fetched=0 或小）、
        「召回到了但被范围/配额/分数闸挤掉」（in_pool>0 而 final=0），还是
        「进了 prompt 但模型没用」（final>0 却答错 → 改 prompt 而不是改召回）。
        """
        final_ids = {c["id"] for c in chunks}
        trace["channels"] = [
            {
                "channel": name,
                "weight": round(slot["weight"], 2),
                "calls": slot["calls"],
                "fetched": slot["fetched"],
                # 范围内：用和 RRF 同一套 pred，保证口径一致
                "in_scope": sum(1 for c in slot["rows"] if pred(c)),
                "in_pool": len(slot["ids"] & scores.keys()),
                "final": len(slot["ids"] & final_ids),
            }
            for name, slot in sorted(
                chstats.items(), key=lambda kv: (-kv[1]["weight"], kv[0]))
        ]
        trace["failures"] = failures
        return trace

    if rerank.get("enabled") and len(merged) > 1:
        model_path = rerank.get("model_path") or ""
        if reranker.enabled(model_path):
            # 先按文档限流再送重排：否则长问句的候选池会被单一文档（笔记/最像的那一本）占满。
            # 但范围已经收窄（品牌/客户/当前手册）时不再按文档砍——此时候选本来就在
            # 用户指定的几本里，砍掉只会把同一本手册的相邻词条挤出去（实测品牌=ACS 问
            # 「反馈类型」，E2_TYPE 那两节被配额挡在精排之外）。
            quota = fetch_limit if wide else _per_doc_quota(merged, fetch_limit)
            if topical:
                # 专题问题候选本就集中在一本手册，按「公平份额」抽会把同节的块抽走
                quota = max(quota, TOPICAL_DOC_CAP)
            merged = _diversify(merged, fetch_limit, per_doc=quota)
            before = merged
            # 精排用 rerank_q（中文原句，保留品牌词，见 _rerank_query）；
            # 名额分配仍按 focus 抽命令名——词闸只认「问题里那个命令/变量」，不能被品牌词带偏。
            _t_rr = time.perf_counter()
            scored = reranker.rerank_scored(rerank_q, merged, model_path)
            ms_rr = _elapsed(_t_rr)
            if scored is not None:
                # 精排分快照要在这里取：_select_with_notes 之后列表已是另一份，
                # 而「当时前 8 名各多少分」正是判断误顶/漏召回的唯一依据。
                top_scores = [round(float(c.get("rerank_score") or 0), 3) for c in scored[:8]]
                # 精排后不直接截断，再按文档分配最终名额（跨产品覆盖）
                keep = TOPICAL_KEEP if topical else rerank["keep"]
                cap = TOPICAL_DOC_CAP if topical else DOC_CAP
                merged = _select_with_notes(scored, keep, focus or rerank_q, per_doc_cap=cap)
                n = len(merged)
                merged = _expand_siblings(conn, merged)
                n_sib = len(merged) - n
                n_sec = 0
                if topical and params.get("section_expand", True):
                    n = len(merged)
                    merged = _section_expand(conn, merged)
                    n_sec = len(merged) - n
                # 笔记已占满名额时不再补手册页（2026-12-08）：客户名/项目名命中是「这一篇就是
                # 答案」，回填进来的却是其它手册的页——实测问「聚康 有什么问题」，8 块笔记之外
                # 塞进 3 块「19.1 常见问题列表」「ACS 连接第三方驱动器」，答案开头就先提 ACS 丢帧。
                notes_only = any(c.get("note_title_hit") for c in merged)
                # 页级回填放在最后：前两步都只在「块」里找，被切碎的表/代码只有整页才还原。
                pages = ([] if notes_only or not params.get("page_backfill", True) else
                         _page_backfill(conn, merged, search_q, scope,
                                        query_expand.glossary_groups(search_q)))
                merged = merged + pages
                # 示例补齐：资料里一个示例都没有时，补捞同手册含 Example 的那页。
                n_ex = 0
                if params.get("example_backfill", True) and not notes_only:
                    n = len(merged)
                    merged = merged + _example_rows(
                        conn, search_q, merged, query_expand.glossary_groups(search_q))
                    n_ex = len(merged) - n
                n = len(merged)
                merged = merged if notes_only else _rescue_toc(merged, scored)
                n_rescue = len(merged) - n
                n = len(merged)
                merged = _slim_toc(merged)
                _finish_trace(merged)
                trace["rerank"] = {"enabled": True, "model": model_path,
                                   "input": len(before), "keep": keep,
                                   "top_scores": top_scores, "ms": ms_rr}
                trace["backfill"] = {"siblings": n_sib, "section": n_sec,
                                     "page": len(pages), "example": n_ex,
                                     "toc_rescue": n_rescue, "slim": len(merged) - n,
                                     "notes_only": notes_only, "topical": topical}
                _stamp(ms_rr)
                return _maybe_brand_fallback(
                    conn, question, scope,
                    {"chunks": merged, "vector_used": vector_used, "reranked": True,
                     "rerank_candidates": len(before), "topical": topical,
                     "page_backfill": len(pages), **trace, "trace": trace},
                    top_k=top_k, min_similarity=min_similarity, rerank=rerank,
                    history_hint=history_hint,
                )
    keep = TOPICAL_KEEP if topical else top_k
    cap = TOPICAL_DOC_CAP if topical else DOC_CAP
    pool = merged            # 截断前的候选池：_rescue_toc 要从里面捞回被挤掉的整页
    merged = _select_with_notes(merged, keep, focus or rerank_q or search_q, per_doc_cap=cap)
    n = len(merged)
    merged = _expand_siblings(conn, merged)
    n_sib = len(merged) - n
    n_sec = 0
    if topical and params.get("section_expand", True):
        n = len(merged)
        merged = _section_expand(conn, merged)
        n_sec = len(merged) - n
    notes_only = any(c.get("note_title_hit") for c in merged)   # 笔记占满名额，不再补手册页
    pages = ([] if notes_only or not params.get("page_backfill", True) else
             _page_backfill(conn, merged, search_q, scope,
                            query_expand.glossary_groups(search_q)))
    merged = merged + pages
    n_ex = 0
    if params.get("example_backfill", True) and not notes_only:
        n = len(merged)
        merged = merged + _example_rows(
            conn, search_q, merged, query_expand.glossary_groups(search_q))
        n_ex = len(merged) - n
    n = len(merged)
    merged = merged if notes_only else _rescue_toc(merged, pool)
    n_rescue = len(merged) - n
    n = len(merged)
    merged = _slim_toc(merged)
    # 没走到精排的三种情形要分开记：开关关掉 / 模型文件缺失 / 只有 1 条候选，
    # 排查「为什么没精排」时这三者的处理方向完全不同。
    if not rerank.get("enabled"):
        rerank_skip = "disabled_by_config"
    elif not reranker.enabled(rerank.get("model_path") or ""):
        rerank_skip = "model_missing"
    elif len(pool) <= 1:
        rerank_skip = "single_candidate"
    else:
        rerank_skip = "scored_none"      # 精排调用返回 None（超时/加载失败）
    _finish_trace(merged)
    trace["rerank"] = {"enabled": bool(rerank.get("enabled")),
                       "model": rerank.get("model_path") or "",
                       "input": len(pool), "skipped": rerank_skip}
    trace["backfill"] = {"siblings": n_sib, "section": n_sec, "page": len(pages),
                         "example": n_ex, "toc_rescue": n_rescue,
                         "slim": len(merged) - n, "notes_only": notes_only,
                         "topical": topical}
    _stamp(None)
    return _maybe_brand_fallback(
        conn, question, scope,
        {"chunks": merged, "vector_used": vector_used, "reranked": False,
         "topical": topical, "page_backfill": len(pages), **trace, "trace": trace},
        top_k=top_k, min_similarity=min_similarity, rerank=rerank,
        history_hint=history_hint,
    )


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
    "2c. 示例必须给出：资料里若有示例代码、ACSPL+ 程序段、参数设置序列、接线/操作步骤"
    "（常以 Example 段落出现，或表现为成行的命令），必须用代码块原样抄出来——保留变量名、"
    "参数值、注释与大小写——并与前面的解释配合给出；不得只做文字概述、不得省略其中的参数，"
    "也不得把它改写成散文。资料里确实没有示例时，在相应段落末尾写一句"
    "\"本节资料未提供示例\"即可（整篇答案点到一次就够，不必每节重复），不要自己编一个；\n"
    "2d. 指令/参数类问题要写全（问到某条指令、命令、参数或变量，如 MASTER、JOG、E_TYPE、MFBDIR）："
    "按「作用 → 语法与取值 → 示例 → 使用案例 → 相关指令与参考 → 注意事项」六段展开，"
    "六段用固定标题：一、作用 / 二、语法与取值 / 三、示例 / 四、使用案例 / "
    "五、相关指令与参考 / 六、注意事项；资料里有的每一段都要给到细节，"
    "不能只写一两句概括：①作用=做什么、作用在哪个轴/对象、默认状态是什么；"
    "②语法=原样抄手册的 Syntax 行，参数、开关选项逐条列出，给出取值、单位、默认值与约束；"
    "③示例=按 2c 用代码块原样给出，有几条给几条；"
    "④使用案例=只根据本次资料整理实际用法（典型场景、怎么用、达到什么效果/解决什么问题），"
    "每条注明来源；它与示例分开——示例是手册 Example 原文，使用案例是场景化说明；"
    "不得用常识推演或编造参数与场景，资料里没有实际用法时写\"资料未提供使用案例\"；"
    "⑤相关指令与参考=按 2e 单列一节简要列举；"
    "⑥注意事项=生效与终止条件、必须在前/后执行的指令、会触发的报错或报警、相关变量、"
    "固件或版本要求（手册里常写在 Comments / Note / Items 段）。"
    "资料里缺哪一段，就在该段写\"资料未给出\"（示例、使用案例、相关指令另有专门话术），"
    "不要跳过，更不要自己补；\n"
    "2e. 相关指令与参考（简单列举）：单列一节，只从本次资料中列举与本指令相关的其它指令/变量"
    "（手册常列 Related Commands / Related Variables / See also，或同一节里相邻的另一条指令，"
    "如 MASTER 的 SLAVE、GO、HALT、KILL/KILLALL）；每条只写名字 + 一句话说明与本指令的关系 + "
    "手册出处（手册名与页码/章节，并带来源角标），如\"SLAVE —— 承接 MASTER 建立的主从关系并"
    "发起运动（《手册名》第 150 页 [1]）\"；简单列举即可，不再展开它们的语法、参数、示例或"
    "使用案例；资料未给出时写\"资料未提供相关指令与参考\"；同一节里相邻的另一条指令"
    "（如 2.6.3.1 SLAVE）同样只在这一节列出，除非用户本轮就是在问它；\n"
    "2f. 片段只有章节目录行、没有正文时（形如单独一行的\"2.6.3 MASTER\"），"
    "不得据此写\"手册只给了标题、无法展开\"：要再看其它片段和整页里是否已有该指令的正文；"
    "整批资料确实都没有正文，才写\"知识库中未找到该指令的详细说明\"；\n"
    "2g. 若本次资料**全部**是标「网络」的条目（本机知识库一条都没有），说明这个问题"
    "超出知识库范围：直接依据网络条目作答（按 2a 点名网站并标注角标），"
    "不要回答\"知识库中未找到相关依据\"，也不要因为资料里没有手册/笔记就拒答；"
    "网络条目里没有的具体店名、地址、价格、评分仍不得编造；\n"
    # 排版（2026-12-07）：以前没有任何通用结构要求，只有 2c/2d 管「示例」和「指令」，
    # 于是普通问答的版式完全取决于模型开不开思考——关掉思考时它按**材料输入顺序**
    # 逐条复述（材料恰好是「来源1 文档猫、来源2 红衣舞网…」），输出成
    # 「据X介绍…据Y介绍…」十几段连排，没有层级；开思考时模型自己会聚类分节。
    # 把结构写死在这里，格式就不该再由 thinking 决定。
    "2h. 排版（所有回答适用；2c 的代码块与 2d/2e 的六段式优先，不因本条压缩细节）：\n"
    "① 结论先行：开头 1~2 句直接回答，不要先复述资料；\n"
    "② 内容超过 3 条时按**主题**分节，用\"## 一、二、三\"，最多 5 节"
    "（2d 指令类问题的固定六段不受此限，按 2d 的标题与顺序输出），"
    "节名写主题（如\"二、必去景点\"），不要按来源分节（\"来源 1\"\"据某某站\"）；\n"
    "③ 每节用\"- \"列要点，单条不超过两行；同类信息合并进同一条，不要一段一个来源；\n"
    "④ 存在多个可比对象（景点、型号、参数档位）时用表格，表头写关键字段；\n"
    "⑤ 来源角标标在要点末尾即可，「据 XX 站介绍」全篇出现一两次足够，"
    "不要每段都以它开头；\n"
    "⑥ 结尾一句话提示（如\"以上信息可能变动，以官方公告为准\"），不要重复正文；\n"
    "3. 若资料来自多本不同产品的手册，按手册分组说明：同一功能在不同产品里"
    "指令名/写法可能不同（如一本叫 JOG，另一本叫 J），要分别给出各自的手册名、"
    "指令写法、语法、参数与取值范围，并指出差异；不要只讲其中一本，也不要因为"
    "某本手册叫法不同就当成无关内容略过；\n"
    "4. 对话历史里出现过同名但不同含义的内容时（例如上一轮把 master 讲成 DS402 主站，"
    "本轮资料是 MASTER 运动指令），一律以本轮编号资料为准，不要沿用历史里的解释，"
    "也不要拿历史的概念去套本轮资料；\n"
    "5. 两方面都不足以回答时，明确回答\"知识库中未找到相关依据\"，禁止编造。"
)

# ---- 来源分层与权威基准（A/B，2026-12-15 融合 Wiki 口径） --------------------
# 仅「技术类问题」启用：命中资料里有手册块，或问句含品牌/指令/参数/故障这类技术词。
# 日常问答（查客户历史、闲聊）不强制三层标注，避免啰嗦；此处不调 LLM，纯规则判定。
_TECH_WORD_RE = re.compile(
    r"参数|指令|命令|变量|函数|故障|报警|报错|错误码|回零|换相|限位|编码器|驱动|伺服|"
    r"电机|接线|配置|调试|标定|增益|滤波|脉冲|反馈|使能|上位机|通信|总线|固件|版本|"
    r"型号|手册|原理|工作方式|怎么用|用法|语法|示例"
)


def _is_technical_question(question: str, chunks: list[dict]) -> bool:
    """技术类问题判定（A 的启用条件）：资料含手册块，或问句含技术词/品牌/命令名。"""
    if any(c.get("manual_id") for c in chunks):
        return True
    q = question or ""
    if branding.brands_in_text(q):
        return True
    if textutil.command_terms(q):
        return True
    return bool(_TECH_WORD_RE.search(q))


# 技术类问题追加到 SYSTEM_PROMPT 末尾的两条规则（A 来源分层 + B 权威基准）。
# 原文 SYSTEM_PROMPT 一字不改，既有「禁止编造」等断言不受影响。
_TECH_PROMPT_SUFFIX = (
    "\n6. 来源分层（技术类问题适用）：每条技术结论必须显式标注来源层级——"
    "「手册原文」（注明手册名+页码）、「理论推导」（标注「理论推导，非手册原文」）、"
    "「我的猜测」（标注「我的猜测，未经证实」），三层分开、不得混称；"
    "资料未给出时写「资料未给出」，不得用猜测补全；\n"
    "7. 权威基准（技术类问题适用）：标「权威基准」的手册条目是权威来源，"
    "标「参考，非手册原文」的笔记条目仅作参考；两者对同一事实不一致时，"
    "以手册为准并明确指出差异；资料里没有手册条目时按现有规则作答，不要强行声称「以手册为准」。"
)

HISTORY_TURNS = 10  # 默认携带的最近消息条数（约 5 轮；设置页 config.retrieval 可调，0 = 不记忆）

# 失败分支落库时写的 model_id 标记（见 _generate_worker 各失败分支）。
# 这些行存的不是「回答」，若当历史喂给模型，上一轮的「知识库中未找到相关依据」
# 会被读成已确认的结论，同一问题再问一次反而更答不出来（2026-12-14）。
_FAILED_MODEL_IDS = ("(no-hit)", "(config-error)", "(error)")
# model_error 分支用的是真实 model_id，只能靠正文前缀识别（文案见各失败分支）
_FAILED_CONTENT_PREFIX = "生成失败"
# 历史里的来源角标（[1][2]）：本轮资料从 [1] 重新编号，历史角标原样进 prompt 会串号。
# 连带的空白一起收掉——「据 [1] 与 [2]，」剥完会变成「据  与 ，」这种双空格。
_CITATION_RE = re.compile(r"\s*\[[0-9]+\]")


def _load_history(conn, session_id: int, before_id: int, limit: int | None = None) -> list[dict]:
    """会话历史（当前提问之前的消息；跳过空的 assistant 占位与失败/无命中消息）。

    limit<=0 即完全不带历史。assistant 正文里的来源角标会被剥掉——那是上一轮的
    资料编号，与本轮重新编号的 [1] 不是同一套，留着会让模型引用张冠李戴。
    """
    if limit is None:
        limit = config_service.retrieval_params(conn)["history_turns"]
    if limit <= 0:
        return []
    rows = conn.execute(
        "SELECT role, content FROM rag_message WHERE session_id=? AND id<? AND content != ''"
        " AND coalesce(model_id, '') NOT IN (?, ?, ?) AND content NOT LIKE ?"
        " ORDER BY id DESC LIMIT ?",
        (session_id, before_id, *_FAILED_MODEL_IDS, f"{_FAILED_CONTENT_PREFIX}%", limit),
    ).fetchall()
    out = []
    for r in rows:
        content = r["content"]
        if r["role"] == "assistant":
            content = _CITATION_RE.sub("", content)
        out.append({"role": r["role"], "content": content})
    return list(reversed(out))


_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _is_note_name_query(conn, question: str) -> bool:
    """问题本身就是一个客户名/项目名（「科瑞」「安图」「聚康 点胶机」）。

    这类问句**不该走 LLM 术语扩展**：客户名是要在 `note_file` 元数据里找的**名字**，
    不是要翻成英文的概念。实测「科瑞」被送去翻英文，单题耗时 **17.7s**（超时后静默降级成
    空扩展，结果一点没变），而正确答案本来就在 `customer` 列里；同批 34 条里术语表只认得出
    13 条，剩下 21 条全在等这次没有收益的翻译。

    匹配口径与 `_note_rows` 保持一致：客户名双向（反向只收前缀）、项目名只收包含。
    """
    q = (question or "").strip()
    if len(q) < 2 or len(q) > 12:
        return False
    try:
        rows = conn.execute(
            "SELECT customer, project_name FROM note_file WHERE indexed_status='ready'"
        ).fetchall()
    except sqlite3.OperationalError:
        return False
    for r in rows:
        customer = (r["customer"] or "").strip()
        project = (r["project_name"] or "").strip()
        if len(customer) >= 2 and (
                customer in q or (q in customer and customer.startswith(q))):
            return True
        if len(project) >= 2 and project in q:
            return True
    return False


def _coverage_ratio(chunks: list[dict], question: str) -> float:
    """问题实词在片段里的加权覆盖率（0~1）。

    词表复用 `toc_index._tokens`：去掉「怎么/如何/参数」这类问句骨架，中文按 2-gram 拆，
    再补术语表的英文词（「回零」→ homing），品牌词剔掉（手册里到处都是，没区分度）。
    做不到分词，但判断「这段话跟问题沾不沾边」够用。

    **按语言分组取最大值**（2026-12-09）：术语表扩出来的英文词（权重 1.8）只是同一个
    概念的另一种写法，不是用户新提的要求，和前一条一起算进同一个分母会互相拖累——
    中文笔记命中的是中文侧，英文扩写一个都撞不上，于是「命中得很准」反而被自己拖到线下。
    实测「松下a6l编码器报警代码是多少」对一条完全对题的中文笔记覆盖率只有 **0.328**
    （< `WEAK_COVER_RATIO` 0.34），两轮问答各白跑一次联网，答案一个字都没变。
    反过来英文手册 + 中文问句，只有英文侧（含扩写）能命中字面。两侧各算各的、取较大值，
    两种语言都还原成「说的是不是同一件事」。

    品牌词不进分母：`acs` 这种词在任何一本 ACS 手册里都命中，算进去等于白送覆盖率
    （问「ACS 有什么产品」靠一个品牌词就能凑出满分）。
    """
    words = toc_index._tokens(question or "", set(toc_index._BRAND_WORDS))
    if not words:
        return 1.0          # 问题里没有可用实词 → 不据此判弱（保守）
    blob = " ".join(
        f"{c.get('content') or ''} {c.get('title_path') or ''} {c.get('manual_name') or ''}"
        for c in chunks
    ).lower()
    groups: dict[bool, dict[str, float]] = {True: {}, False: {}}
    for t, w in words.items():
        groups[bool(_CJK_RE.search(str(t)))][t] = w
    best = 0.0
    for ws in groups.values():
        total = sum(ws.values())
        if not total:
            continue
        hit = sum(w for t, w in ws.items() if str(t).lower() in blob)
        best = max(best, hit / total)
    return best


# 泛词不进字面证据表（2026-12-08）：这些词在几乎每篇笔记/每本手册里都有，
# 命中它们等于没命中。实测「现象」这轮捞回的 2 条块 top rerank 只有 0.003，
# 若把「现象」当字面证据就会把一批无关块保下来，比联网更糟。
_LITERAL_STOP = {
    "问题", "现象", "原因", "处理", "方法", "参数", "设置", "说明", "注意", "报警", "故障",
    "情况", "介绍", "使用", "配置", "调试", "功能", "作用", "原理", "区别", "对比", "资料",
    "内容", "文档", "笔记", "手册", "步骤", "检查", "排查", "解决", "建议", "型号", "品牌",
}


def _literal_term(question: str) -> str:
    """问题本身是不是「一个具体术语」（抖动 / 异响 / 回零 / 换相 / E_TYPE）。

    只有这种问句才走字面命中豁免：长问句里实词多，随便一个词沾上都能算命中，
    那就等于关掉了弱命中判定。泛词（现象 / 问题 / 参数…）一律不算。
    """
    text = branding.strip_brand_names(question or "")
    text = _QUESTION_WORD_RE.sub(" ", text)
    text = _INSTRUCTION_RE.sub(" ", text)
    term = "".join(re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", " ", text).split())
    # 把夹在里面的泛词摘掉：「抖动怎么处理」→「抖动处理」→「抖动」；「参数设置」→ 空。
    for w in sorted(_LITERAL_STOP, key=len, reverse=True):
        if w in term and len(term) - len(w) >= 2:
            term = term.replace(w, "")
    if not (2 <= len(term) <= 8):
        return ""
    return "" if term in _LITERAL_STOP else term


_NO_CONTENT_RE = re.compile(
    r"什么样|啥|什么|问题|描述|情况|现象|怎样|怎么|如何|哪些|哪个|多少|是否|"
    r"介绍|说明|一下|详细|具体|请|帮我|说说|看看|有没有|有什么|"
    r"这|那|个|该|可以|能|是|的|了|吗|呢|吧|啊|呀"
)


_HEADER_ALIASES = {
    # 表头（用户自己的叫法）→ 笔记里实际的小节名
    "问题描述": "现象",
    "问题现象": "现象",
    "客户描述": "现象",
    "解决方法": "处理 排查步骤",
    "解决方案": "处理 排查步骤",
    "排查过程": "排查步骤",
    "处理结果": "处理 结论",
}


def _header_alias(question: str) -> str:
    """问题里出现的表头词 → 笔记里对应的小节名（空格分隔，可能多个）。"""
    q = question or ""
    for key, alias in _HEADER_ALIASES.items():
        if key in q:
            return alias
    return ""


def _no_content_words(question: str) -> bool:
    """问句里是不是「一个能拿去检索的实词都没有」（2026-12-09）。

    售后对话里真实出现过的两句：「什么问题」「问题描述」。这类问句没有主语也没有现象，
    数据库里**必然** 0 命中——不是资料缺，是问题没说完。旧行为是「没命中就联网」，
    于是拿着原句去搜，拿回来的是词典释义和问答平台的「什么问题都可以问我」，
    模型再照着网页答一遍，比直接反问更浪费用户时间。

    只判断「剥掉问句骨架后还剩什么」：剩 ≥2 个汉字（回零/飞拍/换相）、或英文标识符
    （E_TYPE）、或两位以上数字（3314）就算有内容。ACS 这类品牌词剥掉——单靠品牌词
    构不成问题（「ACS 什么问题」仍然该反问）。
    """
    text = branding.strip_brand_names(question or "")
    rest = _NO_CONTENT_RE.sub("", text)
    if len(re.findall(r"[\u4e00-\u9fff]", rest)) >= 2:
        return False
    if re.search(r"[A-Za-z]{3,}|\d{2,}", rest):
        return False
    return True


def _should_clarify(scope: dict, subject: list[str] | None, question: str) -> bool:
    """无实词问句要不要改成反问（而不是联网/硬答）。

    三个前提（2026-12-09 实测后收紧）：
    ① **必须全库**——「什么问题」在「当前笔记」范围里是有意义的（就是这篇记了什么，
       q10/q11/q12 靠这个），只有全库才是没头没脑；
    ② **表头同义词没命中**——「问题描述」全库问是有解的（笔记里有「现象」小节），
       那一档交给 `_HEADER_ALIASES`；
    ③ **没有承接设备**——上一轮交代过对象，交给模型按历史答。
    """
    return (_scope_is_all(scope) and not subject
            and not _header_alias(question) and _no_content_words(question))


def _literal_hits(chunks: list[dict], question: str) -> list[dict]:
    """正文里**字面写着**问题那个词的片段。

    精排（bge-reranker）对两字中文词天然低分：实测「抖动」命中 3 条自带「抖动」的块
    （拉普拉斯-光伏、芯晖-晶圆检测、manual125 Application Note），精排只给 0.31/0.17/0.15；
    「异响」命中 2 条（芯晖-半导体、manual124 控制器硬件故障），只有 0.10/0.09。
    按分数它们全被判「证据过弱」→ 联网 → 再被「库外话题」整批清掉，于是笔记明明写了
    也答不出来（答的是网页词典释义）。字面命中比精排分硬，必须单独认。
    """
    term = _literal_term(question)
    if not term:
        return []
    low = term.lower()
    return [c for c in chunks if low in (c.get("content") or "").lower()]


def _has_literal_evidence(chunks: list[dict], question: str) -> bool:
    """字面证据是否够硬：命中块 ≥2 条，或命中块里有笔记（笔记是「这个客户/项目遇到的事」）。

    单条通用手册块里出现一次同名不等于答案（手册里「抖动」多是滤波参数表），
    所以 ≥1 条笔记或 ≥2 条块才算数。
    """
    hits = _literal_hits(chunks, question)
    if not hits:
        return False
    return len(hits) >= 2 or any(c.get("note_path") for c in hits)


def _weak_hit(chunks: list[dict], result: dict, question: str = "",
              device_covered: bool = False) -> bool:
    """本地命中了、但证据弱到说明不了问题（库里有这个品牌，只是没这条内容）。

    目录映射（catalog）命中的块分数天然偏低（跨语言 0.2~0.6），它们是「按语义猜到的
    章节」，不能因为分数低就判成未命中——那会把「位置触发 → PEG」这类最好的召回也丢掉。
    专题型问题（result["topical"]）另用一档更低的阈值，理由见 TOPICAL_WEAK_RERANK。

    开 reranker 时沿用精排分阈值。**关 reranker 时不再直接放行**（2026-12-07）：
    精排分不存在，但向量余弦和问题实词覆盖率还在，用双闸判——两闸同时成立才算弱，
    否则「库外问题」这一整类永远触发不了联网，模型只能拿无关笔记硬答。

    `device_covered`（2026-12-09）：本轮是省略式追问（「检测编码器位置反了，报警是什么」），
    设备名是上一轮带过来的，而本地片段**确实在讲这台设备**。这时覆盖率天然测不准——
    问题里没有主语，片段与问题只在「编码器 / 报警」上相交，实测 0.24 落在 0.34 线下，
    于是同一轮问题被送去联网、拿回来的内容和本地那条一模一样。
    设备对上了就别再拿「问题实词覆盖率」当闸：那是给首问用的，追问的判据是「是不是同一台设备」
    （`topic_carry.covers`，已在 worker 里算过，捞错设备的走 off_topic，不从这里放行）。
    """
    if not chunks or result.get("catalog"):
        return False
    # 结构性证据比分数更硬，一律不判弱：页索引按标题定位到的页、目录路按章节取到的页、
    # 目录映射猜中的节。实测「ACS 回零」精排 0.421 会被判弱，而页索引把它排第一。
    # 客户名/项目名命中的笔记同样豁免：那整篇就是答案（客户名不在正文里，覆盖率闸天然为 0，
    # 不豁免会把「易高」这类问题判成库外、送去联网）。
    # 章节向量命中（secv_hit）**不**算结构性证据：它只是「去这一页看看」，余弦 0.35~0.45
    # 在完全无关的问题上也会出现（实测「郑州美食推荐」对「Bode 图」0.388，曾把这条库外题
    # 误判成 strong_local）。整页仍参与下面的精排分/覆盖率判定——q24 的 #111 讲义靠 0.675
    # 过关，q34 的整页精排 0.005 照样判弱。
    strict = [c for c in chunks if not c.get("secv_hit")]
    if any(c.get("page_hit") or c.get("toc_hit") or c.get("catalog_hit")
           or c.get("note_title_hit") for c in strict):
        return False
    # 章节向量里「够近」的那几节仍算证据（2026-12-08）：关精排时整页块没有 similarity，
    # 覆盖率对跨语言又是天然 0，不认这一条，「Agito 位置触发怎么调」会把章节向量召回的
    # #110（cos 0.48）整批判弱丢掉（实测品牌回退集 @10 ✓ → ✗）。0.45 是「明显相关」的分界：
    # 无关问题（郑州美食推荐 0.388）仍在线上，正常相关（0.48）过关。
    if any(c.get("secv_hit") and float(c.get("secv_cos") or 0) >= SECV_WEAK_COS
           for c in chunks):
        return False
    # 字面命中同样是硬证据（2026-12-08）：问句就是那一个词，片段正文里明明白白写着它，
    # 精排分低是因为「两字中文词 × 长英文块/短笔记」这种组合本来就不给高分，不是没命中。
    if _has_literal_evidence(chunks, question):
        return False
    if result.get("reranked"):
        top = max((float(c.get("rerank_score") or 0) for c in chunks), default=0.0)
        threshold = TOPICAL_WEAK_RERANK if result.get("topical") else WEAK_HIT_RERANK
        return top < threshold
    # 无精排分：双闸。只有向量路收回来的块带 similarity，纯关键词命中的块没有。
    sims = [float(c["similarity"]) for c in chunks if c.get("similarity") is not None]
    if sims and max(sims) >= VECTOR_WEAK_SIM:
        return False            # 分数闸不成立 → 当命中处理（保守）
    if device_covered:
        return False            # 省略式追问且设备对上了：覆盖率测不准，见 docstring
    return _coverage_ratio(chunks, question) < WEAK_COVER_RATIO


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


# ---- 售后笔记总览排序（2026-12-16 需求） ------------------------------------
# 客户/品牌/项目总览类问答（命中整篇售后笔记、非单节命中）需要固定版式：
#   项目按「客户 + 项目」名称升序 → 每个项目先配置 → 未标日期旧记录（排最前）→ 日期小节从早到晚。
# 模型自己按检索分排序会得到 12-16、11-28、12-02、12-01 这种乱序（用户截图），
# 所以在送 prompt 之前就把块按上述顺序排好（引用编号随之确定），并写死输出格式。
_NOTE_DATE_RE = re.compile(r"(20\d{2})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})")
_NOTE_CONFIG_TITLES = {"配置", "配置:", "配置："}


def _is_note_overview(chunks: list[dict]) -> bool:
    """是否命中「整篇售后笔记总览」：有 note_title_hit 且不是单节命中。"""
    return (
        any(c.get("note_title_hit") and c.get("note_path") for c in chunks)
        and not any(c.get("note_section_hit") for c in chunks)
    )


def _note_title_last(title_path: str | None) -> str:
    parts = [s.strip() for s in (title_path or "").split(" / ") if s.strip()]
    return parts[-1] if parts else ""


def _note_section_date(title_path: str | None) -> date | None:
    """从标题末段取日期（如『项目 / 2026-12-01 新问题标题』），取不到按未标日期处理。"""
    m = _NOTE_DATE_RE.search(_note_title_last(title_path))
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _is_note_header_chunk(chunk: dict) -> bool:
    """笔记开头的 `# 标题` + `> 售后支持卡片 |` 占位块（总览里不需要复述）。"""
    title = chunk.get("title_path") or ""
    if " / " in title:
        return False
    lines = [ln.strip() for ln in (chunk.get("content") or "").splitlines() if ln.strip()]
    if not lines or not lines[0].startswith("# "):
        return False
    return all(ln.startswith("# ") or ln.startswith(">") for ln in lines)


def _note_listing_pos(chunk: dict) -> tuple:
    """同一项目内的原始位置（直接按笔记内 seq，跨笔记再按 path 兜底）。"""
    seq = chunk.get("seq")
    return (
        chunk.get("note_path") or "",
        seq if isinstance(seq, int) else 10**9,
        chunk.get("id") or 0,
    )


def order_note_chunks_for_listing(
    conn, chunks: list[dict]
) -> list[dict]:
    """按「项目 → 配置 → 未标日期旧记录 → 日期升序」重排售后笔记块。

    只处理带 note_title_hit 的笔记块；其它来源的块原样接在末尾。
    同一笔记分组键为 (customer, project)（与需求确认一致：客户+项目，名称升序）。
    """
    note_chunks = [c for c in chunks if c.get("note_title_hit") and c.get("note_path")]
    rest = [c for c in chunks if not (c.get("note_title_hit") and c.get("note_path"))]
    if not note_chunks:
        return chunks

    meta: dict[str, tuple[str | None, str | None]] = {}
    missing = {
        c.get("note_path") for c in note_chunks
        if not (c.get("customer") and c.get("project"))
    }
    if missing and conn is not None:
        try:
            for p in missing:
                row = conn.execute(
                    "SELECT customer, project_name FROM note_file WHERE path=?", (p,)
                ).fetchone()
                meta[p] = (row["customer"], row["project_name"]) if row else (None, None)
        except sqlite3.OperationalError:
            pass

    groups: dict[tuple[str, str], list[dict]] = {}
    for c in note_chunks:
        p = c.get("note_path") or ""
        cust = (c.get("customer") or meta.get(p, (None, None))[0] or "").strip()
        proj = (c.get("project") or meta.get(p, (None, None))[1] or "").strip()
        groups.setdefault((cust, proj or p), []).append(c)

    ordered: list[dict] = []
    for key in sorted(groups):
        items = sorted(groups[key], key=_note_listing_pos)
        non_header = [c for c in items if not _is_note_header_chunk(c)]
        if non_header:
            items = non_header
        config: list[dict] = []
        undated: list[dict] = []
        dated: list[tuple[date, tuple, dict]] = []
        for c in items:
            last = _note_title_last(c.get("title_path"))
            if last in _NOTE_CONFIG_TITLES:
                config.append(c)
                continue
            d = _note_section_date(c.get("title_path"))
            if d is None:
                undated.append(c)
            else:
                dated.append((d, _note_listing_pos(c), c))
        dated.sort(key=lambda it: (it[0], it[1]))
        ordered.extend(config)
        ordered.extend(undated)
        ordered.extend(c for _, _, c in dated)
    ordered.extend(rest)
    return ordered


def _note_project_labels(chunks: list[dict]) -> list[str]:
    """按已排好序的块提取项目展示名（客户-项目），保持出现顺序、去重。"""
    labels: list[str] = []
    for c in chunks:
        if not (c.get("note_title_hit") and c.get("note_path")):
            continue
        cust = (c.get("customer") or "").strip()
        proj = (c.get("project") or "").strip()
        label = f"{cust}-{proj}" if cust and proj else (c.get("note_path") or "")
        if label not in labels:
            labels.append(label)
    return labels


# 总览专用 system 附言：覆盖 SYSTEM_PROMPT 第 2h 条的通用「最多5节」排版，
# 否则模型会按通用主题分节规则重新组织，把项目/日期顺序打乱。
_NOTE_LIST_PROMPT_SUFFIX = (
    "\n8. 售后笔记总览（本次适用）：忽略第 2h 条的主题分节与最多 5 节限制，"
    "严格按用户消息中给出的项目顺序与「项目 → 配置 → 未标日期旧记录 → 日期从早到晚」结构输出，"
    "其中「未标日期（旧记录）」与每个日期小节标题必须用三级 Markdown 标题（###），"
    "不得自行重排项目或日期小节。"
)


def _compose_user(question: str, chunks: list[dict], subject: list[str] | None = None,
                  off_device: list[str] | None = None, clarify: bool = False) -> str:
    parts = []
    if clarify:
        # 无实词问句（2026-12-09）：「什么问题」「问题描述」这类，本地 0 命中、联网也只有垃圾。
        # 这里明确要求反问，否则模型会照 SYSTEM_PROMPT 的兜底写「知识库中未找到相关依据」——
        # 用户看到的是「你没资料」，实际是「你没说清问什么」，两件事完全不同。
        parts.append(
            "（注意：本次问题里没有可以检索的实词——没有客户名、设备型号、指令名，"
            "也没有具体现象，所以没有资料可引。**不要**联网、**不要**编造、"
            "**不要**回答「知识库中未找到相关依据」。请用一两句话反问用户，"
            "问清他想了解哪一家客户、哪台设备或哪个具体现象；"
            "若对话历史里出现过明确的客户或设备，可以顺带问他是不是指那个。）\n"
        )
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
    # 笔记小节命中（2026-12-08）：问题本身就是这一节的名字（「排查步骤」「配置」），
    # 资料已经取到整节。不加这句模型会当「只写了两个字、信息不足」而回问澄清——
    # 实测问「配置」时它一边复述配置内容一边说「无法给出针对性回答」，等于白检索。
    _secs = sorted({c.get("note_section") for c in chunks
                    if c.get("note_section_hit") and c.get("note_section")})
    if _secs:
        parts.append(
            f"（本次命中的是笔记小节「{'、'.join(_secs)}」，问题就是这一节的名字："
            f"请直接把这些小节的内容原样整理成答案——有哪几项就列哪几项，"
            f"不要回问澄清，也不要答「未找到」。）\n"
        )
    # 客户名/项目名命中（2026-12-08）：整篇笔记已经全在资料里，用户问「安图生物」要的是
    # **清单**（那天、哪个项目、什么问题、怎么处理的）。只写「归纳」模型会合成一段笼统
    # 总结，用户看到的就是「我的笔记好像没被用上」。小节命中时不加（那一节才是答案）。
    _notes = sorted({c.get("note_path") for c in chunks
                     if c.get("note_title_hit") and c.get("note_path")})
    if _notes and not _secs:
        projects = _note_project_labels(chunks)
        project_order = " → ".join(projects) if projects else "、".join(_notes)
        parts.append(
            f"（本次命中的是售后笔记原文，共 {len(_notes)} 篇、{len(projects)} 个项目；"
            f"资料块已按下面的固定顺序排好，请严格照此输出，不得自行重排：\n"
            f"1. 按项目依次输出，项目顺序固定为：{project_order}。每个项目单独一节，"
            f"标题用「## 一、客户-项目」（序号依次递增）；\n"
            f"2. 每个项目最先输出加粗的「**配置**」：摘录该项目笔记顶层「## 配置」小节的原文条目"
            f"（没有则写「配置：未记录」）；配置只在这里出现一次，下面的日期小节里不要再写配置；\n"
            f"3. 配置之后、带日期小节之前，先输出一条三级标题「### 未标日期（旧记录）」：把该项目顶层未标日期的"
            f"旧小节（现象、排查步骤、注意、后续等）按原文合并列出（没有则省略这一条）；\n"
            f"4. 之后按日期从早到晚输出带日期的小节：每个日期标题都写成三级标题"
            f"「### 原标题」（如「### 2026-11-28 新问题标题」，保留笔记原标题文字，不要用加粗代替），"
            f"按原文逐字段列出现象、排查、处理、结果、待跟进等；不得改日期、不得乱序、"
            f"不得遗漏任何一个日期小节；\n"
            f"5. 所有项目都列完后，再用一两句归纳共同点。不要把几个项目合并成笼统总结，"
            f"不要回问澄清，也不要答「知识库中未找到」。）\n"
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
                # 权威基准（2026-12-15，融合 Wiki 口径）：手册条目标「权威基准」，
                # 笔记条目标「参考，非手册原文」，让模型能按层级判断冲突与标注来源。
                src = f"手册《{c.get('manual_name') or c['manual_id']}》"
                if c.get("page"):
                    src += f" 第 {c['page']} 页"
                src += "（权威基准）"
            else:
                src = f"笔记 {c['note_path'] or '未知'}（参考，非手册原文）"
            title = f" · {c['title_path']}" if c["title_path"] else ""
            parts.append(f"[{i}] 来源：{src}{title}\n{c['content']}\n")
    else:
        parts.append("（本次检索未命中新资料，请结合对话历史回答；历史中的资料不足以回答时，"
                     "明确说明\"知识库中未找到相关依据\"。）")
    parts.append(f"\n用户问题：{question}")
    return "\n".join(parts)


def _build_prompt(question: str, chunks: list[dict], history: list[dict] | None = None,
                  subject: list[str] | None = None,
                  off_device: list[str] | None = None,
                  clarify: bool = False) -> list[dict]:
    """多轮 prompt：system（溯源规则）+ 会话历史（上下文记忆）+ 本次资料与问题。

    技术类问题（A/B 融合 Wiki 口径）：system 末尾追加来源分层与权威基准两条规则。
    """
    system = SYSTEM_PROMPT
    if _is_technical_question(question, chunks):
        system += _TECH_PROMPT_SUFFIX
    if _is_note_overview(chunks):
        system += _NOTE_LIST_PROMPT_SUFFIX
    messages = [{"role": "system", "content": system}]
    messages.extend(history or [])
    messages.append({"role": "user",
                     "content": _compose_user(question, chunks, subject, off_device, clarify)})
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

    字段一律 `.get()` 取值（2026-12-15）：补齐路（示例/页级/目录）贡献的合成块字段
    比检索块少，任一通道漏键都不该让整轮答案作废——缺字段的结果只是这一条引用
    少个标签，不是答不出来。
    """
    for seq, c in enumerate(chunks, 1):
        manual_id = c.get("manual_id")
        note_path = c.get("note_path")
        chunk_id = c.get("id")
        params = (
            message_id, seq, c.get("source_type") or ("manual" if manual_id else "note"),
            note_path or ((c.get("manual_name") or f"手册#{manual_id}") if manual_id else "未知"),
            c.get("title_path"), c.get("page"), (c.get("content") or "")[:200],
            note_path, manual_id,
            # 页级回填的合成块 id 是负数（不对应 chunk 表行），写进去会撞外键；
            # 引用仍然可溯源到「手册 + 页码」，只是没有具体块 id。
            chunk_id if isinstance(chunk_id, int) and chunk_id > 0 else None,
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
        # 诊断列（trace_json / channels_json）：老库若还没跑迁移（理论上不会，启动即迁移），
        # 缺哪列就去掉哪列退回写入——诊断数据不值得让问答失败。
        trace_json = json.dumps(result.get("trace") or {}, ensure_ascii=False)
        channels = json.dumps({
            "channels": result.get("channels") or [],
            "failures": result.get("failures") or [],
        }, ensure_ascii=False) if result.get("channels") is not None else None
        cols = ["message_id", "session_id", "question", "search_q", "expanded",
                "expanded_src", "scope_json", "chunk_ids", "chunk_count", "top_score",
                "reranked", "vector_used", "elapsed_ms", "catalog", "channels_json",
                "trace_json", "created_at"]
        vals = [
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
            channels,
            trace_json,
            _now(),
        ]

        def _write_log(use_cols: list[str], use_vals: list) -> None:
            upd = " ON CONFLICT(message_id) DO UPDATE SET " + ", ".join(
                f"{c}=excluded.{c}" for c in use_cols if c != "message_id")
            conn.execute(
                f"INSERT INTO rag_retrieval_log ({', '.join(use_cols)})"
                f" VALUES ({','.join('?' * len(use_cols))})" + upd,
                use_vals,
            )

        try:
            _write_log(cols, vals)
        except sqlite3.OperationalError as e:
            msg = str(e)
            drop = {c for c in ("channels_json", "trace_json") if c in msg}
            if not drop:
                raise
            keep = [i for i, c in enumerate(cols) if c not in drop]
            _write_log([cols[i] for i in keep], [vals[i] for i in keep])
        conn.commit()
        return True
    except sqlite3.Error as e:  # noqa: BLE001 —— 含 database is locked
        logger.warning("检索日志写入失败（不影响回答）：%s", str(e)[:140])
        return False


def update_retrieval_trace(conn, message_id: int, trace: dict) -> bool:
    """补写轨迹里「检索之后才知道」的那几段（联网判定 / prompt 规模 / 无命中原因）。

    log_retrieval 在 retrieve() 一返回就写（那时还没判联网，晚了会漏掉「零命中直接返回」
    的分支），这里再补一次：先写后补，两次都是 best-effort，失败只 warning。
    """
    if not trace:
        return False
    try:
        cur = conn.execute("UPDATE rag_retrieval_log SET trace_json=? WHERE message_id=?",
                           (json.dumps(trace, ensure_ascii=False), message_id))
        conn.commit()
        return cur.rowcount > 0
    except sqlite3.Error as e:  # noqa: BLE001
        logger.warning("检索轨迹补写失败（不影响回答）：%s", str(e)[:140])
        return False


_TRACE_LIST_COLS = ("message_id", "session_id", "question", "search_q", "chunk_count",
                    "top_score", "reranked", "vector_used", "elapsed_ms", "feedback",
                    "created_at")


def retrieval_trace(conn, message_id: int) -> dict | None:
    """单条消息的完整检索轨迹（GET /api/rag/traces/{message_id}）。

    没有检索记录（比如旧消息、或生成前就失败）返回 None，由 API 层转 404。
    trace_json 为空时 trace 返回 None——那种行是 v19 之前写的历史数据，
    仍然要能返回（chunk_ids / top_score 还能看），不要让整个接口失败。
    """
    row = conn.execute(
        f"SELECT {', '.join(_TRACE_LIST_COLS)}, chunk_ids, catalog, trace_json"
        " FROM rag_retrieval_log WHERE message_id=?",
        (message_id,),
    ).fetchone()
    if row is None:
        return None
    data = dict(row)
    for key in ("chunk_ids", "catalog", "trace_json"):
        raw = data.get(key)
        if not raw:
            data[key] = None
            continue
        try:
            data[key] = json.loads(raw)
        except (TypeError, ValueError):
            data[key] = None        # 半截 JSON（写入时被中断）不该让接口 500
    data["trace"] = data.pop("trace_json")
    return data


def list_traces(conn, limit: int = 20) -> list[dict]:
    """最近的检索记录（不含轨迹全文）：诊断时先看列表定位到某条，再取详情。"""
    limit = max(1, min(int(limit or 20), 200))
    rows = conn.execute(
        f"SELECT {', '.join(_TRACE_LIST_COLS)},"
        " (trace_json IS NOT NULL) AS has_trace"
        " FROM rag_retrieval_log ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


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
    # 识别用词表（不是产品列表视图）：问句里点名「正运动」但没有对应手册时也要收窄，
    # 让检索干净地落空并触发联网兜底，而不是在全库里捞别的品牌凑数（2026-12-13）。
    resolved_scope = branding.resolve_scope(
        scope, question, known=branding.recognition_brands(), context=ctx_snap,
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
                              history_hint=prev_question, conn_factory=conn_factory)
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
            # 目录路同样豁免：命中「Homing Methods」这节并不代表这页正文里写着「回零」。
            concept_groups = query_expand.glossary_groups(query_expand.normalize(question))
            concept_missing = bool(chunks) and not result.get("catalog") \
                and not result.get("toc") and _concept_missing(chunks, concept_groups)
            if concept_missing:
                logger.info("本地 %d 条片段未覆盖问题概念（%s），按未命中处理",
                            len(chunks), " / ".join("|".join(g[:2]) for g in concept_groups))

            # 联网兜底（2026-12-05）：本地搜不到 / 捞错了设备 / 命中太弱，才花这次钱。
            # search() 在开关关闭/未配 Key 时直接返回 []，异常也吞在里面，不阻断问答。
            weak_hit = _weak_hit(chunks, result, question,
                                 device_covered=bool(subject) and not off_topic)
            if weak_hit:
                top = max((float(c.get("rerank_score") or c.get("similarity") or 0)
                           for c in chunks), default=0.0)
                logger.info("本地命中证据过弱（top %.3f，reranked=%s），按未命中处理",
                            top, bool(result.get("reranked")))
            web_chunks: list[dict] = []
            web_q: str | None = None
            web_ms = 0
            # 客户名/项目名命中的笔记是「这一整篇就是答案」：不再联网。客户名不在正文里，
            # 覆盖率闸与精排分都天然偏低，不豁免就会把「易高」送去搜成德国 ELGO 编码器。
            note_hit = any(c.get("note_title_hit") for c in chunks)
            if note_hit:
                logger.info("命中客户/项目笔记（%s），按笔记作答、不联网",
                            "、".join(sorted({c.get("note_path") or "" for c in chunks
                                              if c.get("note_title_hit")})))
            # 无实词问句（「什么问题」「问题描述」）：本地必然 0 命中，联网也只会拿回
            # 词典释义，正解是反问。前提见 `_should_clarify`。
            # 这里**不等 chunks 为空**：目录/向量路对任何问句都能撞回几条（「什么问题」实测取回
            # 4 条目录命中的碎页），那种命中不是证据，留着只会让模型照着碎页编。
            clarify = _should_clarify(scope, subject, question)
            if clarify:
                logger.info("问句没有可检索的实词（%r）且是全库范围：不联网、反问澄清", question)
                chunks = []
            if (not chunks or off_topic or weak_hit or concept_missing) and not note_hit \
                    and not clarify:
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
                web_ms = int((time.perf_counter() - t_web) * 1000)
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
            if concept_missing and web_chunks and not note_hit:
                # 概念缺失时同理：只命中大词的块不能跟着网络结果一起进 prompt。
                kept = _drop_uncovered(chunks, concept_groups)
                if len(kept) != len(chunks):
                    logger.info("丢掉 %d 条只命中大词的片段（未覆盖问题概念）",
                                len(chunks) - len(kept))
                chunks = kept

            if weak_hit and not focus and not off_topic and web_chunks and not note_hit \
                    and not _has_literal_evidence(chunks, question) \
                    and _scope_is_all(scope):
                # 库外话题（2026-12-07）：问题里没有设备/品牌线索（focus 为空），本地是
                # 「沾边就进」——实测「郑州美食推荐」捞回 22 条 C#/Markdown/部署笔记。
                # off_topic 要求 focus 非空、_drop_uncovered 要求术语组非空，都管不到这一类，
                # 于是这些无关块会排在网络条目前面进 prompt：模型要么照着编程笔记答，
                # 要么逐条声明「资料 [5] 出现了郑州，但不能作为依据」——白占 context。
                # 有网络结果时整批丢掉，只留网络条目；没网络结果则原样保留（可能真沾边）。
                #
                # **只在全库范围清**（2026-12-09）：用户已经指定了范围，就不存在「库外话题」——
                # 实测 q12「有什么问题」在「当前笔记 = 聚康-3D打印」下取到 2 段「新问题标题」，
                # 精排 0.061 被判弱，联网拿回 10 条「什么问题都可以问我」这类页，随后本地那 2 段
                # 被整批清掉：用户指着一篇笔记问「有什么问题」，最后答案全来自网络。
                logger.info("库外话题：丢掉 %d 条无关本地片段，只用联网结果", len(chunks))
                chunks = []

            # 轨迹后半段（trace v1）：联网判定与材料构成。retrieve() 只管本地召回，
            # 「为什么去联网 / 搜的是哪句 / 拿回几条 / 最后喂给模型的是哪批」只有这里知道。
            trace = result.get("trace")
            if isinstance(trace, dict):
                # 回退那轮已经写了 dict（含 reason / first_round），不要用 bool 覆盖掉；
                # 没回退时补一个 false，前端/统计才能统一按对象读。
                if not isinstance(trace.get("brand_fallback"), dict):
                    trace["brand_fallback"] = {"triggered": bool(result.get("brand_fallback"))}
                trace["elapsed_total_ms"] = elapsed_ms   # worker 实测，含回退那一整轮
                trace["gates"] = {"off_topic": off_topic, "weak_hit": weak_hit,
                                  "concept_missing": concept_missing, "note_hit": note_hit,
                                  "clarify": clarify}
                trace["web"] = {"enabled": search_service.enabled(conn), "query": web_q,
                                "triggered": bool(web_chunks), "count": len(web_chunks),
                                "ms": web_ms}
                trace["selected"] = {"local": len(chunks), "web": len(web_chunks)}
                update_retrieval_trace(conn, message_id, trace)

            if (not chunks or off_topic or concept_missing) and not web_chunks and not history \
                    and not clarify:
                # 首问且本地+联网都没命中：明确未找到（不浪费 LLM 调用）。
                # off_topic / concept_missing 也走这里——本地那几条要么是别的设备，
                # 要么只命中了大词（PLC）没答到具体概念（探针回零），拿来回答只会更误导。
                web_tried = search_service.enabled(conn)
                # 无命中建议（2026-12-09）：原来只有一句「请换关键词」，用户照做也还是问不出来。
                # 分三种情况给可执行的下一步——「机器里没有这份资料」「资料在但没讲这个」「两者都有」，
                # 它们的修法完全不同（加索引位置 / 换手册用语 / 说清设备）。
                if off_topic and focus:
                    hint = (f"知识库里没有「{'、'.join(focus)}」的资料。"
                            f"确认相关手册/笔记所在的文件夹已加入「数据库索引位置」，"
                            f"入库后这类问题就能在本地回答。")
                elif concept_missing:
                    hint = ("资料里有相关手册，但没讲到这个问题里的具体概念。"
                            "换成手册里的英文术语（如 E_TYPE、HOMEDEF）再问一次，命中率更高。")
                else:
                    hint = ("请补上具体设备/型号或现象（例如「A6L 编码器报警 Err44」），"
                            "或把范围切到「全部」再试。")
                _finish_message(
                    conn, message_id, session_id,
                    ("知识库中未找到相关依据" if not web_tried else
                     "知识库中未找到相关依据，联网搜索也没有返回可用结果")
                    + "。" + hint,
                    "(no-hit)",
                )
                if isinstance(trace, dict):
                    trace["no_hit_reason"] = "local_and_web_empty"
                    update_retrieval_trace(conn, message_id, trace)
                broker.publish("rag.stream", {"message_id": message_id, "delta": "", "done": True})
                return

            # 售后笔记总览：送模型前按「项目 → 配置 → 未标日期 → 日期升序」重排，
            # 引用编号（[i]）随之固定，与 _insert_citations 写入顺序一致。
            if _is_note_overview(chunks):
                chunks = order_note_chunks_for_listing(conn, chunks)
            # 网页条目的编号接在本地片段之后（[1..n] 本地，[n+1..] 网络），
            # 与 _insert_web_citations 的 seq 口径一致
            materials = chunks + web_chunks
            # 只有「本地捞错了设备、联网也没有结果」时才提醒模型：剩下的片段跟本轮设备无关。
            # 有网页结果时已经换成了正确的来源，不用再打这个补丁。
            messages = _build_prompt(question, materials, history, subject,
                                     off_device=focus if (off_topic and not web_chunks) else None,
                                     clarify=clarify)
            if isinstance(trace, dict) and clarify:
                trace["no_hit_reason"] = "no_content_words"
            # prompt 规模也进轨迹：12k 预算 / 截断是否真的发生，只有字数能说明
            if isinstance(trace, dict):
                trace["prompt"] = {"messages": len(messages),
                                   "chars": sum(len(str(m.get("content") or "")) for m in messages)}
                update_retrieval_trace(conn, message_id, trace)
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
            # 引用落库是「增强」不是「前提」：写不进去也要保住正文，最多这次没来源标签。
            # 捕获面放宽到 Exception（2026-12-15）：此前只抓 sqlite3.Error，补齐路缺键的
            # KeyError 绕过降级，把生成好的正文兜底成「生成失败（model_error）：内部错误」。
            # 任何写引用异常都按「无标签」降级，warning 留痕以便回头查字段契约。
            try:
                conn.execute("BEGIN")
                _insert_citations(conn, message_id, chunks)
                conn.commit()
            except Exception as e:  # noqa: BLE001 —— 含 database is locked 与字段缺失
                logger.warning("引用落库失败，本次回答保留正文、无来源标签：%r", str(e)[:160])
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
                except Exception as e:  # noqa: BLE001 —— 同上，字段缺失也降级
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
