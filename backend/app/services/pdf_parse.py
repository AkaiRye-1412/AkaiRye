"""PDF 解析服务（M9 · FR-RAG-05/06）：文本抽取 → 章节识别 → 页码感知切块。

设计取向（2026-11-27）：
- **引擎**：需求原定本地 MinerU，但 MinerU 需独立 venv + torch（数 GB），当前环境未部署。
  这里先用 PyMuPDF（已随环境安装、零额外依赖）完成文本型 PDF 的解析，作为默认引擎；
  MinerU 作为可选增强留在 `engine` 字段上，后续接入时只需替换 `_extract_lines`。
- **章节识别**：不依赖 PDF 书签（大量售后手册没有 TOC），用「字号相对正文的倍数 +
  加粗 + 编号/章节关键词」三路启发式；页眉页脚按「跨页重复文本」过滤。
- **切块**：按章节聚合，再按页码与字符预算贪心切分，每块保留 `title_path` 与起始页码，
  供 RAG 引用跳页（FR-RAG-24）；扫描件（无文本层）明确报错而不是入库空块。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from app.services import ocr

logger = logging.getLogger(__name__)

# 切块参数：手册正文信息密度高，块比笔记略小，命中后引用更精准
CHUNK_MAX_CHARS = 900
CHUNK_MIN_CHARS = 12
# 每页平均字符数低于此值按「扫描件」处理（文本层缺失/只有页码水印）
SCANNED_CHARS_PER_PAGE = 30
# 章节标题最长字符数（超过基本是正文段落）
HEAD_MAX_CHARS = 80
# 页眉页脚：同一文本在 >= 该页数出现即视为页眉页脚
REPEAT_PAGE_THRESHOLD = 3

# 「第 3 章」「Chapter 4」「附录 A」等
CHAPTER_RE = re.compile(
    r"^(?:第\s*[0-9一二三四五六七八九十百零]+\s*[章节篇部]|chapter\s+\d+|附录\s*[A-Za-z0-9一二三四五六七八九十])",
    re.IGNORECASE,
)
# 「3.1 参数说明」「2.3.4 接线」等编号标题
NUMBER_RE = re.compile(r"^(\d{1,2}(?:\.\d{1,2}){0,3})[\s、．.]\s*(\S.{0,60})$")
# 标题不应以句末标点结尾
SENTENCE_END = tuple("。；;，,、：:")

# 目录/索引类章节标题：这类标题不入标题栈，否则整本正文都被挂到它下面
INDEX_HEAD_RE = re.compile(
    r"^(?:table of contents|contents|list of tables|list of figures|index)$",
    re.IGNORECASE,
)
# 目录条目行：「3.8.46 RSNAP」「4.2 ECGETSN」等编号开头的短行
TOC_ENTRY_RE = re.compile(r"^\d{1,2}(?:\.\d{1,2}){0,3}\s*[A-Za-z\u4e00-\u9fff]")
# 目录条目的宽松版（只用于目录页计数，不用于切块）：
# OCR/排版稿常见「1.硬件连接」这种编号与名字粘连、以及「一、建立网络连接」中文序号
TOC_LOOSE_RE = re.compile(
    r"^(?:\d{1,2}(?:\.\d{1,2}){0,3}[.．、]?\s*[A-Za-z\u4e00-\u9fff]"
    r"|[一二三四五六七八九十]{1,3}\s*[、.．]\s*\S)"
)
# 纯页码行：「383」「- 21 -」
PAGE_NO_RE = re.compile(r"^[-—\s]*\d{1,4}[-—\s]*$")
# 标题行内编号与名字粘连：「3.8.46RSNAP」→「3.8.46 RSNAP」
HEADING_TIGHT_RE = re.compile(r"^(\d{1,2}(?:\.\d{1,3}){1,3})\s*([A-Z\u4e00-\u9fff].*)$")

# 手册词条的结构标签：它们通常也是加粗短行，会被 _heading_level 的「加粗短行」
# 兜底当成标题，把一个词条拆成「Description / Syntax / Arguments」三个碎节。
# 保住标签（页眉页脚判定改造后它们不再被删）而不当标题，词条才能整块入库。
STRUCT_LABEL_RE = re.compile(
    r"^(?:description|syntax|syntax\s+description|arguments?|parameters?|parameter\s+description"
    r"|remarks?|comments?|notes?|examples?|usage|returns?|return\s+value|result"
    r"|type|types|units?|range|default|accessibility|tag|tags|category|scope"
    r"|format|options?|switches?|see\s+also|related\s+.*"
    r"|\.net\s+library\s+methods?|c\s+library\s+functions?"
    r"|valid\s+values|取值范围|参数|说明|语法|示例|示例代码|备注|返回值|类型|单位|默认值"
    r"|访问权限|标签|相关.*|注意事项?)$",
    re.IGNORECASE,
)


class PdfNoTextError(ValueError):
    """PDF 没有可抽取的文本层（扫描件/纯图片）。"""


@dataclass
class ParsedPdf:
    """解析结果：切块 + 目录 + 统计（不含数据库操作）。"""

    title: str
    pages: int
    chars: int
    engine: str
    scanned: bool
    chunks: list[dict] = field(default_factory=list)
    toc: list[dict] = field(default_factory=list)
    scanned_pages: list[int] = field(default_factory=list)
    # 被判定为目录/索引页而整页跳过的页数（不入库，仅用于入库结果说明）
    index_pages: int = 0
    # 文本层是否来自 OCR（扫描件/整本转图 PDF 的兜底，见 services/ocr.py）
    ocr: bool = False


@dataclass
class _Line:
    page: int
    text: str
    size: float
    bold: bool
    # 页内序号与所在页总行数：用于「页眉页脚只在页首/页尾」的判定。
    # 只按「同一文本跨页重复」判定会把 Description / Syntax / Arguments 这类
    # 每页都出现的**结构标签**当成页脚删掉，词条于是退化成无标签的散句。
    pos: int = 0
    page_lines: int = 1

    @property
    def edge(self) -> bool:
        return self.pos < 2 or self.pos >= self.page_lines - 2


def _import_pymupdf():
    """PyMuPDF 2.x 用 `pymupdf`，老版本只有 `fitz`；两者都兼容。"""
    try:
        import pymupdf  # type: ignore

        return pymupdf
    except ImportError:  # pragma: no cover - 兼容旧环境
        import fitz  # type: ignore

        return fitz


def _clean(text: str) -> str:
    """压缩空白：PDF 抽取常带多余空格/软换行。"""
    return re.sub(r"[ \t\u00a0]+", " ", text).strip()


def _extract_lines(doc) -> tuple[list[_Line], list[int]]:
    """逐页抽取「行」：合并同一行内的 span，记录字号与加粗，便于标题判定。"""
    lines: list[_Line] = []
    empty_pages: list[int] = []
    for pno in range(doc.page_count):
        page = doc[pno]
        page_lines: list[_Line] = []
        try:
            data = page.get_text("dict")
        except Exception:  # noqa: BLE001 —— 单页坏数据不拖垮整本
            logger.warning("第 %d 页文本抽取失败，跳过", pno + 1)
            empty_pages.append(pno + 1)
            continue
        for block in data.get("blocks", []):
            if block.get("type") != 0:  # 图片块不参与（FR-RAG-14 一期不索引图片）
                continue
            for line in block.get("lines", []):
                spans = [s for s in line.get("spans", []) if _clean(s.get("text", ""))]
                if not spans:
                    continue
                text = _clean("".join(s.get("text", "") for s in spans))
                if not text:
                    continue
                size = max(float(s.get("size", 0)) for s in spans)
                bold = any(int(s.get("flags", 0)) & 16 for s in spans)
                page_lines.append(_Line(page=pno + 1, text=text, size=size, bold=bold))
        if not page_lines:
            empty_pages.append(pno + 1)
        else:
            total = len(page_lines)
            for i, ln in enumerate(page_lines):
                ln.pos, ln.page_lines = i, total
        lines.extend(page_lines)
    return lines, empty_pages


def _extract_lines_ocr(doc, *, dpi: int = ocr.OCR_DPI,
                       progress=None) -> tuple[list[_Line], list[int]]:
    """OCR 兜底抽行：逐页渲染 → 识别 → 组装成与 `_extract_lines` 同构的 `_Line`。

    与文本层抽取的差别只有「没有字号/加粗信息」（size=0、bold=False），于是
    `_heading_level` 会自然只走「章节关键词 / 编号」两路判定——对讲义类文档
    （`2.3 检查 SPiiPlus User Mode Driver` 这种编号标题）反而是对的，不会像字号
    启发式那样把大字号的封面/图表标题也当成章节。
    """
    lines: list[_Line] = []
    empty_pages: list[int] = []
    total_pages = doc.page_count
    if not ocr.available():
        logger.warning("OCR 兜底不可用，%d 页将按「无文本层」处理", total_pages)
        return lines, list(range(1, total_pages + 1))

    for pno in range(total_pages):
        texts = ocr.ocr_page(doc[pno], dpi=dpi)
        page_lines = [_Line(page=pno + 1, text=_clean(t), size=0.0, bold=False)
                      for t in texts if _clean(t)]
        if not page_lines:
            empty_pages.append(pno + 1)
            continue
        total = len(page_lines)
        for i, ln in enumerate(page_lines):
            ln.pos, ln.page_lines = i, total
        lines.extend(page_lines)
        done = pno + 1
        if progress is not None:
            try:
                progress(done, total_pages)
            except Exception:  # noqa: BLE001 —— 进度回调不应影响解析
                pass
        if done % 10 == 0 or done == total_pages:
            logger.info("OCR 进度 %d/%d 页（累计 %d 行）", done, total_pages, len(lines))
    return lines, empty_pages


def _body_size(lines: list[_Line]) -> float:
    """正文基准字号：按字符数加权的众数（页眉页脚/表格噪声占比小）。"""
    weight: dict[float, int] = {}
    for ln in lines:
        key = round(ln.size, 1)
        weight[key] = weight.get(key, 0) + len(ln.text)
    if not weight:
        return 0.0
    return max(weight.items(), key=lambda kv: kv[1])[0]


def _heading_level(ln: _Line, body: float) -> int | None:
    """判定标题层级（1 最高）：章节关键词 > 编号深度 > 字号倍数 > 加粗短行。"""
    text = ln.text
    if len(text) > HEAD_MAX_CHARS:
        return None
    # 词条结构标签（Description/Syntax/Arguments…）不当标题，否则词条会被拆碎
    if STRUCT_LABEL_RE.match(text.strip()):
        return None
    # 页眉页脚常见的纯数字/页码行
    if re.fullmatch(r"[-—\s]*\d{1,4}[-—\s]*", text):
        return None
    stripped = text.rstrip()
    looks_like_sentence = stripped.endswith(SENTENCE_END) and len(text) > 16

    level: int | None = None
    if CHAPTER_RE.match(text):
        level = 1
    else:
        m = NUMBER_RE.match(text)
        if m:
            depth = m.group(1).count(".") + 1
            # 「3 概述」→2（章级）；「3.1」→2（章下第一节）；「3.1.1」→3
            level = min(max(depth, 2), 4)
    if level is None and body > 0:
        ratio = ln.size / body
        if ratio >= 1.55:
            level = 1
        elif ratio >= 1.28:
            level = 2
        elif ratio >= 1.12:
            level = 3
    if level is None and ln.bold and len(text) <= 30 and not looks_like_sentence:
        # 单 token 的加粗短行多半是表格行/参数名（Axis_ / Index / Value），当成标题会
        # 从参数表中间把词条劈开；中文短标题（>=4 字）仍按标题认。
        has_cjk = bool(re.search(r"[\u4e00-\u9fff]", text))
        if (has_cjk and len(text) >= 4) or (not has_cjk and len(text.split()) >= 2):
            level = 3
    if level is not None and looks_like_sentence:
        return None
    return level


def _repeated_lines(lines: list[_Line]) -> set[str]:
    """跨页重复的文本（页眉/页脚/水印）：同一行在 >=3 页的**页边**出现即剔除。

    只看页边（页首/页尾 2 行）是有意为之：命令手册的每个词条都会出现
    Description / Syntax / Arguments / Tag / Accessibility，它们同样"跨页重复"，
    但位于版面中部、是词条结构本身。旧实现按全局重复判定，把它们整批删掉，
    导致入库后每个词条只剩描述正文，语法和参数全丢。
    """
    pages_of: dict[str, set[int]] = {}
    for ln in lines:
        if len(ln.text) > 60 or not ln.edge:
            continue
        key = re.sub(r"\d+", "#", ln.text)  # 页码数字归一化，识别「第 # 页」
        pages_of.setdefault(key, set()).add(ln.page)
    return {k for k, pages in pages_of.items() if len(pages) >= REPEAT_PAGE_THRESHOLD}


def _is_index_page(page_lines: list[_Line]) -> bool:
    """目录/索引页判定：整页几乎都是「编号 + 短标题」或纯页码。

    这类页面入库只会贡献噪声——一条命令在目录里出现的块内容就是
    「3.8.46 RSNAP」六个字，却会被关键词检索稳定命中，把真正有正文的词条挤下去。
    双条件（比例 + 平均行长）避免误杀参数表：参数表行更长，比例也达不到。

    2026-12-06：OCR 出来的目录是逐行独立框，编号与名字常粘在一起（`1.硬件连接`）
    或是中文序号（`一、建立网络连接`），只有严格版 TOC_ENTRY_RE 时整页命中率会
    掉到 0.6 以下而漏判（【1-1】第 4 页漏网，产出 8 个 12~32 字的纯标题块）。
    这里放宽计数口径，但仍靠「平均行长 ≤50 + 命中率 ≥0.6」兜底防止误杀正文。
    """
    n = len(page_lines)
    if n < 6:
        return False
    if sum(len(ln.text) for ln in page_lines) / n > 50:
        return False
    hits = sum(1 for ln in page_lines
               if TOC_ENTRY_RE.match(ln.text) or TOC_LOOSE_RE.match(ln.text) or PAGE_NO_RE.match(ln.text))
    return hits / n >= 0.6


def _norm_heading(text: str) -> str:
    """标题归一化：抽出与编号粘连的名字，`3.8.46RSNAP` → `3.8.46 RSNAP`。"""
    m = HEADING_TIGHT_RE.match(text.strip())
    return f"{m.group(1)} {m.group(2)}" if m else text.strip()


def _norm_key(text: str) -> str:
    return re.sub(r"\d+", "#", text)


def _split_lines(lines: list[tuple[int, str]], max_chars: int = CHUNK_MAX_CHARS,
                 overlap: int = 0) -> list[tuple[int, list[str]]]:
    """把一节正文按字符预算切段：优先在句末断，避免把一句话劈开。

    返回 [(起始页, 行列表)]；行列表已保证长度 <= max_chars（超长单行按标点硬切）。
    overlap>0 时把上一段尾部的整行带到下一段开头（页码沿用原行，引用不会跳页）。
    """
    # 1) 超长单行（表格/无换行段落）先按标点硬切，后续累积都基于 <= max_chars 的行
    items: list[tuple[int, str]] = []
    for page, text in lines:
        if len(text) <= max_chars:
            items.append((page, text))
            continue
        rest = text
        while len(rest) > max_chars:
            cut = max(rest.rfind(ch, 0, max_chars) for ch in "。！？；.!?;，,") + 1
            if cut <= 0:
                cut = max_chars
            items.append((page, rest[:cut]))
            rest = rest[cut:]
        if rest:
            items.append((page, rest))

    out: list[tuple[int, list[str]]] = []
    buf: list[tuple[int, str]] = []
    size = 0
    carry_n = 0  # 开头有几行是上一段带过来的重叠，不计入"本段已有新内容"

    def flush() -> list[tuple[int, str]]:
        nonlocal buf, size
        if buf:
            out.append((buf[0][0], [t for _, t in buf]))
        carry: list[tuple[int, str]] = []
        if overlap > 0 and buf:
            # 只带「尾部 overlap 个字符」，不整行带：整行可能本身就接近上限，
            # 带上后就必然超预算（一块 600 字，页面却写着 300）
            tail = "\n".join(t for _, t in buf)[-overlap:].lstrip()
            if tail:
                carry = [(buf[-1][0], tail)]
        buf, size = [], 0
        return carry

    for page, text in items:
        if buf and size + len(text) > max_chars:
            if len(buf) > carry_n:
                carry = flush()
                buf = list(carry)
                carry_n = len(buf)
                size = sum(len(t) for _, t in buf)
        # 落到这里若仍超预算（缓冲里只剩重叠内容，或重叠 + 本行本身就满），
        # 按剩余预算裁短重叠；裁不下就丢掉——绝不为了重叠把块撑过上限
        if buf and size + len(text) > max_chars:
            keep = max_chars - len(text)
            if keep <= 0:
                buf, size, carry_n = [], 0, 0
            else:
                pg, tx = buf[-1]
                buf = [(pg, tx[-keep:])]
                size = keep
        buf.append((page, text))
        size += len(text)
    flush()
    return out


def parse_pdf(path: str | Path, *, max_pages: int = 4000,
              chunk_chars: int = CHUNK_MAX_CHARS, chunk_overlap: int = 0,
              ocr_fallback: bool = True, progress=None) -> ParsedPdf:
    """解析 PDF → 章节感知的切块列表。

    chunk_chars / chunk_overlap 由设置页「检索与切分参数」下发；改这两个值后
    已入库的手册需要重新解析入库才会按新参数切块。
    ocr_fallback=True 时，抽不到文本层（扫描件/整本转图）会走 OCR 再试一次，
    仍失败才抛 PdfNoTextError。
    异常：文件不存在抛 FileNotFoundError；加密/损坏抛 ValueError；
    无文本层（扫描件且 OCR 失败）抛 PdfNoTextError——由调用方把 manual 置 failed
    并给出可读原因。
    """
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"PDF 不存在：{p}")

    pymupdf = _import_pymupdf()
    try:
        doc = pymupdf.open(p)
    except Exception as e:  # noqa: BLE001 —— 损坏/加密统一转成业务可读错误
        raise ValueError(f"PDF 无法打开（可能损坏或加密）：{e}") from e

    try:
        if doc.is_encrypted and not doc.authenticate(""):
            raise ValueError("PDF 已加密，请先解除密码保护再入库")
        if doc.page_count > max_pages:
            raise ValueError(f"PDF 页数过多（{doc.page_count} > {max_pages}），请拆分后再入库")

        lines, empty_pages = _extract_lines(doc)
        total_chars = sum(len(ln.text) for ln in lines)
        pages = max(doc.page_count, 1)
        avg_chars = total_chars / pages
        scanned = avg_chars < SCANNED_CHARS_PER_PAGE
        # 扫描件判据用「每页平均字符」而不是总量：几页的短文档也可能真的只有几十字，
        # 但整本平均下来几乎没有文本，才是缺文本层（图片版）。
        used_ocr = False
        if (scanned or total_chars < 40) and ocr_fallback:
            # 整本转图 PDF：位图质量往往很干净，OCR 能救回正文（见 services/ocr.py）
            alt_lines, alt_empty = _extract_lines_ocr(doc, progress=progress)
            alt_chars = sum(len(ln.text) for ln in alt_lines)
            if alt_chars > total_chars:
                lines, empty_pages = alt_lines, alt_empty
                total_chars = alt_chars
                avg_chars = total_chars / pages
                scanned = avg_chars < SCANNED_CHARS_PER_PAGE
                used_ocr = True
                logger.info("OCR 兜底生效：%d 页 / %d 字符（平均 %.0f 字符/页）",
                            pages, total_chars, avg_chars)
        if used_ocr:
            if total_chars < 40:
                raise PdfNoTextError(
                    f"PDF 没有可抽取的文本层，OCR 也未能识别出文字（{pages} 页仅 "
                    f"{total_chars} 字符）；请确认文件是否为空或图片分辨率过低"
                )
        elif scanned or total_chars < 40:
            hint = ""
            if ocr_fallback:
                hint = ("；OCR 兜底也未能识别出文字" if ocr.available()
                        else "；OCR 兜底不可用（未安装 rapidocr-onnxruntime）")
            raise PdfNoTextError(
                f"PDF 没有可抽取的文本层（{pages} 页仅 {total_chars} 字符，"
                f"平均 {avg_chars:.0f} 字符/页），可能是扫描件/图片版{hint}"
            )

        meta_title = _clean(str((doc.metadata or {}).get("title") or ""))
        body = _body_size(lines)
        repeated = _repeated_lines(lines)

        # ---- 按标题切节（标题栈维护层级路径；目录/索引页整页跳过） ----
        sections: list[dict] = []
        stack: list[tuple[int, str]] = []
        current = {"title_path": "", "heading": "", "page": lines[0].page if lines else 1, "lines": []}
        toc: list[dict] = []

        by_page: dict[int, list[_Line]] = {}
        for ln in lines:
            by_page.setdefault(ln.page, []).append(ln)

        index_pages = 0
        for page in sorted(by_page):
            page_lines = by_page[page]
            if _is_index_page(page_lines):
                # 目录页不产出任何块；同时清空标题栈——目录里的 3.8 / 3.8.46 是索引层级，
                # 不是正文层级，留着会让后面整本正文都挂到「List of Tables」下面。
                index_pages += 1
                stack.clear()
                continue
            for ln in page_lines:
                # 页眉页脚判定：结构标签（Description/Syntax/…）跨页重复但不在页边，
                # 不该删；长串（>=30 字）重复行即使落在版面中部也是页眉页脚，照删。
                # 结构标签直接豁免——有些手册的唯一标签就贴在页首，按位置判会误删。
                if (len(ln.text) <= 60 and _norm_key(ln.text) in repeated
                        and not STRUCT_LABEL_RE.match(ln.text.strip())
                        and (ln.edge or len(ln.text) >= 30)):
                    continue
                text = ln.text.strip()
                level = _heading_level(ln, body)
                if INDEX_HEAD_RE.match(text) and (level or 3) <= 2:
                    # 「Table of Contents / List of Tables」本身也不入栈、不入正文；
                    # 只在章级/节级标题位置上认，避免把参数名 Index 当目录标题
                    if current["lines"] or current["title_path"]:
                        sections.append(current)
                    stack.clear()
                    current = {"title_path": "", "heading": "", "page": page, "lines": []}
                    continue
                if level is not None:
                    # 收束上一节
                    if current["lines"] or current["title_path"]:
                        sections.append(current)
                    while stack and stack[-1][0] >= level:
                        stack.pop()
                    heading = _norm_heading(text)
                    stack.append((level, heading))
                    title_path = " / ".join(t for _, t in stack)
                    toc.append({"title": heading, "level": level, "page": ln.page, "path": title_path})
                    current = {"title_path": title_path, "heading": heading, "page": ln.page,
                               "lines": [(ln.page, heading)]}
                else:
                    current["lines"].append((ln.page, ln.text))
        if current["lines"] or current["title_path"]:
            sections.append(current)

        if index_pages:
            logger.info("跳过目录/索引页 %d 页（不入库）", index_pages)

        # ---- 节内切块 ----
        chunks: list[dict] = []
        for sec in sections:
            title_path = sec["title_path"]
            heading = sec.get("heading") or ""
            # 每节第一行就是该节标题（构建 section 时写入），保留在正文里让块自解释
            for i, (page, part_lines) in enumerate(_split_lines(sec["lines"], chunk_chars, chunk_overlap)):
                # 只有标题、没有正文的节不产出块：这类节几乎都来自目录行或孤立的
                # 编号行（`3.1/0 验证，`），入库后靠短文本+编号被检索稳定命中，
                # 却回答不了任何问题（【2-6】讲义里「ACSPL+ Code」单独成块即此例）。
                if all(t.strip() == heading.strip() for t in part_lines if t.strip()):
                    continue
                content = "\n".join(part_lines).strip()
                if len(content) < CHUNK_MIN_CHARS:
                    continue
                # 一节被切成多块时给后续块补回标题行：否则第二块从半句话开场，
                # 既看不懂是什么词条，引用回跳也认不出位置。
                if i > 0 and heading and not content.startswith(heading):
                    content = f"{heading}\n{content}"
                chunks.append(
                    {"seq": len(chunks), "title_path": title_path or None, "page": page, "content": content}
                )

        return ParsedPdf(
            title=meta_title or p.stem,
            pages=doc.page_count,
            chars=total_chars,
            engine="rapidocr" if used_ocr else "pymupdf",
            scanned=scanned,
            chunks=chunks,
            toc=toc,
            scanned_pages=empty_pages[:50],
            index_pages=index_pages,
            ocr=used_ocr,
        )
    finally:
        doc.close()


def probe_pdf(path: str | Path) -> dict:
    """轻量探测（不切块）：页数、字符数、是否扫描件、是否加密。

    用于目录扫描时给出页数与健康度提示，避免扫描阶段就对每本 PDF 做完整解析。
    """
    p = Path(path)
    pymupdf = _import_pymupdf()
    try:
        doc = pymupdf.open(p)
    except Exception as e:  # noqa: BLE001
        return {"pages": None, "chars": 0, "scanned": False, "error": f"无法打开：{e}"[:200]}
    try:
        if doc.is_encrypted and not doc.authenticate(""):
            return {"pages": doc.page_count, "chars": 0, "scanned": False, "error": "已加密"}
        chars = 0
        for pno in range(min(doc.page_count, 8)):  # 抽样前 8 页估算
            chars += len(_clean(doc[pno].get_text("text")))
        est = chars / max(min(doc.page_count, 8), 1) * doc.page_count
        return {
            "pages": doc.page_count,
            "chars": int(est),
            "scanned": doc.page_count > 0 and est / max(doc.page_count, 1) < SCANNED_CHARS_PER_PAGE,
            "error": "",
        }
    finally:
        doc.close()
