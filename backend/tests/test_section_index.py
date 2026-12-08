"""章节向量索引（P1-5）单元测试：不依赖 Ollama / 真实手册。

打桩 `indexer._embed_texts`，用临时库验证：
- rebuild 写元数据 + 向量；embedding 不可用时只写元数据（检索侧自动缺席）；
- lookup 按余弦过滤/排序，受 per_manual 与 manual_ids 限制；
- 余弦 ≥0.6 映射进 1.5+ 区间（_rescue_toc 认的「这一节就是答案」），
  0.35~0.6 给 0.6+cos 的中间分（只参与 RRF，不享受硬命中豁免）；
- delete 清掉元数据与向量。
"""
import pytest

from app.db import database
from app.services import section_index


def _db():
    """最小库：manual / manual_toc（section_index 只读这两张表）。"""
    conn = database.connect()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS manual (
            id INTEGER PRIMARY KEY, name TEXT, brand TEXT, status TEXT
        );
        CREATE TABLE IF NOT EXISTS manual_toc (
            manual_id INTEGER NOT NULL, seq INTEGER NOT NULL, level INTEGER NOT NULL,
            title TEXT NOT NULL, path TEXT, page INTEGER NOT NULL, page_end INTEGER NOT NULL,
            source TEXT NOT NULL DEFAULT 'heading', PRIMARY KEY (manual_id, seq)
        );
        """
    )
    conn.execute("INSERT INTO manual (id, name, brand, status) VALUES (4, 'ACS 手册', 'ACS', 'ready')")
    conn.execute("INSERT INTO manual (id, name, brand, status) VALUES (110, 'PEG 讲义', NULL, 'ready')")
    rows = [
        (4, 1, 1, "2.1.17 HOME", "", 7, 9),
        (4, 2, 2, "2.2 Predefined Homing Methods", "2 回零", 13, 17),
        (110, 1, 1, "PEG & MARK 配置", "", 56, 60),
        (110, 2, 1, "Buffer 程序执行", "", 70, 72),
    ]
    conn.executemany(
        "INSERT INTO manual_toc (manual_id, seq, level, title, path, page, page_end)"
        " VALUES (?,?,?,?,?,?,?)",
        rows,
    )
    conn.commit()
    return conn


def _stub_embed(monkeypatch, vectors):
    """按固定表打桩：文本 → 向量由调用方给出（测试里只关心余弦关系）。"""
    def fake(conn, texts, on_batch=None):
        out = []
        for i, _t in enumerate(texts):
            out.append(vectors[i % len(vectors)])
        if on_batch:
            on_batch(len(texts), len(texts))
        return out

    monkeypatch.setattr(section_index.indexer, "_embed_texts", fake)


@pytest.fixture(autouse=True)
def _no_embedding_cfg(monkeypatch):
    # 不读真实 config 表（测试库只有最小表结构）
    monkeypatch.setattr(section_index.config_service, "get_raw", lambda *a, **k: {})


def test_rebuild_writes_sections_and_vectors(monkeypatch):
    conn = _db()
    _stub_embed(monkeypatch, [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]])
    try:
        out = section_index.rebuild(conn)
        assert out["sections"] == 4
        assert out["vectors"] == 4
        assert out["dim"] == 3
        assert conn.execute("SELECT count(*) FROM manual_section").fetchone()[0] == 4
        assert conn.execute("SELECT count(*) FROM manual_section_vec").fetchone()[0] == 4
        assert section_index.available(conn) is True
    finally:
        conn.close()


def test_rebuild_partial_keeps_other_manuals(monkeypatch):
    conn = _db()
    _stub_embed(monkeypatch, [[0.1, 0.2, 0.3]])
    try:
        section_index.rebuild(conn)
        section_index.rebuild(conn, [4])
        rows = conn.execute(
            "SELECT manual_id, count(*) c FROM manual_section GROUP BY manual_id ORDER BY manual_id"
        ).fetchall()
        assert [(r["manual_id"], r["c"]) for r in rows] == [(4, 2), (110, 2)]
    finally:
        conn.close()


def test_rebuild_without_embedding_writes_metadata_only(monkeypatch):
    conn = _db()
    monkeypatch.setattr(section_index.indexer, "_embed_texts", lambda *a, **k: None)
    try:
        out = section_index.rebuild(conn)
        assert out["sections"] == 4
        assert out["vectors"] == 0
        assert conn.execute("SELECT count(*) FROM manual_section").fetchone()[0] == 4
        assert section_index.available(conn) is False   # 无向量 → 该路自动缺席
    finally:
        conn.close()


def test_lookup_orders_by_cosine_and_maps_score(monkeypatch):
    conn = _db()
    # 章节向量：HOME=1.0 方向；Homing Methods=0.9；PEG=0；Buffer=0
    _stub_embed(monkeypatch, [
        [1.0, 0.0], [0.9, 0.1], [0.0, 1.0], [0.0, 1.0],
    ])
    try:
        section_index.rebuild(conn)
        # 查询向量与「HOME」几乎同向 → 余弦 ≈1.0
        monkeypatch.setattr(
            section_index.indexer, "_embed_texts", lambda conn, texts, on_batch=None: [[1.0, 0.0]]
        )
        got = section_index.lookup(conn, "回零", limit=5, per_manual=4)
        assert got
        assert got[0]["manual_id"] == 4 and got[0]["page"] == 7
        assert got[0]["score"] >= 1.5              # 硬命中区间
        assert all(g["cosine"] >= 0.35 for g in got)
        # per_manual：同一本最多 2 节
        got2 = section_index.lookup(conn, "回零", limit=5, per_manual=1)
        assert [g["manual_id"] for g in got2].count(4) == 1
    finally:
        conn.close()


def test_lookup_respects_manual_scope(monkeypatch):
    conn = _db()
    _stub_embed(monkeypatch, [[1.0, 0.0], [0.9, 0.1], [0.95, 0.0], [0.0, 1.0]])
    try:
        section_index.rebuild(conn)
        monkeypatch.setattr(
            section_index.indexer, "_embed_texts", lambda conn, texts, on_batch=None: [[1.0, 0.0]]
        )
        got = section_index.lookup(conn, "回零", manual_ids=[110], limit=5)
        assert all(g["manual_id"] == 110 for g in got)
    finally:
        conn.close()


def test_delete_removes_metadata_and_vectors(monkeypatch):
    conn = _db()
    _stub_embed(monkeypatch, [[0.1, 0.2]])
    try:
        section_index.rebuild(conn)
        removed = section_index.delete(conn, [110])
        assert removed == 2
        left = conn.execute("SELECT manual_id FROM manual_section").fetchall()
        assert {r["manual_id"] for r in left} == {4}
        vec = conn.execute("SELECT count(*) FROM manual_section_vec").fetchone()[0]
        assert vec == 2
    finally:
        conn.close()
