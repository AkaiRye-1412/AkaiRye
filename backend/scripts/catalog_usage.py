"""目录映射（catalog）到底还值不值那 2~4 秒？

背景（2026-12-09）：设置页已删掉「目录映射 / 目录映射调用 LLM」两个开关、代码里固定开启。
但那 73 条轨迹显示它被前置路跳过 56 次、产出 0 次——不过当时 LLM 配额一直是 429，
它根本跑不起来，不能据此下结论。这个脚本在 **LLM 可用**的前提下逐题量一次：

- 有多少题真的用上了 catalog（返回非空章节）
- 它在前置路（术语表 / 目录字面 / 章节向量）已覆盖的题上是否还被白跑
- 每题耗时，以及 catalog 命中的题比不命中多花多少

    python scripts/catalog_usage.py                     # 全量 golden
    python scripts/catalog_usage.py --only q24,q31
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent


def main() -> None:
    ap = argparse.ArgumentParser(description="目录映射使用率（只读，LLM 开启）")
    ap.add_argument("--golden", type=Path,
                    default=BACKEND / "tests" / "retrieval_eval" / "golden.jsonl")
    ap.add_argument("--only", default="", help="只跑指定 id")
    ap.add_argument("--json-out", type=Path, default=None)
    args = ap.parse_args()

    import sys
    sys.path.insert(0, str(BACKEND))
    from app.db import database
    from app.services import rag_service

    cases = []
    for line in args.golden.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            cases.append(json.loads(line))
    if args.only:
        want = {x.strip() for x in args.only.split(",") if x.strip()}
        cases = [c for c in cases if c["id"] in want]

    # 必须走 database.connect()：它负责加载 sqlite-vec，裸 sqlite3 连只读库会
    # `no such module: vec0`（章节向量/向量路全废，量出来的 catalog 使用率没有意义）。
    conn = database.connect()
    conn.row_factory = sqlite3.Row
    rows = []
    try:
        for case in cases:
            t0 = time.perf_counter()
            try:
                res = rag_service.retrieve(conn, case["question"], case.get("scope") or
                                           {"mode": "all"})
                err = ""
            except Exception as e:  # noqa: BLE001
                res, err = {}, f"{type(e).__name__}: {e}"
            ms = int((time.perf_counter() - t0) * 1000)
            trace = res.get("trace") or {}
            loc = trace.get("locate") or {}
            cat = loc.get("catalog") or []
            rows.append({
                "id": case["id"],
                "question": case["question"],
                "ms": ms,
                "catalog": len(cat),
                "catalog_source": loc.get("catalog_source"),
                "glossary_hit": bool((trace.get("query") or {}).get("glossary_hit")),
                "toc_strong": bool(loc.get("toc_strong")),
                "secv_strong": bool(loc.get("secv_strong")),
                "skipped": bool(loc.get("catalog_skipped")),
                "error": err,
            })
            flag = "★" if cat else " "
            print(f"{flag} {case['id']:>4} cat={len(cat)} src={loc.get('catalog_source') or '-':<10}"
                  f" 术语表={int(bool((trace.get('query') or {}).get('glossary_hit')))}"
                  f" 目录字面强={int(bool(loc.get('toc_strong')))}"
                  f" 章节向量强={int(bool(loc.get('secv_strong')))}"
                  f" 跳过={int(bool(loc.get('catalog_skipped')))} {ms}ms")
            if err:
                print("      error:", err)
    finally:
        conn.close()

    ok = [r for r in rows if not r["error"]]
    hit = [r for r in ok if r["catalog"]]
    print("\n## 目录映射使用率")
    print(f"- 用例：{len(ok)}（异常 {len(rows) - len(ok)}）")
    print(f"- catalog 产出非空：{len(hit)}/{len(ok)}")
    print(f"- 被前置路跳过：{sum(1 for r in ok if r['skipped'])}/{len(ok)}")
    if ok:
        avg_hit = sum(r["ms"] for r in hit) / len(hit) if hit else 0
        avg_miss = sum(r["ms"] for r in ok if not r["catalog"]) / max(1, len(ok) - len(hit))
        print(f"- 平均耗时：命中 {avg_hit:.0f}ms / 未命中 {avg_miss:.0f}ms")
    if hit:
        print("\n| id | 问题 | catalog 节数 | 来源 |")
        print("|---|---|---|---|")

        def _t(s):  # 章节标题
            return s.get("title") or s.get("title_path") or str(s)[:40]

        for r in hit:
            print(f"| {r['id']} | {r['question']} | {r['catalog']} | {r['catalog_source']} |")

    if args.json_out:
        args.json_out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n已写入 {args.json_out}")


if __name__ == "__main__":
    main()
