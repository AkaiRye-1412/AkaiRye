"""本周整理：把本周（周一~周日）售后笔记里的「日期小节」按天汇总成一份整理稿。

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

排版（2026-12-06 用户反馈后重做）：
- 以前按 112 列**硬折行** + 补全角缩进，结果尾部必然剩下极短的残行（`LockSrc=31；`
  「IO重新初始化后正常；」），看着像又开了一条记录；而且宽度写死进文本，面板一窄就
  二次折行，一宽就白白断句。
- 现在**不预折**：一条记录就是一行（`- 客户，问题描述：…，处理结果：…；`），折行交给
  渲染器。草稿箱是 Markdown 渲染，列表项的续行自带悬挂缩进，压在本条正文下面，跟下一条
  的圆点区分得很清楚。复制成纯文本时 `- ` 退化成行首标记，仍然能看出是一组。

按客户汇总（2026-12-06 用户要求，附在正文末尾）：
- 格式固定为 `1、客户：问题（处理）；问题（处理）。`，一个客户一行，按本周首次出现排序；
- 内容要**归纳**而不是照抄：问题带型号/报警码，处理写「做了什么 + 结果」——交给 LLM 压缩；
- LLM 未配置或调用失败时退回规则版（原文压缩，不编造），保证这段永远有输出。
"""

from __future__ import annotations

import re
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

# 一条记录 = 一个列表项：折行交给渲染器，续行由列表的悬挂缩进压在正文下面。
# 别再按列硬折——短残行会被读成「又一条记录」（见模块 docstring）。
_BULLET = "- "

# 按客户汇总：标题行 + 交给模型的写作口径。格式由用户 2026-12-06 指定，
# 改措辞前先看一眼样例：`1、易高：A3/55.1报警（轧带卡住风扇致A3报警，排查编码器接线与读头安装）；…。`
_CLIENT_HEAD = "按客户汇总"
_CLIENT_PROMPT = """你在帮售后工程师把一周的维修记录压成一张「按客户」的清单。

输出要求（严格遵守）：
- 一个客户一行，格式为：`序号、客户：事项；事项。`
- 事项写成「问题（处理）」：
  - 括号外是问题概括，6~16 字，尽量带上型号或报警码（如「A3/55.1报警」「411报警/DI分配故障」）；
    同一台设备的多条同类报警可以并成一处写（「A3/55.1报警」），不要照抄整句现象描述；
  - 括号内是处理与结果，10~30 字，写清做了什么、最后结果如何（如「重新初始化IO后正常」）；
- 同一客户的多条记录用「；」连接；同一台设备同一个毛病不要拆成两条；
- 只做压缩和归纳，不许编造记录里没有的信息；原文只有动作没写结果时，就只写动作；
- 关键数值不能丢：参数号、设定值/实际值（如「LockSrc 设定 31、实际 32」）、报警码要原样保留；
- 客户顺序严格按用户消息里给出的顺序，不增不减；
- 纯文本：不要标题、不要 Markdown 记号（`-`、`**`、`#`）、不要任何解释，每行以「。」结尾。

两个密度示例（照这个压缩力度写，内容别照抄）：
- 问题「X轴驱动器显示A3；Y轴驱动器报警55.1」+ 处理「轧带卡住了风扇导致A3报警；让其客户检查编码器接线和读头安装等」
  → `A3/55.1报警（轧带卡住风扇致A3报警，排查编码器接线与读头安装）`
- 问题「电机到位抖动」+ 处理「从新调试PID参数」
  → `电机到位抖动（重新调试PID参数）`"""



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


def customer_order(entries: list[dict]) -> list[str]:
    """客户顺序 = 本周首次出现的先后（entries 已按天、客户排好），去重保序。

    用户样例就是这个顺序（易高 周二最先，其次炬光、聚康…），不是按条数排。
    """
    seen: list[str] = []
    for e in entries:
        c = e["customer"]
        if c not in seen:
            seen.append(c)
    return seen


def _strip_tail(text: str) -> str:
    """去掉结尾的「；/，/。」：拼进「问题（处理）」时不能自带句末标点。"""
    return (text or "").strip().rstrip("；;，,。. ")


def _fallback_rows(entries: list[dict], order: list[str]) -> list[str]:
    """LLM 不可用时的兜底：原文压缩成同样的「N、客户：问题（处理）；…。」，不编造。"""
    rows: list[str] = []
    for i, c in enumerate(order, 1):
        parts = [
            f"{_strip_tail(e['problem'])}（{_strip_tail(e['handling'])}）"
            for e in entries
            if e["customer"] == c
        ]
        rows.append(f"{i}、{c}：{'；'.join(parts)}。")
    return rows


def _tidy_rows(raw: str, order: list[str], entries: list[dict]) -> list[str]:
    """把模型输出对齐到既定格式与客户顺序。

    - 清掉可能带上的 Markdown 记号、行首自带编号；
    - 只认 order 里的客户（模型自造的一律丢掉）；
    - 每个客户取第一次出现的行，漏掉的用规则版补，最后按 order 重排编号。
    """
    body: dict[str, str] = {}
    for line in (raw or "").splitlines():
        s = line.strip()
        if not s:
            continue
        s = re.sub(r"^[-*+•·]\s*", "", s)
        s = re.sub(r"^\d+\s*[、.．)）]\s*", "", s)
        s = s.replace("**", "").replace("__", "").lstrip("# ").strip()
        if "：" not in s:
            continue
        name, content = s.split("：", 1)
        name = name.strip()
        if name not in order or name in body:
            continue
        body[name] = content.strip()

    rows: list[str] = []
    for c in order:
        if c in body and body[c]:
            content = body[c]
        else:
            fb = _fallback_rows([e for e in entries if e["customer"] == c], [c])
            content = fb[0].split("：", 1)[1] if fb else ""
        if not content:
            continue
        if not content.endswith("。"):
            content = _strip_tail(content) + "。"
        rows.append((c, content))
    return [f"{i}、{c}：{content}" for i, (c, content) in enumerate(rows, 1)]


def summarize_by_customer(
    conn: Connection, entries: list[dict], *, use_llm: bool = True
) -> str:
    """按客户归纳一段（含「按客户汇总」标题）；没有记录时返回空串。

    LLM 失败一律退回规则版：这段是对外发的，宁可少些润色也不能整段消失。
    """
    if not entries:
        return ""
    order = customer_order(entries)
    rows: list[str] = []
    if use_llm:
        try:
            rows = _tidy_rows(_llm_summary(conn, entries, order), order, entries)
        except Exception:  # 网络/额度/返回格式：都退回规则版
            rows = []
    if not rows:
        rows = _fallback_rows(entries, order)
    return "\n".join([_CLIENT_HEAD, "", *rows])


def _llm_summary(conn: Connection, entries: list[dict], order: list[str]) -> str:
    """让模型按客户归纳；配置缺失直接抛，交给上游兜底。"""
    from app.services import config_service

    cfg = config_service.get_raw(conn, "llm")
    if not cfg.get("base_url") or not cfg.get("model"):
        raise RuntimeError("llm_not_configured")

    lines = [f"客户顺序：{'、'.join(order)}", ""]
    for c in order:
        lines.append(f"【{c}】")
        for i, e in enumerate((x for x in entries if x["customer"] == c), 1):
            lines.append(f"{i}. 问题：{e['problem']}")
            lines.append(f"   处理：{e['handling']}")
        lines.append("")

    from openai import OpenAI

    client = OpenAI(
        base_url=cfg["base_url"],
        api_key=cfg.get("api_key") or "sk-empty",
        timeout=25,
    )
    # 思考必须显式关掉：deepseek-v4.1-flash 开着思考时，这一小段要吐几十秒思维链
    # （实测 78s，关掉后 3s）。口径同 rag_service._llm_stream，非思考模型不认该字段就退回。
    kwargs = dict(
        model=cfg["model"],
        messages=[
            {"role": "system", "content": _CLIENT_PROMPT},
            {"role": "user", "content": "\n".join(lines).strip()},
        ],
        temperature=0.3,
    )
    if cfg.get("thinking") is not True:
        try:
            resp = client.chat.completions.create(
                **kwargs, extra_body={"thinking": {"type": "disabled"}}
            )
        except Exception:  # noqa: BLE001 —— 网关不认 thinking 开关时按默认方式再发一次
            resp = client.chat.completions.create(**kwargs)
    else:
        resp = client.chat.completions.create(**kwargs)
    return (resp.choices[0].message.content or "") if resp.choices else ""


def render(
    days: list[date], entries: list[dict], client_digest: str = ""
) -> tuple[str, dict]:
    """渲染成 txt 正文；返回 (文本, 统计)。

    `client_digest` 是已算好的「按客户汇总」段，非空就接在统计行下面。
    """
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
        # 一天多客户时「周二：」只写一次当小标题，客户各占一个列表项：
        # 列表项的续行会自动悬挂缩进，不会跟下一条的圆点混在一起（见模块 docstring）。
        lines: list[str] = [f"{label}："]
        for e in items:
            lines.append(
                f"{_BULLET}{e['customer']}，问题描述：{e['problem']}，"
                f"处理结果：{e['handling']}；"
            )
        blocks.append("\n".join(lines))

    customers = {e["customer"] for e in entries}
    blocks.append(f"—— 共 {len(entries)} 条记录 · {len(customers)} 位客户")
    if client_digest.strip():  # 按客户汇总接在最下面，空表（整周没记录）时不出现
        blocks.append(client_digest.strip())
    return "\n\n".join(blocks) + "\n", {
        "count": len(entries),
        "customers": sorted(customers),
        "days": len(days),
    }


def build(
    conn: Connection, today: date | None = None, *, use_llm: bool = True
) -> tuple[str, dict]:
    """供 API 调用：扫描 + 渲染 + 按客户汇总一步到位。"""
    days, entries = collect(conn, today or date.today())
    digest = summarize_by_customer(conn, entries, use_llm=use_llm)
    return render(days, entries, digest)
