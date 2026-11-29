#!/usr/bin/env python
"""按品牌别名规则重算全部笔记的 note_brand 标签（v9）。

只写 note_brand 元数据：不解析笔记、不重建 chunk / FTS / 向量，因此不需要重建索引。
来源优先级：manual（人工，保留）> path（文件夹）> tag（笔记 tags）> content（正文命中率）。
用法：python scripts/retag_note_brands.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app.db import database, migrations  # noqa: E402
from app.services import branding  # noqa: E402


def main() -> int:
    migrations.init_db()
    conn = database.connect()
    try:
        result = branding.retag_notes(conn)
        dist: dict[str, int] = {}
        for item in result["changes"]:
            for b in item["new"]:
                dist[b] = dist.get(b, 0) + 1
        # 全量分布（含未变化的笔记）
        rows = conn.execute(
            "SELECT brand, COUNT(DISTINCT note_path) n FROM note_brand GROUP BY brand ORDER BY n DESC"
        ).fetchall()
        untagged = conn.execute(
            "SELECT COUNT(*) FROM note_file WHERE path NOT IN (SELECT note_path FROM note_brand)"
        ).fetchone()[0]
    finally:
        conn.close()

    print(f"检查 {result['total']} 篇，标签变化 {result['changed']} 篇")
    for item in result["changes"]:
        print(f"  {item['old'] or ['未分类']} -> {item['new']}  {item['path']}")
    print("--- 品牌分布（笔记数）---")
    for row in rows:
        print(f"  {row['brand']}: {row['n']}")
    print(f"  未分类: {untagged}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
