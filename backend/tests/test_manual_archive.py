"""手册归档（迁移 v20）与台账订正规则测试。

为什么单开归档维度而不是复用 `manual.status`：status 有 CHECK 约束、是**解析生命周期**，
「下架」是正交的业务状态。这里锁住三件事，防止以后有人把两者混回去：

1. 归档的判定只看 `archived_at`，与 `status` 无关（ready 的手册也能被归档）；
2. `_exclude_archived` 把归档手册的块从**所有**检索路上一律排除，笔记块不受影响；
3. 台账脚本的三条规则各自只在自己该管的时候动手，且幂等（重跑不重复改）。
"""

import sqlite3

from app.services import rag_service
from scripts import manual_ledger


def _conn(rows: list[tuple]) -> sqlite3.Connection:
    """(id, name, status, pages, archived_at, chunks) → 最小 manual + chunk 表。"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE manual (id INTEGER PRIMARY KEY, name TEXT, brand TEXT,"
        " status TEXT, pages INTEGER, archived_at TEXT)"
    )
    conn.execute("CREATE TABLE chunk (id INTEGER PRIMARY KEY, manual_id INTEGER)")
    for mid, name, status, pages, archived_at, chunks in rows:
        conn.execute(
            "INSERT INTO manual (id, name, brand, status, pages, archived_at)"
            " VALUES (?, ?, 'ACS', ?, ?, ?)",
            (mid, name, status, pages, archived_at),
        )
        for _ in range(chunks):
            conn.execute("INSERT INTO chunk (manual_id) VALUES (?)", (mid,))
    conn.commit()
    return conn


# ---- 检索侧：归档排除 -------------------------------------------------------

def test_exclude_archived_drops_archived_manual_chunks():
    conn = _conn([(4, "ACSPL", "ready", 1149, None, 3), (3, "ACSPL", "invalid", 1149, "2026-12-09", 0)])
    try:
        pred = rag_service._exclude_archived(conn, rag_service._scope_predicate(conn, {"mode": "all"}))
        assert pred({"manual_id": 4}) is True
        assert pred({"manual_id": 3}) is False     # 已归档 → 任何范围都不给
    finally:
        conn.close()


def test_exclude_archived_short_circuits_when_nothing_archived():
    """常态一本都没归档时必须原样返回原谓词，不能多包一层（每次检索都会走这条路）。"""
    conn = _conn([(4, "ACSPL", "ready", 1149, None, 3)])
    try:
        base = rag_service._scope_predicate(conn, {"mode": "all"})
        assert rag_service._exclude_archived(conn, base) is base
    finally:
        conn.close()


def test_exclude_archived_ignores_notes():
    """笔记块 manual_id 为 NULL，归档逻辑不能把笔记一起挡掉。"""
    conn = _conn([(3, "ACSPL", "invalid", 1149, "2026-12-09", 0)])
    try:
        pred = rag_service._exclude_archived(conn, lambda chunk: True)
        assert pred({"manual_id": None, "note_path": "a.md"}) is True
    finally:
        conn.close()


def test_exclude_archived_applies_on_top_of_brand_scope():
    """归档排除要叠加在品牌范围之上：范围内的归档手册同样被排除。"""
    conn = _conn([(4, "ACSPL", "ready", 1149, None, 3), (9, "ACSPL", "ready", 99, "2026-12-09", 1)])
    try:
        scope = {"mode": "brand", "brands": ["ACS"]}
        pred = rag_service._exclude_archived(conn, rag_service._scope_predicate(conn, scope))
        assert pred({"manual_id": 4, "manual_brand": "ACS"}) is True
        assert pred({"manual_id": 9, "manual_brand": "ACS"}) is False
    finally:
        conn.close()


# ---- 台账侧：三条规则 -------------------------------------------------------

def test_ledger_archives_duplicate_keeping_richest():
    conn = _conn([
        (3, "ACSPL-Guide", "invalid", 1149, None, 0),
        (4, "ACSPL-Guide", "ready", 300, None, 3365),
    ])
    try:
        changes = manual_ledger.plan(manual_ledger._manuals(conn))
    finally:
        conn.close()
    assert [(c[0]["id"], c[1]) for c in changes] == [(3, "archive")]


def test_ledger_keeps_ambiguous_duplicate_group():
    """同名且整组都没块：分不清哪本是真身，R1 一律不挑赢家。

    用例刻意用「页数像正经手册的 ready」：这类行 R2（残片规则）管不到，
    如果 R1 不守手就会变成一本都不剩。注意 invalid + 10 页 + 0 块的同名组
    会被 R2 按「导入残片」两本都归档——那是残片规则的正当结果，不是 R1 在猜。
    """
    conn = _conn([
        (1, "Same", "ready", 300, None, 0),
        (2, "Same", "ready", 280, None, 0),
    ])
    try:
        assert manual_ledger.plan(manual_ledger._manuals(conn)) == []
    finally:
        conn.close()


def test_ledger_archives_invalid_fragment():
    conn = _conn([
        (90, "ACSPL", "invalid", 10, None, 1),
        (91, "STX", "invalid", 200, None, 1),     # 页数像正经手册 → 不动
        (92, "Agito", "invalid", 10, None, 40),   # 块多 → 有内容，不是残片
    ])
    try:
        changes = manual_ledger.plan(manual_ledger._manuals(conn))
    finally:
        conn.close()
    assert [(c[0]["id"], c[1]) for c in changes] == [(90, "archive")]


def test_ledger_fixes_mislabeled_failed():
    conn = _conn([
        (97, "PDIcl", "failed", 22, None, 50),   # 有成规模正文 → 状态错标
        (122, "Scan", "failed", 24, None, 0),    # 真解析失败 → 保持 failed
    ])
    try:
        changes = manual_ledger.plan(manual_ledger._manuals(conn))
    finally:
        conn.close()
    assert [(c[0]["id"], c[1]) for c in changes] == [(97, "ready")]


def test_ledger_skips_already_archived():
    """幂等：已归档的行不再出现在计划里，也不因 status=invalid 被二次处理。"""
    conn = _conn([
        (90, "ACSPL", "invalid", 10, "2026-12-09T00:00:00+00:00", 1),
        (97, "PDIcl", "failed", 22, "2026-12-09T00:00:00+00:00", 50),
    ])
    try:
        assert manual_ledger.plan(manual_ledger._manuals(conn)) == []
    finally:
        conn.close()


def test_ledger_distribution_does_not_double_count():
    """状态分布只数未归档行，归档单独计——两边相加必须等于手册总数。"""
    conn = _conn([
        (3, "ACSPL-Guide", "invalid", 1149, "2026-12-09T00:00:00+00:00", 0),
        (4, "ACSPL-Guide", "ready", 300, None, 10),
        (97, "PDIcl", "ready", 22, None, 50),
    ])
    try:
        dist = manual_ledger._distribution(conn)
    finally:
        conn.close()
    assert dist == {"ready": 2, "已归档": 1}
    assert sum(dist.values()) == 3


# ---- 台账健康统计（/api/kb/stats 扩展） -------------------------------------

def _stats_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        "CREATE TABLE manual (id INTEGER PRIMARY KEY, path TEXT, name TEXT, brand TEXT,"
        "                     status TEXT, archived_at TEXT);"
        "CREATE TABLE chunk (id INTEGER PRIMARY KEY, manual_id INTEGER, status TEXT,"
        "                    model_id TEXT, dim INTEGER, indexed_at TEXT);"
        "CREATE TABLE note_file (path TEXT PRIMARY KEY, indexed_status TEXT);"
    )
    conn.executemany(
        "INSERT INTO manual (id, path, name, brand, status, archived_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        [
            (4, "C:/kb/ACS/a.pdf", "ACSPL-Guide", "ACS", "ready", None),
            (5, "C:/kb/ACS/b.pdf", "ACSPL-Guide", None, "ready", None),      # 未分类 + 同名重复
            (90, "C:/kb/ACS/c.pdf", "ACSPL", "ACS", "invalid", None),
            (3, "C:/kb/ACS/d.pdf", "ACSPL-Guide", "ACS", "invalid", "2026-12-09"),
        ],
    )
    conn.executemany(
        "INSERT INTO chunk (id, manual_id, status, model_id, dim, indexed_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        [
            (1, 4, "ready", "m1", 1024, "2026-12-09T00:00:00"),
            (2, 4, "ready", "m1", 1024, "2026-12-09T00:00:01"),
            (3, 3, "ready", "test", 1024, "2026-12-09T00:00:02"),  # 归档手册的块，不该被数进去
            (4, None, "ready", "m1", 1024, "2026-12-09T00:00:03"),  # 笔记块
        ],
    )
    conn.commit()
    return conn


def test_kb_stats_reports_ledger_health(monkeypatch):
    """台账四项只数未归档，块数排除归档手册；老字段 `manuals` 口径不变。"""
    from app.api import kb as kb_api

    # 索引根判定依赖配置，这里直接放开，只测聚合逻辑
    monkeypatch.setattr(kb_api.pdf_scan, "in_kb_roots", lambda conn, path: True)
    conn = _stats_conn()
    try:
        out = kb_api.stats(conn)
    finally:
        conn.close()

    assert out["manuals"] == 2                              # 只有 ready 的 4、5
    assert out["manuals_total"] == 3                        # 未归档的 4、5、90
    assert out["manuals_by_status"] == {"ready": 2, "invalid": 1}
    assert out["manuals_unclassified"] == 1                 # id 5
    assert out["manuals_duplicate"] == 1                    # 4 与 5 同名，多出 1 行
    assert out["manuals_archived"] == 1                     # id 3
    assert out["chunks"] == 3                               # 4 的两块 + 笔记块，归档的 test 块不算
    assert out["notes"] == 0 and out["vector_model"]["model_id"] == "m1"


def test_kb_stats_aggregation_sums_to_total(monkeypatch):
    """`manuals_by_status` 各项之和必须等于 `manuals_total`，两者不能各算一套口径。"""
    from app.api import kb as kb_api

    monkeypatch.setattr(kb_api.pdf_scan, "in_kb_roots", lambda conn, path: True)
    conn = _stats_conn()
    try:
        out = kb_api.stats(conn)
    finally:
        conn.close()
    assert sum(out["manuals_by_status"].values()) == out["manuals_total"]
