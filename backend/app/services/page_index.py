"""页级索引：把块级碎片聚成「整页」，提供 `术语 → 手册+页码` 的定位能力。

对应 vault（Obsidian）那套四层检索链里的两层：

    L1  倒排表 _keywords.tsv（术语 → 手册 + 页码）   ← 本模块 lookup()
    L4  直读 PDF 该页（整页原文，表格/代码不被切开） ← 本模块 page 表 + fetch()

L2（全文缓存行首带页码）与 L3（章节索引带页码范围）项目里已经有等价物：
FTS5 的 chunk 行自带 `page` 字段；`catalog.Section` 自带 `page` 且 `chunks_of()` 能按节取块。
缺的只有「页」这个粒度——块是 900 字切出来的，PPT/参数表被切碎后
（实测【2-6】回零讲义 24 页被切成 51 块，"ACSPL+ Code" 单独成块），
既赢不了精排，也拼不回一条完整的代码或一张完整的表。

为什么建表而不是每次现算
------------------------
按 (manual_id, page) 分组拼文本要走全表扫描；查询时每问一次都扫 1.8 万块太重。
表是**派生数据**（源数据仍是 chunk，随时可重建），体积 ~9MB，重建只需几秒，
不涉及向量化，因此不触发重建索引那套长事务。

术语来源（与 vault 的 build_keywords.py 同一思路）
------------------------------------------------
- 英文/代码类：只认「全大写」或「驼峰」形态（HOMEDEF / PEG_I / VarCom），
  普通小写词噪音太大；
- 中文类：走 `query_expand` 的内置术语表中文键 + 标题里的中文片段。
"""
from __future__ import annotations

import logging
import math
import re
from typing import Iterable

logger = logging.getLogger(__name__)

# 标题命中权重远高于正文命中：标题就是「这一页讲什么」的归纳，
# 正文命中可能只是顺带提一句（手册里到处都有 "see Home…"）。
TITLE_WEIGHT = 3.0
BODY_WEIGHT = 1.0

# 泛词闸：出现在太多页上的词对定位没有区分度（`ACS` 几乎每页都有）。
# 与 vault 的 build_keywords.py 同一条判据（DISTINCT_MAX），只是这里按页数算。
GENERIC_MAX_DF = 40
GENERIC_MAX_RATIO = 0.25

# 拼接相邻块时的去重叠上限：chunk_overlap 默认 150，留点余量。
OVERLAP_CAP = 200

_CAMEL_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,}")

# 标题里的小写虚词不单独成术语（标题才是定位主信号，需要放宽到任意实词）。
_TITLE_STOP = set("""the and for with that this from are was were will can not you your our its
have has had all any use used using see also may such than then when where which while who
whom whose into out over under more most other some only same each per via etc page pages
figure table chapter section appendix note notes example examples following above below
should would could must shall does did done being been because before after between both
during few further here how itself once own too very what new old part parts step steps""".split())

_SCHEMA = """
CREATE TABLE IF NOT EXISTS manual_page (
  manual_id INTEGER NOT NULL,
  page      INTEGER NOT NULL,
  title     TEXT,
  chars     INTEGER,
  content   TEXT,
  PRIMARY KEY (manual_id, page)
)
"""

_TERM_SCHEMA = """
CREATE TABLE IF NOT EXISTS manual_term (
  term      TEXT    NOT NULL,   -- 统一小写，查询侧也小写
  manual_id INTEGER NOT NULL,
  page      INTEGER NOT NULL,
  in_title  INTEGER NOT NULL,   -- 1 = 出现在该页标题里（定位精度最高）
  PRIMARY KEY (term, manual_id, page)
)
"""


def ensure_schema(conn) -> None:
    conn.execute(_SCHEMA)
    conn.execute(_TERM_SCHEMA)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_manual_term_term ON manual_term (term)")


def available(conn) -> bool:
    """页表是否可用（已建好且有内容）。没有就静默降级，不影响主链路。"""
    try:
        row = conn.execute("SELECT count(*) FROM manual_page").fetchone()
        return bool(row and row[0])
    except Exception:
        return False


def _join_texts(parts: list[str]) -> str:
    """按顺序拼接同一页的多个块，消掉切块重叠（上一段尾巴被带到下一段开头）。"""
    out = ""
    for part in parts:
        part = (part or "").strip()
        if not part:
            continue
        if not out:
            out = part
            continue
        cap = min(OVERLAP_CAP, len(out), len(part))
        overlap = 0
        for n in range(cap, 15, -1):
            if out[-n:] == part[:n]:
                overlap = n
                break
        out = out + ("\n" if overlap == 0 else "") + part[overlap:]
    return out


def _glossary_cn_keys() -> list[str]:
    """内置术语表的中文键（回零 / 换相 / 飞拍 …）。

    中文没法可靠自动分词，直接拿现成的高质量词表当"种子术语"——
    这与 vault 的 build_keywords.py 用 keywords_seed.txt 是同一个取舍。
    """
    from app.services import query_expand

    out: list[str] = []
    for cn_words, _en in query_expand.GLOSSARY:
        out.extend(w for w in cn_words if w)
    return sorted(set(out))


def rebuild_terms(conn) -> dict:
    """重建「术语 → 手册+页」倒排表。

    术语来源两条：
      1. 英文/代码：只认全大写缩写与驼峰（HOMEDEF / PEG_I / VarCom）——
         普通小写单词（the/axis/motor）噪音太大，vault 的脚本也是这个口径；
      2. 中文：内置术语表的中文键，按子串命中。
    """
    ensure_schema(conn)
    conn.execute("DELETE FROM manual_term")
    cn_keys = _glossary_cn_keys()
    rows = conn.execute("SELECT manual_id, page, title, content FROM manual_page").fetchall()

    batch: list[tuple] = []
    for manual_id, page, title, content in rows:
        text = content or ""
        title = title or ""
        seen: dict[str, int] = {}
        # 标题：放宽到任意实词（`Homing` / `Autofocus` 首字母大写的写法很常见，
        # 按「全大写/驼峰」口径会整条漏掉——实测 `homing` 全库只剩 1 行）。
        for tok in _CAMEL_RE.findall(title):
            low = tok.lower()
            if len(low) >= 3 and low not in _TITLE_STOP:
                seen[low] = 1
        # 正文：仍只收全大写缩写与驼峰（普通小写词噪音太大）
        for tok in _CAMEL_RE.findall(text):
            if tok.isupper() or (tok[0].isupper() and any(c.isupper() for c in tok[1:])):
                if len(tok) >= 3:
                    seen.setdefault(tok.lower(), 0)
        for key in cn_keys:
            if key in title:
                seen[key] = 1
            elif key in text:
                seen.setdefault(key, 0)
        batch.extend((t, manual_id, page, flag) for t, flag in seen.items())

    if batch:
        conn.executemany(
            "INSERT OR IGNORE INTO manual_term(term, manual_id, page, in_title) VALUES (?,?,?,?)",
            batch,
        )
    conn.commit()
    return {"terms": len({b[0] for b in batch}), "rows": len(batch)}


def rebuild(conn, manual_ids: Iterable[int] | None = None) -> dict:
    """（重）建页表 + 术语倒排表。manual_ids 为空则全量。

    只读 chunk 表，不碰向量/FTS，属于轻量派生，可以随时跑。
    """
    ensure_schema(conn)
    ids = sorted({int(m) for m in (manual_ids or []) if m})
    where = "WHERE manual_id IS NOT NULL AND page IS NOT NULL"
    args: list = []
    if ids:
        where += " AND manual_id IN (%s)" % ",".join("?" * len(ids))
        args = ids

    rows = conn.execute(
        f"SELECT manual_id, page, title_path, content FROM chunk {where} "
        "ORDER BY manual_id, page, seq, id",
        args,
    ).fetchall()

    if ids:
        conn.execute(
            "DELETE FROM manual_page WHERE manual_id IN (%s)" % ",".join("?" * len(ids)), ids
        )
    else:
        conn.execute("DELETE FROM manual_page")

    cur_key = None
    buf: list[str] = []
    title = ""
    pages = 0
    buf_title = ""

    def flush() -> None:
        nonlocal pages, buf, title
        if cur_key is None or not buf:
            return
        text = _join_texts(buf)
        conn.execute(
            "INSERT OR REPLACE INTO manual_page(manual_id, page, title, chars, content) "
            "VALUES (?,?,?,?,?)",
            (cur_key[0], cur_key[1], title, len(text), text),
        )
        pages += 1
        buf = []

    for manual_id, page, title_path, content in rows:
        key = (manual_id, page)
        if key != cur_key:
            flush()
            cur_key = key
            seg = (title_path or "").split(" / ")[-1].strip()
            title = seg or ""
        elif not title:
            # 本页首块没有标题（表名/无编号段），用后面任意块里第一个像标题的段兜底
            seg = (title_path or "").split(" / ")[-1].strip()
            if seg:
                title = seg
        buf.append(content or "")
    flush()
    conn.commit()
    info = {"pages": pages, "manuals": len({r[0] for r in rows})}
    info.update(rebuild_terms(conn))
    return info


def terms_of(question: str, extra: Iterable[str] | None = None) -> list[str]:
    """从问题里抽「值得去页索引里查」的术语。

    与 `textutil.command_terms` 的区别：那个只给命令名精确匹配用（限 4 个、只认全大写）；
    这里还要收驼峰词与中文概念词，且不去重命令/概念两条路。
    """
    out: list[str] = []
    seen: set[str] = set()

    def add(t: str) -> None:
        t = (t or "").strip()
        if len(t) < 2:
            return
        key = t.upper()
        if key in seen:
            return
        seen.add(key)
        out.append(t)

    for m in _CAMEL_RE.finditer(question or ""):
        tok = m.group()
        if tok.isupper() or (tok[0].isupper() and any(c.isupper() for c in tok[1:])):
            add(tok)
    for t in extra or []:
        add(t)
    return out[:8]


def lookup(conn, terms: list[str], manual_ids: list[int] | None = None,
           limit: int = 8) -> list[dict]:
    """术语 → 页（走 manual_term 倒排表，不扫正文）。

    排序同时用两个信号：
    - **区分度**：df 越小的术语权重越高（`acs` 满库都是 → 权重≈0；`3314` 只在 2 页 → 权重高）；
    - **位置**：命中标题的页权重 3 倍于正文——问「回零」时 `Homing Methods` 的标题页
      才是"这一页讲回零"，正文里顺带出现 homing 的页不算。
    泛词（df 超阈值）直接丢弃，避免「ACS 回零」里 `ACS` 把所有 ACS 手册的页都拉进来。
    """
    keys = sorted({t.lower().strip() for t in (terms or []) if len((t or "").strip()) >= 2})
    if not keys:
        return []
    scope = ""
    args: list = list(keys)
    if manual_ids:
        scope = " AND manual_id IN (%s)" % ",".join("?" * len(manual_ids))
        args += list(manual_ids)

    try:
        rows = conn.execute(
            "SELECT term, manual_id, page, in_title FROM manual_term "
            "WHERE term IN (%s)%s" % (",".join("?" * len(keys)), scope),
            args,
        ).fetchall()
    except Exception:
        return []   # 表还没建：静默降级，主链路照常
    if not rows:
        return []

    df: dict[str, int] = {}
    for term, _m, _p, _t in rows:
        df[term] = df.get(term, 0) + 1
    pages_total = conn.execute(
        "SELECT count(*) FROM manual_page WHERE 1=1" +
        (" AND manual_id IN (%s)" % ",".join("?" * len(manual_ids)) if manual_ids else ""),
        list(manual_ids or []),
    ).fetchone()[0] or 0
    cap = max(GENERIC_MAX_DF, int(pages_total * GENERIC_MAX_RATIO))
    weight = {t: 1.0 / math.log2(2 + n) for t, n in df.items() if n <= cap}
    if not weight:
        return []   # 命中的全是泛词，定位没有意义

    agg: dict[tuple[int, int], float] = {}
    hits: dict[tuple[int, int], int] = {}
    in_title_any: set[tuple[int, int]] = set()
    for term, manual_id, page, in_title in rows:
        w = weight.get(term)
        if w is None:
            continue
        key = (manual_id, page)
        agg[key] = agg.get(key, 0.0) + w * (TITLE_WEIGHT if in_title else BODY_WEIGHT)
        hits[key] = hits.get(key, 0) + 1
        if in_title:
            in_title_any.add(key)

    top = sorted(agg.items(), key=lambda kv: -kv[1])[: limit * 2]
    out: list[dict] = []
    for (manual_id, page), score in top:
        row = conn.execute(
            "SELECT p.title, p.chars, p.content, m.name FROM manual_page p "
            "LEFT JOIN manual m ON m.id = p.manual_id WHERE p.manual_id=? AND p.page=?",
            (manual_id, page),
        ).fetchone()
        if not row:
            continue
        out.append({
            "manual_id": manual_id,
            "page": page,
            "title": row[0] or "",
            "chars": row[1] or 0,
            "content": row[2] or "",
            "manual_name": row[3] or "",
            "term_score": round(score, 2),
            "term_hits": hits.get((manual_id, page), 0),
            # title_hit = 有术语落在该页标题里（不是按分数猜：加权后分数都小于 3）
            "title_hit": (manual_id, page) in in_title_any,
        })
    out.sort(key=lambda r: (-r["term_score"], -r["term_hits"], r["chars"]))
    return out[:limit]


def fetch(conn, keys: list[tuple[int, int]]) -> list[dict]:
    """按 (manual_id, page) 取整页。"""
    if not keys or not available(conn):
        return []
    out: list[dict] = []
    for manual_id, page in keys:
        row = conn.execute(
            "SELECT p.manual_id, p.page, p.title, p.content, m.name "
            "FROM manual_page p LEFT JOIN manual m ON m.id = p.manual_id "
            "WHERE p.manual_id=? AND p.page=?",
            (manual_id, page),
        ).fetchone()
        if row:
            out.append({
                "manual_id": row[0], "page": row[1], "title": row[2] or "",
                "content": row[3] or "", "manual_name": row[4] or "",
            })
    return out
