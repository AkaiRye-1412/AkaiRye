#!/usr/bin/env python
"""手册台账订正：归档死记录、对齐错标状态。

用法（在 backend 目录下）：
    python scripts/manual_ledger.py                 # 只打印计划，不写库（默认）
    python scripts/manual_ledger.py --apply         # 真正写库
    python scripts/manual_ledger.py --unarchive 3   # 解除归档（可多次给）
    python scripts/manual_ledger.py --list-archived # 列出已归档手册

为什么有这个脚本（2026-12-09）：
`/api/kb/stats` 的 `manuals` 只统计 `status='ready'`，42 本手册里 6 本看不见，
看起来像覆盖率窟窿，实际拆开是三件事：

1. **同名重复**：id 3 与 id 4 都叫 `ACSPL-Commands-Variables-Reference-Guide`，
   id 3 是 1149 页 0 块的死记录，真身 id 4 有 3365 块。
2. **导入残片**：id 90/91/92（ACSPL / STX / Agito，各 10 页、各 1 块），
   那一块正文分别是「E2_TYPE is the encoder feedback type.」这类单句，
   且 `chunk.model_id` 是字符串 `'test'`——早期实验留下的假数据。
3. **状态错标**：id 97 标 `failed`（错误写「没有可抽取的文本层」），
   实际有 50 块正文、均 303 字，而且检索链**从不按 `manual.status` 过滤**，
   所以它一直在被检索。

归档语义（与用户确认）：归档 = 下架，不参与任何范围的问答
（`rag_service._exclude_archived` 在融合谓词外面统一排除），但数据保留、可逆
（`--unarchive`）。归档记在 `manual.archived_at`（迁移 v20），不动 `status`——
后者是解析生命周期，有 CHECK 约束且与「下架」正交。

三条规则都是通用的、保守的，不写死 id：
    R1 同名重复 → 保留块最多的那本，其余归档（保留者 0 块则跳过，交人工）
    R2 `invalid` + 块数 ≤1 + 页数 ≤20 → 导入残片，归档
    R3 `failed` + 块数 ≥5 → 状态错标，改 `ready`
不确定的一律不动，只打印出来让人看。

这个脚本**不碰索引、不重建、不调 embedding**，只改 `manual` 的两列，可随时重跑（幂等）。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from app.core import paths  # noqa: E402

# 导入残片的判据：状态是 invalid（解析出的东西不可用）、几乎没有块、页数也不像正经手册
FRAGMENT_MAX_CHUNKS = 1
FRAGMENT_MAX_PAGES = 20
# 状态错标的判据：标着 failed 却有成规模的正文块，说明内容其实抽出来了
MISLABEL_MIN_CHUNKS = 5


def _now() -> str:
    """与 manual_index._now 同一格式（UTC ISO，带时区），别混用本地时间字符串。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _connect(db: Path | None) -> sqlite3.Connection:
    target = db or paths.db_path()
    if not Path(target).exists():
        raise SystemExit(f"数据库不存在：{target}")
    conn = sqlite3.connect(Path(target).as_posix(), timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def _manuals(conn: sqlite3.Connection) -> list[dict]:
    """手册 + 块数，一次查全，规则判断只看内存。"""
    rows = conn.execute(
        "SELECT m.id, m.name, m.brand, m.status, m.pages, m.archived_at,"
        "       (SELECT COUNT(*) FROM chunk c WHERE c.manual_id = m.id) AS chunks"
        "  FROM manual m ORDER BY m.id"
    ).fetchall()
    return [dict(r) for r in rows]


def plan(items: list[dict]) -> list[tuple[dict, str, str]]:
    """算出要改的行：(手册, 动作, 理由)，动作取 'archive' / 'ready'。

    **纯函数**，不改入参，便于单测锁住三条规则的边界。
    已归档的行不再出现在计划里（幂等：重跑不会重复归档，也不会把已归档的改回 ready）。
    """
    changes: list[tuple[dict, str, str]] = []
    touched: set[int] = set()

    # R1 同名重复：保留块最多的一本（并列看页数，再并列取 id 小的），其余归档
    by_name: dict[str, list[dict]] = {}
    for it in items:
        if it.get("archived_at"):
            continue
        by_name.setdefault(it["name"], []).append(it)
    for group in by_name.values():
        if len(group) < 2:
            continue
        ranked = sorted(group, key=lambda x: (-x["chunks"], -x["pages"], x["id"]))
        keep = ranked[0]
        if keep["chunks"] <= 0:
            continue  # 整组都没块：无从判断哪本是真身，交给人工
        for it in ranked[1:]:
            changes.append(
                (it, "archive", f"同名重复，保留 id {keep['id']}（{keep['chunks']} 块）")
            )
            touched.add(it["id"])

    # R2 导入残片：invalid 且几乎没块、页数也不像手册
    for it in items:
        if it["id"] in touched or it.get("archived_at") or it["status"] != "invalid":
            continue
        if it["chunks"] <= FRAGMENT_MAX_CHUNKS and it["pages"] <= FRAGMENT_MAX_PAGES:
            changes.append(
                (it, "archive",
                 f"导入残片（{it['pages']} 页 / {it['chunks']} 块），不是可用手册")
            )
            touched.add(it["id"])

    # R3 状态错标：failed 但有成规模正文 → 内容其实在库里，标 failed 与事实矛盾
    for it in items:
        if it["id"] in touched or it.get("archived_at") or it["status"] != "failed":
            continue
        if it["chunks"] >= MISLABEL_MIN_CHUNKS:
            changes.append(
                (it, "ready",
                 f"状态错标：标 failed 但有 {it['chunks']} 块正文，实际一直在被检索")
            )
            touched.add(it["id"])

    return changes


def _distribution(conn: sqlite3.Connection) -> dict[str, int]:
    """状态分布只统计**未归档**的行，归档单独一个键。

    两个维度混在一起会加不出总数（归档的 4 本 status 仍是 invalid，
    「invalid 4 + 已归档 4」就把同一批手册数了两遍），健康卡片上会显得前后矛盾。
    """
    dist = {
        r["status"]: r["n"]
        for r in conn.execute(
            "SELECT status, COUNT(*) n FROM manual WHERE archived_at IS NULL GROUP BY status"
        )
    }
    archived = conn.execute(
        "SELECT COUNT(*) c FROM manual WHERE archived_at IS NOT NULL"
    ).fetchone()["c"]
    if archived:
        dist["已归档"] = archived
    return dist


def _unarchive(conn: sqlite3.Connection, ids: list[int]) -> int:
    done = 0
    with conn:
        for mid in ids:
            cur = conn.execute(
                "UPDATE manual SET archived_at=NULL, updated_at=? "
                "WHERE id=? AND archived_at IS NOT NULL",
                (_now(), mid),
            )
            if cur.rowcount:
                done += 1
                print(f"  已解除归档：id {mid}")
            else:
                print(f"  跳过（不存在或本就未归档）：id {mid}")
    return done


def _list_archived(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        "SELECT m.id, m.name, m.brand, m.status, m.archived_at,"
        "       (SELECT COUNT(*) FROM chunk c WHERE c.manual_id = m.id) AS chunks"
        "  FROM manual m WHERE m.archived_at IS NOT NULL ORDER BY m.id"
    ).fetchall()
    if not rows:
        print("没有已归档的手册。")
        return
    print(f"已归档 {len(rows)} 本（不参与任何范围的问答）：")
    for r in rows:
        print(f"  id {r['id']:>3}  {r['archived_at']}  [{r['brand'] or '未分类'}]"
              f" {r['name'][:40]}  ({r['status']}, {r['chunks']} 块)")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="手册台账订正（归档死记录 / 对齐错标状态）")
    ap.add_argument("--apply", action="store_true", help="真正写库（默认只打印计划）")
    ap.add_argument("--db", type=Path, default=None, help="指定数据库（默认取配置的库）")
    ap.add_argument("--unarchive", type=int, nargs="+", metavar="ID",
                    help="解除指定手册的归档（可给多个 id）")
    ap.add_argument("--list-archived", action="store_true", help="列出已归档手册后退出")
    args = ap.parse_args(argv)

    conn = _connect(args.db)
    try:
        print(f"数据库：{args.db or paths.db_path()}")
        if args.list_archived:
            _list_archived(conn)
            return 0
        if args.unarchive:
            print(f"解除归档 {len(args.unarchive)} 本：")
            _unarchive(conn, args.unarchive)
            print(f"状态分布 {_distribution(conn)}")
            return 0

        before = _distribution(conn)
        items = _manuals(conn)
        changes = plan(items)

        print(f"手册总数 {len(items)}，状态分布 {before}")
        if not changes:
            print("\n没有需要订正的行。")
            return 0

        print(f"\n计划改动 {len(changes)} 行：")
        for it, action, reason in changes:
            verb = "归档  " if action == "archive" else "改 ready"
            print(f"  id {it['id']:>3}  {it['status']:>7} → {verb:<8} "
                  f"[{it.get('brand') or '未分类'}] {it['name'][:38]}")
            print(f"          理由：{reason}")

        # 只报不改的观察项：品牌未分类归 tagger 管，这里不越界
        unclassified = [it for it in items if not it.get("brand")]
        if unclassified:
            print(f"\n注意：{len(unclassified)} 本手册没有品牌（按文件夹规则应能自动打上，")
            print("      未自动打上通常说明文件不在索引根的子目录里）：")
            for it in unclassified[:10]:
                print(f"  id {it['id']:>3}  {it['name'][:50]}")

        if not args.apply:
            print("\n（默认不写库。确认后加 --apply 执行）")
            return 0

        with conn:
            stamp = _now()
            for it, action, _reason in changes:
                if action == "ready":
                    conn.execute(
                        "UPDATE manual SET status='ready', error=NULL, updated_at=? WHERE id=?",
                        (stamp, it["id"]),
                    )
                else:
                    conn.execute(
                        "UPDATE manual SET archived_at=?, updated_at=? WHERE id=?",
                        (stamp, stamp, it["id"]),
                    )
        print(f"\n已写库。状态分布 {before} → {_distribution(conn)}")
        print("提示：服务不需要重启；归档即时生效（检索每次请求重算归档集合）。")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
