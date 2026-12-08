"""品牌识别与检索范围解析（FR-RAG-12/13/17）。

规则集中在这里，扫描打标、手册筛选、问答范围三处共用同一套别名，避免
「文件名能识别、提问却识别不了」的口径分裂。

设计要点：
- 规范品牌仍以 `brand` 表为准；本模块只负责「文本 → 规范品牌」；
- 别名按最长匹配优先，ASCII 用词边界，避免 `asd` 命中 `based` 之类；
- 产品系列/型号（ACSPl/SPiiPlus/CDHD/DDHD/ZBasic/AGE900）都算品牌线索；
- 对比类问题（不同品牌/对比/区别/分别）不自动收窄，保留全库。
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from datetime import datetime, timezone

# 规范品牌顺序：同时用于 UI 排序与同分时的稳定选择
DEFAULT_BRANDS: tuple[str, ...] = ("高创", "ACS", "正运动", "Agito")

# 规范品牌 → 别名/产品系列。顺序不重要，匹配时按别名长度取最优。
BRAND_ALIASES: dict[str, tuple[str, ...]] = {
    "高创": (
        "servotronix", "gaochuang", "servo drive",
        "cdhd", "ddhd", "casd", "高创", "gt-", "asd",
    ),
    "ACS": ("spiiplus.net", "spiiplus", "acspl", "acs"),
    "正运动": ("正运动", "zbasic", "zmotion", "age900"),
    "Agito": ("agito",),
}

# 只用于「检索词清理」的品牌名/公司名。产品系列名（ACSPL/SPiiPlus/ZBasic/AGE900）
# 不在这里——它们本身就是有效检索词，剥掉反而丢焦点。
_BRAND_WORDS: tuple[str, ...] = (
    "高创", "gaochuang", "servotronix", "servo drive",
    "acs", "正运动", "zmotion", "agito",
)

# 对比意图：出现这些词时不自动收窄，避免把「ACS 和高创有什么区别」限成单品牌。
_CROSS_BRAND_RE = re.compile(
    r"不同品牌|各品牌|各个品牌|多个品牌|跨品牌|品牌间|对比|比较|区别|差异|分别|各自"
)


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").lower()


def _alias_pattern(alias: str) -> re.Pattern[str]:
    """别名转正则：词边界 + 空格/点/下划线/连字符宽松分隔。"""
    parts = [re.escape(p) for p in re.split(r"[\s._-]+", alias.strip()) if p]
    if not parts:
        return re.compile(r"(?!x)x")
    body = r"[\s._-]*".join(parts)
    return re.compile(rf"(?<![a-z0-9]){body}(?![a-z0-9])", re.IGNORECASE)


def _strip_pattern(alias: str) -> re.Pattern[str]:
    """清理用正则：比识别更严格，避免把 `ACS-2600i` 这类型号拆成半截。"""
    parts = [re.escape(p) for p in re.split(r"[\s._-]+", alias.strip()) if p]
    if not parts:
        return re.compile(r"(?!x)x")
    body = r"[\s._-]*".join(parts)
    return re.compile(rf"(?<![a-z0-9]){body}(?![a-z0-9._-])", re.IGNORECASE)


_ALIAS_PATTERNS: dict[str, re.Pattern[str]] = {
    alias: _alias_pattern(alias)
    for aliases in BRAND_ALIASES.values()
    for alias in aliases
}
_STRIP_PATTERNS: dict[str, re.Pattern[str]] = {
    word: _strip_pattern(word) for word in _BRAND_WORDS
}


def _brand_order(brand: str) -> int:
    try:
        return DEFAULT_BRANDS.index(brand)
    except ValueError:
        return len(DEFAULT_BRANDS)


def brand_hits(text: str, known: list[str] | None = None) -> dict[str, tuple[str, float]]:
    """返回 {规范品牌: (最佳别名, 分数)}；同品牌只留最长命中。"""
    norm = _norm(text)
    if not norm:
        return {}
    brands = known or list(DEFAULT_BRANDS)
    hits: dict[str, tuple[str, float]] = {}
    for brand in brands:
        aliases = (brand,) + BRAND_ALIASES.get(brand, ())
        best: tuple[str, float] | None = None
        for alias in aliases:
            if not alias:
                continue
            pattern = _ALIAS_PATTERNS.get(alias) or _alias_pattern(alias)
            if not pattern.search(norm):
                continue
            score = float(len(alias))
            if alias.lower() == brand.lower():
                score += 0.5
            if f"/{alias.lower()}/" in norm or norm.endswith("/" + alias.lower()):
                score += 0.25
            if best is None or score > best[1]:
                best = (alias, score)
        if best is not None:
            hits[brand] = best
    return hits


def detect_brand(text: str, known: list[str] | None = None) -> str | None:
    """从路径/文件名识别品牌；识别不了返回 None。"""
    hits = brand_hits(text, known)
    if not hits:
        return None
    return sorted(hits.items(), key=lambda kv: (-kv[1][1], _brand_order(kv[0])))[0][0]


#: 目录名里跟品牌无关的后缀：「ACS资料」「高创手册」「Agito文档」都该只留品牌词
_ROOT_SUFFIXES: tuple[str, ...] = (
    "资料", "文档", "文件", "手册", "教程", "培训", "知识库", "汇总", "存档", "pdf",
)


def brand_from_dir_name(name: str, known: list[str] | None = None) -> str | None:
    """按**文件夹名**判定品牌：`ACS资料` → ACS，`高创手册` → 高创。

    为什么需要（2026-12-09 用户口径）：品牌不再由设置页维护，而是「数据库索引位置」
    这个文件夹决定——`D:\\BaiduNetdiskDownload\\ACS资料` 下所有文档都算 ACS，
    问 ACS 就只在这批文档里搜。

    为什么不能只靠 detect_brand：扫描时喂给它的是**相对索引根的路径**（`rel`），
    根名被剥掉了。文件直接摊在根下时 `rel` 只剩 `【2】程序编写资料/x.pdf`，
    里面没有任何品牌词 → 判 NULL（那 24 本 ACS 讲义长期未分类就是这么来的）。
    `detect_brand("acs资料")` 本身能判出 ACS（别名正则用 ASCII 前后界，不吃 CJK）。

    匹配比 detect_brand 宽松（纯「包含」）：目录名少、且由用户自己命名，
    宽松点能吃掉「ACS资料 / 高创手册 / Agito文档」这类写法；仍按别名长度加权，
    避免 `asd` / `gt-` 这类短别名抢标。
    """
    if not name:
        return None
    base = re.split(r"[\\/]", str(name).strip().rstrip("\\/"))[-1]
    if not base:
        return None
    text = _norm(base)
    for suf in _ROOT_SUFFIXES:
        if len(text) > len(suf) and text.endswith(suf):
            text = text[: -len(suf)]
    text = text.strip(" -_·[]()（）")
    if not text:
        return None
    known = known or list(DEFAULT_BRANDS)
    best: tuple[str, float] | None = None
    for brand in known:
        for alias in (brand, *BRAND_ALIASES.get(brand, ())):
            a = _norm(alias)
            if not a or a not in text:
                continue
            # 完全相等 > 包含；别名越长越可信（避免 asd / gt- 这类短别名抢标）
            score = len(a) + (10.0 if a == text else 0.0)
            if best is None or score > best[1]:
                best = (brand, score)
    return best[0] if best else None


def brand_from_path_dirs(path: str, known: list[str] | None = None) -> str | None:
    """从路径的**各层目录名**里找品牌，越靠近文件的目录优先。

    `.../ACS资料/【2】程序编写资料/x.pdf` → ACS（父目录不含品牌，祖父目录含）。
    只看目录、不看文件名：文件名归 detect_brand 管（型号/系列更准）。
    """
    if not path:
        return None
    parts = [p for p in re.split(r"[\\/]+", str(path).strip()) if p]
    # 从最靠近文件的目录往上找
    for seg in reversed(parts[:-1]):
        hit = brand_from_dir_name(seg, known)
        if hit:
            return hit
    return None


def brands_in_text(text: str, known: list[str] | None = None) -> list[str]:
    """从问句里识别全部品牌，按命中强度排序（用于跨品牌问题同时检索）。"""
    hits = brand_hits(text, known)
    return [
        brand
        for brand, _ in sorted(
            hits.items(), key=lambda kv: (-kv[1][1], _brand_order(kv[0]))
        )
    ]


def strip_brand_names(text: str) -> str:
    """剥掉品牌词本身，保留型号/产品系列，供检索焦点词构造使用。"""
    out = text or ""
    for word in sorted(_BRAND_WORDS, key=len, reverse=True):
        out = _STRIP_PATTERNS[word].sub(" ", out)
    return " ".join(out.split())


def known_brands(conn: sqlite3.Connection) -> list[str]:
    """启用的品牌枚举；空表回落到内置四项。"""
    rows = conn.execute(
        "SELECT name FROM brand WHERE enabled=1 ORDER BY sort, name"
    ).fetchall()
    names = [r["name"] for r in rows]
    return names or list(DEFAULT_BRANDS)


def _has_scope_context(scope: dict, mode: str, context: dict | None) -> bool:
    """判断 current/project 是否真的落在某篇笔记/某本手册/某个客户上。"""
    keys = ["customer", "project"]
    if mode == "current":
        keys += ["notePath", "manualId"]
    explicit = any(k in scope for k in ("customer", "project", "notePath", "manualId"))
    source = scope if explicit else (context or {})
    return any(source.get(k) for k in keys)


def has_cross_brand_intent(question: str) -> bool:
    """问句是否要求跨品牌（"不同品牌/对比/区别/分别"）——这类不收窄、也不沿用会话品牌。"""
    return bool(_CROSS_BRAND_RE.search(question or ""))


def resolve_scope(
    scope: dict,
    question: str,
    known: list[str] | None = None,
    context: dict | None = None,
    carry: list[str] | None = None,
) -> dict:
    """把问题里的品牌/型号词转成 brand 范围。

    优先级：
    1. 前端显式 brand 范围 → 原样；
    2. 对比意图词 → 不收窄，也不沿用会话品牌；
    3. 问题里识别到品牌，且 current/project 没有实际上下文 → 收窄到问题里的品牌；
    4. 问题没提品牌，但本会话此前已指定过品牌（carry）→ 沿用该品牌；
    5. 其它情况原样。

    第 4 条是「品牌粘性」：用户说过「ACS 的…」之后，后续追问（哪怕只写
    「详细介绍下」）都默认还在 ACS 里，直到本轮点名别的品牌或要求对比。
    """
    out = dict(scope or {})
    if not question:
        return out
    mode = out.get("mode") or "all"
    if mode == "brand" and out.get("brands"):
        return out
    if has_cross_brand_intent(question):
        return out
    brands = brands_in_text(question, known)
    if brands:
        if mode in ("current", "project") and _has_scope_context(out, mode, context):
            return out
        out["mode"] = "brand"
        out["brands"] = brands
        out["brand_source"] = "question"
        return out
    if carry and mode in ("all", "current", "project"):
        if mode in ("current", "project") and _has_scope_context(out, mode, context):
            return out
        out["mode"] = "brand"
        out["brands"] = list(carry)
        out["brand_source"] = "history"
    return out


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def retag_all(conn: sqlite3.Connection) -> dict:
    """按当前路径重算全部手册品牌；只更新 manual.brand，不解析 PDF、不动 chunk。"""
    known = known_brands(conn)
    rows = conn.execute(
        "SELECT id, path, brand, status FROM manual WHERE status != 'invalid'"
    ).fetchall()
    changes: list[dict] = []
    for row in rows:
        new_brand = detect_brand(row["path"], known) or brand_from_path_dirs(row["path"], known)
        if new_brand == row["brand"]:
            continue
        conn.execute(
            "UPDATE manual SET brand=?, updated_at=? WHERE id=?",
            (new_brand, _now(), row["id"]),
        )
        changes.append(
            {"id": row["id"], "path": row["path"], "old": row["brand"], "new": new_brand}
        )
    conn.commit()
    return {"total": len(rows), "updated": len(changes), "changes": changes}


# ---- 笔记品牌标签（v9，FR-RAG-13 衍生） ---------------------------------------
#
# 口径（2026-11-29 用户确认）：
# - 客户名不作品牌依据（客户不会叫 ACS/高创/正运动/Agito）；
# - 路径文件夹是主依据（放 ACS/ 就整篇算 ACS）；
# - tags 里显式写了品牌词也算整篇；
# - 一篇售后笔记可能同时涉及多个品牌：整篇标签用于粗召回，检索另有「块正文命中」
#   兜底，保证 ACS 段和高创段各归各家；
# - 正文自动标签（source='content'）只做展示/粗召回，阈值挡住 emacs→acs 这类假命中。

#: 正文命中阈值：至少 3 块且占比 ≥10%（短笔记 1-2 块时命中 1 块即算）
_BLOCK_MIN = 3
_BLOCK_RATIO = 0.10


def block_mentions(text: str, brands: list[str], known: list[str] | None = None) -> bool:
    """块正文是否命中指定品牌之一（检索块级判定）。"""
    if not text or not brands:
        return False
    hits = brand_hits(text, list(brands) if known is None else known)
    return any(b in hits for b in brands)


def note_path_brands(path: str, known: list[str] | None = None) -> list[str]:
    """路径/文件夹命中的品牌（整篇生效）。"""
    return brands_in_text(path or "", known)


def note_tag_brands(tags: str | None, known: list[str] | None = None) -> list[str]:
    """note_file.tags 里显式写出的品牌（整篇生效）。"""
    return brands_in_text(tags or "", known)


def _content_brands(contents: list[str], known: list[str]) -> list[str]:
    """正文命中达到阈值的品牌（多值）。"""
    total = len(contents)
    if not total:
        return []
    counts = {b: 0 for b in known}
    for text in contents:
        for brand in brand_hits(text or "", known):
            counts[brand] += 1
    out: list[str] = []
    for brand, n in counts.items():
        if not n:
            continue
        if n >= _BLOCK_MIN and n / total >= _BLOCK_RATIO:
            out.append(brand)
        elif total <= 2 and n >= 1:  # 短笔记：只要命中就算
            out.append(brand)
    return out


def tag_note(
    conn: sqlite3.Connection, path: str, *, known: list[str] | None = None, commit: bool = True
) -> list[tuple[str, str]]:
    """重算单篇笔记的品牌标签（保留 manual）。返回 [(brand, source)]。

    只读写 note_brand 与 chunk 正文，不碰 chunk/向量，因此不需要重建索引。
    """
    row = conn.execute(
        "SELECT path, tags FROM note_file WHERE path=?", (path,)
    ).fetchone()
    if row is None:
        return []
    known = known or known_brands(conn)

    collected: dict[tuple[str, str], None] = {}
    for brand in note_path_brands(row["path"], known):
        collected[(brand, "path")] = None
    for brand in note_tag_brands(row["tags"], known):
        collected[(brand, "tag")] = None

    contents = [
        r["content"] or ""
        for r in conn.execute("SELECT content FROM chunk WHERE note_path=?", (path,)).fetchall()
    ]
    for brand in _content_brands(contents, known):
        collected[(brand, "content")] = None

    # 重写自动标签，manual 保留
    conn.execute("DELETE FROM note_brand WHERE note_path=? AND source != 'manual'", (path,))
    now = _now()
    for brand, source in collected:
        conn.execute(
            "INSERT OR IGNORE INTO note_brand (note_path, brand, source, updated_at)"
            " VALUES (?, ?, ?, ?)",
            (path, brand, source, now),
        )
    if commit:
        conn.commit()
    return sorted(collected.keys(), key=lambda kv: (_brand_order(kv[0]), kv[1]))


def clear_note_brands(conn: sqlite3.Connection, path: str, *, commit: bool = True) -> None:
    """笔记移出知识库/删除时清掉自动标签（manual 一并清，笔记不在了留着没意义）。"""
    conn.execute("DELETE FROM note_brand WHERE note_path=?", (path,))
    if commit:
        conn.commit()


def set_manual_brands(
    conn: sqlite3.Connection, path: str, brands: list[str], *, commit: bool = True
) -> list[str]:
    """人工指定笔记品牌（覆盖自动结果里同品牌的行，优先级最高）。"""
    known = known_brands(conn)
    wanted = [b for b in brands if b in known]
    conn.execute("DELETE FROM note_brand WHERE note_path=? AND source='manual'", (path,))
    now = _now()
    for brand in wanted:
        conn.execute(
            "INSERT OR IGNORE INTO note_brand (note_path, brand, source, updated_at)"
            " VALUES (?, ?, 'manual', ?)",
            (path, brand, now),
        )
    if commit:
        conn.commit()
    return wanted


def note_brands_of(conn: sqlite3.Connection, path: str) -> list[str]:
    """某篇笔记的全部品牌（去重，manual 优先排序）。"""
    rows = conn.execute(
        "SELECT brand, source FROM note_brand WHERE note_path=?", (path,)
    ).fetchall()
    brands = {r["brand"] for r in rows}
    return [b for b in known_brands(conn) if b in brands] + sorted(brands - set(known_brands(conn)))


def retag_notes(conn: sqlite3.Connection) -> dict:
    """重算全部笔记的品牌标签；只写 note_brand，不重建索引。"""
    known = known_brands(conn)
    paths = [r["path"] for r in conn.execute("SELECT path FROM note_file").fetchall()]
    changed = 0
    detail: list[dict] = []
    for path in paths:
        before = set(note_brands_of(conn, path))
        after = {b for b, _ in tag_note(conn, path, known=known, commit=False)}
        if before != after:
            changed += 1
            detail.append({"path": path, "old": sorted(before), "new": sorted(after)})
    conn.commit()
    return {"total": len(paths), "changed": changed, "changes": detail}

