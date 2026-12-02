#!/usr/bin/env python
"""检索质量报告：把 rag_retrieval_log 里「没检索好」的样本捞出来。

用法（在 backend 目录下）：
    python scripts/retrieval_report.py                # 近 14 天
    python scripts/retrieval_report.py --days 30
    python scripts/retrieval_report.py --all
    python scripts/retrieval_report.py --out report.md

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
    """chunk 标题/页码（块可能已被重建删除，缺失的按已删除显示）。"""
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        f"SELECT id, title_path, page, manual_id, source_type FROM chunk WHERE id IN ({marks})",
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


def _table(headers: list[str], rows: list[list[str]]) -> str:
    if not rows:
        return "_（无）_\n"
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(out) + "\n"


def build_report(conn: sqlite3.Connection, days: int | None, min_score: float, limit: int) -> str:
    where = ""
    params: list = []
    if days:
        since = datetime.now(timezone.utc) - timedelta(days=days)
        where = " WHERE created_at >= ?"
        # 与 rag_service._now() 同格式（isoformat +00:00），否则字符串比较会错位
        params.append(since.isoformat(timespec="seconds"))
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM rag_retrieval_log" + where + " ORDER BY created_at DESC", params
    ).fetchall()]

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
    out.append("2. 再看第 1、2 节：把「本该命中却没命中」的块 id 记下来——")
    out.append("   它们的 `title_path` 就是别名表要覆盖的位置（方案 B 只补这些块，不铺全库）。")
    out.append("3. 第 4 节是「没人抱怨但分数低」的灰区，用来发现你没注意到的盲点。")
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(description="RAG 检索质量报告（只读）")
    ap.add_argument("--db", type=Path, default=None, help="数据库路径（默认取运行时配置）")
    ap.add_argument("--days", type=int, default=14, help="统计最近多少天（默认 14）")
    ap.add_argument("--all", action="store_true", help="不限时间，统计全部记录")
    ap.add_argument("--min-score", type=float, default=0.45, help="低分阈值（默认 0.45）")
    ap.add_argument("--limit", type=int, default=30, help="每个板块最多列多少行（默认 30）")
    ap.add_argument("--out", type=Path, default=None, help="写到文件（默认打印到终端）")
    args = ap.parse_args()

    conn = _connect(args.db)
    try:
        if not _has_table(conn, "rag_retrieval_log"):
            raise SystemExit(
                "没有 rag_retrieval_log 表：请先启动一次后端（迁移 v10 会自动建表）。"
            )
        report = build_report(conn, None if args.all else args.days, args.min_score, args.limit)
    finally:
        conn.close()

    if args.out:
        args.out.write_text(report, encoding="utf-8")
        print(f"已写入 {args.out}")
    else:
        try:
            sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 —— 老终端不支持就按默认编码输出
            pass
        print(report)


if __name__ == "__main__":
    main()
