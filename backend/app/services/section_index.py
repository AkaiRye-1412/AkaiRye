"""章节向量索引（P1-5）：问题 → 章节标题语义 → 页码范围。

与 toc_index 的分工：
- `toc_index.lookup` 是按标题字面/术语匹配，便宜、精确，但「飞拍 / 位置触发」这类
  黑话在标题里没有对应词时 0 命中；
- `catalog` 是让 LLM 从章节清单里猜，2~4s 且结果不稳定（实测同一问题两次选不同节）；
- 本模块把章节标题做成小向量索引（当前约 4,600 条），先做 section-level 语义检索，
  命中后再交给 `toc_index.pages_of` / `rag_service._toc_rows` 取整页。

数据是派生的：源为 `manual_toc`（PDF 书签优先 / 标题派生兜底），可随时 rebuild；
不碰 chunk/chunk_fts/chunk_vec，不触发手册重切/重嵌。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from typing import Iterable

from app.services import config_service, indexer

logger = logging.getLogger(__name__)

# 与迁移 v18 的占位维度一致；实际维度以 embedding 模型返回为准（R4）
DEFAULT_DIM = 1024
# 章节向量召回后默认的余弦下限：低于此值不交给取页（避免把“标题里有个泛词”的章节
# 整页塞进 prompt）。可在设置页扩展；当前先用常量，评测后再调。
MIN_SCORE = 0.35
# 每本手册最多几个章节，防止单一手册占满
PER_MANUAL = 4

_SCHEMA = """
CREATE TABLE IF NOT EXISTS manual_section (
  id           INTEGER PRIMARY KEY,
  manual_id    INTEGER NOT NULL REFERENCES manual(id),
  seq          INTEGER NOT NULL,
  level        INTEGER NOT NULL,
  title        TEXT    NOT NULL,
  path         TEXT,
  page         INTEGER NOT NULL,
  page_end     INTEGER NOT NULL,
  content_hash TEXT    NOT NULL,
  model_id     TEXT,
  dim          INTEGER NOT NULL DEFAULT 0,
  indexed_at   TEXT,
  UNIQUE(manual_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_manual_section_manual ON manual_section(manual_id, page);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _hash(title: str, path: str, page: int, page_end: int) -> str:
    raw = f"{title}|{path}|{page}|{page_end}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _vec_table_sql(dim: int) -> str:
    return f"CREATE VIRTUAL TABLE IF NOT EXISTS manual_section_vec USING vec0(embedding float[{dim}])"


def _declared_dim(conn) -> int | None:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='manual_section_vec'"
    ).fetchone()
    if row is None:
        return None
    m = re.search(r"float\[(\d+)\]", row["sql"] or "")
    return int(m.group(1)) if m else None


def _ensure_dim(conn, dim: int) -> None:
    """向量维度不一致时重建（与 chunk_vec 同一套 R4 自愈逻辑）。"""
    declared = _declared_dim(conn)
    if declared == dim:
        conn.execute(_vec_table_sql(dim))
        return
    conn.execute("DROP TABLE IF EXISTS manual_section_vec")
    conn.execute(_vec_table_sql(dim))
    conn.execute("UPDATE manual_section SET dim=0 WHERE dim != 0 AND dim != ?", (dim,))
    logger.info("manual_section_vec 维度 %s → %s，已重建（待重建章节向量）", declared, dim)


def ensure_schema(conn) -> bool:
    """建表（写操作）；sqlite-vec 不可用时只建元数据表，返回 False。"""
    conn.executescript(_SCHEMA)
    try:
        conn.execute(_vec_table_sql(DEFAULT_DIM))
        return True
    except Exception as e:  # noqa: BLE001 —— 向量扩展不可用：降级到字面/LLM
        logger.warning("manual_section_vec 建表失败（章节向量降级）：%s", e)
        return False


def available(conn) -> bool:
    """只读探测：章节元数据与向量表都有内容才启用（不在只读连接上建表）。"""
    try:
        if conn.execute("SELECT 1 FROM manual_section LIMIT 1").fetchone() is None:
            return False
        return conn.execute("SELECT 1 FROM manual_section_vec LIMIT 1").fetchone() is not None
    except Exception:  # noqa: BLE001 —— 表未建：静默降级
        return False


def _delete_ids(conn, manual_ids: Iterable[int] | None) -> None:
    """删除指定/全部章节的向量与元数据（调用方负责事务）。"""
    ids = sorted({int(x) for x in (manual_ids or []) if x})
    try:
        if ids:
            marks = ",".join("?" * len(ids))
            conn.execute(
                f"DELETE FROM manual_section_vec WHERE rowid IN "
                f"(SELECT id FROM manual_section WHERE manual_id IN ({marks}))",
                ids,
            )
            conn.execute(f"DELETE FROM manual_section WHERE manual_id IN ({marks})", ids)
        else:
            conn.execute("DELETE FROM manual_section_vec")
            conn.execute("DELETE FROM manual_section")
    except Exception:  # noqa: BLE001 —— 向量表可能不存在；元数据仍要清
        if ids:
            marks = ",".join("?" * len(ids))
            conn.execute(f"DELETE FROM manual_section WHERE manual_id IN ({marks})", ids)
        else:
            conn.execute("DELETE FROM manual_section")


def delete(conn, manual_ids: Iterable[int]) -> int:
    """手册删除时清理章节索引（调用方事务内执行，不 commit）。"""
    ids = sorted({int(x) for x in manual_ids if x})
    if not ids:
        return 0
    before = conn.execute(
        "SELECT count(*) c FROM manual_section WHERE manual_id IN (%s)"
        % ",".join("?" * len(ids)), ids
    ).fetchone()["c"]
    _delete_ids(conn, ids)
    return int(before or 0)


def rebuild(conn, manual_ids: list[int] | None = None) -> dict:
    """（重）建章节向量。只读 manual_toc，不碰 chunk/FTS/chunk_vec。

    - manual_ids 为空 → 全量 ready 手册；
    - 先算 embedding，再单事务删旧 + 写新（失败保留旧数据）；
    - embedding 未配置/失败 → 只写元数据、不写向量（章节向量路自动缺席）。
    """
    if not ensure_schema(conn):
        return {"manuals": 0, "sections": 0, "vectors": 0, "reason": "sqlite-vec 不可用"}

    ids = sorted({int(x) for x in (manual_ids or []) if x})
    where = "WHERE m.status='ready'"
    args: list = []
    if ids:
        where += " AND m.id IN (%s)" % ",".join("?" * len(ids))
        args = ids
    manuals = conn.execute(f"SELECT m.id, m.name FROM manual m {where} ORDER BY m.id", args).fetchall()

    items: list[dict] = []
    for m in manuals:
        mid = int(m["id"])
        try:
            rows = conn.execute(
                "SELECT seq, level, title, path, page, page_end FROM manual_toc"
                " WHERE manual_id=? ORDER BY seq",
                (mid,),
            ).fetchall()
        except Exception:  # noqa: BLE001 —— 目录表未建：跳过
            rows = []
        for r in rows:
            title = (r["title"] or "").strip()
            if not title:
                continue
            items.append({
                "manual_id": mid,
                "seq": int(r["seq"]),
                "level": int(r["level"] or 1),
                "title": title,
                "path": r["path"] or "",
                "page": int(r["page"] or 0),
                "page_end": int(r["page_end"] or r["page"] or 0),
                "content_hash": _hash(title, r["path"] or "", int(r["page"] or 0),
                                      int(r["page_end"] or r["page"] or 0)),
            })

    if not items:
        return {"manuals": len(manuals), "sections": 0, "vectors": 0, "reason": "无目录条目"}

    cfg = config_service.get_raw(conn, "embedding")
    model_id = str(cfg.get("model") or "(fts-only)")
    texts = [f"{it['title']}\n{it['path']}"[:600] for it in items]
    vectors: list[list[float]] | None
    try:
        vectors = indexer._embed_texts(conn, texts)  # noqa: SLF001 —— 与块向量共用客户端/限频
    except Exception as e:  # noqa: BLE001 —— 向量化失败：只写元数据，字面/LLM 路仍可用
        logger.warning("章节向量化失败（只写元数据）：%s", str(e)[:160])
        vectors = None
    if vectors is not None and len(vectors) != len(items):
        logger.warning("章节向量数量不符（%s != %s），只写元数据", len(vectors), len(items))
        vectors = None

    dim = len(vectors[0]) if vectors else 0
    if vectors:
        _ensure_dim(conn, dim)

    now = _now()
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN")
    try:
        _delete_ids(conn, ids or None)
        inserted = 0
        for i, it in enumerate(items):
            cur = conn.execute(
                "INSERT INTO manual_section (manual_id, seq, level, title, path, page,"
                " page_end, content_hash, model_id, dim, indexed_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (it["manual_id"], it["seq"], it["level"], it["title"], it["path"],
                 it["page"], it["page_end"], it["content_hash"], model_id, dim, now),
            )
            sid = cur.lastrowid
            if vectors:
                conn.execute(
                    "INSERT INTO manual_section_vec (rowid, embedding) VALUES (?, ?)",
                    (sid, json.dumps(vectors[i])),
                )
            inserted += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    logger.info("章节向量索引：%d 本手册 / %d 节 / %d 向量（model=%s dim=%d）",
                len(manuals), inserted, inserted if vectors else 0, model_id, dim)
    return {"manuals": len(manuals), "sections": inserted,
            "vectors": inserted if vectors else 0, "model_id": model_id, "dim": dim}


def lookup(conn, question: str, manual_ids: list[int] | None = None,
           limit: int = 6, per_manual: int = PER_MANUAL,
           min_score: float = MIN_SCORE) -> list[dict]:
    """问题 → 章节（语义）。返回结构兼容 `rag_service._toc_rows` 需要的字段。"""
    question = (question or "").strip()
    if not question or not available(conn):
        return []
    try:
        qvec = indexer._embed_texts(conn, [question])  # noqa: SLF001
    except Exception as e:  # noqa: BLE001 —— 向量化失败降级到字面/LLM
        logger.warning("章节查询向量化失败（跳过章节向量）：%s", str(e)[:160])
        return []
    if not qvec:
        return []
    qjson = json.dumps(qvec[0])
    # 候选池要足够大：全量建库后 4,598 节，只取最近 32 条时「111 配置示例」这种
    # 余弦 0.37 的正确章节会被一堆 0.42+ 的无关章节（回零/异常触发）挤出候选，
    # 实测 q24「位置触发/飞拍」就是这样失效的。128 条在 4,598 行上仍是毫秒级。
    k = max(limit * 20, 128)
    try:
        rows = conn.execute(
            "SELECT s.manual_id, s.level, s.title, s.path, s.page, s.page_end,"
            " m.brand, m.name, vec_distance_cosine(v.embedding, ?) AS cos_dist"
            " FROM manual_section_vec v JOIN manual_section s ON s.id = v.rowid"
            " LEFT JOIN manual m ON m.id = s.manual_id"
            " WHERE v.embedding MATCH ? AND k=?",
            (qjson, qjson, k),
        ).fetchall()
    except Exception as e:  # noqa: BLE001 —— 表/扩展不可用：静默降级
        logger.warning("章节向量检索失败（跳过）：%s", str(e)[:160])
        return []

    ids = sorted({int(x) for x in (manual_ids or []) if x})
    used: dict[int, int] = {}
    scored: list[dict] = []
    for r in rows:
        mid = int(r["manual_id"])
        if ids and mid not in ids:
            continue
        cos = 1.0 - float(r["cos_dist"] or 0.0)
        if cos < min_score:
            continue
        if used.get(mid, 0) >= per_manual:
            continue
        # 余弦 ≥0.6 才映射到 toc 的 1.5+ 区间（「这一节就是答案」，享受 _rescue_toc 补回、
        # 不被 _slim_toc 按精排低分丢掉）；0.35~0.6 只是「语义沾边」，给 0.6+cos 的中间分，
        # 照常参与 RRF 与精排裁决——语义相似不配享有标题字面硬命中同等的豁免。
        score = round(1.5 + cos, 2) if cos >= 0.6 else round(0.6 + cos, 2)
        scored.append({
            "manual_id": mid,
            "manual_name": r["name"] or "",
            "brand": r["brand"] or "",
            "level": int(r["level"] or 1),
            "title": r["title"] or "",
            "page": int(r["page"] or 0),
            "page_end": int(r["page_end"] or r["page"] or 0),
            "score": score,
            "cosine": round(cos, 4),
            "source": "vector",
        })
        used[mid] = used.get(mid, 0) + 1
    scored.sort(key=lambda x: (-x["cosine"], x["page"]))
    return scored[:limit]
