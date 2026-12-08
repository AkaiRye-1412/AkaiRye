"""品牌未分类回退（P0-4）单元测试。

只测范围判定与回退触发条件，不依赖真实库/向量：
- 默认品牌范围不纳入 brand=NULL 手册；
- include_unclassified=true 时纳入；
- 零命中时触发一次回退；
- 已有强证据时不回退（精度优先）。
"""
import sqlite3

from app.services import rag_service


def _fake_manual_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE manual (id INTEGER PRIMARY KEY, brand TEXT)")
    conn.execute("INSERT INTO manual (id, brand) VALUES (4, 'ACS')")
    conn.execute("INSERT INTO manual (id, brand) VALUES (109, NULL)")
    return conn


def test_scope_predicate_excludes_unclassified_by_default():
    pred = rag_service._scope_predicate(None, {"mode": "brand", "brands": ["ACS"]})
    assert pred({"manual_id": 4, "manual_brand": "ACS"}) is True
    assert pred({"manual_id": 109, "manual_brand": None}) is False


def test_scope_predicate_includes_unclassified_on_fallback():
    pred = rag_service._scope_predicate(
        None, {"mode": "brand", "brands": ["ACS"], "include_unclassified": True}
    )
    assert pred({"manual_id": 4, "manual_brand": "ACS"}) is True
    assert pred({"manual_id": 109, "manual_brand": None}) is True


def test_scope_manuals_adds_null_brand_on_fallback():
    conn = _fake_manual_db()
    try:
        strict = rag_service._scope_manuals(conn, {"mode": "brand", "brands": ["ACS"]})
        loose = rag_service._scope_manuals(
            conn, {"mode": "brand", "brands": ["ACS"], "include_unclassified": True}
        )
    finally:
        conn.close()
    assert strict == [4]
    assert set(loose) == {4, 109}


def test_brand_fallback_triggers_on_empty_result(monkeypatch):
    conn = _fake_manual_db()
    monkeypatch.setattr(
        rag_service, "retrieve",
        lambda *a, **k: {"chunks": [{"id": 110, "manual_id": 110}],
                          "vector_used": False, "reranked": False, "catalog": []},
    )
    try:
        out = rag_service._maybe_brand_fallback(
            conn, "飞拍", {"mode": "brand", "brands": ["Agito"]},
            {"chunks": []},
            top_k=10, min_similarity=0, rerank={"enabled": False}, history_hint=None,
        )
    finally:
        conn.close()
    assert out["brand_fallback"] is True
    assert out["chunks"]


def test_brand_fallback_keeps_strong_local_result(monkeypatch):
    conn = _fake_manual_db()
    monkeypatch.setattr(rag_service, "_weak_hit", lambda *a, **k: False)
    try:
        out = rag_service._maybe_brand_fallback(
            conn, "回零", {"mode": "brand", "brands": ["ACS"]},
            {"chunks": [{"id": 4, "manual_id": 4, "manual_brand": "ACS"}],
             "vector_used": False, "reranked": False, "catalog": []},
            top_k=10, min_similarity=0, rerank={"enabled": False}, history_hint=None,
        )
    finally:
        conn.close()
    assert out["brand_fallback"] is False
    assert out["chunks"]


def test_brand_fallback_not_used_for_non_brand_scope():
    out = rag_service._maybe_brand_fallback(
        None, "回零", {"mode": "all"}, {"chunks": []},
        top_k=10, min_similarity=0, rerank={"enabled": False}, history_hint=None,
    )
    assert out["brand_fallback"] is False
