"""检索日志与用户反馈（migration v10）测试。

覆盖：迁移建表 / 检索轨迹落库（含 UPSERT）/ 反馈写入与取消 / 非法值 /
消息不存在 / API 路由状态码 / 会话消息带回 feedback。

背景（2026-12-02）：中文提问检索英文手册的缺口只能靠真实使用发现。
这张表是「方案 B 补别名」的证据来源——先把失败样本攒下来，再按需补，
不预先猜覆盖率。测试守住的是「样本别丢」：无命中、差评这些最该留证的路径都要写得进。
"""

import json

import pytest
from fastapi.testclient import TestClient

from app.db import database
from app.main import create_app
from app.services import rag_service


@pytest.fixture()
def app_client():
    with TestClient(create_app()) as c:
        yield c


@pytest.fixture()
def conn(app_client):
    c = database.connect()
    yield c
    c.close()


def _new_answer(conn) -> int:
    """造一条 assistant 消息（反馈只能打在回答上）。"""
    now = "2026-12-02T00:00:00Z"
    sid = conn.execute(
        "INSERT INTO rag_session (title, created_at, updated_at) VALUES ('t', ?, ?)", (now, now)
    ).lastrowid
    mid = conn.execute(
        "INSERT INTO rag_message (session_id, role, content, created_at)"
        " VALUES (?, 'assistant', '答案', ?)",
        (sid, now),
    ).lastrowid
    conn.commit()
    return mid


def _result(**over) -> dict:
    base = {
        "chunks": [{"id": 10861, "rerank_score": 0.937}, {"id": 10895, "rerank_score": 0.71}],
        "search_q": "ACS中的回零方式",
        "expanded": ["homing", "HOMEDEF"],
        "expanded_source": "glossary",
        "reranked": True,
        "vector_used": True,
    }
    base.update(over)
    return base


def test_migration_creates_table(app_client):
    row = app_client.get("/api/config")  # 触发应用启动（迁移在 create_app 内执行）
    assert row.status_code == 200
    conn = database.connect()
    try:
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rag_retrieval_log'"
        ).fetchone() is not None
    finally:
        conn.close()


def test_migration_v19_adds_trace_column_idempotent(conn):
    """v19 加 trace_json 列；重复执行迁移不能报错（用户每次启动都会跑一遍）。"""
    from app.db.migrations import apply_migrations

    apply_migrations(conn)
    apply_migrations(conn)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(rag_retrieval_log)")]
    assert cols.count("trace_json") == 1


def test_log_retrieval_records_trace(conn):
    mid = _new_answer(conn)
    assert rag_service.log_retrieval(conn, mid, 1, "ACS中的回零方式", {"mode": "brand", "brands": ["ACS"]},
                                     _result(), 1234) is True
    row = conn.execute("SELECT * FROM rag_retrieval_log WHERE message_id=?", (mid,)).fetchone()
    assert row["question"] == "ACS中的回零方式"
    assert row["search_q"] == "ACS中的回零方式"
    assert json.loads(row["expanded"]) == ["homing", "HOMEDEF"]
    assert row["expanded_src"] == "glossary"
    assert json.loads(row["chunk_ids"]) == [10861, 10895]
    assert row["chunk_count"] == 2
    assert row["top_score"] == pytest.approx(0.937)
    assert row["reranked"] == 1 and row["vector_used"] == 1
    assert row["elapsed_ms"] == 1234
    assert row["feedback"] is None


def test_log_retrieval_handles_no_hit(conn):
    """无命中是最该留证的样本：chunk_count=0 但记录必须写进去。"""
    mid = _new_answer(conn)
    assert rag_service.log_retrieval(conn, mid, 1, "某种没人写过的概念", {}, _result(chunks=[]), 300)
    row = conn.execute("SELECT * FROM rag_retrieval_log WHERE message_id=?", (mid,)).fetchone()
    assert row["chunk_count"] == 0
    assert row["top_score"] is None
    assert json.loads(row["chunk_ids"]) == []


def test_log_retrieval_upserts_same_message(conn):
    """同一消息重复记录应更新而不是插两条（message_id 唯一）。"""
    mid = _new_answer(conn)
    rag_service.log_retrieval(conn, mid, 1, "q1", {}, _result(), 100)
    rag_service.log_retrieval(conn, mid, 1, "q2", {}, _result(expanded=[], expanded_source=""), 200)
    rows = conn.execute("SELECT * FROM rag_retrieval_log WHERE message_id=?", (mid,)).fetchall()
    assert len(rows) == 1
    assert rows[0]["question"] == "q2"
    assert rows[0]["elapsed_ms"] == 200


def test_trace_json_roundtrip(conn):
    """轨迹整份落库并能原样取回（trace v1）。"""
    mid = _new_answer(conn)
    trace = {
        "version": 1,
        "query": {"raw": "位置触发怎么配置", "search_q": "位置触发", "expanded": ["PEG"]},
        "routes": [{"name": "fts_main", "candidates": 50, "in_scope": 50, "ms": 3},
                   {"name": "section_vector", "candidates": 6, "in_scope": 6, "ms": 3019}],
        "fusion": {"merged": 80, "rrf_weights": {"fts_main": 1.0}},
        "rerank": {"enabled": True, "input": 20, "keep": 10, "top_scores": [0.149]},
        "backfill": {"siblings": 0, "section": 6},
        "timings_ms": {"total": 12000},
        "total_ms": 12000,
    }
    assert rag_service.log_retrieval(conn, mid, 1, "位置触发怎么配置", {}, _result(trace=trace), 12000)
    got = rag_service.retrieval_trace(conn, mid)
    assert got["question"] == "位置触发怎么配置"
    assert got["trace"]["version"] == 1
    # 候选数与「范围内数」要分开存：只记候选数看不出「召回了但全在范围外」
    assert got["trace"]["routes"][1] == {"name": "section_vector", "candidates": 6,
                                         "in_scope": 6, "ms": 3019}
    assert got["trace"]["rerank"]["top_scores"] == [0.149]
    assert got["chunk_ids"] == [10861, 10895]      # 旧字段仍然可读


def test_update_retrieval_trace_merges_later_phases(conn):
    """检索之后才知道的那几段（联网/无命中原因）要能补写进同一行。"""
    mid = _new_answer(conn)
    rag_service.log_retrieval(conn, mid, 1, "q", {}, _result(trace={"version": 1}), 10)
    trace = rag_service.retrieval_trace(conn, mid)["trace"]
    trace["web"] = {"enabled": True, "query": "q", "triggered": True, "count": 5, "ms": 800}
    trace["no_hit_reason"] = "local_and_web_empty"
    assert rag_service.update_retrieval_trace(conn, mid, trace) is True

    got = rag_service.retrieval_trace(conn, mid)["trace"]
    assert got["web"]["count"] == 5
    assert got["no_hit_reason"] == "local_and_web_empty"
    assert got["version"] == 1                    # 补写是整份替换，不是只写新字段


def test_retrieval_trace_without_log_row(conn):
    assert rag_service.retrieval_trace(conn, 999999) is None


def test_retrieval_trace_handles_legacy_row(conn):
    """v19 之前的老样本 trace_json 为 NULL：仍要能返回（chunk_ids 还有用），不能 500。"""
    mid = _new_answer(conn)
    rag_service.log_retrieval(conn, mid, 1, "老问题", {}, _result(), 100)
    conn.execute("UPDATE rag_retrieval_log SET trace_json=NULL WHERE message_id=?", (mid,))
    conn.commit()
    got = rag_service.retrieval_trace(conn, mid)
    assert got is not None and got["trace"] is None
    assert got["chunk_count"] == 2


def test_trace_endpoints(app_client, conn):
    mid = _new_answer(conn)
    rag_service.log_retrieval(conn, mid, 1, "q", {}, _result(trace={"version": 1}), 10)

    detail = app_client.get(f"/api/rag/traces/{mid}")
    assert detail.status_code == 200
    assert detail.json()["trace"]["version"] == 1

    lst = app_client.get("/api/rag/traces?limit=5").json()
    mine = [r for r in lst if r["message_id"] == mid]
    assert mine and mine[0]["has_trace"] == 1
    assert "trace" not in mine[0]                 # 列表不返回全文，避免一次拉几 MB

    assert app_client.get("/api/rag/traces/999999").status_code == 404


def test_feedback_roundtrip_and_clear(conn):
    mid = _new_answer(conn)
    rag_service.log_retrieval(conn, mid, 1, "q", {}, _result(), 100)

    out = rag_service.set_feedback(conn, mid, "down")
    assert out == {"message_id": mid, "feedback": "down", "logged": True}
    row = conn.execute("SELECT feedback, feedback_at FROM rag_retrieval_log WHERE message_id=?", (mid,)).fetchone()
    assert row["feedback"] == "down" and row["feedback_at"]

    # 取消评价：feedback 置空，时间戳也清掉（避免留下「取消过的时间」误导统计）
    assert rag_service.set_feedback(conn, mid, None)["feedback"] is None
    row = conn.execute("SELECT feedback, feedback_at FROM rag_retrieval_log WHERE message_id=?", (mid,)).fetchone()
    assert row["feedback"] is None and row["feedback_at"] is None


def test_feedback_rejects_unknown_value(conn):
    mid = _new_answer(conn)
    with pytest.raises(ValueError):
        rag_service.set_feedback(conn, mid, "maybe")


def test_feedback_unknown_message_returns_none(conn):
    assert rag_service.set_feedback(conn, 999999, "up") is None


def test_feedback_without_log_row_is_not_an_error(conn):
    """升级前的老消息没有检索日志：接口仍成功，只是 logged=False。"""
    mid = _new_answer(conn)
    out = rag_service.set_feedback(conn, mid, "up")
    assert out == {"message_id": mid, "feedback": "up", "logged": False}


def test_api_feedback_status_codes(app_client, conn):
    mid = _new_answer(conn)
    rag_service.log_retrieval(conn, mid, 1, "q", {}, _result(), 100)

    ok = app_client.post(f"/api/rag/messages/{mid}/feedback", json={"feedback": "down"})
    assert ok.status_code == 200 and ok.json()["feedback"] == "down"

    bad = app_client.post(f"/api/rag/messages/{mid}/feedback", json={"feedback": "meh"})
    assert bad.status_code == 422

    missing = app_client.post("/api/rag/messages/999999/feedback", json={"feedback": "up"})
    assert missing.status_code == 404


def test_session_messages_carries_feedback(app_client, conn):
    mid = _new_answer(conn)
    sid = conn.execute("SELECT session_id FROM rag_message WHERE id=?", (mid,)).fetchone()["session_id"]
    rag_service.log_retrieval(conn, mid, sid, "q", {}, _result(), 100)
    rag_service.set_feedback(conn, mid, "down")

    msgs = app_client.get(f"/api/rag/sessions/{sid}/messages").json()
    assert len(msgs) == 1
    assert msgs[0]["feedback"] == "down"


def test_ask_writes_retrieval_log(app_client, conn, monkeypatch):
    """端到端：一次真实提问（无索引数据 → 无命中）也要留下检索样本。

    no-hit 是最该复盘的一类，所以走的是「检索为空 → 直接返回未找到」那条分支，
    而不是正常生成分支。
    """
    import time

    monkeypatch.setattr(rag_service, "_llm_stream", lambda conn, messages: iter(["未找到。"]))
    sid = app_client.post("/api/rag/sessions", json={}).json()["id"]
    resp = app_client.post(
        "/api/rag/ask",
        json={"session_id": sid, "question": "ACS中的回零方式", "scope": {"mode": "all"}},
    )
    assert resp.status_code == 200
    mid = resp.json()["message_id"]

    row = None
    for _ in range(60):
        row = conn.execute("SELECT * FROM rag_retrieval_log WHERE message_id=?", (mid,)).fetchone()
        if row is not None:
            break
        time.sleep(0.05)
    assert row is not None, "提问后应写入检索日志"
    assert row["question"] == "ACS中的回零方式"
    # 记的是「实际生效」的范围：请求传 all，但问题里点名 ACS，branding.resolve_scope
    # 会把它收窄成 brand=ACS——日志必须反映真实检索范围，否则复盘时范围是假的
    scope = json.loads(row["scope_json"])
    assert scope.get("mode") == "brand" and "ACS" in (scope.get("brands") or [])
    assert row["elapsed_ms"] is not None and row["elapsed_ms"] >= 0

    # 轨迹要一路写到「联网判定」之后：只看 retrieve() 返回的那一刻，
    # 无法解释「为什么去联网」「为什么答未找到」——这两件事都在 worker 里决定。
    trace = json.loads(row["trace_json"]) if row["trace_json"] else None
    assert trace is not None, "提问后应写入检索轨迹"
    assert trace["version"] == 1
    assert set(trace["gates"]) == {"off_topic", "weak_hit", "concept_missing", "note_hit",
                                   "clarify"}
    assert trace["gates"]["clarify"] is False        # 「ACS中的回零方式」有实词，不该反问
    assert trace["web"]["query"] is not None or trace["web"]["triggered"] is False
    assert trace["no_hit_reason"] == "local_and_web_empty"

