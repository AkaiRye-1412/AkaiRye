#!/usr/bin/env python
"""按品牌别名规则重算全部手册的 manual.brand。

只更新元数据：不打开 PDF、不解析、不写 chunk / FTS / 向量，因此不需要重建索引。
用法：python scripts/retag_brands.py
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
        result = branding.retag_all(conn)
    finally:
        conn.close()
    print(f"检查 {result['total']} 本，更新 {result['updated']} 本")
    for item in result["changes"]:
        print(f"  id={item['id']}: {item['old']} -> {item['new']}  {item['path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
