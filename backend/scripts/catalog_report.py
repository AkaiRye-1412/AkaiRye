#!/usr/bin/env python
"""手册目录体检：看目录映射能不能用、某本手册的章节解析得对不对。

用法（在 backend 目录下）：
    python scripts/catalog_report.py                 # 所有手册概况
    python scripts/catalog_report.py --manual 4      # 某本手册的全部章节
    python scripts/catalog_report.py --manual 4 --md catalog.md

为什么有这个脚本（2026-12-02）：
目录映射把「中文问题 → 手册章节」交给 LLM，喂给它的就是这份从 chunk.title_path
聚合出来的章节清单。清单的质量完全取决于 PDF 解析——有书签的手册很干净，
扫描件/参数表则会解析成一堆正文碎片。所以**导入新手册后值得扫一眼**：
章节数突然很少、或者标题里混进 "1 stop bit" 这种，说明这本手册不参与目录映射。

只读打开数据库（mode=ro），不会写任何东西，可以和后端同时跑。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from app.core import paths  # noqa: E402
from app.services import catalog  # noqa: E402


def _connect(db: Path | None) -> sqlite3.Connection:
    target = db or paths.db_path()
    if not Path(target).exists():
        raise SystemExit(f"数据库不存在：{target}")
    conn = sqlite3.connect(f"file:{Path(target).as_posix()}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _overview(conn) -> None:
    cat = catalog.get(conn)
    manuals = conn.execute("SELECT id, name, brand, status FROM manual ORDER BY id").fetchall()
    print(f"数据库：{paths.db_path()}\n")
    print(f"{'ID':>4}  {'章节':>4}  {'参与':>4}  {'品牌':<8}  手册")
    print("-" * 78)
    for m in manuals:
        secs = cat.groups.get(m["id"]) or []
        mark = "是" if secs else "否"
        print(f"{m['id']:>4}  {len(secs):>4}  {mark:>4}  {(m['brand'] or '-'):<8}  {(m['name'] or '')[:38]}")
    skipped = [m["id"] for m in manuals if not cat.groups.get(m["id"])]
    print()
    print(f"可参与目录映射：{len(cat.groups)} 本 / 共 {cat.total} 个章节")
    if skipped:
        print(f"未参与（章节结构解析不足）：{skipped}")
        print("  这几本仍可正常检索（FTS/向量/命令路），只是不走进「目录选章节」这一路。")
    print("\n看某本手册的完整目录：python scripts/catalog_report.py --manual <id>")


def _detail(conn, manual_id: int) -> None:
    cat = catalog.get(conn)
    if manual_id not in cat.groups:
        names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM manual")}
        print(f"手册 {manual_id}（{names.get(manual_id, '不存在')}）没有参与目录映射。")
        print("原因通常是：PDF 没有章节结构（扫描件 / 参数表），解析出来的标题不足。")
        return
    secs = sorted(cat.groups[manual_id], key=lambda s: s.page)
    print(f"手册 {manual_id}：{cat.names.get(manual_id, '')}　品牌 {cat.brands.get(manual_id) or '-'}")
    print(f"共 {len(secs)} 个章节（按页码排序）：\n")
    print(f"{'块数':>4}  {'页码':>6}  章节")
    print("-" * 88)
    for s in secs:
        print(f"{s.blocks:>4}  {s.page:>6}  {s.title[:74]}")


def main() -> None:
    ap = argparse.ArgumentParser(description="手册目录体检（只读）")
    ap.add_argument("--manual", type=int, help="只看某本手册的完整章节清单")
    ap.add_argument("--db", type=Path, help="指定数据库文件（默认用运行时配置的库）")
    args = ap.parse_args()

    conn = _connect(args.db)
    try:
        catalog.clear_cache()
        if args.manual:
            _detail(conn, args.manual)
        else:
            _overview(conn)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
