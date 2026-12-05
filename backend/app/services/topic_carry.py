"""跨轮主题承接（2026-12-05）：把上一轮问过的设备/品牌/型号带进本轮的检索与联网查询。

**要解决的场景**（用户实测）：
    第 2 轮「松下 a6l 编码器报警代码是多少」→ 第 3 轮「检测编码器位置反了，报警是什么」

第 3 轮自己没点名设备，于是：本地检索把它当泛问题，捞出一段 ACS 手册讲 #ENC 的段落；
本地「有命中」又让联网兜底不触发（兜底只认零命中），最后一本正经地用 ACS 的资料回答
一个松下的问题。历史虽然整段进了 prompt，但系统提示词要求「事实只来自资料」，
模型只能照着 ACS 那段讲。

**做法**（纯规则，不额外调模型、不多一次 HTTP）：
1. `subject_tokens()`：从一句话里抽「设备线索」——已登记品牌（ACS/高创/…）、
   常见伺服工控厂商名（松下/安川/三菱/台达…，它们不在 brand 表里）、型号编码（A6L/MR-J4）；
2. `inherit()`：本轮没有线索时才承接，且要求与上一轮**在同一话题上**
   （中文 bigram + 英文词的字符重叠），用来挡住「张力怎么调」这种换了话题的新问题；
3. `covers()`：本地片段有没有提到承接来的线索——没提到就说明捞到的是别的设备，
   这时才允许联网（否则「本地有命中就不联网」这条省钱规则会把答案锁死在错设备上）。
"""

from __future__ import annotations

import re
import unicodedata

from app.services import branding

# 常见伺服 / 工控 / 运动控制厂商。brand 表里只有 ACS、高创、正运动、Agito 四家，
# 用户实际会问的远不止这些；这里只用来「承接主题」，不参与品牌收窄（手册打标仍以 brand 表为准）。
# 每个元组是「同一家厂商的不同写法」：中文名在前、英文名在后。
# 分组是为了让「松下」和「Panasonic」在判断「本地有没有这台设备」时能对上，
# 否则中文提问永远匹配不到英文手册名。
_VENDOR_GROUPS: tuple[tuple[str, ...], ...] = (
    ("松下", "panasonic"), ("安川", "yaskawa"), ("三菱", "mitsubishi"),
    ("西门子", "siemens"), ("台达", "delta"), ("汇川", "inovance"),
    ("欧姆龙", "omron"), ("施耐德", "schneider"), ("倍福", "beckhoff"),
    ("发那科", "fanuc"), ("富士", "fuji"), ("埃斯顿", "estun"),
    ("雷赛", "leadshine"), ("禾川", "hcb"), ("步科", "kinco"),
    ("力士乐", "rexroth"), ("多摩川", "tamagawa"), ("基恩士", "keyence"),
    ("日立", "hitachi"), ("东芝", "toshiba"), ("派克", "parker"),
    ("穆格", "moog"), ("丹佛斯", "danfoss"), ("东元", "teco"),
    ("士林", "shihlin"), ("信捷", "xinje"), ("研华", "advantech"),
    ("凌华", "adlink"), ("固高", "googol"), ("科尔摩根", "kollmorgen"),
    ("伦茨", "lenze"),
)

_VENDOR_WORDS: tuple[str, ...] = tuple(w for g in _VENDOR_GROUPS for w in g)

# 写法 → 同组其它写法（只做「中文 → 英文」的反向不展开，避免 delta（增量）、parker
# 这类普通英文词在手册正文里到处出现，把「没这台设备」误判成「有」）
_VENDOR_ALTS: dict[str, tuple[str, ...]] = {
    w: tuple(x for x in g if x != w and x.isascii())
    for g in _VENDOR_GROUPS for w in g if not w.isascii()
}

# 型号编码：A6L / A5B / MR-J4 / SGDV-1R6A / CDHD2 / ZMC432。
# 规则要求「字母 + 数字」组合，纯字母词（motion/axis）与纯数字（2026）都不会命中。
_MODEL_RE = re.compile(r"[a-z]{1,5}(?:[-_][a-z]{0,3})?\d{1,4}[a-z]{0,3}")

# 数字后缀但显然不是型号的：电压电流写法、版本号 v1/v2、标准号
_IGNORE_RE = re.compile(r"^(?:dc|ac)\d{1,4}v$|^[a-z]\d{1,2}$")

# 功能字：由这些字组成的 bigram 不参与「同一话题」判断，
# 否则任何带「怎么 / 什么」的问句都会和上一轮假重叠。
_STOP_CHARS = set("的了是在有和与及或怎么什如何为何哪这个那些一下可以能不要会吗呢吧啊请问我你他它们就都也还但而如果为所以没")

_VENDOR_PATTERNS: dict[str, re.Pattern[str]] = {}

# 承接来的线索最多带几个，太多会把检索/搜索查询变成一串词
_MAX_TOKENS = 3


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").lower()


def _vendor_pattern(word: str) -> re.Pattern[str]:
    """ASCII 厂商名加词边界，避免 `fuji` 命中 `fujitsu-x` 之外的普通词；中文直接子串。"""
    pat = _VENDOR_PATTERNS.get(word)
    if pat is None:
        if word.isascii():
            pat = re.compile(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])")
        else:
            pat = re.compile(re.escape(word))
        _VENDOR_PATTERNS[word] = pat
    return pat


def subject_tokens(text: str, known: list[str] | None = None) -> list[str]:
    """抽出一句话里的「设备线索」：品牌 / 厂商 / 型号，按出现顺序去重，最多 3 个。"""
    text = text or ""
    if not text.strip():
        return []
    out: list[str] = []
    seen: set[str] = set()

    def add(tok: str) -> None:
        key = _norm(tok).strip()
        if len(key) < 2 or key in seen or _IGNORE_RE.match(key):
            return
        seen.add(key)
        out.append(tok.strip())

    # 1) 已登记品牌（用规范名，后续与 manual.brand 能直接对上）
    for brand in branding.brands_in_text(text, known or list(branding.BRAND_ALIASES)):
        add(brand)

    # 2) 常见厂商名（不在 brand 表里的松下/安川…）
    low = _norm(text)
    for word in _VENDOR_WORDS:
        if _vendor_pattern(word).search(low):
            add(word)

    # 3) 型号编码（保留原文大小写，搜索里 A6L 比 a6l 命中率高）
    for m in _MODEL_RE.finditer(low):
        add(text[m.start():m.end()])
    return out[:_MAX_TOKENS]


def _features(text: str) -> set[str]:
    """话题指纹：英文按词，中文按 bigram（丢掉纯功能字组成的 bigram）。"""
    t = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", " ", _norm(text))
    out: set[str] = set()
    for seg in t.split():
        if seg.isascii():
            if len(seg) >= 2:
                out.add(seg)
            continue
        for i in range(len(seg) - 1):
            bg = seg[i:i + 2]
            if any(ch in _STOP_CHARS for ch in bg):
                continue
            out.add(bg)
    return out


def shares_topic(a: str, b: str) -> bool:
    """两段文字是否在聊同一件事（至少共享一个实词 bigram / 英文词）。"""
    if not a or not b:
        return False
    return bool(_features(a) & _features(b))


def inherit(question: str, prev_questions: list[str], prev_context: str = "",
            force: bool = False) -> list[str]:
    """本轮没点名设备时，从上一轮继承主题线索；承接不到或换了话题就返回 []。

    prev_questions：同一会话里最近的两条用户提问（由近到远取第一条带线索的，
        这样连续两轮省略句也能顺藤摸到最初那句）。
    prev_context：上一轮问答的原文，用来判断「本轮到底是不是还在这个设备上」。
    force：本轮已被判定为省略式追问（「详细介绍下」「再详细点」）时置真——
        这种句子一个字的话题都没有，靠字符重叠判断不出来，直接承接。
    """
    if subject_tokens(question):
        return []                       # 本轮自己带了设备，以本轮为准（用户明确换了对象）
    if not force and not shares_topic(
            question, prev_context or (prev_questions[-1] if prev_questions else "")):
        return []                       # 换了话题（「张力怎么调」），别把上一轮的设备硬塞进来
    for q in reversed(list(prev_questions or [])[-2:]):
        toks = subject_tokens(q)
        if toks:
            return toks
    return []


def alt_forms(token: str) -> tuple[str, ...]:
    """同一个设备线索的其它写法（「松下」↔「Panasonic」），判断「本地有没有它」时用。"""
    key = _norm(token).strip()
    alts = _VENDOR_ALTS.get(key, ())
    return (token, *alts)


def covers(texts: list[str], tokens: list[str]) -> bool:
    """本地片段里是否提到这些线索（任一即可）——没提到就说明捞到的是别的设备。"""
    if not tokens:
        return True
    blob = _norm(" ".join(t for t in texts if t))
    return any(_norm(form) in blob for tok in tokens for form in alt_forms(tok))


def chunk_text(c: dict) -> str:
    """把片段里所有「可能写着设备名」的字段拼起来（判断用）。"""
    parts = [
        c.get("content"), c.get("source_name"), c.get("title_path"),
        c.get("manual_name"), c.get("manual_brand"), c.get("note_path"),
        c.get("site_name"), c.get("title"), c.get("url"),   # 网页条目（v14）
        " ".join(c.get("note_brands") or ()),      # 笔记整篇的品牌标签（v9）
    ]
    return " ".join(p for p in parts if isinstance(p, str) and p)


def chunk_texts(chunks: list[dict]) -> list[str]:
    """把片段里所有「可能写着设备名」的字段拼起来给 covers() 判断。"""
    return [chunk_text(c) for c in chunks]


def wrong_device(text: str, tokens: list[str]) -> bool:
    """这条片段是否明确属于「另一台设备」。

    只在片段里出现了**已登记品牌**（ACS/高创/…）且都不在承接线索里时判真——
    宁可不删也不要把「没写品牌」的通用笔记（讲编码器接反怎么查这类）当成跑题丢掉。
    """
    if not tokens:
        return False
    brands = branding.brands_in_text(text)
    if not brands:
        return False
    low = {_norm(t) for t in tokens}
    return not any(_norm(b) in low for b in brands)



# 缩写的中文规范写法：博查按中文检索比按英文准得多。
# 实测同一问题四种拼法（2026-12-06，真 Key）：
#   「chip select CS signal 松下驱动器怎么查看cs的实时状态」→ 0 条松下相关（全是 ceph/Jetson/Oracle）
#   「松下驱动器怎么查看CS信号的实时状态」             → 3 条松下相关
#   「松下伺服驱动器 CS信号 实时状态 怎么查看」         → 5 条松下相关
# 差别就在「中文词 + 领域词」，英文术语前置反而把查询带进英文语义。
_ABBREV_CN: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![a-z0-9])cs(?![a-z0-9])(?!信号)", re.IGNORECASE), "CS信号"),
    (re.compile(r"(?<![a-z0-9])hall(?![a-z0-9])(?!霍尔)", re.IGNORECASE), "霍尔"),
)

# 只保留「标识符型」英文（E_TYPE / HOMEDEF / CDHD2）：博查搜英文参数名、命令名时准。
# 普通英文名词短语（chip select / status monitor / statusword）一律不带——它们和中文问句
# 里的概念重复，却会把博查的语义理解拽到英文那边（上面那组实测）。
_IDENT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.\-]{2,}$")


def _is_ident(term: str) -> bool:
    if " " in term.strip() or len(term.strip()) < 3:
        return False
    return bool(re.search(r"[\d_]", term)) or term.isupper() or term[:1].isupper()


def build_query(question: str, tokens: list[str], base: str | None = None,
                terms: list[str] | None = None, limit: int = 100) -> str:
    """联网查询：把设备线索拼在中文问句前面（「松下 A6L 检测编码器位置反了 报警是什么」）。

    base 是本地检索用的 `search_q`（省略式追问时已拼过上一轮），已经含线索就不要重复拼。

    查询扩展算出的英文术语**不能无脑前置**：博查按英文语义走，会把「松下 CS 实时状态」
    理解成计算机领域的 CS。这里只把两类东西拼进去：
    1. 缩写的中文规范写法（cs → CS信号、hall → 霍尔）；
    2. 标识符型英文（E_TYPE / HOMEDEF），参数名和命令名博查搜得准。
    其余普通英文短语丢弃。
    """
    text = (base or question or "").strip()
    for pat, cn in _ABBREV_CN:
        text = pat.sub(cn, text)
    low = _norm(text)
    extra = [t for t in tokens if _norm(t) not in low]
    idents: list[str] = []
    for t in terms or []:
        key = _norm(t).strip()
        if not _is_ident(t) or key in low or key in idents:
            continue
        idents.append(t)
        if len(idents) >= 2:
            break
    merged = " ".join(extra + idents + [text])
    return merged[:limit]
