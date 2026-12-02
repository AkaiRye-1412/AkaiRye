"""文本工具（M3/M9 共用）：bigram 分词、FTS 短语表达式、Markdown 切块。

分词实现来自 V2 spike 定案（backend/tests/spike_v2_fts.py / database-rules 第 10 节）：
- 中文按两字一 token（bigram），ASCII 连续串（型号/故障码）整体保留；
- **分词必须保持原文顺序**（否则 FTS5 短语邻接失效）；
- 查询侧每段各自成短语（段内 bigram 邻接），多段 OR 连接，token 加双引号（"-" 是 MATCH 特殊字符）。
"""

from __future__ import annotations

import hashlib
import re

# 型号/故障码整体保留：字母数字加 -_. 连接（ACS-2600i / ERR-1204 / v1.2）
ASCII_RE = re.compile(r"[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*")
# 分段：ASCII 连续串 | 中文连续段
SEG_RE = re.compile(r"[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*|[\u4e00-\u9fff]+")

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?", re.DOTALL)

# 切块参数（规模内优先简单性：单块上限，超过按段落拆分）
MAX_CHUNK_CHARS = 1200
MIN_CHUNK_CHARS = 4  # 仅过滤空节/纯分隔噪声，避免误伤短小节


def bigram_tokens(text: str) -> str:
    """索引侧：中文 bigram + ASCII 原样，按原文顺序，空格连接。"""
    tokens: list[str] = []
    for m in SEG_RE.finditer(text):
        seg = m.group()
        if ASCII_RE.fullmatch(seg):
            tokens.append(seg)
        elif len(seg) == 1:
            tokens.append(seg)
        else:
            tokens.extend(seg[i : i + 2] for i in range(len(seg) - 1))
    return " ".join(tokens)


def phrase_expr(q: str) -> str:
    """查询侧：bigram 逐词 OR 表达式。

    演进说明：
    - V1 spike：所有段合并为单个短语——混合查询必 0 命中，废弃；
    - V2：分段短语 OR——仅按中文/英文边界分段，"介绍下集合"这类纯中文查询仍是
      一个整段短语（要求"介绍 绍下 下集 集合"四个 bigram 在原文紧邻），
      而笔记里没有该原句，实测 0 命中（2026-11-26 用户反馈）；
    - V3（当前）：每个 bigram 独立成短语后 OR。索引侧 bigram 本就是独立 token，
      查询逐词 OR 与之对称；跨词噪声 bigram（绍下/下集）索引中通常不存在，
      不会引入误命中；相关性排序由 FTS5 bm25（多词命中优先）保证。
    """
    out: list[str] = []
    seen: set[str] = set()
    for m in SEG_RE.finditer(q):
        seg = m.group()
        if ASCII_RE.fullmatch(seg) or len(seg) == 1:
            cand = [seg]
        else:
            cand = [seg[i : i + 2] for i in range(len(seg) - 1)]
        for t in cand:
            if t not in seen:
                seen.add(t)
                out.append(f'"{t}"')
    if not out:
        return '""'
    return " OR ".join(out)


# ---- 命令名抽取（手册问答：RSNAP / VSD / #SD / C2TIME） -------------------------
# 与 SEG_RE 不同，这里允许 # . _ 出现在词首/词中（#SD、MST.#INTARGA、S_DCN）
CMD_TOKEN_RE = re.compile(r"#?[A-Za-z][A-Za-z0-9_#.]{1,23}")

# 大写但显然不是命令名的词（文档名、英文常用词、泛指词）
CMD_STOP = {
    "ACS", "ACSPL", "SPIIPLUS", "PDF", "API", "HTTP", "JSON", "OK", "NULL",
    "HOW", "WHAT", "WHY", "WHEN", "WHERE", "THE", "AND", "FOR", "USE", "USED",
    "COMMAND", "COMMANDS", "VARIABLE", "VARIABLES", "FUNCTION", "FUNCTIONS",
    "GUIDE", "REFERENCE", "MANUAL", "DOC", "DOCS", "TODO", "NOTE",
}


# 小写英文词里的通用词：抽「检索焦点词」时剔除，避免拿 how/the/command 去打匹配
TERM_STOP = {
    "how", "what", "why", "when", "where", "which", "the", "and", "for", "use", "used",
    "command", "commands", "variable", "variables", "function", "functions",
    "manual", "guide", "reference", "with", "from", "about",
    # 产品名/文档类型泛词：手册正文里到处都有（"may be used with ACS DS402 products"），
    # 留在检索焦点里会把真正要问的词条压下去（实测 "ACS中的master" 只捞到 PDOEXT）
    "acs", "acspl", "spiiplus", "pdf", "api", "http", "json",
    "to", "of", "in", "on", "at", "is", "are", "was", "were", "be", "been",
    "it", "this", "that", "these", "those", "a", "an", "or", "if", "then",
    "can", "could", "do", "does", "did", "not", "no", "yes", "you", "your",
    "have", "has", "had", "will", "would", "should", "shall", "may", "might",
    "all", "any", "some", "more", "most", "than", "there", "here", "please",
    "tell", "give", "show", "explain", "want", "need", "using", "between",
}

_ASCII_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{1,23}")

# 指令词/疑问词/语气词：判断「省略式追问」和给术语表做归一化时都要剥掉。
# 放在这里而不是 rag_service，是因为 query_expand（查询侧跨语言扩展）也要用同一份口径，
# 两处各写一份必然漂移（剥得不一样，术语表就永远匹配不上）。
INSTRUCTION_RE = re.compile(
    r"详细介绍|详细|介绍|说明|解释|讲解|讲|说说|说|写|给出|给|帮|我|一下|下|再|继续|展开|"
    r"具体|补充|完整|系统|全部|都|还|有|和|与|及|这|那|它|其|关于|方面|内容|资料|"
    r"怎么|怎样|如何|什么|哪些|用法|语法|参数|取值|范围|写法|示例|例子|区别|聊聊|看|"
    r"的|了|呢|吗|吧|啊|呀|请"
)


def ascii_terms(text: str, limit: int = 4) -> list[str]:
    """抽英文检索焦点词（小写也认，用于 `jog`、`__main__` 这类非全大写写法）。

    与 command_terms 的区别：这里不要求全大写，但会把词首尾的 `_ . -` 剥掉——
    `__main__` → `main`，否则拿 `main__` 去打词边界匹配永远打不中
    （实测把含 `__main__` 的块整块过滤掉，2026-11-29）。
    """
    out: list[str] = []
    seen: set[str] = set()
    for m in _ASCII_WORD_RE.finditer(text or ""):
        word = m.group().strip("._-")
        if len(word) < 2 or word.lower() in TERM_STOP:
            continue
        key = word.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(word)
        if len(out) >= limit:
            break
    return out


def command_terms(text: str, limit: int = 4) -> list[str]:
    """从问题里抽出「命令/变量名」候选，供精确匹配通道使用。

    判据刻意保守——只认「全大写 token」（RSNAP/VSD/SD/C2TIME）或 `#` 开头的
    命令（#SD）：中文问题里的英文小写词、英文句子的普通单词都不会被当成命令名，
    否则会把整句英文都变成"命令"，反而稀释检索。
    """
    out: list[str] = []
    seen: set[str] = set()
    for m in CMD_TOKEN_RE.finditer(text or ""):
        raw = m.group()
        name = raw.lstrip("#")
        if not (2 <= len(name) <= 24):
            continue
        if name.upper() in CMD_STOP:
            continue
        if not (raw.startswith("#") or name.isupper()):
            continue
        key = name.upper()
        if key in seen:
            continue
        seen.add(key)
        out.append(name)
        if len(out) >= limit:
            break
    return out


def _hard_cut(text: str, max_chars: int) -> list[str]:
    """单段就超长时按句末标点硬切（切不动才按字数切），保证块不会超过上限。

    没有这一步时，一个 3000 字的整段会整块入库：既超过「分块大小」的设置，
    也会在嵌入时被 EMBED_MAX_CHARS 砍掉大半，向量只代表前半段。
    """
    out: list[str] = []
    rest = text
    while len(rest) > max_chars:
        cut = max(rest.rfind(ch, 0, max_chars) for ch in "。！？；.!?;\n") + 1
        if cut <= 0:
            cut = max_chars
        out.append(rest[:cut])
        rest = rest[cut:]
    if rest:
        out.append(rest)
    return out


def _overlap_tail(text: str, overlap: int) -> str:
    """取上一块的尾部作下一块的开头；尽量从句首/段首起，避免半句话就开场。"""
    if overlap <= 0 or not text:
        return ""
    tail = text[-overlap:]
    # 在尾段里找一个自然断点（换行优先），断点后内容作为重叠部分
    for sep in ("\n", "。", "！", "？", "；", ". ", "! ", "? ", "，", ", "):
        i = tail.find(sep)
        if 0 <= i < len(tail) - 1 and len(tail) - (i + len(sep)) >= overlap // 2:
            return tail[i + len(sep):].lstrip()
    return tail


def _split_long(text: str, max_chars: int, overlap: int = 0) -> list[str]:
    """超长块按空行段落累积拆分；overlap>0 时相邻块共享一段尾巴。"""
    if len(text) <= max_chars:
        return [text]
    parts: list[str] = []

    def emit(piece: str) -> None:
        parts.append(piece)

    buf: list[str] = []
    size = 0
    # 硬切时给重叠留出位置：seg + 上一块尾巴 才不会超过 max_chars
    seg_max = max(1, max_chars - overlap)
    for para in re.split(r"\n\s*\n", text):
        for seg in _hard_cut(para, seg_max) if len(para) > seg_max else [para]:
            if buf and size + len(seg) > max_chars:
                emit("\n\n".join(buf))
                buf, size = [], 0
                tail = _overlap_tail(parts[-1], overlap)
                if tail:
                    buf.append(tail)
                    size = len(tail) + 2
            buf.append(seg)
            size += len(seg) + 2  # 段落分隔符计入，避免累积长度失真
    if buf:
        emit("\n\n".join(buf))
    return parts


def content_hash_text(text: str) -> str:
    """块级内容哈希（增量索引比对用）。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def strip_frontmatter(text: str) -> str:
    m = _FRONTMATTER_RE.match(text)
    return text[m.end() :] if m else text


def chunk_note_markdown(text: str, max_chars: int = MAX_CHUNK_CHARS, overlap: int = 0) -> list[dict]:
    """售后笔记切块：按标题分节（title_path 记录标题层级路径），超长按段落拆。

    售后笔记形态为 `# 标题` + `## 日期小节`（FR-NOTE-08），按 `## ` 分节
    正好对应一次现场处理记录，是天然检索单元；无标题正文整文为一块。
    max_chars / overlap 由设置页「检索与切分参数」下发（见 config.retrieval）。
    返回 [{seq, title_path, content}]（content 含所属标题行，保证切块自含语义）。
    """
    body = strip_frontmatter(text).strip()
    if not body:
        return []

    # 标题栈：支持 h1..h6，title_path = 各级标题拼接
    stack: list[tuple[int, str]] = []
    sections: list[tuple[str, list[str]]] = []  # (title_path, 行列表)
    in_fence = False
    fence_marker = ""
    for line in body.splitlines():
        stripped = line.lstrip()
        # 代码围栏跟踪（``` / ~~~）：围栏内的 # 是代码注释而非标题
        if stripped.startswith("```") or stripped.startswith("~~~"):
            marker = stripped[:3]
            if not in_fence:
                in_fence = True
                fence_marker = marker
            elif marker == fence_marker:
                in_fence = False
                fence_marker = ""
            if not sections:
                sections.append(("", []))
            sections[-1][1].append(line)
            continue
        h = None if in_fence else re.match(r"^(#{1,6})\s+(.*)$", line)
        if h:
            level = len(h.group(1))
            title_text = h.group(2).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, title_text))
            title = " / ".join(t for _, t in stack)
            sections.append((title, [line]))
        else:
            if not sections:
                sections.append(("", []))
            sections[-1][1].append(line)

    chunks: list[dict] = []
    for title, lines in sections:
        content = "\n".join(lines).strip()
        if not content:
            continue
        for piece in _split_long(content, max_chars, overlap):
            piece = piece.strip()
            if len(piece) < MIN_CHUNK_CHARS:
                continue  # 过滤纯分隔线等噪声
            chunks.append({"seq": len(chunks), "title_path": title or None, "content": piece})
    return chunks
