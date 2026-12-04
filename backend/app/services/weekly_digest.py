"""本周整理：把本周（周一~周日）售后笔记里的「日期小节」按天汇总成一份纯文本。

口径（2026-12-04 与用户确认）：
- 时间窗固定为**本周一到本周日**，未来几天照样输出一行「无记录」，方便一眼看到
  「这周还有哪天没跟进」；
- 主体只认正文里的 `## YYYY-MM-DD 标题` 小节（与「按日期小节」的口径一致）；
- **保底一条**：整篇笔记一个小节都没有时，按头部 `start_date`（开始日期）落在本周就补
  一条主段落摘要——否则「本周新建、还没来得及写日期小节」的卡片（如 炬光-新项目）
  在整理稿里会整篇消失。此处只看开始日期、不看 `updated`：老按日卡片被扫描/整理时
  也会刷新 `updated`，按它补会把几个月前的记录翻到本周；
- 一条记录 = 一个小节：客户取头部 `name`、项目取 `project`；
- 问题描述取小节里的「现象」，处理结果取「处理」+「结果」（两段都缺时才退回「排查」，
  免得整行变成「未记录」而实际已经查过）；
- 图片（`![](...)`）一律剥掉，只保留文字。
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

from sqlite3 import Connection

from app.services import vault

WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

# `## 2026-12-02 新问题标题` / `### 2026-12-02 …`
_SECTION_RE = re.compile(r"^(#{2,3})[ \t]+(\d{4}-\d{2}-\d{2})\b[ \t]*(.*)$")
# 小节内的小标题：`**现象**：` / `现象：` / `## 现象`（主段落保底用，需容忍标题井号）
# 长标签在前，避免「排查步骤」被当成「排查」+"步骤" 拼进正文
_FIELD_RE = re.compile(
    r"^\s*#{0,6}\s*(?:\*\*|__)?\s*"
    r"(问题描述|排查步骤|排查过程|处理结果|处理情况|现象|问题|排查|处理|结果|待跟进|后续|原因|根因|注意)"
    r"\s*(?:\*\*|__)?\s*[:：]?\s*(.*)$"
)
# 同义标签归到统一字段名
_FIELD_ALIAS = {
    "问题描述": "问题",
    "排查步骤": "排查",
    "排查过程": "排查",
    "处理结果": "处理",
    "处理情况": "处理",
}
_HEADING_RE = re.compile(r"^#{1,6}\s")
_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")

# 单段文字上限：摘要要能一屏读完，超长的步骤类描述截断并加省略号
_LIMIT_PROBLEM = 160
_LIMIT_HANDLING = 220

# 每行最大显示宽度（半角列）。纯文本没有「悬挂缩进」，折行位置由查看器按容器宽度决定：
# 不预折就会顶格回到第一列，看起来像另起一条记录。按 112 列（约 56 个汉字）预折，
# 常见面板宽度下都不会再被二次折行；想更宽/更窄只改这一个数。
_WRAP_COLS = 112
# 续行缩进：与「周二：」等宽（3 个全角 = 6 列），折下来的部分正好压在客户名下面
_INDENT = "　" * 3
_BREAK_AFTER = "；;，,、。"


def _cols(s: str) -> int:
    """显示宽度：中文/全角算 2 列，其余算 1 列。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in s)


def _wrap_line(line: str, width: int = _WRAP_COLS, indent: str = _INDENT) -> list[str]:
    """按显示宽度折行，续行前补 indent，使折下来的文字与客户名左对齐。

    优先在「；，、」后断开（断在标点处读起来不断句），找不到合适断点才硬切。
    """
    indent_w = _cols(indent)
    out: list[str] = []
    # 只去 ASCII 空白：str.strip() 会把 U+3000（全角空格缩进）也吃掉，行首缩进就没了
    rest = line.strip(" \t\r\n")
    first = True
    while rest:
        avail = width if first else width - indent_w
        acc = 0
        cut = len(rest)
        last_break = 0
        for i, ch in enumerate(rest):
            w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
            if acc + w > avail:
                cut = i
                break
            acc += w
            if ch in _BREAK_AFTER:
                last_break = i + 1
        # 标点断点太靠前会把一行切得很碎，那种情况直接按宽度硬切
        if cut < len(rest) and last_break and _cols(rest[:last_break]) >= avail * 0.55:
            cut = last_break
        chunk = rest[:cut].strip(" \t\r\n")
        rest = rest[cut:].strip(" \t\r\n")
        if not chunk:  # 兜底：切出空串会死循环
            break
        out.append(chunk if first else indent + chunk)
        first = False
    return out or [line.strip(" \t\r\n")]


def _clean(text: str, limit: int) -> str:
    """压成一行可读文字：剥图片/链接/强调符号/列表符号，空行丢掉，多段用「；」连。"""
    if not text:
        return ""
    t = _IMAGE_RE.sub(" ", text)
    t = _LINK_RE.sub(r"\1", t)
    t = re.sub(r"`{1,3}", "", t).replace("**", "").replace("__", "")
    out: list[str] = []
    for line in t.splitlines():
        s = line.strip()
        if not s:
            continue
        s = re.sub(r"^[>]+\s*", "", s)  # 引用
        s = re.sub(r"^[-*+]\s+", "", s)  # 无序列表
        s = re.sub(r"^\d+[.)、]\s*", "", s)  # 有序列表
        s = re.sub(r"\s+", " ", s).strip()
        if s:
            out.append(s)
    t = "；".join(out).strip("；; ，,")
    if len(t) > limit:
        t = t[:limit].rstrip("，,；; ") + "…"
    return t


def _date_or_none(raw: str) -> date | None:
    """`2026-12-01` / `2026/12/01` / `2026.12.01` → date；空或写坏返回 None。"""
    s = (raw or "").strip()[:10]
    if not s:
        return None
    s = s.replace("/", "-").replace(".", "-")
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _sections(body: str) -> list[tuple[date, str]]:
    """切出所有「日期小节」：标题以 YYYY-MM-DD 开头的二级/三级标题，内容是到下一个小节/标题为止。"""
    out: list[tuple[date, str]] = []
    cur_date: date | None = None
    cur_lines: list[str] = []

    def flush() -> None:
        if cur_date is not None:
            out.append((cur_date, "\n".join(cur_lines)))

    for line in body.splitlines():
        m = _SECTION_RE.match(line)
        if m:
            flush()
            try:
                cur_date = date.fromisoformat(m.group(2))
            except ValueError:  # 2026-13-45 这种写错的日期：当成普通文字，不建条目
                cur_date = None
            cur_lines = []
            continue
        if cur_date is None:
            continue
        if _HEADING_RE.match(line):  # 非日期标题：小节到此结束
            flush()
            cur_date = None
            cur_lines = []
            continue
        cur_lines.append(line)
    flush()
    return out


def _fields(text: str) -> dict[str, str]:
    """把一段正文拆成 {字段名: 内容}；字段名来自 `**现象**：` / `## 现象` 这类小标题。

    遇到不属于字段的标题（`## 配置`、`## 备注` 等）就断开当前字段：它们下面的内容
    多带配置型号，混进「现象」里会把问题描述挤掉。
    """
    out: dict[str, str] = {}
    key: str | None = None
    buf: list[str] = []
    for line in text.splitlines():
        m = _FIELD_RE.match(line)
        if m:
            if key is not None:
                out.setdefault(key, "\n".join(buf))
            key = _FIELD_ALIAS.get(m.group(1), m.group(1))
            buf = [m.group(2)] if m.group(2).strip() else []
            continue
        if _HEADING_RE.match(line):
            if key is not None:
                out.setdefault(key, "\n".join(buf))
            key, buf = None, []
            continue
        if key is not None:
            buf.append(line)
    if key is not None:
        out.setdefault(key, "\n".join(buf))
    return out


def _one_section(sec_text: str) -> tuple[str, str]:
    """小节 → (问题描述, 处理结果)。"""
    f = _fields(sec_text)
    problem = _clean(f.get("现象") or f.get("问题") or "", _LIMIT_PROBLEM)
    parts = [p for p in (_clean(f.get("处理") or "", _LIMIT_HANDLING),
                         _clean(f.get("结果") or "", _LIMIT_HANDLING)) if p]
    if not parts:  # 处理和结果都没写：退回排查，总比「未记录」有用
        parts = [p for p in (_clean(f.get("排查") or "", _LIMIT_HANDLING),) if p]
    if not parts:  # 连排查都没有：用「后续」兜一层（新建卡片常常只有待办）
        parts = [p for p in (_clean(f.get("后续") or "", _LIMIT_HANDLING),) if p]
    handling = "；".join(parts)
    return problem or "未记录", handling or "未记录"


def collect(conn: Connection, today: date) -> tuple[list[date], list[dict]]:
    """扫描本周的日期小节，返回 (本周七天, 记录列表)。

    记录字段：day / weekday / customer / project / problem / handling / path。
    """
    monday = today - timedelta(days=today.weekday())
    days = [monday + timedelta(days=i) for i in range(7)]
    lo, hi = days[0], days[-1]

    rows = [dict(r) for r in conn.execute("SELECT * FROM note_file")]
    entries: list[dict] = []
    for r in rows:
        rel = str(r.get("path") or "")
        if not rel or Path(rel).is_absolute():  # 外部知识库/随手记不是售后卡片
            continue
        target = vault.resolve_note_abs(conn, rel)
        try:
            text = target.read_bytes().decode("utf-8", errors="replace")
        except OSError:
            continue  # 文件被占用/刚被删除：跳过这一篇，不影响整份整理
        fields, body, _, _ = vault.parse_frontmatter(text)
        customer = (fields.get("name") or fields.get("customer") or r.get("customer") or "").strip()
        project = (fields.get("project") or r.get("project_name") or "").strip()
        sections = _sections(body)
        for d, sec in sections:
            if not (lo <= d <= hi):
                continue
            problem, handling = _one_section(sec)
            if problem == "未记录" and handling == "未记录":
                continue  # 刚点「插入今日小节」还没写：空壳不占一行
            entries.append({
                "day": d,
                "weekday": WEEKDAYS[d.weekday()],
                "customer": customer or "未知客户",
                "project": project,
                "problem": problem,
                "handling": handling,
                "path": rel,
            })
        if sections:
            continue
        # 整篇没有日期小节：本周新建的卡片（炬光-新项目、拉普拉斯-光伏）走这里补一条，
        # 否则当周新开的项目在整理稿里一次都不出现。只认 start_date，理由见模块 docstring。
        created = _date_or_none(str(r.get("start_date") or ""))
        if not created or not (lo <= created <= hi):
            continue
        problem, handling = _one_section(body)
        if problem == "未记录" and handling == "未记录":  # 空卡片（只有标题）不占一行
            continue
        entries.append({
            "day": created,
            "weekday": WEEKDAYS[created.weekday()],
            "customer": customer or "未知客户",
            "project": project,
            "problem": problem,
            "handling": handling,
            "path": rel,
        })
    entries.sort(key=lambda e: (e["day"], e["customer"], e["project"]))
    return days, entries


def render(days: list[date], entries: list[dict]) -> tuple[str, dict]:
    """渲染成 txt 正文；返回 (文本, 统计)。"""
    by_day: dict[date, list[dict]] = defaultdict(list)
    for e in entries:
        by_day[e["day"]].append(e)

    # 标题与每天的行都不带日期/项目名（2026-12-04 用户要求）：只留「周一」+ 客户，
    # 项目名属于内部信息，整理稿是发出去看的；文件名的日期已经够定位是哪一周。
    head = "本周整理"
    blocks: list[str] = [head]
    for d in days:
        label = WEEKDAYS[d.weekday()]
        items = by_day.get(d, [])
        if not items:
            blocks.append(f"{label}：无记录")
            continue
        # 一天多客户时「周二：」只写一次，后续客户缩进对齐到客户名下面（「周二：」占 3 个全角位）。
        # 全部塞一行会超长换行，看起来还是一坨，所以每个客户各占一行、只省掉重复的日期字样。
        indent = _INDENT
        lines: list[str] = []
        for i, e in enumerate(items):
            prefix = (label + "：") if i == 0 else indent
            raw = (
                f"{prefix}{e['customer']}，问题描述：{e['problem']}，"
                f"处理结果：{e['handling']}；"
            )
            lines.extend(_wrap_line(raw))  # 折行后的续行也缩进到客户名，不会顶格
        blocks.append("\n".join(lines))

    customers = {e["customer"] for e in entries}
    blocks.append(f"—— 共 {len(entries)} 条记录 · {len(customers)} 位客户")
    return "\n\n".join(blocks) + "\n", {
        "count": len(entries),
        "customers": sorted(customers),
        "days": len(days),
    }


def build(conn: Connection, today: date | None = None) -> tuple[str, dict]:
    """供 API 调用：扫描 + 渲染一步到位。"""
    days, entries = collect(conn, today or date.today())
    return render(days, entries)
