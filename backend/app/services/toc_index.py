"""目录索引（L3）：每本手册的「章节 → 页码范围」。

对应 vault（Obsidian）四层检索链的第 3 层「读 50 Wiki/附件PDF索引 对应小节」：

    L1  术语倒排（manual_term）        → 手册 + 页码      page_index.lookup()
    L2  全文缓存（manual_page）        → 每页一条、带页码  page_index.fetch()
    L3  目录索引（manual_toc）         → 章节结构、页码范围 本模块
    L4  直读该页（manual_page.content）→ 整页原文

为什么单开一层
--------------
`catalog`（2026-12-02）也读章节，但它只认「编号开头的标题」且要求 20% 以上是
两级节，够不着两类手册：

- 讲义（`【2-3】ACSPL+编程`）：标题是「什么是ACSPL+?」「Buffer程序如何执行？」，
  没有编号，catalog 整本跳过；
- 大手册（ACSPL 命令参考）：900 个词条级书签，catalog 压到 220 条就够 LLM 挑，
  但**给不出页码范围**，只能回表按块取。

本模块把两件事补上：**章节树 + 精确页码范围**。来源两条腿：

1. `PDF 书签`（`get_toc`）—— 权威，带层级，页码即物理页，与 `chunk.page` 同一坐标系
   （实测「1. Introduction」书签页 45，正文标称页 27，差的就是前置页）；
2. `chunk.title_path` 前缀 —— 无书签的讲义用正文标题识别的结果兜底。

有书签（≥3 条）就不掺 title_path：书签是作者写的，正文标题识别会在代码行、
步骤句上误判（实测回零讲义把 `XCURI(axis) = 5` 当成了标题）。

派生数据，可随时 rebuild；只读 PDF 目录页 + 已有 chunk，不向量化、不动 FTS。
"""
from __future__ import annotations

import logging
import math
import re
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_LEVEL = 4             # 只收 1~4 级（词条级书签是 3~4 级，再深就是参数行）
MIN_OUTLINE = 3           # 书签少于此数不算「有目录」，退回正文标题派生
MIN_ENTRIES = 2           # 一本手册少于 2 条目录视为无结构，不写入

# 噪声章节：对「这个功能在哪一节」没有指向性，留在目录里只会让 LLM/人误选
_NOISE_RE = re.compile(
    r"(?i)^(revision history|document revision|table of contents|contents|"
    r"list of (tables|figures)|index|glossary|preface|foreword|about this|"
    r"related documents|warranty|disclaimer|version history|"
    r"版本历史|修订记录|索引|目录|附录|前言|声明)"
)

# 句子式标题的引导词：正文里的操作步骤会被识别成 "set FPOS(axis) = 0"
_SENT_HEAD_RE = re.compile(
    r"(?i)^(if|when|after|before|once|check|set|move|use|using|ensure|verify|"
    r"connect|select|enter|click|open|close|make|note|see|refer|this|these|those|"
    r"the|a|an|for|from|to|in|on|at|don't|do not|is|are|was|were|it|its|there|"
    r"here|press|read|write|install|configure|enable|disable|wait|until|repeat)\b"
)

_CN_SENT_START_RE = re.compile(
    r"^(若|则|由此|因此|但是|如果|当|由于|此时|这时|所谓|注意|说明|例如|比如|"
    r"然后再|接着|首先|其次|最后|假如|假设|一般|通常|可以|需要|要)"
)

# 中文问题切分用：这些词是问句骨架，不参与章节名匹配。
# 必须用非捕获组：`re.split` 带捕获括号时会把分隔符本身留在结果里（"怎么" 会被当成词）。
_CN_STOP_RE = re.compile(
    r"(?:怎么|怎样|如何|什么|为什么|为何|哪里|在哪|哪个|哪些|是不是|能不能|可不可以|"
    r"可以|需要|应该|一下|请问|告诉|介绍|详细|具体|方法|方式|用法|使用|设置|配置|"
    r"参数|手册|文档|里面|中的|里的|关于|对于|我们|我想|想看|的话|"
    # 「指令/命令」是问句骨架，不是概念（2026-12-07）：问「master 指令怎么用」时
    # 它让所有讲义标题（`PATH指令`、`运动指令介绍`、`快速换相指令`）都拿到 1.6 分，
    # 目录路返回六节无关内容，真正的 `2.6.3 MASTER` 被挤到第二、随整页一起被淘汰。
    r"指令|命令)"
)

# 去掉标题前的章节编号（`2.1.17 HOME` → `HOME`），用于判断「标题是不是就这个词条」
_BARE_NUM_RE = re.compile(r"^\s*(?:\d+(?:\.\d+)*\.?|[A-Z](?:\.\d+)*\.?)\s+")

_EN_STOP = {
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
    "will", "can", "not", "you", "your", "our", "its", "have", "has", "had",
    "all", "any", "use", "used", "using", "see", "also", "may", "such", "than",
    "then", "when", "where", "which", "while", "who", "into", "out", "over",
    "under", "more", "most", "other", "some", "only", "same", "each", "per",
    "via", "etc", "page", "pages", "figure", "table", "chapter", "section",
    "how", "what", "why", "does", "did", "done", "should", "would", "could",
    "must", "shall", "there", "here", "about", "want", "know", "tell", "please",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS manual_toc (
  manual_id INTEGER NOT NULL,
  seq       INTEGER NOT NULL,
  level     INTEGER NOT NULL,
  title     TEXT    NOT NULL,
  path      TEXT,
  page      INTEGER NOT NULL,
  page_end  INTEGER NOT NULL,
  source    TEXT    NOT NULL DEFAULT 'heading',
  PRIMARY KEY (manual_id, seq)
)
"""


def ensure_schema(conn) -> None:
    conn.execute(_SCHEMA)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_manual_toc_manual ON manual_toc (manual_id, page)")


def available(conn) -> bool:
    try:
        return bool(conn.execute("SELECT count(*) FROM manual_toc").fetchone()[0])
    except Exception:
        return False


# ---- 标题判定 -----------------------------------------------------------------

def _clean(seg: str) -> str:
    return " ".join((seg or "").split()).strip(" .·—-")


def _ok_heading(seg: str, manual_name: str = "") -> bool:
    """title_path 里的一段是否像章节名（比 catalog._usable 宽：允许无编号）。"""
    s = _clean(seg)
    if not (2 <= len(s) <= 70):
        return False
    if _NOISE_RE.match(s):
        return False
    # 结尾的 ?/？ 先剥掉再判句子：「什么是ACSPL+?」是真章节
    core = s.rstrip("?？")
    if core != s and len(core) >= 2:
        s = core
    if s.endswith(("。", "：", ":", "，", ",", ";", "；", "、")):
        return False
    if re.fullmatch(r"[\d\s.\-—_/]+", s):
        return False
    if "..." in s or "…" in s:
        return False
    cn = bool(re.search(r"[\u4e00-\u9fff]", s))
    # 英文标题带句子标点/算式 → 正文行（`PTP/ev(axis), 0, home_velocity`）
    if not cn and re.search(r"[,?;/=]", s):
        return False
    # 中文标题过长且带逗号 → 正文句子。阈值必须低（>10）：换相讲义把正文首行
    # 「电源是直流的，电枢电流却」当成了标题，它们只有 12~19 字。
    if cn and len(s) > 10 and re.search(r"[,，。]", s):
        return False
    if re.search(r"[-—]{3,}", s):
        return False
    if cn and len(s) > 30:
        return False
    if _SENT_HEAD_RE.match(s):
        return False
    if cn and _CN_SENT_START_RE.match(s) and len(s) > 10:
        return False
    # 文件名残片：「ACS 电机换相原理及特殊处理」被切出来的「及特殊处理」
    name = (manual_name or "").strip()
    if name and len(s) <= 8 and s in name:
        return False
    if not re.search(r"[A-Za-z]{2,}|[\u4e00-\u9fff]{2,}", s):
        return False
    return True


# ---- 来源 1：PDF 书签 ---------------------------------------------------------

def _from_outline(path: str) -> list[tuple[int, str, int]]:
    """读 PDF 书签，返回 [(level, title, page)]。失败返回空（调用方退回标题派生）。"""
    try:
        import pymupdf
    except Exception:  # noqa: BLE001
        logger.debug("pymupdf 不可用，目录索引退回标题派生")
        return []
    try:
        doc = pymupdf.open(path)
    except Exception as e:  # noqa: BLE001
        logger.debug("打开 PDF 失败（跳过书签）：%s", str(e)[:120])
        return []
    try:
        total = doc.page_count
        out: list[tuple[int, str, int]] = []
        for item in doc.get_toc(simple=True) or []:
            if not (isinstance(item, (list, tuple)) and len(item) >= 3):
                continue
            lvl, title, page = int(item[0]), _clean(item[1]), int(item[2])
            if not (1 <= lvl <= MAX_LEVEL):
                continue
            if not title or len(title) > 120 or _NOISE_RE.match(title):
                continue
            if not (1 <= page <= total):
                continue
            out.append((lvl, title, page))
        return out
    finally:
        doc.close()


# ---- 来源 2：chunk.title_path 前缀 -------------------------------------------

def _from_headings(conn, manual_id: int, manual_name: str) -> list[tuple[int, str, int]]:
    """用块上记的标题路径反推章节树：`A / B / C` → A(1) A/B(2) A/B/C(3)。"""
    rows = conn.execute(
        "SELECT page, title_path FROM chunk"
        " WHERE manual_id=? AND coalesce(title_path,'') <> ''"
        " ORDER BY seq, id",
        (manual_id,),
    ).fetchall()
    first: dict[str, tuple[int, int]] = {}
    order: list[str] = []
    for r in rows:
        page = int(r["page"] or 0)
        if page <= 0:
            continue
        segs = [x for x in (r["title_path"] or "").split(" / ") if x.strip()]
        for i in range(1, len(segs) + 1):
            if i > MAX_LEVEL:
                break
            prefix = " / ".join(segs[:i])
            if prefix in first:
                continue
            if len(segs[:i]) != len(set(segs[:i])):   # 「A / A」这种重复段
                continue
            first[prefix] = (page, i)
            order.append(prefix)

    out: list[tuple[int, str, int]] = []
    for prefix in order:
        page, lvl = first[prefix]
        if not _ok_heading(prefix.split(" / ")[-1], manual_name):
            # 末段不合格时整条丢（父级合格的由自己的前缀条目承担）
            continue
        out.append((lvl, prefix, page))
    return out


# ---- 重建 ---------------------------------------------------------------------

def _finalize(entries: list[dict], total_pages: int) -> list[dict]:
    """排序 + 算 page_end（下一个同级或更浅标题的前一页）。"""
    dedup: dict[tuple, dict] = {}
    for e in entries:
        key = (e["title"].lower(), e["page"])
        old = dedup.get(key)
        if old is None or e["level"] < old["level"]:
            dedup[key] = e
    items = sorted(dedup.values(), key=lambda e: (e["page"], e["level"], e["title"]))
    for i, e in enumerate(items):
        end = total_pages
        for f in items[i + 1:]:
            if f["level"] <= e["level"] and f["page"] >= e["page"]:
                end = f["page"] - 1
                break
        e["page_end"] = max(e["page"], min(end, total_pages))
    for i, e in enumerate(items):
        e["seq"] = i
    return items


def rebuild(conn, manual_ids: list[int] | None = None) -> dict:
    """（重）建目录索引。只读 PDF 书签 + chunk 标题路径，不触向量/FTS。"""
    ensure_schema(conn)
    ids = sorted({int(m) for m in (manual_ids or []) if m})
    where = "WHERE status = 'ready'"
    args: list = []
    if ids:
        where += " AND id IN (%s)" % ",".join("?" * len(ids))
        args = ids
    manuals = conn.execute(
        f"SELECT id, name, path, pages FROM manual {where} ORDER BY id", args
    ).fetchall()

    if ids:
        conn.execute(
            "DELETE FROM manual_toc WHERE manual_id IN (%s)" % ",".join("?" * len(ids)), ids
        )
    else:
        conn.execute("DELETE FROM manual_toc")

    source_count = {"outline": 0, "heading": 0}
    total = 0
    for m in manuals:
        mid = int(m["id"])
        name = m["name"] or ""
        total_pages = int(m["pages"] or 0)
        raw: list[tuple[int, str, int]] = []
        source = "heading"
        path = m["path"] or ""
        if path and Path(path).exists():
            raw = _from_outline(path)
            if len(raw) >= MIN_OUTLINE:
                source = "outline"
        if source != "outline":
            raw = _from_headings(conn, mid, name)
        if len(raw) < MIN_ENTRIES:
            logger.debug("手册 %s 目录条目不足（%d 条），跳过", mid, len(raw))
            continue
        if total_pages <= 0:
            total_pages = max(p for _, _, p in raw)
        entries = [
            {"level": lvl, "title": title, "path": path if source == "outline" else title,
             "page": page, "source": source}
            for lvl, title, page in raw
        ]
        fin = _finalize(entries, total_pages)
        conn.executemany(
            "INSERT OR REPLACE INTO manual_toc(manual_id, seq, level, title, path,"
            " page, page_end, source) VALUES (?,?,?,?,?,?,?,?)",
            [(mid, e["seq"], e["level"], e["title"], e["path"],
              e["page"], e["page_end"], e["source"]) for e in fin],
        )
        total += len(fin)
        source_count[source] += 1
    conn.commit()
    return {"manuals": len(manuals), "entries": total,
            "outline_manuals": source_count["outline"],
            "heading_manuals": source_count["heading"]}


# ---- 查询：问题 → 章节 --------------------------------------------------------

def _tokens(question: str, brand_words: set[str] | None = None) -> dict[str, float]:
    """问题里的匹配词 → 权重。

    中文没法可靠分词，用两条便宜的路：整段（去问句骨架后）+ 2-gram；
    再用 `query_expand` 的内置术语表补英文（「回零」→ homing）——手册目录是英文，
    光靠中文子串在英文标题上 0 命中。

    品牌词（ACS / ZBasic）在这里就剔掉：它们只会命中「ACS 的硬件结构」这种
    顺带提一句的标题（品牌词在手册目录里到处都是，没有区分度）。
    """
    out: dict[str, float] = {}
    skip = brand_words or set()
    q = question or ""
    low = q.lower()

    for m in re.finditer(r"[a-z][a-z0-9_+#\-]{2,}", low):
        tok = m.group().strip("-_")
        if tok in skip:
            continue
        if len(tok) >= 3 and tok not in _EN_STOP:
            # 1.3 而不是 1.0（2026-12-07）：用户直接敲的英文命令名（MASTER、JOG）
            # 就是词条本体，权重低于 bare_hit 的 1.2 门槛就拿不到 +2.6 加成，
            # 词条级书签（`2.6.3 MASTER` 是 L3）又被层级闸挡掉——
            # 结果「master 怎么用」一条目录都取不到，只剩切碎的标题块。
            out[tok] = max(out.get(tok, 0), 1.3)
    # 型号/错误码（3314、0x50）：标题里出现即强信号
    for m in re.finditer(r"(?<![0-9a-z])\d{3,5}(?![0-9])", low):
        out[m.group()] = max(out.get(m.group(), 0), 1.4)

    for cn in re.findall(r"[\u4e00-\u9fff]+", q):
        parts = [p for p in _CN_STOP_RE.split(cn) if len(p) >= 2]
        if not parts:
            parts = [cn] if len(cn) >= 2 else []
        for p in parts:
            out[p] = max(out.get(p, 0), 1.6)
            if len(p) >= 4:                     # 长词再拆 2-gram，提高部分命中
                for i in range(len(p) - 1):
                    g = p[i:i + 2]
                    out.setdefault(g, 0.9)

    try:
        from app.services import query_expand

        # GLOSSARY 的形状是 ((中文词元组), (英文词元组))——英文侧是元组不是字符串，
        # 按字符串 split 会抛异常并被吞掉，整条扩展静默失效（实测「ACS 回零」
        # 一个 homing 都没扩出来，只拿「回零」去撞英文目录）。
        for cn_words, en_words in query_expand.GLOSSARY:
            if not any(w and w in q for w in cn_words):
                continue
            terms = en_words if isinstance(en_words, (list, tuple)) else (en_words,)
            for t in terms:
                t = (t or "").strip().lower()
                if len(t) >= 3:
                    out[t] = max(out.get(t, 0), 1.8)
    except Exception:  # noqa: BLE001
        pass
    return out


def _hit(title_low: str, tok: str) -> bool:
    if re.search(r"[\u4e00-\u9fff]", tok):
        if tok in title_low:
            return True
        # 中文长词去尾字：问「换相角度」，目录写「手动设定换相角法」（少个「度」）。
        # 中文没有词形变化，少一个字就差 0 命中，这条能把整节捞回来。
        return len(tok) >= 4 and tok[:-1] in title_low
    pat = re.escape(tok).replace(r"\ ", r"\s+")
    # 单复数归一：术语表给 "homing method"，目录写 "Homing Methods"，
    # 少了这个 s 就只有 "homing" 命中，整章分数被词条级条目反超。
    if re.search(r"(?<![a-z])" + pat + r"s?(?![a-z])", title_low):
        return True
    # 词根近似：homing ≈ home/homes、datum ≈ datums。术语表只给一种词形，
    # 目录里常见另一种（`Homing Methods` 章、`Home at Current Position` 节），
    # 不近似就等于英文讲义整批漏召回。
    if len(tok) >= 4:
        stem = tok[: max(4, len(tok) - 3)]
        return re.search(r"(?<![a-z])" + re.escape(stem) + r"[a-z]{0,4}(?![a-z])", title_low) is not None
    return False


# 这些词在问题里出现只是「品牌」，不是「词条标识符」：`ACS 回零` 的 ACS
# 不该让目录路放开到词条级（那会把 `2.2.10 Homing Method 53` 顶到最前）。
_BRAND_WORDS = {
    "acs", "acspl", "spiiplus", "zbasic", "zmotion", "agito", "cdhd", "ddhd",
    "casd", "varcom", "servotronix", "akai", "akribis",
}


def lookup(conn, question: str, manual_ids: list[int] | None = None,
           limit: int = 3, min_score: float = 1.2, per_manual: int = 2) -> list[dict]:
    """问题 → 目录条目（章节 + 页码范围）。

    打分：命中词权重和 × 层级加成（越深的节越具体）× 长标题惩罚。
    阈值 1.2 = 「一个整段中文词（1.6）× 长标题折扣（0.75）」的量级：只靠 2-gram
    拼出来的命中（「位置触发」的「位置」撞上 `关闭对位置误差检测`）落在 1.0 以下，
    放进来只会挤掉真正该走的 catalog 路（LLM 把它认成 PEG）。

    **层级限制**：问题里没有英文标识符（RSNAP / E_TYPE / 3314）时只取 1~2 级。
    概念问题（「ACS 回零」）要的是整章，不是 `2.2.10 Homing Method 53` 那种
    单条参数说明——词条级靠 L1 术语倒排（page_index）定位，不该占目录路的位。
    """
    try:
        from app.services import branding

        brands = branding.brands_in_text(question)
    except Exception:  # noqa: BLE001
        brands = []
    brand_words = {w.lower() for w in brands} | _BRAND_WORDS
    toks = _tokens(question, brand_words)
    if not toks:
        return []
    # 品牌词不算「标识符」：「ACS 回零」里的 ACS 是主语不是词条，
    # 不剔掉就放开到词条级，`2.2.10 Homing Method 53` 会压过整章。
    rest = re.sub(
        r"[A-Za-z0-9_+#\-]+",
        lambda m: "" if m.group().lower().strip("-_") in brand_words else m.group(),
        question or "",
    )
    has_ident = bool(
        re.search(r"(?<![A-Za-z])[A-Z][A-Z0-9_]{2,}(?![A-Za-z])", rest)
        or re.search(r"(?<![0-9a-z])\d{3,5}(?![0-9])", rest)
        # 术语表扩展出的标识符（E_TYPE 是小写形态，正则看不出来）
        or any("_" in t for t in toks)
    )
    scope = ""
    args: list = []
    if manual_ids:
        scope = " WHERE t.manual_id IN (%s)" % ",".join("?" * len(manual_ids))
        args = list(manual_ids)
    # 层级闸不放在 SQL 里：`2.1.17 HOME` 是 L3，但它是「词条本体」那一节，
    # 语法/参数表/示例都在里面，正是概念问题最需要的。先全量打分，再按
    # 「层级 ≤2，或标题就是某个词条（见下面的 bare 加成）」过滤。
    try:
        rows = conn.execute(
            "SELECT t.manual_id, t.level, t.title, t.page, t.page_end, m.brand, m.name"
            " FROM manual_toc t LEFT JOIN manual m ON m.id = t.manual_id" + scope,
            args,
        ).fetchall()
    except Exception:
        return []       # 表未建：静默降级
    if not rows:
        return []

    # 问题里点名了品牌就收窄：否则「ACS 回零」会被 ZBasic 的 `DATUM -- 回零`、
    # Agito 的 `回零（原点回归）` 抢走（它们的标题更短、层级更深，分更高）。
    if brands and len(brands) == 1:
        kept = [r for r in rows if (r["brand"] or "") in brands]
        if len(kept) >= 2:
            rows = kept

    scored: list[dict] = []
    for r in rows:
        title = r["title"] or ""
        # 用末段匹配：`2.6 回零 / 2.6.3 Homing` 命中「Homing」即可，不必整条都中
        tail = title.split(" / ")[-1]
        low = tail.lower()
        s = 0.0
        for tok, w in toks.items():
            if _hit(low, tok):
                s += w + (0.4 if len(tok) >= 6 else 0.0)
        if s <= 0:
            continue
        # 「整本手册就是讲这个」是最强信号：【2-6】手册名就叫 Homing Methods，
        # 它的一级标题不带编号、名字短，不加成会被 ACSPL 的词条级书签反超。
        name_low = (r["name"] or "").lower()
        if any(w >= 1.6 and _hit(name_low, tok) for tok, w in toks.items()):
            s += 0.8
        # 「标题就等于这个词」= 词条本体那一节（`2.1.17 HOME`、`3.1.19.28 HOMEDEF`）。
        # 这类标题只有一个词，命中权重天然最低（长度没加成），而**语法、参数表、
        # 示例代码恰恰都在这一节**。不单独加权时，「ACS 回零」永远只拿到
        # `2.2 Predefined Homing Methods` 这种多词概览——它讲方法号定义，不讲怎么用
        # （2026-12-07 实测：答案里方法表齐全、参数表和示例全缺）。
        bare = _BARE_NUM_RE.sub("", tail).strip().strip(":：.-").lower()
        # 只认「单个词」的标题：`2.1.17 HOME`、`3.1.19.28 HOMEDEF`。
        # 带空格的（`HOME command (FW 2.60)`、`Predefined Homing Methods`）不算，
        # 否则长标题靠 `_hit` 也能蹭到加成，反而把词条本体挤掉。
        # 还要求命中的是**概念级词**（权重 ≥1.2）：2-gram 补位词（「位置」0.6）
        # 撞上「关闭对位置误差检测」不能算词条本体，否则「位置触发」又会被它占位。
        bare_hit = bool(bare) and " " not in bare and any(
            _hit(bare, tok) and w >= 1.2 for tok, w in toks.items())
        if bare_hit:
            s += 2.6
        s *= 1.0 + 0.12 * max(0, int(r["level"] or 1) - 1)
        if len(tail) > 48:
            s *= 0.75
        scored.append({
            "manual_id": int(r["manual_id"]),
            "manual_name": r["name"] or "",
            "brand": r["brand"] or "",
            "level": int(r["level"] or 1),
            "title": title,
            "page": int(r["page"]),
            "page_end": int(r["page_end"]),
            "score": round(s, 2),
            "_bare": bare_hit,
        })

    if not has_ident:
        scored = [x for x in scored if x["level"] <= 2 or x["_bare"]]

    scored.sort(key=lambda x: (-x["score"], x["level"] > 2, x["page"]))
    out: list[dict] = []
    used: dict[int, int] = {}
    # 同族变量去重：`3.1.19.28 HOMEDEF` / `.29 HOMEVELI` / `.30 HOMEVELL` 三条同分，
    # 会把名额吃满、把真正讲语法的 `2.1.17 HOME` 挤到第 4 位之外（实测回零问题
    # 拿到的全是三个变量条目，HOME 指令本体反而丢了）。同前缀最多留 2 条。
    fam_used: dict[tuple[int, str], int] = {}
    for item in scored:
        if item["score"] < min_score:
            continue
        if used.get(item["manual_id"], 0) >= per_manual:
            continue
        if item.get("_bare"):
            m = re.match(r"^\s*(\d+(?:\.\d+){0,2})", item["title"] or "")
            key = (item["manual_id"], m.group(1) if m else item["title"])
            if fam_used.get(key, 0) >= 2:
                continue
            fam_used[key] = fam_used.get(key, 0) + 1
        out.append({k: v for k, v in item.items() if k != "_bare"})
        used[item["manual_id"]] = used.get(item["manual_id"], 0) + 1
        if len(out) >= limit:
            break
    return out


_DOTS_RE = re.compile(r"\.{4,}|…{2,}")


def _toc_like(text: str) -> bool:
    """整页是不是目录/封面（点线引导 + 页码行占多）。

    命中章节后取的是「该节起始页」，而很多 PDF 的节标题页前面还有一张封面/
    目录页（【2-6】p1 就是讲义封面 + 目录），当正文喂给模型只会浪费预算。
    """
    if not text:
        return True
    if len(_DOTS_RE.findall(text)) >= 4:
        return True
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) < 6:
        return False
    tail_num = sum(1 for ln in lines if re.fullmatch(r"[-—\s]*\d{1,4}[-—\s]*", ln))
    return tail_num / len(lines) >= 0.25


MAX_PAGE_CHARS = 6000     # 单页硬上限（全库 99 分位 3321 字，仅防极端大表）


def pages_of(conn, section: dict, max_pages: int = 2, page_chars: int = 0) -> list[dict]:
    """取该节起始的整页（L4）。页表缺失时返回空，调用方退回取块。

    `page_chars=0` = 整页不截断（默认）。**不要轻易改回定长截断**：手册的
    `Example` 代码块几乎都排在一节最后，按 2000 字切正好切掉它——实测
    `2.1.17 HOME` 的示例（`HOME 0,34` / `TILL MFLAGS 0.#HOME=1`）就在 p75 末尾
    最后 105 字里，截断后模型只能给出语法和参数表，答不出示例。
    """
    start = int(section.get("page") or 0)
    end = int(section.get("page_end") or start)
    if start <= 0:
        return []
    end = min(end, start + max_pages - 1)
    try:
        rows = conn.execute(
            "SELECT p.page, p.title, p.content, m.name FROM manual_page p"
            " LEFT JOIN manual m ON m.id = p.manual_id"
            " WHERE p.manual_id=? AND p.page BETWEEN ? AND ? ORDER BY p.page",
            (section["manual_id"], start, end),
        ).fetchall()
    except Exception:
        return []
    out: list[dict] = []
    for r in rows:
        text = (r["content"] or "").strip()
        if len(text) < 80 or _toc_like(text):
            continue        # 封面/目录页不作为正文（封面常只有一行书名）
        if page_chars and len(text) > page_chars:
            text = text[:page_chars]
        elif len(text) > MAX_PAGE_CHARS:
            text = text[:MAX_PAGE_CHARS]
        out.append({
            "manual_id": section["manual_id"],
            "manual_name": section.get("manual_name") or r["name"] or "",
            "page": int(r["page"]),
            "title": section.get("title") or r["title"] or "",
            "content": text,
        })
    return out


def sections_of(conn, manual_id: int, max_level: int = MAX_LEVEL) -> list[dict]:
    rows = conn.execute(
        "SELECT seq, level, title, page, page_end, source FROM manual_toc"
        " WHERE manual_id=? AND level<=? ORDER BY seq",
        (manual_id, max_level),
    ).fetchall()
    return [dict(r) for r in rows]


# ---- 渲染成可读索引（仿 vault 的附件PDF索引.md） ------------------------------

def render_md(conn, max_level: int = 3, per_manual: int = 0) -> str:
    """生成 markdown 目录索引：按品牌分组，每本一节，表格「章节 | 页码 | 页数」。

    默认放到 3 级、不截断。1~2 级只有章节名，`2.1.17 HOME` 这种「标题就是一个词」
    的词条本体恰恰在 3 级，而语法/参数表/示例都在它下面——只渲染 1~2 级，
    这份索引就答不了「HOME 指令在第几页」。4 级多为参数子项，噪音大于价值，仍不渲染。
    """
    manuals = conn.execute(
        "SELECT id, name, brand, pages FROM manual WHERE status='ready' ORDER BY brand, id"
    ).fetchall()
    groups: dict[str, list] = {}
    for m in manuals:
        groups.setdefault(m["brand"] or "未分组", []).append(m)

    total_entries = 0
    covered = 0
    pages_total = 0
    blocks: list[str] = []
    for brand in sorted(groups, key=lambda b: (b == "未分组", b)):
        rows = groups[brand]
        buf: list[str] = [f"## {brand}（{len(rows)} 本）", ""]
        for m in rows:
            pages_total += int(m["pages"] or 0)
            secs = sections_of(conn, int(m["id"]), max_level)
            if not secs:
                buf.append(f"### {m['name']}（{m['pages']} 页，无目录结构）")
                buf.append("")
                continue
            covered += 1
            total_entries += len(secs)
            buf.append(f"### {m['name']}（{m['pages']} 页，{len(secs)} 条）")
            buf.append("")
            buf.append("| 章节 | 页码 | 页数 |")
            buf.append("| --- | --- | --- |")
            for s in (secs[:per_manual] if per_manual > 0 else secs):
                title = s["title"].replace("|", "\\|")
                span = max(1, int(s["page_end"]) - int(s["page"]) + 1)
                indent = "　" * max(0, int(s["level"]) - 1)
                buf.append(f"| {indent}{title} | {s['page']} | {span} |")
            if per_manual > 0 and len(secs) > per_manual:
                buf.append(f"| … 另有 {len(secs) - per_manual} 条（层级更深，见库内 manual_toc） | | |")
            buf.append("")
        blocks.append("\n".join(buf))

    head = [
        "# 📎 手册目录索引",
        "",
        f"> 本页由 `toc_index.render_md()` 从 `manual_toc` 表生成，覆盖 {covered} 本手册、"
        f"{total_entries} 条章节、{pages_total} 页。",
        ">",
        "> 页码是 **PDF 物理页**，与库内 `chunk.page` / `manual_page.page` 同一坐标系，"
        "可直接跳页（与印刷标称页码可能差前置页数）。",
        ">",
        "> 来源：`outline` = PDF 书签（权威）；`heading` = 正文标题识别派生（讲义类无书签时用）。",
        f"> 渲染到 {max_level} 级章节；更深的参数子项见库表 `manual_toc`。",
        "> 本文件是一次性派生产物，**入库新手册后会自动重写**；删掉不影响检索。",
        "",
        "---",
        "",
    ]
    return "\n".join(head + blocks)


def md_path() -> Path:
    """索引文件的默认位置：与数据库同目录（`data/pdf_index.md`）。

    跟库走而不是写死项目路径：`instance.db_file_dir` 可以指到项目外（本机就是
    `E:\\AkaiRye\\data`），索引文件跟着数据走，迁移/备份时才不会两处分离。
    """
    from app.core import paths

    return paths.db_path().parent / "pdf_index.md"


def write_md(conn, path: str | Path | None = None) -> Path:
    """把全库目录渲染成一份可读 md。

    这只是一份**人看的视图**，检索从不读它（检索读 `manual_toc` 表），
    所以删掉不影响任何功能，下次入库会自动重写。
    """
    p = Path(path) if path else md_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(render_md(conn), encoding="utf-8")
    return p
