"""目录映射检索（第二层，2026-12-02）：中文口语 → 手册章节标题。

背景：跨语言扩展（query_expand）只能把中文概念映射到「内置术语表里有的词」。
但用户说的是行业黑话，手册用的是另一套功能名——实测「位置触发」在 ACS 手册里
对应的是 `3.36 Position Event Generation (PEG) Methods`，「飞拍」也是它。
`position trigger` 在手册里 0 命中（直译反而更差），所以「让 LLM 把中文翻成英文」
这条路走不通：问题是**术语体系不同**，不是语言不同。

这里的做法换一层：不让 LLM 造词，让它**从手册真实章节标题里挑**。
手册目录本身就是一份完整的功能清单（章节标题在入库时已写进 `chunk.title_path`），
LLM 只做「中文黑话 → 章节标题」的语义匹配——这是它擅长的，且不可能幻觉出
不存在的标题。挑中的章节再回表取块，作为独立一路进 RRF。

数据是派生的：`chunk` 表一变（导入新手册、删手册），指纹就变，下次自动重建，
不需要重新生成任何东西，也不需要人工填写目录。

只读 + 查询侧改写，不碰索引/向量，不需要重建索引。
"""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass, field

from app.services import branding, config_service

logger = logging.getLogger(__name__)

MAX_PER_MANUAL = 220     # 单本手册最多进候选清单的章节数（超出按块数降序截断）
MAX_SELECTED = 3         # 最多采纳几个章节
CHUNKS_PER_SECTION = 8   # 单个章节最多取几块进候选池
MIN_ENTRIES = 10         # 一本手册可用章节少于此数，判定「无章节结构」，不参与
MIN_SECTION_RATIO = 0.2  # 节数占（章+节）的比例下限：纯正文列表的 PDF 会远低于此
CACHE_MAX = 128          # 问题级缓存条数

# 章节名：编号（可多级）+ 大写字母或汉字开头。
# 末位限定大写/汉字，是为了把正文里的编号列表挡掉——"1 stop bit"、"0 to VLIM" 这类
# 是表格里的取值说明，不是章节名（高创参数表 PDF 里大量存在）。
_SEG_RE = re.compile(r"^(\d+)((?:[.．]\d+)*)[.．]?\s*([A-Z\u4e00-\u9fff].*)$")

# 噪声章节：版本历史、索引、目录页、附录，对「这个功能在哪一节」没有指向性
_NOISE_RE = re.compile(
    r"(?i)^(revision history|document revision|index|table of contents|contents|appendix|"
    r"glossary|preface|foreword|about this|related documents|warranty|disclaimer|"
    r"版本历史|修订记录|索引|目录|附录|前言|声明)"
)

# 句子式标题的引导词：正文里的操作步骤会被解析成 "2. If that's the case - Check…"
_SENTENCE_HEAD = re.compile(
    r"(?i)^(if|when|after|before|once|check|set|move|use|using|ensure|verify|connect|select|"
    r"enter|click|open|close|make|note|see|refer|this|these|those|the|a|an|for|from|to|in|on|at|"
    r"don't|do not|is|are|was|were|it|its|there|here|press|read|write|install|configure)\b"
)

_CHUNK_COLS = "id, note_path, title_path, content, source_type, manual_id, page"


@dataclass
class Section:
    """一个可选章节（只到「章/节」两级，词条级交给命令路精确匹配）。"""

    manual_id: int
    manual_name: str
    brand: str
    title: str          # 章节名，如 "3.36 Position Event Generation (PEG) Methods"
    major: int          # 主编号
    minor: int | None   # 次编号（None = 章级）
    blocks: int         # 该章节覆盖的块数
    page: int           # 起始页
    sid: str = ""       # 给 LLM 看的短 id，如 "A12"
    ids: list[int] = field(default_factory=list)  # 命中的块 id（按页序）

    @property
    def path(self) -> str:
        return self.title

    def brief(self) -> str:
        return f"{self.sid} | {self.title}"

    def as_dict(self) -> dict:
        return {
            "sid": self.sid,
            "manual_id": self.manual_id,
            "manual_name": self.manual_name,
            "brand": self.brand,
            "title": self.title,
            "page": self.page,
        }


@dataclass
class Catalog:
    """一次构建出的目录快照：按手册分组，带指纹。"""

    fingerprint: tuple = ()
    groups: dict[int, list[Section]] = field(default_factory=dict)
    names: dict[int, str] = field(default_factory=dict)
    brands: dict[int, str] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return sum(len(v) for v in self.groups.values())

    def manuals(self) -> list[int]:
        return list(self.groups.keys())


_catalog: Catalog | None = None
_catalog_lock = threading.Lock()
_select_cache: dict[str, tuple[list[str], str]] = {}
_select_lock = threading.Lock()


# ---- 标题识别 -----------------------------------------------------------------

def _clean_seg(seg: str) -> str:
    """章节名归一：压空白、去掉尾部页码/页眉残留。"""
    s = " ".join((seg or "").split())
    return s.strip(" .·—-")


def _usable(seg: str) -> bool:
    """一个 title_path 段是否像「章节名」。"""
    s = _clean_seg(seg)
    # 中文信息密度高：「5.4.原点回零」9 个字符就是完整章节名；
    # 英文「1 Axis」「26.0 Size」这类表格行要靠长度挡住。
    floor = 6 if re.search(r"[\u4e00-\u9fff]", s) else 12
    if not (floor <= len(s) <= 96):
        return False
    if _NOISE_RE.match(s):
        return False
    m = _SEG_RE.match(s)
    if not m:
        return False
    if int(m.group(1)) < 1:      # 章号从 1 开始，「0 Axis」是表格里的行
        return False
    rest = m.group(3).strip()
    if len(rest) < 2:
        return False
    if _SENTENCE_HEAD.match(rest):
        return False
    # 章节名不带句子标点与算式；带这些的多半是正文行或参数取值被切上来了。
    # 注意 "+" 不能算：`2.ACSPL+ Commands` 这种是正常章节名。
    if re.search(r"[,，?？;；/=＝]", rest):
        return False
    if rest.endswith((".", "。", ":")):
        return False
    if rest[0].isdigit():        # 「10.0 Acontinuous/20.0Apeak」这类取值
        return False
    # 去掉编号后要剩实词：至少一个 ≥3 字母的词或 ≥2 个汉字
    return re.search(r"[A-Za-z]{3,}|[\u4e00-\u9fff]{2,}", rest) is not None


def _parse(seg: str) -> tuple[int, int | None] | None:
    """取编号层级：(major, minor)。三级以上返回 None（词条级，不进目录）。"""
    m = _SEG_RE.match(_clean_seg(seg))
    if not m:
        return None
    major = int(m.group(1))
    tail = re.findall(r"\d+", m.group(2) or "")
    if not tail:
        return (major, None)
    if len(tail) > 1:
        return None
    return (major, int(tail[0]))


def _ancestors(seg: str) -> list[tuple]:
    """一个段可能归属的上级章节链：`3.1.19.20 E2_TYPE` → [(3,), (3, 1)]。

    子词条块的路径里往往只写自己的编号（`2.4.5 PEG_I`），不带父标题，
    所以要按编号前缀把它挂回 `2.4`，否则选中「PEG 命令」只捞得到那一行标题。
    """
    m = _SEG_RE.match(_clean_seg(seg))
    if not m:
        return []
    nums = [int(m.group(1))] + [int(x) for x in re.findall(r"\d+", m.group(2) or "")]
    if nums[0] < 1:
        return []
    chain: list[tuple] = [(nums[0],)]
    if len(nums) >= 2:
        chain.append((nums[0], nums[1]))
    return chain


# ---- 构建 ---------------------------------------------------------------------

def _fingerprint(conn) -> tuple:
    """目录指纹：块数、最大块/手册 id、手册名集合。

    导入新手册 → 块数与 max(id) 变；删手册 → 块数变；手册改名 → 名字串变。
    任何一种都会让缓存失效并自动重建，调用方无需关心。
    """
    row = conn.execute(
        "SELECT (SELECT count(*) FROM chunk) AS c,"
        " (SELECT coalesce(max(id), 0) FROM chunk) AS m,"
        " (SELECT count(*) FROM manual) AS nm,"
        " (SELECT coalesce(max(id), 0) FROM manual) AS mm,"
        " (SELECT coalesce(group_concat(id || ':' || coalesce(name, ''), '|'), '') FROM manual) AS ns"
    ).fetchone()
    return (row["c"], row["m"], row["nm"], row["mm"], hash(row["ns"] or ""))


def build(conn) -> Catalog:
    """从 chunk.title_path 聚合目录（纯派生，不写库）。

    章节号散落在路径的各段里（ACS 手册的路径形如
    `2.4 PEG / 2.4.5 PEG_I`，也形如 `0 (default) - xxx / Table 4-2 Homing`），
    所以不能「取最后一段」，要扫描所有段、只认编号开头的那些。

    同时预计算「章节 → 块 id」：子词条块（`2.4.5 PEG_I`）的路径里不一定带父标题，
    光靠 `title_path LIKE '%2.4 PEG and MARK Commands%'` 只能捞到父标题自己那一块。
    """
    rows = conn.execute(
        "SELECT id, manual_id, title_path, page FROM chunk"
        " WHERE manual_id IS NOT NULL AND title_path IS NOT NULL AND title_path != ''"
        "   AND (source_type IS NULL OR source_type != 'note')"
        " ORDER BY manual_id, page, id"
    ).fetchall()

    # 第一遍：登记所有「像章节名」的标题（章 X. / 节 X.Y）
    titles: dict[int, dict[tuple, str]] = {}
    for r in rows:
        mid = r["manual_id"]
        slot = titles.setdefault(mid, {})
        for seg in (r["title_path"] or "").split(" / "):
            if not _usable(seg):
                continue
            lvl = _parse(seg)
            if lvl is not None and lvl not in slot:
                slot[lvl] = _clean_seg(seg)

    # 第二遍：把每个块挂到它的上级章节上（含子词条按编号前缀回溯）
    acc: dict[int, dict[tuple, dict]] = {}
    for r in rows:
        mid = r["manual_id"]
        known = titles.get(mid) or {}
        bucket = acc.setdefault(mid, {})
        seen_here: set[tuple] = set()
        for seg in (r["title_path"] or "").split(" / "):
            for lvl in _ancestors(seg):
                if lvl not in known or lvl in seen_here:
                    continue
                seen_here.add(lvl)
                slot = bucket.setdefault(
                    lvl, {"title": known[lvl], "page": r["page"] or 0, "ids": []}
                )
                slot["ids"].append(r["id"])
                slot["page"] = min(slot["page"], r["page"] or 0)

    meta = conn.execute("SELECT id, name, brand FROM manual").fetchall()
    names = {r["id"]: (r["name"] or f"手册{r['id']}") for r in meta}
    brand_of = {r["id"]: (r["brand"] or "") for r in meta}

    cat = Catalog(fingerprint=(), names=names, brands=brand_of)
    for mid, bucket in acc.items():
        # 有节（X.Y）的章（X.）是父级容器，整本都挂在它下面，选它等于「全选」。
        # ACS 那本 `2.ACSPL+ Commands` 挂了 431 块，正是它把向量相似度摊平的。
        majors_with_minor = {m for (m, n) in bucket if n is not None}
        picked: list[Section] = []
        for (major, minor), slot in bucket.items():
            if minor is None and major in majors_with_minor:
                continue
            picked.append(Section(
                manual_id=mid,
                manual_name=names.get(mid, ""),
                brand=brand_of.get(mid, ""),
                title=slot["title"],
                major=major,
                minor=minor,
                blocks=len(slot["ids"]),
                page=slot["page"],
                ids=slot["ids"],
            ))
        sections = sum(1 for s in picked if s.minor is not None)
        if len(picked) < MIN_ENTRIES or sections / max(len(picked), 1) < MIN_SECTION_RATIO:
            # 没有真正的章节层级（参数表 / 扫描件的正文列表），硬塞进目录只会污染选择
            logger.debug(
                "手册 %s 目录质量不足（%d 条，其中节 %d 条），跳过目录映射", mid, len(picked), sections
            )
            continue
        picked.sort(key=lambda s: (-s.blocks, s.page))
        cat.groups[mid] = picked[:MAX_PER_MANUAL]
    return cat


def get(conn) -> Catalog:
    """取目录（指纹变化时自动重建）。"""
    global _catalog
    fp = _fingerprint(conn)
    with _catalog_lock:
        if _catalog is not None and _catalog.fingerprint == fp:
            return _catalog
    built = build(conn)
    built.fingerprint = fp
    with _catalog_lock:
        _catalog = built
    # 目录变了，缓存的短 id（A12…）就指向别的章节了——必须一起清掉。
    # 缓存键里也带了指纹（见 select），这里清只是别留一堆永远不会再命中的旧条目。
    with _select_lock:
        _select_cache.clear()
    logger.info("目录映射已构建：%d 本手册 / %d 个章节", len(built.groups), built.total)
    return built


def clear_cache() -> None:
    """清空目录与选择缓存（手册变更后的强制刷新，测试也用它）。"""
    global _catalog
    with _catalog_lock:
        _catalog = None
    with _select_lock:
        _select_cache.clear()


# ---- 选章节 -------------------------------------------------------------------

_SYSTEM = (
    "你是伺服/运动控制手册的目录检索助手。用户用中文口语提问（常是行业黑话），"
    "手册是英文或其他译法。下面给出手册的章节清单，每行形如 `A12 | 3.36 Position Event Generation (PEG) Methods`。\n"
    "任务：找出与用户问题最相关的 1-3 个章节编号。\n"
    "规则：\n"
    "1. 按**功能语义**匹配，不要按字面翻译。例：中文「位置触发」在手册里叫 "
    "Position Event Generation (PEG)；「飞拍」也是 PEG；「找零」是 Homing。\n"
    "2. 优先选能直接回答问题的「最细章节」，不要选父级章名。\n"
    "3. 确实没有相关章节就输出 []，不要硬凑。\n"
    "4. 只输出 JSON 数组，元素是编号字符串，如 [\"A12\",\"B3\"]；不要解释、不要代码块。"
)


def _letter(gi: int) -> str:
    return chr(ord("A") + gi) if gi < 26 else "Z"


def _assign_sids(cat: Catalog, manuals: list[int]) -> dict[str, Section]:
    """给候选打短 id（A1、A2…B1…），既省 token 又防模型改写标题。"""
    index: dict[str, Section] = {}
    for gi, mid in enumerate(manuals):
        for si, sec in enumerate(cat.groups.get(mid, []), start=1):
            sec.sid = f"{_letter(gi)}{si}"
            index[sec.sid] = sec
    return index


def _prompt(cat: Catalog, manuals: list[int], question: str) -> str:
    lines: list[str] = []
    for gi, mid in enumerate(manuals):
        name = cat.names.get(mid, "")
        brand = cat.brands.get(mid, "")
        lines.append(f"【{_letter(gi)}】{name}" + (f"（品牌：{brand}）" if brand else ""))
        for sec in cat.groups.get(mid, []):
            lines.append(sec.brief())
        lines.append("")
    lines.append(f"【用户问题】{question}")
    return "\n".join(lines)


def _parse_ids(raw: str) -> list[str]:
    """从模型返回里抠编号：优先 JSON 数组，退化为正则扫 A12 形态。"""
    s = (raw or "").strip()
    s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s*```$", "", s)
    out: list[str] = []
    try:
        data = json.loads(s)
        if isinstance(data, list):
            out = [str(x).strip().upper() for x in data]
        elif isinstance(data, dict):
            for key in ("ids", "sections", "result"):
                if isinstance(data.get(key), list):
                    out = [str(x).strip().upper() for x in data[key]]
                    break
    except json.JSONDecodeError:
        start, end = s.find("["), s.rfind("]")
        if 0 <= start < end:
            try:
                out = [str(x).strip().upper() for x in json.loads(s[start:end + 1])]
            except json.JSONDecodeError:
                out = []
        if not out:
            out = [m.upper() for m in re.findall(r"\b([A-Z]\d{1,3})\b", s)]
    seen: set[str] = set()
    kept: list[str] = []
    for sid in out:
        if not re.fullmatch(r"[A-Z]\d{1,3}", sid or "") or sid in seen:
            continue
        seen.add(sid)
        kept.append(sid)
        if len(kept) >= MAX_SELECTED:
            break
    return kept


def _ask_llm(conn, text: str) -> list[str] | None:
    """让 LLM 从候选清单里选章节。

    返回 None 表示**调用失败**（未配置 / 超时 / 异常），调用方不能把它当成
    「模型说没有」缓存起来——否则一次超时会让这个问题在缓存期内一直失效。
    返回 [] 才是「模型看过目录，确实没有相关章节」。
    """
    cfg = config_service.get_raw(conn, "llm")
    if not cfg.get("base_url") or not cfg.get("model"):
        return None
    try:
        from openai import OpenAI

        # 超时压得比 query_expand 紧：正常 2~4s，实测偶发 20s+。
        # 选章节是「锦上添花」的一路，不值得让整次问答等它。
        client = OpenAI(base_url=cfg["base_url"], api_key=cfg.get("api_key") or "sk-empty", timeout=8)
        resp = client.chat.completions.create(
            model=cfg["model"],
            messages=[
                {"role": "system", "content": _SYSTEM},
                {"role": "user", "content": text},
            ],
            temperature=0.0,
        )
        raw = (resp.choices[0].message.content or "") if resp.choices else ""
        return _parse_ids(raw)
    except Exception as e:  # noqa: BLE001 —— 选章节失败绝不能阻断检索
        logger.warning("目录映射 LLM 失败（按未命中继续）：%s", str(e)[:160])
        return None


def _scope_manuals(cat: Catalog, scope: dict | None, question: str) -> list[int]:
    """把候选收窄到「问题涉及的手册」：范围品牌 > 问句品牌词 > 手册名关键词。

    收窄不到就返回空（这条召回不作数）。全库 200 条章节塞给模型既慢又容易挑错，
    而「没有任何品牌/手册线索」的问题多半是问笔记里的经验（张力波动怎么处理），
    给手册目录反而添噪声——这类问题交给 FTS/向量就够了。
    """
    manuals = cat.manuals()
    if scope:
        brands = [b for b in (scope.get("brands") or []) if b]
        if brands:
            hit = [m for m in manuals if cat.brands.get(m) in brands]
            if hit:
                return hit
        mid = scope.get("manual_id")
        if mid and mid in cat.groups:
            return [mid]
    detected = branding.brands_in_text(question) if question else []
    if detected:
        hit = [m for m in manuals if cat.brands.get(m) in detected]
        if hit:
            return hit
    low = (question or "").lower()
    return [
        m for m in manuals
        if any(tok and len(tok) >= 4 and tok in low
               for tok in re.split(r"[^a-z0-9]+", (cat.names.get(m) or "").lower()))
    ]


def select(conn, question: str, scope: dict | None = None, *, allow_llm: bool = True) -> dict:
    """把中文问题映射到手册章节。

    返回 {sections: [Section], source: "llm"/"", candidates: int}。
    纯英文问题、未开启 LLM、无可选章节时返回空 sections（调用方据此跳过这一路召回）。
    """
    empty = {"sections": [], "source": "", "candidates": 0}
    text = (question or "").strip()
    if not text or not re.search(r"[\u4e00-\u9fff]", text):
        return empty

    cat = get(conn)
    if not cat.groups:
        return empty
    if len(cat.groups) == 1:
        manuals = cat.manuals()
    else:
        manuals = _scope_manuals(cat, scope, text)
    index = _assign_sids(cat, manuals)
    if len(index) < MIN_ENTRIES:
        return empty

    # 缓存键带目录指纹：短 id（A1、A2…）是按「目录里的数组下标」现编号的，
    # 手册一增删，同一批 id 就指向别的章节。只按 (问题, 手册集合) 缓存的话，
    # 指纹变化后旧条目仍会命中，静默返回一篇已经对不上的章节（`get` 重建时
    # 也会清空，两处冗余是故意的：指纹比对本身有成本，不能靠它兜底正确性）。
    cache_key = f"{cat.fingerprint}|{hash(text)}|{','.join(map(str, manuals))}"
    with _select_lock:
        hit = _select_cache.get(cache_key)
    if hit is not None:
        ids, src = hit
    else:
        if not allow_llm:
            return empty
        picked = _ask_llm(conn, _prompt(cat, manuals, text))
        if picked is None:
            return empty          # 调用失败：不写缓存，下次重试
        ids, src = picked, ("llm" if picked else "")
        with _select_lock:
            if len(_select_cache) >= CACHE_MAX:
                _select_cache.clear()
            _select_cache[cache_key] = (ids, src)

    sections = [index[i] for i in ids if i in index]
    return {"sections": sections, "source": src, "candidates": len(index)}


# ---- 取章节下的块 -------------------------------------------------------------

def chunks_of(conn, sections: list[Section], per_section: int = CHUNKS_PER_SECTION) -> list[dict]:
    """取选中章节覆盖的块（按页序取前 N 块，块 id 在构建目录时已算好）。

    每块带 `catalog_section`（第几个选中章节），供上层「每节先取代表块」前置，
    否则整节排在前面的块会把后面章节的名额吃光（实测选中 PEG 三节，
    真答案在第三节，前置的却是第一节里精排分 0.000x 的普通块）。
    """
    out: list[dict] = []
    seen: set[int] = set()
    for idx, sec in enumerate(sections):
        ids = [i for i in sec.ids[:per_section] if i not in seen]
        if not ids:
            continue
        marks = ",".join("?" * len(ids))
        rows = conn.execute(
            f"SELECT {_CHUNK_COLS} FROM chunk WHERE id IN ({marks}) ORDER BY page, id", ids
        ).fetchall()
        for r in rows:
            item = dict(r)
            if item["id"] in seen:
                continue
            seen.add(item["id"])
            item["catalog_section"] = idx
            out.append(item)
    return out
