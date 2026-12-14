#!/usr/bin/env python
"""检索质量报告：把 rag_retrieval_log 里「没检索好」的样本捞出来。

用法（在 backend 目录下）：
    python scripts/retrieval_report.py                # 近 14 天
    python scripts/retrieval_report.py --days 30
    python scripts/retrieval_report.py --all
    python scripts/retrieval_report.py --out report.md
    python scripts/retrieval_report.py --collect      # 把差样本写成评测草稿
    python scripts/retrieval_report.py --collect my.jsonl --days 30

为什么有这个脚本（2026-12-02）：
方案 B（给英文块加中文别名）不该预先猜覆盖率——随机铺一千条别名，很可能七成对应的
标题从来没人问过。正确顺序是先看真实提问里哪些没答好，再只给那几个块补别名。
本脚本负责把「哪些」列清楚，四个来源：

    1. 👎 差评     用户明确点了「没用」——最硬的真需求
    2. 无命中      chunk_count = 0，一条都没捞到
    3. 未扩展      expanded_src 为空：术语表没这个词，LLM 兜底也没给出结果
    4. 低分        精排首条分 < --min-score，没人标差评但质量可疑

只读打开数据库（mode=ro），不会写任何东西，可以和后端同时跑。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from app.core import paths  # noqa: E402


def _connect(db: Path | None) -> sqlite3.Connection:
    target = db or paths.db_path()
    if not Path(target).exists():
        raise SystemExit(f"数据库不存在：{target}")
    conn = sqlite3.connect(f"file:{Path(target).as_posix()}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _chunk_meta(conn: sqlite3.Connection, ids: list[int]) -> dict[int, dict]:
    """chunk 标题/页码（块可能已被重建删除，缺失的按已删除显示）。

    manual_name / note_path 只给 --collect 生成候选锚点用；报告只读 title_path/page。
    """
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        "SELECT c.id, c.title_path, c.page, c.manual_id, c.source_type, c.note_path,"
        "       m.name AS manual_name"
        "  FROM chunk c LEFT JOIN manual m ON m.id = c.manual_id"
        f" WHERE c.id IN ({marks})",
        ids,
    ).fetchall()
    return {r["id"]: dict(r) for r in rows}


def _label(meta: dict[int, dict], cid: int, width: int = 46) -> str:
    m = meta.get(cid)
    if not m:
        return f"#{cid}（块已删除）"
    title = (m.get("title_path") or "").strip() or "（无标题）"
    if len(title) > width:
        title = title[:width] + "…"
    page = m.get("page")
    return f"p{page} {title}" if page else title


def _ids(raw: str | None) -> list[int]:
    try:
        values = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return [int(v) for v in values if isinstance(v, (int, float, str)) and str(v).isdigit()]


def _ids_cell(meta: dict[int, dict], raw: str | None, limit: int = 2) -> str:
    ids = _ids(raw)
    if not ids:
        return "—"
    shown = "；".join(_label(meta, i) for i in ids[:limit])
    return shown + (f"（共 {len(ids)} 块）" if len(ids) > limit else "")


def _short(text: str | None, n: int) -> str:
    t = (text or "").replace("\n", " ").replace("|", "／").strip()
    return t if len(t) <= n else t[:n] + "…"


def _time(ts: str | None) -> str:
    """UTC ISO 串 → 本地时间（库里存 UTC，直接截断会差 8 小时，看报告的人容易误判）。

    注意库里存在两种写法：`...+00:00`（rag_service._now）与 `...Z`（迁移记录），
    统一按 ISO 解析，解析不了才退回截断。
    """
    if not ts:
        return ""
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return ts[:16].replace("T", " ")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone().strftime("%Y-%m-%d %H:%M")


def _score(v: float | None) -> str:
    return "—" if v is None else f"{v:.2f}"


_CHANNEL_LABEL = {
    "fts_main": "关键词(原句)",
    "fts_expand": "关键词(扩展词)",
    "vec_main": "向量(原句)",
    "vec_expand": "向量(扩展词)",
    "cmd": "命令名精确",
    "note_name": "客户/项目名",
    "note_section": "笔记小节",
    "catalog": "目录映射",
    "toc": "目录路",
}


def _channel_tables(raw: str | None) -> str:
    """把 channels_json 渲染成「每路召回漏斗」+ 失败路清单。

    一个答错的问题，先看这张表：某路 fetched 有、in_scope 为 0 ⇒ 范围设窄了；
    in_scope 有、in_pool 为 0 ⇒ 被范围过滤/去重截掉；in_pool 有、final 为 0
    ⇒ 进了候选池却被配额/分数闸挤掉；final 有却仍答错 ⇒ 块是对的，问题在 prompt。
    """
    if not raw:
        return "_（该记录早于归因埋点 v18，没有每路数据）_\n"
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return "_（channels_json 无法解析）_\n"
    chans = data.get("channels") or []
    fails = data.get("failures") or []
    if not chans and not fails:
        return "_（这次检索所有召回路都没有产出）_\n"
    parts: list[str] = []
    if chans:
        parts.append(_table(
            ["召回路", "权重", "调用", "召回", "范围内", "进池", "进答案"],
            [[
                _CHANNEL_LABEL.get(c.get("channel"), c.get("channel") or "?"),
                _score(c.get("weight")), str(c.get("calls", "")), str(c.get("fetched", "")),
                str(c.get("in_scope", "")), str(c.get("in_pool", "")), str(c.get("final", "")),
            ] for c in chans],
        ))
    if fails:
        parts.append("失败/未产出：\n" + _table(
            ["召回路", "原因"],
            [[_CHANNEL_LABEL.get(f.get("channel"), f.get("channel") or "?"),
              _short(f.get("error"), 60)] for f in fails],
        ))
    return "\n".join(parts)


def _down_detail(meta: dict[int, dict], rows: list[dict]) -> str:
    """差评逐条展开：问题 + 归因漏斗 + 当时命中的块（报告里最该细看的一段）。"""
    if not rows:
        return ""
    out = ["### 差评逐条归因\n"]
    for r in rows:
        out.append(f"**{_time(r.get('created_at'))}｜{_short(r.get('question'), 60)}**")
        scope_raw = r.get("scope_json") or "{}"
        out.append(f"- 范围 `{_short(scope_raw, 40)}`｜扩展 "
                   f"{_short(' '.join(json.loads(r.get('expanded') or '[]')), 36) or '（无）'}"
                   f"｜首条分 {_score(r.get('top_score'))}｜{r.get('elapsed_ms') or '—'}ms")
        out.append(f"- 当时命中的块：{_ids_cell(meta, r.get('chunk_ids'), 3)}")
        out.append("")
        out.append(_channel_tables(r.get("channels_json")))
        out.append("")
    return "\n".join(out)


def _table(headers: list[str], rows: list[list[str]]) -> str:
    if not rows:
        return "_（无）_\n"
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(out) + "\n"


def _suggest_anchors(meta: dict[int, dict], raw: str | None, keep: int = 3) -> list[dict]:
    """把「当时命中的块」翻成评测集能认的锚点候选（title_path 取末段做子串）。

    这不是答案——只是让 --collect 的输出不必手抄块名。是否算命中由人确认，
    所以草稿里它放在 `_suggest` 而不是 `expect`。
    """
    out: list[dict] = []
    for cid in _ids(raw)[:keep]:
        m = meta.get(cid)
        if not m:
            continue
        anchor: dict = {}
        if m.get("source_type") == "note":
            if m.get("note_path"):
                anchor["note"] = m["note_path"]
        else:
            if m.get("manual_name"):
                anchor["manual"] = m["manual_name"]
            seg = (m.get("title_path") or "").split(" / ")[-1].strip()
            if seg:
                anchor["title"] = seg
            if m.get("page"):
                anchor["page"] = m["page"]
        if anchor:
            out.append(anchor)
    return out


_COLLECT_HEADER = """\
# 检索评测草稿（retrieval_report.py --collect 生成）
# 每行是一道「真实提问里没答好」的题：_reason 说明它为什么被挑出来，
# _suggest 是当时进 prompt 的块翻成的锚点候选（不是答案，只是省得手抄）。
#
# 怎么用：
#   1. 逐条跑 `python scripts/retrieval_eval.py --id todo-01 -v` 看现在捞了什么
#      （先要把这几行复制进 eval/retrieval_eval.jsonl，评测脚本才认）
#   2. 确认哪块才是真答案 → 把 _suggest 里对的那条挪进 expect
#   3. 删掉 _reason / _suggest，id 改成有意义的短名，kind 按锚点类型订正
#   4. 追加进 eval/retrieval_eval.jsonl，跑全量基线，确认这题现在是通的
#
# 注意：expect 仍为空的行**不要**直接追加——评测脚本会把「非 web 但没锚点」
# 的样本按联网判据处理（见 retrieval_eval.run_sample），统计会被拉偏。
"""


def _collect_draft(conn: sqlite3.Connection, rows: list[dict],
                   min_score: float, limit: int) -> str:
    """把四类差样本按证据强度合并、按问题去重，输出评测集草稿（JSONL 文本）。"""
    downs = [r for r in rows if r.get("feedback") == "down"]
    misses = [r for r in rows if (r.get("chunk_count") or 0) == 0]
    noexp = [r for r in rows if not (r.get("expanded_src") or "").strip()]
    low = [
        r for r in rows
        if r.get("top_score") is not None and r["top_score"] < min_score
        and (r.get("chunk_count") or 0) > 0
    ]

    # 同一问题可能在多个板块出现（差评 + 未覆盖很常见）：只留证据最强的那次。
    seen: dict[str, dict] = {}
    for reason, bucket in (("差评", downs), ("无命中", misses),
                           ("未扩展", noexp), ("低分", low)):
        for r in bucket:
            key = " ".join((r.get("question") or "").split()).lower()
            if key and key not in seen:
                seen[key] = {"reason": reason, "row": r}

    all_ids = sorted({i for r in rows for i in _ids(r.get("chunk_ids"))})
    meta = _chunk_meta(conn, all_ids)

    lines = [_COLLECT_HEADER]
    for n, item in enumerate(list(seen.values())[:limit], 1):
        r = item["row"]
        suggest = _suggest_anchors(meta, r.get("chunk_ids"))
        n_manual = sum(1 for a in suggest if "manual" in a)
        n_note = sum(1 for a in suggest if "note" in a)
        if n_manual and n_note:
            kind = "mixed"
        elif n_note:
            kind = "note"
        elif n_manual:
            kind = "manual"
        else:
            kind = "manual"            # 无命中/无扩展时判不出来，留给人订正
        entry = {
            "id": f"todo-{n:02d}",
            "question": r.get("question") or "",
            "scope": json.loads(r.get("scope_json") or "{}"),
            "kind": kind,
            "expect": [],
            "_reason": item["reason"],
            "_at": _time(r.get("created_at")),
            "_suggest": suggest,
        }
        lines.append(json.dumps(entry, ensure_ascii=False))
    return "\n".join(lines) + "\n"


def _query_rows(conn: sqlite3.Connection, days: int | None) -> list[dict]:
    where = ""
    params: list = []
    if days:
        since = datetime.now(timezone.utc) - timedelta(days=days)
        where = " WHERE created_at >= ?"
        # 与 rag_service._now() 同格式（isoformat +00:00），否则字符串比较会错位
        params.append(since.isoformat(timespec="seconds"))
    return [dict(r) for r in conn.execute(
        "SELECT * FROM rag_retrieval_log" + where + " ORDER BY created_at DESC", params
    ).fetchall()]


def build_report(conn: sqlite3.Connection, days: int | None, min_score: float, limit: int) -> str:
    rows = _query_rows(conn, days)

    if not rows:
        return (
            "# 检索质量报告\n\n"
            "_区间内没有检索记录。先在问答面板里正常提问几天，再来跑这个脚本。_\n"
        )

    all_ids = sorted({i for r in rows for i in _ids(r.get("chunk_ids"))})
    meta = _chunk_meta(conn, all_ids)

    downs = [r for r in rows if r.get("feedback") == "down"]
    ups = [r for r in rows if r.get("feedback") == "up"]
    misses = [r for r in rows if (r.get("chunk_count") or 0) == 0]
    noexp = [r for r in rows if not (r.get("expanded_src") or "").strip()]
    low = [
        r for r in rows
        if r.get("top_score") is not None and r["top_score"] < min_score
        and (r.get("chunk_count") or 0) > 0
    ]
    elapsed = [r["elapsed_ms"] for r in rows if r.get("elapsed_ms") is not None]
    avg_ms = sum(elapsed) / len(elapsed) if elapsed else 0.0

    span = f"近 {days} 天" if days else "全部"
    total = len(rows)
    pct = lambda n: f"{n / total * 100:.1f}%"  # noqa: E731

    out: list[str] = [
        "# 检索质量报告\n",
        f"统计区间：{span}（{_time(rows[-1]['created_at'])} ~ {_time(rows[0]['created_at'])}）\n",
        f"- 总提问 **{total}** 条｜平均检索耗时 **{avg_ms / 1000:.1f}s**",
        f"- 👎 差评 **{len(downs)}**（{pct(len(downs))}）｜👍 好评 **{len(ups)}**",
        f"- 无命中 **{len(misses)}**（{pct(len(misses))}）",
        f"- 术语表未覆盖 **{len(noexp)}**（{pct(len(noexp))}）｜首条分 < {min_score} **{len(low)}**",
        "",
        "> 差的样本才有信息量。四个板块按「证据强度」排序：差评 > 无命中 > 未覆盖 > 低分。",
        "",
    ]

    # 1. 差评
    out.append(f"## 1. 👎 差评样本（{len(downs)}）\n")
    out.append(_table(
        ["时间", "问题", "扩展词", "首条分", "当时命中的块"],
        [[
            _time(r["created_at"]), _short(r["question"], 28),
            _short(" ".join(json.loads(r["expanded"] or "[]")), 30) or "（未扩展）",
            _score(r.get("top_score")), _ids_cell(meta, r.get("chunk_ids")),
        ] for r in downs[:limit]],
    ))
    out.append("")
    detail = _down_detail(meta, downs[: min(len(downs), 8)])
    if detail:
        out.append(detail)
        out.append("")

    # 2. 无命中
    out.append(f"## 2. 无命中（{len(misses)}）\n")
    out.append(_table(
        ["时间", "问题", "扩展词", "检索范围"],
        [[
            _time(r["created_at"]), _short(r["question"], 34),
            _short(" ".join(json.loads(r["expanded"] or "[]")), 34) or "（未扩展）",
            _short(r.get("scope_json"), 26),
        ] for r in misses[:limit]],
    ))
    out.append("")

    # 3. 未覆盖：按问题聚合，出现次数更能说明需求强度
    counter = Counter(_short(r["question"], 40) for r in noexp)
    out.append(f"## 3. 术语表未覆盖（{len(noexp)} 条，{len(counter)} 个不同问题）\n")
    out.append("> `expanded_src` 为空：术语表里没有这个概念，LLM 兜底也没产出检索词。")
    out.append("> 这一类最该先处理——补进 `query_expand.GLOSSARY` 立刻生效，不用重建索引。\n")
    first_seen = {}
    for r in noexp:
        first_seen.setdefault(_short(r["question"], 40), r)
    out.append(_table(
        ["次数", "问题", "当时首条命中"],
        [[
            str(cnt), q, _ids_cell(meta, first_seen[q].get("chunk_ids"), 1),
        ] for q, cnt in counter.most_common(limit)],
    ))
    out.append("")

    # 4. 低分
    out.append(f"## 4. 低分（首条 < {min_score}，{len(low)}）\n")
    out.append(_table(
        ["时间", "问题", "首条分", "当时命中的块"],
        [[
            _time(r["created_at"]), _short(r["question"], 30),
            _score(r.get("top_score")), _ids_cell(meta, r.get("chunk_ids")),
        ] for r in low[:limit]],
    ))
    out.append("")

    out.append("## 下一步\n")
    out.append("1. 先处理第 3 节：把缺少的概念补进术语表（改一份内置词典即可，不写库）。")
    out.append("2. 差评按「归因漏斗」定位（见 1 节逐条表）：")
    out.append("   - 某路 `召回` 有、`范围内` 为 0 → 范围设窄了（品牌/客户识别错），改 scope 不是改召回；")
    out.append("   - `范围内` 有、`进池` 为 0 → 被范围过滤/去重截掉，查 `_scope_predicate` / 内容去重；")
    out.append("   - `进池` 有、`进答案` 为 0 → 被配额/分数闸挤掉，调 `_select_with_coverage` / `_is_topical`；")
    out.append("   - `进答案` 有却仍答错 → 块是对的，改 `SYSTEM_PROMPT`，别再动召回。")
    out.append("3. 用 `--collect` 把差评题落成评测草稿，改完用 `retrieval_eval.py --baseline` 验证无回归。")
    out.append("4. 第 4 节是「没人抱怨但分数低」的灰区，用来发现你没注意到的盲点。")
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(description="RAG 检索质量报告（只读）")
    ap.add_argument("--db", type=Path, default=None, help="数据库路径（默认取运行时配置）")
    ap.add_argument("--days", type=int, default=14, help="统计最近多少天（默认 14）")
    ap.add_argument("--all", action="store_true", help="不限时间，统计全部记录")
    ap.add_argument("--min-score", type=float, default=0.45, help="低分阈值（默认 0.45）")
    ap.add_argument("--limit", type=int, default=30, help="每个板块最多列多少行（默认 30）")
    ap.add_argument("--out", type=Path, default=None, help="写到文件（默认打印到终端）")
    ap.add_argument(
        "--collect", type=Path, nargs="?", const=Path("eval/collect_draft.jsonl"),
        default=None, metavar="OUT",
        help="不打印报告，改成生成评测集草稿 JSONL（省略路径写 eval/collect_draft.jsonl）",
    )
    args = ap.parse_args()

    conn = _connect(args.db)
    try:
        if not _has_table(conn, "rag_retrieval_log"):
            raise SystemExit(
                "没有 rag_retrieval_log 表：请先启动一次后端（迁移 v10 会自动建表）。"
            )
        days = None if args.all else args.days
        if args.collect:
            text = _collect_draft(conn, _query_rows(conn, days), args.min_score, args.limit)
        else:
            text = build_report(conn, days, args.min_score, args.limit)
    finally:
        conn.close()

    target = args.collect or args.out
    if target:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        print(f"已写入 {target}")
        if args.collect:
            print("下一步：照草稿头部的注释人工确认锚点，再追加进 eval/retrieval_eval.jsonl。")
    else:
        try:
            sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 —— 老终端不支持就按默认编码输出
            pass
        print(text)


if __name__ == "__main__":
    main()
