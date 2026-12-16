"""C1 RAG 测试：会话 CRUD / 混合检索 RRF / scope 过滤 / 流式 ask / 引用 / 409 并发。"""

import shutil
import tempfile
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services import catalog, indexer, query_expand, rag_service
from app.ws.events import broker


@pytest.fixture()
def client(monkeypatch):
    """临时 vault（conftest 已隔离 DB），2 篇笔记 + 已索引。"""
    tmp = Path(tempfile.mkdtemp(prefix="wb_test_rag_"))
    notes_dir = tmp / "客户售后问题"
    notes_dir.mkdir(parents=True)
    (notes_dir / "星河纸业-复卷机.md").write_bytes(
        ("---\nname: 星河纸业\nproject: 复卷机\nstatus: 进行中\n"
         "start_date: 2026-10-28\nupdated: 2026-11-24\n---\n\n"
         "# 复卷机\n\n## 2026-11-20 现场处理\n\n"
         "现象：张力波动大，ACS-2600i 报 ERR-1204。\n"
         "处理：调整 PID 参数后恢复正常。\n").encode("utf-8")
    )
    (notes_dir / "炬光-振镜温控.md").write_bytes(
        ("---\nname: 炬光\nproject: 振镜温控\nstatus: 进行中\n"
         "start_date: 2026-09-01\nupdated: 2026-09-15\n---\n\n"
         "# 振镜温控\n\n## 2026-09-01 初访\n\n水冷机流量报警，GK-800 传感器接线松动。\n").encode("utf-8")
    )

    c = TestClient(create_app())
    c.__enter__()
    c.put("/api/config", json={"paths": {"vault_root": str(tmp), "notes_folder": "客户售后问题"}})
    c.post("/api/kb/reindex")
    yield c, notes_dir, tmp
    c.__exit__(None, None, None)
    c.put("/api/config", json={"paths": {"vault_root": "", "notes_folder": "客户售后问题"}})
    shutil.rmtree(tmp, ignore_errors=True)


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    """清空上下文/并发标记；默认模拟 embedding（向量路可测）。"""
    rag_service._latest_context.clear()
    rag_service._generating.clear()

    def fake_embed(conn, texts):
        return [[0.1 * (len(t) % 8 + 1)] * 1024 for t in texts]

    monkeypatch.setattr(indexer, "_embed_texts", fake_embed)
    yield
    # 等待可能的后台生成线程收尾，避免污染下一个测试
    for _ in range(50):
        if not rag_service._generating:
            break
        time.sleep(0.1)


def _wait_done(c, message_id: int, timeout: float = 5.0) -> dict:
    """轮询 REST 补拉端点直至 assistant 消息落库完成（Q-14 对账口径）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        msg = c.get(f"/api/rag/messages/{message_id}").json()
        if msg["content"]:
            return msg
        time.sleep(0.05)
    raise AssertionError("回答未在超时时间内落库")


# ---- 会话 CRUD（FR-RAG-25/26） ------------------------------------------------

def test_session_crud(client):
    c, _, _ = client
    s1 = c.post("/api/rag/sessions", json={}).json()
    assert s1["title"] == "新会话"
    s2 = c.post("/api/rag/sessions", json={"title": "复卷机排查"}).json()

    lst = c.get("/api/rag/sessions").json()
    assert [s["id"] for s in lst] == [s2["id"], s1["id"]]  # updated_at 倒序

    renamed = c.patch(f"/api/rag/sessions/{s1['id']}", json={"title": "改名"}).json()
    assert renamed["title"] == "改名"

    assert c.delete(f"/api/rag/sessions/{s2['id']}").json()["deleted"] is True
    assert len(c.get("/api/rag/sessions").json()) == 1

    # 级联删除：消息与引用一并清理（OQ-08 单事务）
    ask = c.post("/api/rag/ask", json={"session_id": s1["id"], "question": "张力",
                                       "scope": {"mode": "all"}}).json()
    _wait_done(c, ask["message_id"])
    c.delete(f"/api/rag/sessions/{s1['id']}")
    assert c.get(f"/api/rag/sessions/{s1['id']}/messages").status_code == 404
    assert c.get(f"/api/rag/citations/{ask['message_id']}").status_code == 404

    # 一键清空
    c.post("/api/rag/sessions", json={})
    assert c.delete("/api/rag/sessions").json()["cleared"] == 1


# ---- 流式 ask 与引用（Q-14 / FR-RAG-20/21） -------------------------------------

def test_first_question_auto_names_session(client, monkeypatch):
    """首次提问用问题内容自动命名会话；已有标题（含手动改名）不被覆盖。"""
    c, _, _ = client

    def fake_llm(conn, messages):
        yield "张力已通过调整 PID 恢复 [1]。"

    monkeypatch.setattr(rag_service, "_llm_stream", fake_llm)

    s = c.post("/api/rag/sessions", json={}).json()
    assert s["title"] == "新会话"

    ask = c.post("/api/rag/ask", json={"session_id": s["id"], "question": "张力波动",
                                       "scope": {"mode": "all"}}).json()
    assert ask["title"] == "张力波动"
    _wait_done(c, ask["message_id"])

    lst = c.get("/api/rag/sessions").json()
    assert lst[0]["title"] == "张力波动"

    # 第二次提问不再改名（title 回 None）
    ask2 = c.post("/api/rag/ask", json={"session_id": s["id"], "question": "再问一个别的",
                                        "scope": {"mode": "all"}}).json()
    assert ask2["title"] is None
    _wait_done(c, ask2["message_id"])
    assert c.get("/api/rag/sessions").json()[0]["title"] == "张力波动"

    # 手动改名后提问：不覆盖用户命名
    s2 = c.post("/api/rag/sessions", json={"title": "手工标题"}).json()
    ask3 = c.post("/api/rag/ask", json={"session_id": s2["id"], "question": "随便问问",
                                        "scope": {"mode": "all"}}).json()
    assert ask3["title"] is None
    _wait_done(c, ask3["message_id"])
    titles = {x["id"]: x["title"] for x in c.get("/api/rag/sessions").json()}
    assert titles[s2["id"]] == "手工标题"

    # 兼容旧会话：标题仍是默认值但已有历史 → 用会话里的第一条问题命名
    s3 = c.post("/api/rag/sessions", json={}).json()
    ask3_first = c.post("/api/rag/ask", json={"session_id": s3["id"], "question": "第一条问题",
                                              "scope": {"mode": "all"}}).json()
    _wait_done(c, ask3_first["message_id"])  # 等生成结束，避免下一次提问撞 409 state_conflict
    c.patch(f"/api/rag/sessions/{s3['id']}", json={"title": "新会话"})  # 模拟历史遗留数据
    ask4 = c.post("/api/rag/ask", json={"session_id": s3["id"], "question": "第二条不同的问题",
                                        "scope": {"mode": "all"}}).json()
    assert ask4["title"] == "第一条问题"
    _wait_done(c, ask4["message_id"])


def test_backfill_default_titles(client, monkeypatch):
    """启动补齐：仍是默认标题且有历史的会话，按第一条提问命名（幂等）。"""
    from app.db import database

    c, _, _ = client
    monkeypatch.setattr(rag_service, "_llm_stream", lambda conn, messages: iter(["资料见 [1]。"]))
    s = c.post("/api/rag/sessions", json={}).json()
    ask = c.post("/api/rag/ask", json={"session_id": s["id"], "question": "第一条问题",
                                       "scope": {"mode": "all"}}).json()
    _wait_done(c, ask["message_id"])
    c.patch(f"/api/rag/sessions/{s['id']}", json={"title": "新会话"})  # 模拟旧数据

    empty = c.post("/api/rag/sessions", json={}).json()  # 空会话保持默认标题

    with database.get_conn() as conn:
        renamed = rag_service.backfill_default_titles(conn)
        assert renamed == 1
        assert rag_service.backfill_default_titles(conn) == 0  # 幂等

    titles = {x["id"]: x["title"] for x in c.get("/api/rag/sessions").json()}
    assert titles[s["id"]] == "第一条问题"
    assert titles[empty["id"]] == "新会话"


def test_derive_session_title():
    """标题派生：取首行、压缩空白、超长截断加省略号。"""
    d = rag_service.derive_session_title
    assert d("  张力波动  ") == "张力波动"
    assert d("第一行问题\n第二行补充") == "第一行问题"
    assert d("多余    空白") == "多余 空白"
    assert d("") == "新会话"
    long = "超长问题" * 10
    out = d(long)
    assert len(out) == rag_service.SESSION_TITLE_MAX + 1 and out.endswith("…")


def test_ask_stream_and_citations(client, monkeypatch):
    c, _, _ = client
    s = c.post("/api/rag/sessions", json={}).json()

    frames: list[dict] = []
    broker.subscribe("rag.stream", frames.append)

    def fake_llm(conn, messages):
        # 校验 prompt 含编号资料与系统禁编造指令
        sys = messages[0]["content"]
        assert "禁止编造" in sys and "[1]" in messages[1]["content"]
        yield "根据资料，"
        yield "调整 PID 参数可解决张力问题 [1]。"

    monkeypatch.setattr(rag_service, "_llm_stream", fake_llm)

    ask = c.post("/api/rag/ask", json={"session_id": s["id"], "question": "张力波动",
                                       "scope": {"mode": "all"}}).json()
    assert "message_id" in ask
    msg = _wait_done(c, ask["message_id"])

    # 流式帧：delta 逐帧 + done 收尾帧
    deltas = [f["delta"] for f in frames if f["message_id"] == ask["message_id"] and not f["done"]]
    dones = [f for f in frames if f["message_id"] == ask["message_id"] and f["done"]]
    assert "".join(deltas) == msg["content"]
    assert dones and dones[-1]["chunk_count"] >= 1

    # 引用：来源为命中的星河笔记，chunk 断链校验为 True
    cits = c.get(f"/api/rag/citations/{ask['message_id']}").json()
    assert cits and cits[0]["source_type"] == "note"
    assert "星河纸业-复卷机.md" in cits[0]["note_path"]
    assert cits[0]["chunk_valid"] is True
    assert "张力" in cits[0]["snippet"]

    # 消息回放：scope/context 快照随消息返回
    msgs = c.get(f"/api/rag/sessions/{s['id']}/messages").json()
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert msgs[1]["scope"] == {"mode": "all"}
    assert msgs[1]["citations"]

    broker._subscribers.get("rag.stream", []).clear()


def test_reindex_after_citations_does_not_break_fk(client, monkeypatch):
    """引用落库后重索引笔记：应先给 rag_citation 脱钩，不触发 FK 约束错误（2026-11-26 修复）。"""
    c, _, _ = client
    s = c.post("/api/rag/sessions", json={}).json()

    def fake_llm(conn, messages):
        yield "资料见 [1]。"

    monkeypatch.setattr(rag_service, "_llm_stream", fake_llm)
    ask = c.post("/api/rag/ask", json={"session_id": s["id"], "question": "张力波动",
                                       "scope": {"mode": "all"}}).json()
    _wait_done(c, ask["message_id"])

    from app.db.database import connect

    conn = connect()
    try:
        assert conn.execute("SELECT count(*) FROM rag_citation").fetchone()[0] >= 1
    finally:
        conn.close()

    # 重索引（删旧块 → 重插）不应因外键失败
    resp = c.post("/api/kb/reindex")
    assert resp.status_code == 200
    assert resp.json()["failed"] == 0

    # 旧引用仍保留（chunk_id 置空但 snippet/source_name 在，展示不丢）
    conn = connect()
    try:
        row = conn.execute(
            "SELECT chunk_id, snippet FROM rag_citation WHERE message_id=?", (ask["message_id"],)
        ).fetchone()
        assert row is not None and row["chunk_id"] is None
    finally:
        conn.close()


# ---- 引用落库字段契约（2026-12-15） ----------------------------------------------
# 补齐路（示例/页级/目录）贡献的合成块字段比检索块少。示例补齐曾漏了 note_path，
# _insert_citations 下标取值 KeyError，绕过「引用失败也保住正文」的降级，
# 把已生成的回答兜底成「生成失败（model_error）：内部错误」（用户问「PCSuite 内的画圆程序」时复现）。

def _seed_message(conn) -> int:
    """建会话 + 一条 assistant 消息，返回消息 id（引用落库的挂载点）。"""
    session_id = conn.execute(
        "INSERT INTO rag_session (title, created_at, updated_at)"
        " VALUES ('新会话', '2026-12-15T00:00:00Z', '2026-12-15T00:00:00Z')"
    ).lastrowid
    return conn.execute(
        "INSERT INTO rag_message (session_id, role, content, model_id, created_at)"
        " VALUES (?, 'assistant', '', 'fake-model', '2026-12-15T00:00:00Z')",
        (session_id,),
    ).lastrowid


def test_example_backfill_rows_carry_citation_fields(client):
    """示例补齐产出的合成块必须带 note_path 键（值为 None），可直接进引用落库。"""
    from app.db.database import connect

    conn = connect()
    try:
        now = "2026-12-15T00:00:00+00:00"
        mid = conn.execute(
            "INSERT INTO manual (name, path, size, file_mtime, status, progress, pages, updated_at)"
            " VALUES ('CIRCLE 讲义', 'C:/tmp/circle.pdf', 1, 1, 'ready', 100, 80, ?)", (now,),
        ).lastrowid
        conn.execute(
            "INSERT INTO manual_page (manual_id, page, title, chars, content)"
            " VALUES (?, 52, '2.5 CIRCLE', 400, ?)",
            (mid, "2.5 CIRCLE\nSyntax: CIRCLE center_x center_y radius\nExample:\nCIRCLE 10 20 5"),
        )
        conn.commit()

        chunks = [{
            "id": 1, "manual_id": mid, "note_path": None, "source_type": "manual",
            "title_path": "2.4 CIRCLE", "page": 50, "content": "CIRCLE draws a circle.",
        }]
        rows = rag_service._example_rows(conn, "CIRCLE 怎么画圆", chunks)
        assert rows, "含 Example 的页应被示例补齐捞到"
        for r in rows:
            assert "note_path" in r and r["note_path"] is None

        # 直接进引用落库：两条（原块 + 补齐块）都要写成功，不再 KeyError
        message_id = _seed_message(conn)
        rag_service._insert_citations(conn, message_id, chunks + rows)
        conn.commit()
        assert conn.execute(
            "SELECT count(*) FROM rag_citation WHERE message_id=?", (message_id,)
        ).fetchone()[0] == 1 + len(rows)
    finally:
        conn.close()


def test_insert_citations_tolerates_missing_fields(client):
    """块缺 note_path/title_path 等键时按缺省值落库，不再让整轮回答作废。"""
    from app.db.database import connect

    conn = connect()
    try:
        message_id = _seed_message(conn)
        # 只有最小字段：模拟某个通道漏给键
        rag_service._insert_citations(conn, message_id, [
            {"source_type": "manual", "manual_id": 7, "page": 52, "content": "CIRCLE example"},
        ])
        conn.commit()
        row = conn.execute(
            "SELECT source_name, note_path, manual_id, chunk_id FROM rag_citation WHERE message_id=?",
            (message_id,),
        ).fetchone()
        assert row is not None
        assert row["source_name"] and row["note_path"] is None
        assert row["manual_id"] == 7 and row["chunk_id"] is None
    finally:
        conn.close()


def test_citation_write_failure_keeps_generated_answer(client, monkeypatch):
    """引用落库抛出任何异常（含字段缺失的 KeyError）都只降级为无标签，正文必须保住。"""
    c, _, _ = client
    s = c.post("/api/rag/sessions", json={}).json()

    def fake_llm(conn, messages):
        yield "调整 PID 参数即可 [1]。"

    def broken_insert(conn, message_id, chunks):
        raise KeyError("note_path")

    monkeypatch.setattr(rag_service, "_llm_stream", fake_llm)
    monkeypatch.setattr(rag_service, "_insert_citations", broken_insert)

    ask = c.post("/api/rag/ask", json={"session_id": s["id"], "question": "张力波动",
                                       "scope": {"mode": "all"}}).json()
    msg = _wait_done(c, ask["message_id"])
    assert msg["content"] == "调整 PID 参数即可 [1]。"    # 不再被兜底成「生成失败」
    assert msg["citations"] == []
    # 未配置 LLM 时 model_id 记为 (unknown)；关键是没落到兜底的 (error)
    assert msg["model_id"] not in ("(error)", "(config-error)")


def test_ask_no_hit_returns_not_found(client, monkeypatch):
    # 向量 KNN 恒有最近邻，"无命中"场景存在于 FTS-only 模式（未配置 embedding）
    monkeypatch.setattr(indexer, "_embed_texts", lambda conn, texts: None)
    c, _, _ = client
    s = c.post("/api/rag/sessions", json={}).json()
    ask = c.post("/api/rag/ask", json={"session_id": s["id"], "question": "量子纠缠叠加态",
                                       "scope": {"mode": "all"}}).json()
    msg = _wait_done(c, ask["message_id"])
    assert "未找到" in msg["content"]
    assert msg["citations"] == []


def test_ask_llm_not_configured(client):
    c, _, _ = client
    s = c.post("/api/rag/sessions", json={}).json()
    ask = c.post("/api/rag/ask", json={"session_id": s["id"], "question": "张力",
                                       "scope": {"mode": "all"}}).json()
    msg = _wait_done(c, ask["message_id"])
    assert "未配置 LLM" in msg["content"] and msg["model_id"] == "(config-error)"


# ---- 范围过滤（FR-RAG-17/18） ---------------------------------------------------

def test_scope_current_uses_reported_context(client, monkeypatch):
    # FTS-only：关键词精确命中路径下验证范围过滤（向量 KNN 恒有最近邻，不适合判"无命中"）
    monkeypatch.setattr(indexer, "_embed_texts", lambda conn, texts: None)
    c, _, _ = client
    s = c.post("/api/rag/sessions", json={}).json()

    def fake_llm(conn, messages):
        yield "ok"

    monkeypatch.setattr(rag_service, "_llm_stream", fake_llm)

    # 上报上下文为星河 → current 范围下查"水冷机"（仅炬光命中）→ 范围内无依据
    rag_service.update_context({"notePath": "星河纸业-复卷机.md", "customer": "星河纸业", "project": "复卷机"})
    ask = c.post("/api/rag/ask", json={"session_id": s["id"], "question": "水冷机",
                                       "scope": {"mode": "current"}}).json()
    msg = _wait_done(c, ask["message_id"])
    assert "未找到" in msg["content"]
    assert msg["context"]["customer"] == "星河纸业"  # 快照落库

    # 显式 customer 覆盖 context：查炬光内容可命中
    ask2 = c.post("/api/rag/ask", json={"session_id": s["id"], "question": "水冷机",
                                        "scope": {"mode": "current", "customer": "炬光"}}).json()
    msg2 = _wait_done(c, ask2["message_id"])
    cits = msg2["citations"]
    assert cits and all("炬光" in (ct["note_path"] or "") for ct in cits)


def test_ask_auto_brand_scope(client, monkeypatch):
    """问题里出现品牌/产品词时，scope 快照应自动落成 brand；对比类问句保持全库。"""
    c, _, _ = client
    s = c.post("/api/rag/sessions", json={}).json()

    monkeypatch.setattr(rag_service, "_llm_stream", lambda conn, messages: iter(["ok"]))

    ask = c.post("/api/rag/ask", json={
        "session_id": s["id"],
        "question": "ACS 的 ERR-1204 怎么处理",
        "scope": {"mode": "all"},
    }).json()
    msg = _wait_done(c, ask["message_id"])
    assert msg["scope"]["mode"] == "brand"
    assert msg["scope"]["brands"] == ["ACS"]
    assert msg["scope"]["brand_source"] == "question"

    s2 = c.post("/api/rag/sessions", json={}).json()
    cross = c.post("/api/rag/ask", json={
        "session_id": s2["id"],
        "question": "ACS 和高创的 JOG 有什么区别",
        "scope": {"mode": "all"},
    }).json()
    cross_msg = _wait_done(c, cross["message_id"])
    assert cross_msg["scope"] == {"mode": "all"}


# ---- 思维链透传（2026-11-29：思考模型 30s 空白期） --------------------------------

def test_reasoning_not_stored_in_answer(client, monkeypatch):
    """思考流只走 WS 展示，不落库：答案正文里不能混进 reasoning_content。"""
    c, _, _ = client

    monkeypatch.setattr(rag_service, "_llm_stream",
                        lambda conn, messages: iter(["先答一句 [1]。"]))
    s = c.post("/api/rag/sessions", json={}).json()
    first = c.post("/api/rag/ask", json={"session_id": s["id"], "question": "第一问",
                                        "scope": {"mode": "all"}}).json()
    _wait_done(c, first["message_id"])

    def fake_llm(conn, messages):
        yield ("reasoning", "先找 SETTLEA 的定义……")
        yield ("content", "SETTLEA 是到位窗口 [1]。")

    # 第二轮带上会话历史，走正常生成分支（首问且无命中会直接返回"未找到"）
    monkeypatch.setattr(rag_service, "_llm_stream", fake_llm)
    ask = c.post("/api/rag/ask", json={"session_id": s["id"], "question": "SETTLEA 是什么",
                                       "scope": {"mode": "all"}}).json()
    msg = _wait_done(c, ask["message_id"])
    assert msg["content"] == "SETTLEA 是到位窗口 [1]。"
    assert "先找 SETTLEA 的定义" not in msg["content"]


# ---- 同会话并发 409（04 文档 3.10） ----------------------------------------------
def test_ask_conflict_while_generating(client, monkeypatch):
    c, _, _ = client
    s = c.post("/api/rag/sessions", json={}).json()

    gate = threading.Event()

    def slow_llm(conn, messages):
        gate.wait(timeout=5)
        yield "slow answer"

    monkeypatch.setattr(rag_service, "_llm_stream", slow_llm)

    first = c.post("/api/rag/ask", json={"session_id": s["id"], "question": "张力",
                                         "scope": {"mode": "all"}}).json()
    second = c.post("/api/rag/ask", json={"session_id": s["id"], "question": "水冷机",
                                          "scope": {"mode": "all"}})
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "state_conflict"

    gate.set()
    _wait_done(c, first["message_id"])


# ---- 混合检索单元（RRF 融合） ----------------------------------------------------

def test_retrieve_rrf_fusion(client):
    from app.db.database import connect

    conn = connect()
    try:
        result = rag_service.retrieve(conn, "张力", {"mode": "all"})
        assert result["vector_used"] is True  # fake embedding 使向量路可用
        assert result["chunks"]
        scores = [ch["rrf_score"] for ch in result["chunks"]]
        assert scores == sorted(scores, reverse=True)  # 融合分降序
        # 关键词精确命中 ACS-2600i（型号字符，FR-RAG-16）
        exact = rag_service.retrieve(conn, "ACS-2600i", {"mode": "all"})
        assert any("ACS-2600i" in ch["content"] for ch in exact["chunks"])
    finally:
        conn.close()


# ---- 多轮上下文记忆（2026-11-26 用户反馈：追问需依托对话历史） ---------------------

def test_context_memory_followup(client, monkeypatch):
    """第二轮短追问（检索无命中）→ 携带会话历史调用 LLM，而非直接"未找到"。"""
    monkeypatch.setattr(indexer, "_embed_texts", lambda conn, texts: None)  # FTS-only
    c, _, _ = client
    s = c.post("/api/rag/sessions", json={}).json()

    captured: dict = {}

    def fake_llm(conn, messages):
        captured["messages"] = messages
        yield "已结合上文给出建议。"

    monkeypatch.setattr(rag_service, "_llm_stream", fake_llm)

    # 第一轮：命中"张力"，回答落库
    a1 = c.post("/api/rag/ask", json={"session_id": s["id"], "question": "张力",
                                      "scope": {"mode": "all"}}).json()
    m1 = _wait_done(c, a1["message_id"])
    assert m1["content"]  # 第一轮回答已落库

    # 第二轮：短追问，FTS 无命中 → 走历史上下文路径
    a2 = c.post("/api/rag/ask", json={"session_id": s["id"], "question": "建议如何做",
                                      "scope": {"mode": "all"}}).json()
    msg2 = _wait_done(c, a2["message_id"])
    assert "未找到" not in msg2["content"]

    # LLM 收到：system + 上一轮 user/assistant + 本次问题
    msgs = captured["messages"]
    assert msgs[0]["role"] == "system" and "禁止编造" in msgs[0]["content"]
    assert msgs[1]["role"] == "user" and "张力" in msgs[1]["content"]
    assert msgs[2]["role"] == "assistant"
    assert "本次检索未命中" in msgs[3]["content"]  # 无新资料提示


# ---- 历史质量（2026-12-14） ----------------------------------------------------
# 失败/无命中消息进历史会让模型沿用上一轮的「未找到」；历史角标与本轮资料编号
# 不是同一套，原样回灌会串号。两条都在 _load_history 出口统一处理。

def _seed_session(conn, rows: list[tuple]) -> tuple[int, int]:
    """建一个会话并按顺序写消息，返回 (session_id, 最后一条消息 id)。"""
    conn.execute(
        "INSERT INTO rag_session (title, created_at, updated_at)"
        " VALUES ('新会话', '2026-12-14T00:00:00Z', '2026-12-14T00:00:00Z')"
    )
    session_id = conn.execute("SELECT max(id) FROM rag_session").fetchone()[0]
    last = 0
    for role, content, model_id in rows:
        last = conn.execute(
            "INSERT INTO rag_message (session_id, role, content, model_id, created_at)"
            " VALUES (?, ?, ?, ?, '2026-12-14T00:00:00Z')",
            (session_id, role, content, model_id),
        ).lastrowid
    conn.commit()
    return session_id, last


def test_load_history_skips_failed_messages(client):
    """失败/无命中消息不进历史：三支失败标记 + model_error 的正文前缀都要排除。"""
    from app.db import database

    c, _, _ = client  # 触发 DB 初始化（进程内库文件与迁移）
    with database.get_conn() as conn:
        sid, before = _seed_session(conn, [
            ("user", "张力怎么调", None),
            ("assistant", "调整 PID 到 0.8", "fake-model"),
            ("user", "量子纠缠是什么", None),
            ("assistant", "知识库中未找到相关依据。", "(no-hit)"),
            ("user", "再问一次", None),
            ("assistant", "生成失败：未配置 LLM 服务", "(config-error)"),
            ("user", "还是不行", None),
            ("assistant", "生成失败（model_error）：timeout", "fake-model"),
            ("user", "内部错误", None),
            ("assistant", "生成失败（model_error）：内部错误", "(error)"),
            ("user", "本轮问题", None),
        ])
        history = rag_service._load_history(conn, sid, before)

    # 只剩第一轮那对正常的 user/assistant；后续 user 提问保留（它们是真问题），
    # 但对应的失败回答一条都不能进历史
    assert "张力怎么调" in history[0]["content"]
    assert "调整 PID" in history[1]["content"]
    assert not any("未找到" in m["content"] or "生成失败" in m["content"] for m in history)
    # assistant 只剩一条（正常那轮）
    assert sum(1 for m in history if m["role"] == "assistant") == 1


def test_load_history_strips_assistant_citations(client):
    """历史里 assistant 的来源角标剥离；user 提问原样保留（提问里可能真带 [n]）。"""
    from app.db import database

    c, _, _ = client
    with database.get_conn() as conn:
        sid, before = _seed_session(conn, [
            ("user", "张力波动见 [1] 的说法对吗", None),
            ("assistant", "据 [1] 与 [2]，先调 PID [1][3]。", "fake-model"),
            ("user", "再展开", None),
        ])
        history = rag_service._load_history(conn, sid, before)

    assert history[0]["content"] == "张力波动见 [1] 的说法对吗"   # user 不动
    assert history[1]["content"] == "据 与，先调 PID。"


def test_load_history_zero_limit_returns_empty(client):
    """history_turns=0：完全不带历史（设置页的「不记忆」档）。"""
    from app.db import database

    c, _, _ = client
    with database.get_conn() as conn:
        sid, before = _seed_session(conn, [("user", "张力", None)])
        assert rag_service._load_history(conn, sid, before, limit=0) == []


def test_no_hit_first_question_still_short_circuit(client, monkeypatch):
    """首问无命中且无历史：保持短路"未找到"（不浪费 LLM 调用）。"""
    monkeypatch.setattr(indexer, "_embed_texts", lambda conn, texts: None)
    called = {"n": 0}

    def fake_llm(conn, messages):
        called["n"] += 1
        yield "should not be called"

    monkeypatch.setattr(rag_service, "_llm_stream", fake_llm)
    c, _, _ = client
    s = c.post("/api/rag/sessions", json={}).json()
    a = c.post("/api/rag/ask", json={"session_id": s["id"], "question": "量子纠缠",
                                     "scope": {"mode": "all"}}).json()
    msg = _wait_done(c, a["message_id"])
    assert "未找到" in msg["content"] and called["n"] == 0


def test_clear_current_session_messages(client, monkeypatch):
    """清空当前会话：只清消息与引用，会话本身保留（面板"清空"按键的契约）。"""
    c, _, _ = client
    s = c.post("/api/rag/sessions", json={}).json()

    def fake_llm(conn, messages):
        yield "资料见 [1]。"

    monkeypatch.setattr(rag_service, "_llm_stream", fake_llm)
    ask = c.post("/api/rag/ask", json={"session_id": s["id"], "question": "张力波动",
                                       "scope": {"mode": "all"}}).json()
    _wait_done(c, ask["message_id"])
    assert len(c.get(f"/api/rag/sessions/{s['id']}/messages").json()) == 2

    resp = c.delete(f"/api/rag/sessions/{s['id']}/messages")
    assert resp.status_code == 200 and resp.json()["cleared"] == 2

    # 消息与引用清空，会话仍在（可继续追问）
    assert c.get(f"/api/rag/sessions/{s['id']}/messages").json() == []
    assert c.get(f"/api/rag/citations/{ask['message_id']}").status_code == 404
    assert any(x["id"] == s["id"] for x in c.get("/api/rag/sessions").json())

    # 会话不存在 → 404
    assert c.delete("/api/rag/sessions/99999/messages").status_code == 404


def test_context_report_accepts_path_alias():
    """context.report 历史上报字段为 path（M2 笔记侧）：应兼容映射到 notePath。"""
    rag_service.update_context({"path": "a/b.md", "customer": "星河纸业"})
    assert rag_service.current_context() == {"notePath": "a/b.md", "customer": "星河纸业"}
    rag_service.update_context({})  # 清空
    assert rag_service.current_context() == {}


def test_scope_explicit_null_skips_stale_context(client, monkeypatch):
    """显式传 customer/project=null 不得回落到过期进程快照（面板"未感知到笔记=全库"）。

    回归场景：页面切走后后端仍留着上一篇笔记的上下文，前端已按全库发送，
    若后端强行回落会静默过滤掉其他笔记 → 表现为"切了范围查不到"。
    """
    monkeypatch.setattr(indexer, "_embed_texts", lambda conn, texts: None)
    c, _, _ = client
    s = c.post("/api/rag/sessions", json={}).json()

    def fake_llm(conn, messages):
        yield "ok"

    monkeypatch.setattr(rag_service, "_llm_stream", fake_llm)
    rag_service.update_context({"customer": "星河纸业", "project": "复卷机"})

    # 水冷机仅炬光笔记命中；若回落到星河快照则一条都拿不到
    ask = c.post(
        "/api/rag/ask",
        json={"session_id": s["id"], "question": "水冷机",
              "scope": {"mode": "current", "customer": None, "project": None}},
    ).json()
    msg = _wait_done(c, ask["message_id"])
    assert any("炬光" in (ct["note_path"] or "") for ct in msg["citations"])
    rag_service.update_context({})


# ---- 2026-11-29：手册命令名精确匹配 + 目录空块剔除 --------------------------------

def test_command_terms_extraction():
    from app.services import textutil

    assert textutil.command_terms("RSNAP 是什么") == ["RSNAP"]
    assert textutil.command_terms("SETTLEA 取值范围") == ["SETTLEA"]
    assert textutil.command_terms("how to use the VSD command") == ["VSD"]
    assert textutil.command_terms("#SD 和 SD 有什么区别") == ["SD"]  # # 前缀归一
    assert textutil.command_terms("怎么设置轴的参数") == []
    assert textutil.command_terms("ACSPL+ 手册在哪") == []  # 文档名不算命令


def test_toc_only_chunk_detection():
    assert rag_service.is_toc_only({"content": "3.8.46 RSNAP"})
    assert rag_service.is_toc_only({"content": "3.8.46RSNAP\n4.1 VSD"})
    assert not rag_service.is_toc_only({"content": "3.8.46 RSNAP\nRSNAP is a real array."})
    # 点引导目录页：整块大部分行是「条目名 + 点 + 页码」，正文信息为零
    toc_page = "1Introduction ____ 14\nVarCom Overview ........ 14\nManual Format ........ 14\nAdded x .......... 15"
    assert rag_service.is_toc_only({"content": toc_page})
    # 只是正文里偶尔出现点引导，不当目录块
    body = "Syntax\nMASTER axis=1\n ........ 5\nMASTER defines master-slave motion between axes.\nDone."
    assert not rag_service.is_toc_only({"content": body})


def test_toc_only_bare_heading_chunk():
    """纯标题块（正文就是标题本身）也算目录块：信息量为零，却会占掉进 prompt 的名额。

    2026-12-02 实测：`2.2 Predefined Homing Methods` 只有 29 字，标题与正文一模一样，
    `_TOC_ONLY_RE` 只认「编号 + 单个标识符」，带空格的章节标题从它眼皮下溜走。
    """
    assert rag_service.is_toc_only(
        {"content": "2.2 Predefined Homing Methods", "title_path": "2.2 Predefined Homing Methods"}
    )
    # 标题下面有实质正文 → 不是目录块
    assert not rag_service.is_toc_only({
        "content": "2.2 Predefined Homing Methods\nHoming method 1 moves left until the switch.",
        "title_path": "2.2 Predefined Homing Methods",
    })


def test_cross_lingual_expand_recalls_english_manual(client):
    """中文提问要能捞到英文手册里的词条（2026-12-02 用户反馈的核心场景）。

    「回零方式」的 bigram 在英文正文里 0 命中，靠 query_expand 把概念翻成 homing
    再走一路关键词召回（该路恒开，无开关）。
    """
    from app.db.database import connect

    c, _, _ = client
    conn = connect()
    try:
        now = "2026-12-02T00:00:00+00:00"
        cur = conn.execute(
            "INSERT INTO manual (name, path, size, file_mtime, status, progress, pages, updated_at, brand)"
            " VALUES ('ACSPL', 'C:/tmp/acsapl.pdf', 1, 1, 'ready', 100, 80, ?, 'ACS')", (now,),
        )
        mid = cur.lastrowid
        rows = [
            ("2.2 Predefined Homing Methods",
             "Table 4-2. Homing Methods\n1 Homing Method 1: Homing on the negative limit switch\n"
             "2 Homing Method 2: Homing on the positive limit switch and index pulse", 31),
            ("2.3 Gain Tuning", "The position loop gain KP is tuned by the autotuning routine.", 40),
        ]
        for seq, (title, body, page) in enumerate(rows):
            cur = conn.execute(
                "INSERT INTO chunk (source_type, manual_id, seq, title_path, page, content,"
                " content_hash, model_id, dim, status, indexed_at)"
                " VALUES ('manual', ?, ?, ?, ?, ?, ?, 'test', 0, 'ready', ?)",
                (mid, seq, title, page, body, f"h{seq}", now),
            )
            conn.execute("INSERT INTO chunk_fts (tokens, chunk_id) VALUES (?, ?)",
                         (f"{title}\n{body}", cur.lastrowid))
        conn.commit()

        kw = {"top_k": 8, "min_similarity": 0,
              "rerank": {"enabled": False, "model_path": "", "top_n": 30, "keep": 5}}
        hit = rag_service.retrieve(conn, "ACS中的回零方式", {"mode": "brand", "brands": ["ACS"]}, **kw)
        contents = [ch["content"] for ch in hit["chunks"]]
        assert any("Homing Method" in x for x in contents), "中文「回零方式」应命中英文 Homing Methods"
    finally:
        conn.close()
        query_expand.clear_cache()


def test_parallel_prefetch_matches_serial(client, monkeypatch):
    """并行预取与串行必须给出同样的结果（并行只是为了省那 2~4s 等待，不是换算法）。

    真实链路传 conn_factory 时，术语表未命中会走 `_expand_and_catalog_parallel`；
    评测脚本/单测传单连接走串行。两条路若分叉，评测集就失去了对线上行为的代表性。
    """
    from app.db.database import connect  # noqa: F401 —— 复用 conftest 已配置的临时库
    from app.db import database

    # 用假 LLM：扩展与选章节都可控，避免真的联网、也让等待可以人为拉长验证重叠
    monkeypatch.setattr(query_expand, "llm_terms", lambda c, t: ["homing", "HOMEDEF"])
    monkeypatch.setattr(catalog, "_ask_llm", lambda c, t: ["A1"])

    conn = connect()
    try:
        manual_id = conn.execute(
            "INSERT INTO manual (path, name, brand, status, updated_at)"
            " VALUES ('/tmp/par.pdf', 'ACS Manual', 'ACS', 'ready', '2026-01-01T00:00:00Z')"
        ).lastrowid
        rows = [
            ("2.2 Predefined Homing Methods",
             "Table 4-2. Homing Methods\n1 Homing Method 1: Homing on the negative limit switch", 31),
            ("2.3 Gain Tuning", "The position loop gain KP is tuned by the autotuning routine.", 40),
        ]
        now = "2026-01-01T00:00:00Z"
        for seq, (title, body, page) in enumerate(rows):
            cur = conn.execute(
                "INSERT INTO chunk (source_type, manual_id, seq, title_path, page, content,"
                " content_hash, model_id, dim, status, indexed_at)"
                " VALUES ('manual', ?, ?, ?, ?, ?, ?, 'test', 0, 'ready', ?)",
                (manual_id, seq, title, page, body, f"h{seq}", now),
            )
            conn.execute("INSERT INTO chunk_fts (tokens, chunk_id) VALUES (?, ?)",
                         (f"{title}\n{body}", cur.lastrowid))
        # 凑够 MIN_ENTRIES，否则 catalog 直接判「无章节结构」
        for i in range(12):
            cur = conn.execute(
                "INSERT INTO chunk (source_type, manual_id, seq, title_path, page, content,"
                " content_hash, model_id, dim, status, indexed_at)"
                " VALUES ('manual', ?, ?, ?, ?, ?, ?, 'test', 0, 'ready', ?)",
                (manual_id, 10 + i, f"3.{i + 1} Filler Section {i}", 50 + i,
                 f"filler body {i}", f"f{i}", now),
            )
            conn.execute("INSERT INTO chunk_fts (tokens, chunk_id) VALUES (?, ?)",
                         (f"3.{i + 1} Filler Section {i}\nfiller body {i}", cur.lastrowid))
        conn.commit()

        kw = dict(top_k=4, min_similarity=0, rerank={"enabled": False})

        def ids_of(res):
            return [c["id"] for c in res["chunks"]]

        catalog.clear_cache()
        query_expand.clear_cache()
        serial = rag_service.retrieve(conn, "位置触发怎么配置", {"mode": "all"}, **kw)

        catalog.clear_cache()
        query_expand.clear_cache()
        parallel = rag_service.retrieve(
            conn, "位置触发怎么配置", {"mode": "all"}, conn_factory=database.connect, **kw)

        assert ids_of(serial) == ids_of(parallel), "并行与串行的命中集合必须一致"
        assert serial["expanded"] == parallel["expanded"]
        assert [s["title"] for s in serial["catalog"]] == \
               [s["title"] for s in parallel["catalog"]]
    finally:
        conn.close()
        catalog.clear_cache()
        query_expand.clear_cache()


def test_command_channel_prefers_entry_over_toc(client):
    """命令名精确匹配：词条块要压过「只有标题」的目录块。"""
    from app.db.database import connect

    monkeypatch_free = connect()
    try:
        now = "2026-11-29T00:00:00+00:00"
        cur = monkeypatch_free.execute(
            "INSERT INTO manual (name, path, size, file_mtime, status, progress, pages, updated_at)"
            " VALUES ('REF', 'C:/tmp/ref.pdf', 1, 1, 'ready', 100, 10, ?)", (now,),
        )
        mid = cur.lastrowid
        rows = [
            ("3.8.46 RSNAP", "3.8.46 RSNAP", 21),                       # 目录空块
            ("3.8.46 RSNAP", "3.8.46 RSNAP\nDescription\nRSNAP is a real array, one element per axis.", 436),
        ]
        for seq, (title, body, page) in enumerate(rows):
            cur = monkeypatch_free.execute(
                "INSERT INTO chunk (source_type, manual_id, seq, title_path, page, content,"
                " content_hash, model_id, dim, status, indexed_at)"
                " VALUES ('manual', ?, ?, ?, ?, ?, ?, 'test', 0, 'ready', ?)",
                (mid, seq, title, page, body, f"h{seq}", now),
            )
            cid = cur.lastrowid
            monkeypatch_free.execute(
                "INSERT INTO chunk_fts (tokens, chunk_id) VALUES (?, ?)",
                (body, cid),
            )
        monkeypatch_free.commit()

        result = rag_service.retrieve(
            monkeypatch_free, "RSNAP 是什么", {"mode": "all"},
            top_k=8, min_similarity=0, rerank={"enabled": False, "model_path": "", "top_n": 30, "keep": 5},
        )
        contents = [c["content"] for c in result["chunks"]]
        assert any("real array" in c for c in contents), "词条正文应被检索到"
        assert not any(c.strip() == "3.8.46 RSNAP" for c in contents), "目录空块应被剔除"
        assert "real array" in contents[0], "词条块应排在第一位"
    finally:
        monkeypatch_free.close()


# ---- 2026-11-29：跨产品覆盖（同一概念在不同手册叫法不同） -------------------------

def _chunk(cid, manual_id, score, text, page=1, note=None):
    return {"id": cid, "manual_id": manual_id, "note_path": note, "content": text,
            "rerank_score": score, "title_path": "", "page": page,
            "source_type": "manual" if manual_id else "note", "note_title": ""}


def test_coverage_pulls_in_other_products_and_gates_noise():
    """名额先保证每本手册 1 条，但「只沾到边」和「不含关键词」的块要被挡住。"""
    ranked = [
        _chunk(1, 4, 0.95, "JOG command: JOG axis_list"),
        _chunk(2, 4, 0.90, "JOG syntax"),
        _chunk(3, 4, 0.85, "JOG example"),
        _chunk(4, 4, 0.80, "more JOG"),
        _chunk(5, 7, 0.75, "J\nDefinition\nJog Command\nType\nCommand\nSyntax J"),
        _chunk(6, 6, 0.30, "jogging related", page=9),   # 分数太低：不保底
        _chunk(7, 5, 0.70, "0 to 3", page=9),            # 不含 jog：词闸挡掉
    ]
    out = rag_service._select_with_coverage(ranked, 5, "jog")
    ids = [c["id"] for c in out]

    assert 5 in ids, "另一本手册里叫 J 的 jog 词条必须进榜"
    assert 7 not in ids, "不含关键词的参数碎片不能为了覆盖而进榜"
    assert 6 not in ids, "分数过低的文档不保底"
    assert sum(1 for c in out if c["manual_id"] == 4) <= rag_service.DOC_CAP


def test_coverage_without_command_term_keeps_score_order():
    """纯中文问题没有命令名，词闸不生效，按分数取（不强行覆盖）。"""
    ranked = [_chunk(1, 4, 0.9, "报错处理"), _chunk(2, 4, 0.8, "报错处理二"),
              _chunk(3, 7, 0.1, "无关")]
    out = rag_service._select_with_coverage(ranked, 2, "驱动器报错怎么办")
    assert [c["id"] for c in out] == [1, 2]


def test_coverage_fill_prefers_entry_title_over_chapter_listing():
    """补位时「标题里写着命令名」的词条块，要压过分数更高的整章变量清单块。

    实测场景：查 `RSNAP`，`3.8.46 RSNAP`（205 字定义）与 `3. ACSPL+ Variables`
    （整章变量表，顺带含 RSNAP）同时入池，清单正文更长、分数更高，补位时把名额占走。
    """
    ranked = [
        _chunk(1, 4, 0.90, "n the system RPOSCOMP RSNAP PPOS"),   # 章节清单（高分）
        _chunk(2, 7, 0.85, "RSNAP 也出现在高创手册的说明里"),
        _chunk(3, 4, 0.74, "3. ACSPL+ Variables RPOS RSNAP PPOS"),  # 章节清单
        _chunk(4, 4, 0.70, "3.8.46 RSNAP Description RSNAP is a real array"),  # 词条本体
    ]
    ranked[0]["title_path"] = "3. ACSPL+ Variables"
    ranked[2]["title_path"] = "3. ACSPL+ Variables"
    ranked[3]["title_path"] = "3.8.46 RSNAP"

    ids = [c["id"] for c in rag_service._select_with_coverage(ranked, 3, "RSNAP 是什么")]
    assert 4 in ids, "标题命中命令名的词条块应优先补位"
    assert 3 not in ids, "同分数的章节清单块应让位给词条本体"


def test_elliptical_followup_inherits_previous_topic(client):
    """「jog」→「详细介绍下acs的」：省略句要沿用上一轮主题，否则检索会退化成讲品牌介绍。"""
    from app.db.database import connect

    assert rag_service._is_topicless("详细介绍下acs的")
    assert rag_service._is_topicless("继续说")
    assert not rag_service._is_topicless("jog")
    assert not rag_service._is_topicless("介绍下高创的mfbdir")

    conn = connect()
    try:
        now = "2026-11-30T00:00:00+00:00"
        mid = conn.execute(
            "INSERT INTO manual (name, path, size, file_mtime, status, progress, pages, updated_at, brand)"
            " VALUES ('ACSPL+ 手册', 'C:/tmp/acspl.pdf', 1, 1, 'ready', 100, 500, ?, 'ACS')", (now,),
        ).lastrowid
        rows = [
            ("1. 手册介绍", "本手册介绍 ACS 控制器的界面、历史记录功能与安装说明。", 3),
            ("3.17 Jog Methods", "Table 3-22. Jog Methods\nJog  Initiates a single-axis jog motion.", 160),
        ]
        ids = {}
        for seq, (title, body, page) in enumerate(rows):
            cid = conn.execute(
                "INSERT INTO chunk (source_type, manual_id, seq, title_path, page, content,"
                " content_hash, model_id, dim, status, indexed_at)"
                " VALUES ('manual', ?, ?, ?, ?, ?, ?, 'test', 0, 'ready', ?)",
                (mid, seq, title, page, body, f"h{seq}", now),
            ).lastrowid
            conn.execute("INSERT INTO chunk_fts (tokens, chunk_id) VALUES (?, ?)", (body, cid))
            ids[title] = cid
        conn.commit()

        scope = {"mode": "brand", "brands": ["ACS"]}
        kw = dict(top_k=3, rerank={"enabled": False})
        jog_id = ids["3.17 Jog Methods"]
        without = [c["id"] for c in rag_service.retrieve(conn, "详细介绍下acs的", scope, **kw)["chunks"]]
        assert jog_id not in without, "不补主题时，「介绍」类噪声会把上一轮的 JOG 挤出去"

        with_hint = [c["id"] for c in rag_service.retrieve(
            conn, "详细介绍下acs的", scope, history_hint="jog", **kw)["chunks"]]
        assert jog_id in with_hint, "补主题后应命中上一轮的 JOG"
    finally:
        conn.close()


def test_followup_with_qualifier_inherits_topic(client):
    """「peg」→「增量式介绍下」：带限定词的追问也要拼上上一轮主题。

    实测这个句子在英文手册里一个字都匹配不上，FTS 退化成「增量/量式/介绍」的 bigram，
    捞回 EtherCAT 介绍、换相笔记，那轮只拿到 1 条 ASSIGNMARK 例子。
    """
    assert rag_service._needs_history_topic("增量式介绍下")
    assert rag_service._needs_history_topic("详细介绍下acs的")
    assert rag_service._needs_history_topic("再详细点")
    # 带疑问词的是新问题，不是追问
    assert not rag_service._needs_history_topic("高创的换相怎么调")
    assert not rag_service._needs_history_topic("ACS 的状态获取函数怎么写")
    # 直接给命令名的也不算追问
    assert not rag_service._needs_history_topic("PEG_I")
    assert not rag_service._needs_history_topic("jog")

    from app.db.database import connect

    conn = connect()
    try:
        now = "2026-11-30T00:00:00+00:00"
        mid = conn.execute(
            "INSERT INTO manual (name, path, size, file_mtime, status, progress, pages, updated_at, brand)"
            " VALUES ('ACSPL+ 手册', 'C:/tmp/acspl-peg.pdf', 1, 1, 'ready', 100, 900, ?, 'ACS')", (now,),
        ).lastrowid
        rows = [
            ("2.4.5 PEG_I", "2.4.5 PEG_I\nPEG_I defines the interval of an incremental PEG."),
            ("2.4.5 PEG_I", "PEG_I syntax: PEG_I(peg, eng, dist)  Range: -2^31 to 2^31-1."),
            ("9.1 EtherCAT 介绍", "EtherCAT 介绍：增量式编码器与分布式时钟。"),
        ]
        ids = {}
        for seq, (title, body) in enumerate(rows):
            cid = conn.execute(
                "INSERT INTO chunk (source_type, manual_id, seq, title_path, page, content,"
                " content_hash, model_id, dim, status, indexed_at)"
                " VALUES ('manual', ?, ?, ?, 110, ?, ?, 'test', 0, 'ready', ?)",
                (mid, seq, title, body, f"peg{seq}", now),
            ).lastrowid
            conn.execute("INSERT INTO chunk_fts (tokens, chunk_id) VALUES (?, ?)", (body, cid))
            ids.setdefault(title, cid)
        conn.commit()

        # 词条名识别：`peg` 要认到带下划线后缀的 `2.4.5 PEG_I`
        assert rag_service._is_entry_name(conn, "peg")

        ent = ids["2.4.5 PEG_I"]
        chunks = rag_service.retrieve(conn, "增量式介绍下", {"mode": "all"}, top_k=3,
                                      rerank={"enabled": False}, history_hint="peg")["chunks"]
        assert ent in [c["id"] for c in chunks], "追问应带回上一轮主题的词条本体"
    finally:
        conn.close()


def test_concept_entry_ignores_incidental_mention():
    """参数块正文提到 "a JOG Command triggered by…" 不算词条本体。"""
    entry = {"content": "J\nDefinition\nJog Command\nType\nCommand"}
    param = {"content": "JOGSPD2\nDefinition\nJog Speed 2\nDescription\n"
                        "Defines a speed for a JOG command triggered by a digital input."}
    assert rag_service._concept_entry(entry, ["jog"])
    assert not rag_service._concept_entry(param, ["jog"])


def test_ascii_terms_strips_identifier_edges():
    """`__main__` 这类带下划线的标识符要抽成 `main`，否则词闸永远打不中自己。"""
    from app.services import textutil

    assert textutil.ascii_terms("__main__什么意思") == ["main"]
    assert textutil.ascii_terms("jog 指令怎么用") == ["jog"]
    assert textutil.ascii_terms("how to use the VSD command") == ["VSD"]
    assert textutil.ascii_terms("怎么设置轴的参数") == []


def test_term_gate_matches_identifier_with_underscores():
    """含 `__main__` 的块不能被词闸误杀（2026-11-29 回归）。"""
    ranked = [
        _chunk(1, 0, 0.9, "## main 的作用\nif __name__ == '__main__' 表示直接运行。", note="py-入门.md"),
        _chunk(2, 0, 0.8, "现象：张力波动大", note="星河.md"),
    ]
    out = rag_service._select_with_coverage(ranked, 5, "__main__什么意思")
    assert [c["id"] for c in out] == [1]


def test_retrieve_dedupes_identical_content_across_manuals(client):
    """同一份 PDF 重复入库（STX / CASD 副本）时，同一段内容只进一次 prompt。"""
    from app.db.database import connect

    conn = connect()
    try:
        now = "2026-11-29T00:00:00+00:00"
        body = "J\nDefinition\nJog Command\nType\nCommand\nSyntax\nJ speed"
        for mid, name in ((1, "STX"), (2, "CASD")):
            cur = conn.execute(
                "INSERT INTO manual (name, path, size, file_mtime, content_hash, status, progress, pages,"
                " updated_at) VALUES (?, ?, 1, 1, ?, 'ready', 100, 10, ?)",
                (name, f"C:/tmp/{name}.pdf", f"h{mid}", now),
            )
            cid = conn.execute(
                "INSERT INTO chunk (source_type, manual_id, seq, title_path, page, content, content_hash,"
                " model_id, dim, status, indexed_at)"
                " VALUES ('manual', ?, 0, 'J', 310, ?, ?, 'fts-only', 0, 'ready', ?)",
                (cur.lastrowid, body, f"c{mid}", now),
            ).lastrowid
            conn.execute("INSERT INTO chunk_fts (tokens, chunk_id) VALUES (?, ?)",
                         (f"J {body}", cid))
        conn.commit()

        result = rag_service.retrieve(conn, "J command", {"mode": "all"}, top_k=8,
                                      min_similarity=0, rerank={"enabled": False, "model_path": "",
                                                                "top_n": 30, "keep": 8})
        got = [c for c in result["chunks"] if "Jog Command" in c["content"]]
        assert len(got) == 1, "重复入库的同一段内容只应出现一次"
    finally:
        conn.close()


def test_expand_siblings_only_for_entry_titles(client):
    """补块只对词条级标题生效：`2.6.3 MASTER` 要补，`3. ACSPL+ Variables` 不能补。

    章节级标题下挂着几十个互不相关的词条，按 seq 补下一条会补进别的变量
    （实测查 RSNAP 时补出了同章节的无关变量）。
    """
    from app.db.database import connect

    conn = connect()
    try:
        now = "2026-11-29T00:00:00+00:00"
        mid = conn.execute(
            "INSERT INTO manual (name, path, size, file_mtime, content_hash, status, progress, pages,"
            " updated_at) VALUES ('ACSPL', 'C:/tmp/acsp.pdf', 1, 1, 'he', 'ready', 100, 10, ?)",
            (now,),
        ).lastrowid

        def add(seq, title, body):
            return conn.execute(
                "INSERT INTO chunk (source_type, manual_id, seq, title_path, page, content, content_hash,"
                " model_id, dim, status, indexed_at)"
                " VALUES ('manual', ?, ?, ?, 149, ?, ?, 'fts-only', 0, 'ready', ?)",
                (mid, seq, title, body, f"ch{seq}", now),
            ).lastrowid

        entry_desc = add(1, "2.6.3 MASTER", "Description\nMASTER defines master-slave motion")
        entry_syn = add(2, "2.6.3 MASTER", "Syntax\nMASTER axis_MPOS=formula\nArguments\naxis_MPOS")
        chap_a = add(3, "3. ACSPL+ Variables", "RSNAP is a real array.")
        chap_b = add(4, "3. ACSPL+ Variables", "VSD is an integer variable, unrelated.")
        conn.commit()

        rows = conn.execute(
            "SELECT id, note_path, title_path, content, source_type, manual_id, page FROM chunk"
            " WHERE id IN (?, ?)", (entry_desc, chap_a),
        ).fetchall()
        out = rag_service._expand_siblings(conn, [dict(r) for r in rows], max_extra=2)
        ids = [c["id"] for c in out]

        assert entry_syn in ids, "词条级标题要补上 Syntax/Arguments 那一块"
        assert chap_b not in ids, "章节级标题不能补，否则会补进无关词条"
        assert ids.index(entry_syn) == ids.index(entry_desc) + 1, "补块要紧跟在词条块后面"
    finally:
        conn.close()


def test_expand_siblings_includes_table_with_other_title(client):
    """取值表被解析成另一个标题时，也要按 seq + 同页补进来（MFBDIR 实测，2026-11-30）。

    背景：MFBDIR 定义块 279 字，0-15 取值表是下一块，但标题被解析成
    `1.0.6 / Drive status`——按 title_path 找兄弟永远找不到，短查询就只能答
    "本页未给出取值范围"。兜底补块必须只认「像表格的相邻块」，不能把相邻词条拖进来。
    """
    from app.db.database import connect

    conn = connect()
    try:
        now = "2026-11-30T00:00:00+00:00"
        mid = conn.execute(
            "INSERT INTO manual (name, path, size, file_mtime, content_hash, status, progress, pages,"
            " updated_at) VALUES ('STX', 'C:/tmp/stx.pdf', 1, 1, 'hs', 'ready', 100, 400, ?)",
            (now,),
        ).lastrowid

        def add(seq, title, body, page=379):
            return conn.execute(
                "INSERT INTO chunk (source_type, manual_id, seq, title_path, page, content, content_hash,"
                " model_id, dim, status, indexed_at)"
                " VALUES ('manual', ?, ?, ?, ?, ?, ?, 'fts-only', 0, 'ready', ?)",
                (mid, seq, title, page, body, f"st{seq}", now),
            ).lastrowid

        entry = add(1, "MFBDIR", "MFBDIR\nDefinition\nMotor and Feedback Direction\nType\nVariable (R/W)")
        table = add(2, "1.0.6 / Drive status",
                    "Drive status\nDisabled\nRange\nMFBDIR\nSwap\nU-V\nSwap\nHalls\nDecoding\nInvert\nIndex\n"
                    "0\nNo\nNo\nNo\nNo\n1\nYes\nNo\nNo\nNo")
        prose = add(3, "3. ACSPL+ Variables", "RSNAP is a real array of integers used by the controller.")
        conn.commit()

        rows = conn.execute(
            "SELECT id, note_path, title_path, content, source_type, manual_id, page FROM chunk WHERE id=?",
            (entry,),
        ).fetchall()
        out = rag_service._expand_siblings(conn, [dict(r) for r in rows], max_extra=2)
        ids = [c["id"] for c in out]

        assert table in ids, "同页的取值表（标题不同）必须补进来"
        assert prose not in ids, "成句的相邻词条不能补（只补像表格的块）"
        # 补进来的块要沿用同一本手册（真实链路里还会继承 manual_name，供引用与分组使用）
        assert out[1]["manual_id"] == mid
    finally:
        conn.close()


def test_acs_is_not_a_focus_term():
    """`ACS` 是手册里到处都有的产品名，不能留在检索焦点里（会顶出 PDOEXT 那类沾边块）。"""
    from app.services import textutil

    assert textutil.ascii_terms("ACS中的master") == ["master"]
    assert textutil.ascii_terms("ACSPL+ 手册里的 JOG") == ["JOG"]


def test_lowercase_command_name_resolved_from_entry_titles(client):
    """小写输入的指令名也要走命令通道：按「标题末段是否为词条名」确认，不靠全大写。

    回归 2026-11-29 用户反馈：问「ACS中的master」只返回第 691 页 PDOEXT
    （"may be used with ACS DS402 products"），答成 DS402 主站概念；
    而同问题只打 `master` 时能正常命中 2.6.3 MASTER 运动指令。
    """
    from app.db.database import connect
    from app.services import textutil

    conn = connect()
    try:
        now = "2026-11-29T00:00:00+00:00"
        mid = conn.execute(
            "INSERT INTO manual (name, path, size, file_mtime, content_hash, status, progress, pages,"
            " updated_at) VALUES ('ACSPL', 'C:/tmp/acsp.pdf', 1, 1, 'hx', 'ready', 100, 10, ?)",
            (now,),
        ).lastrowid
        rows = (
            ("2.6.3 MASTER", "2.6.3 MASTER\nDescription\nMASTER defines master-slave motion"),
            ("2.6.3 MASTER", "MASTER axis_MPOS=formula\nArguments\naxis MPOS"),
            ("4.5.32 PDOEXT", "The PDOEXT command may be used with ACS DS402 products."),
        )
        for i, (title, body) in enumerate(rows):
            cid = conn.execute(
                "INSERT INTO chunk (source_type, manual_id, seq, title_path, page, content, content_hash,"
                " model_id, dim, status, indexed_at)"
                " VALUES ('manual', ?, ?, ?, 149, ?, ?, 'fts-only', 0, 'ready', ?)",
                (mid, i, title, body, f"cm{i}", now),
            ).lastrowid
            conn.execute("INSERT INTO chunk_fts (tokens, chunk_id) VALUES (?, ?)",
                         (textutil.bigram_tokens(body), cid))
        conn.commit()

        assert rag_service._is_entry_name(conn, "master")
        assert not rag_service._is_entry_name(conn, "pdoext"), "只有 1 条词条标题不算，避免误认"
        assert rag_service._resolve_command_terms(conn, "ACS中的master") == ["master"]
        assert rag_service._focus_query("ACS中的master", conn) == "master"
    finally:
        conn.close()


# ---- 来源分层与权威基准（A/B，2026-12-15 融合 Wiki 口径） ---------------------

def test_is_technical_question_rules(client):
    """技术类判定：资料含手册块 / 问句含品牌 / 命令名 / 技术词 → True；日常问答 → False。"""
    note_chunk = {"id": 1, "source_type": "note", "note_path": "星河纸业-复卷机.md"}
    manual_chunk = {"id": 2, "source_type": "manual", "manual_id": 3,
                    "manual_name": "ACSPL", "page": 10}
    # 资料含手册块 → 技术类（即使问句本身没有技术词）
    assert rag_service._is_technical_question("这个怎么弄", [manual_chunk])
    # 纯笔记资料 + 日常问句 → 非技术类
    assert not rag_service._is_technical_question("安图生物 有哪些记录", [note_chunk])
    # 问句含品牌 / 命令名 / 技术词 → 技术类
    assert rag_service._is_technical_question("ACS 回零方式", [note_chunk])
    assert rag_service._is_technical_question("PE_G 是什么", [note_chunk])
    assert rag_service._is_technical_question("张力波动怎么调参数", [note_chunk])
    # 无资料时：普通闲聊仍非技术类
    assert not rag_service._is_technical_question("今天天气怎么样", [])


def test_instruction_prompt_six_sections(client):
    """指令/参数类问题固定六段式：新增「使用案例」与「相关指令与参考」两节。"""
    manual_chunk = {
        "id": 2, "source_type": "manual", "manual_id": 3, "manual_name": "ACSPL",
        "page": 10, "title_path": "2.6.3 MASTER", "content": "MASTER defines motion",
    }
    system = rag_service._build_prompt("MFBDIR 指令怎么用", [manual_chunk])[0]["content"]
    for heading in ("作用", "语法与取值", "示例", "使用案例", "相关指令与参考", "注意事项"):
        assert heading in system
    # 使用案例：只能来自资料，没有就明确写未提供；不得用常识编造
    assert "只根据本次资料整理实际用法" in system
    assert "资料未提供使用案例" in system
    # 相关指令与参考：简单列举 + 手册出处，不展开语法/参数/示例
    assert "手册名与页码/章节" in system
    assert "资料未提供相关指令与参考" in system
    assert "不再展开它们的语法、参数、示例或使用案例" in system
    # 六段式不受 2h「最多 5 节」限制
    assert "2d 指令类问题的固定六段不受此限" in system
    assert "六段式" in system


def test_build_prompt_tech_suffix(client):
    """技术类问题：system 追加来源分层与权威基准规则；非技术类不追加。"""
    manual_chunk = {
        "id": 2, "source_type": "manual", "manual_id": 3, "manual_name": "ACSPL",
        "page": 10, "title_path": "2.6.3 MASTER", "content": "MASTER defines motion",
    }
    note_chunk = {"id": 1, "source_type": "note", "note_path": "星河纸业-复卷机.md",
                  "title_path": "复卷机", "content": "张力波动大"}
    tech = rag_service._build_prompt("MASTER 指令怎么用", [manual_chunk, note_chunk])
    sys_tech = tech[0]["content"]
    assert "来源分层" in sys_tech and "权威基准" in sys_tech
    assert "手册原文" in sys_tech and "理论推导" in sys_tech and "我的猜测" in sys_tech
    assert "禁止编造" in sys_tech  # 原规则保留
    user_tech = tech[-1]["content"]
    # 来源标签：手册标「权威基准」，笔记标「参考，非手册原文」
    assert "来源：手册《ACSPL》 第 10 页（权威基准）" in user_tech
    assert "来源：笔记 星河纸业-复卷机.md（参考，非手册原文）" in user_tech

    daily = rag_service._build_prompt("安图生物 有哪些记录", [note_chunk])
    assert "来源分层" not in daily[0]["content"]
    assert "权威基准" not in daily[0]["content"]
    assert "（参考，非手册原文）" in daily[-1]["content"]  # 标签仍带，供模型识别来源


# ---- 售后笔记总览排序（2026-12-16 需求） ---------------------------------------

def _note_chunk(i, seq, title, content, *, note="易高-玻璃切割.md",
                customer="易高", project="玻璃切割", hit=True):
    return {
        "id": i, "seq": seq, "note_path": note, "title_path": title,
        "content": content, "note_title_hit": hit,
        "customer": customer, "project": project, "source_type": "note",
    }


def test_order_note_chunks_for_listing_config_undated_dates():
    """项目内：配置 → 未标日期旧记录（保持原顺序）→ 日期小节从早到晚；
    笔记开头 `# 标题 + > 售后支持卡片` 占位块不进总览。"""
    chunks = [
        _note_chunk(10, 9, "玻璃切割 / 2026-12-16 新问题标题", "## 2026-12-16 新问题标题\n现象：画圆不圆"),
        _note_chunk(7, 6, "玻璃切割 / 2026-11-28 新问题标题", "## 2026-11-28 新问题标题\n现象：报警88.0"),
        _note_chunk(9, 8, "玻璃切割 / 2026-12-02 新问题标题", "## 2026-12-02 新问题标题\n现象：55.1"),
        _note_chunk(8, 7, "玻璃切割 / 2026-12-01 新问题标题", "## 2026-12-01 新问题标题\n现象：A3"),
        _note_chunk(3, 2, "玻璃切割 / 配置", "## 配置\n- 松下总线\n- AKM100定制电机"),
        _note_chunk(2, 1, "玻璃切割 / 现象", "## 现象\n驱动器报警88.0"),
        _note_chunk(1, 0, "玻璃切割", "# 玻璃切割\n\n> 售后支持卡片 |"),
        _note_chunk(4, 3, "玻璃切割 / 排查步骤", "## 排查步骤\n- 检查供电"),
        _note_chunk(5, 4, "玻璃切割 / 注意：", "## 注意："),
        _note_chunk(6, 5, "玻璃切割 / 后续：", "## 后续：\n无"),
    ]
    got = rag_service.order_note_chunks_for_listing(None, chunks)
    assert [c["id"] for c in got] == [3, 2, 4, 5, 6, 7, 8, 9, 10]


def test_order_note_chunks_for_listing_projects_sorted_by_customer_project():
    """多个项目按（客户，项目）名称升序分组：半导体 排在 晶圆检测 前。"""
    chunks = [
        _note_chunk(11, 3, "半导体 / 2026-12-07 新问题标题", "D", note="芯晖-半导体.md", customer="芯晖", project="半导体"),
        _note_chunk(12, 2, "半导体 / 配置", "C", note="芯晖-半导体.md", customer="芯晖", project="半导体"),
        _note_chunk(21, 3, "晶圆检测 / 2026-12-16 新问题标题", "D", note="芯晖-晶圆检测.md", customer="芯晖", project="晶圆检测"),
        _note_chunk(22, 1, "晶圆检测 / 配置", "C", note="芯晖-晶圆检测.md", customer="芯晖", project="晶圆检测"),
    ]
    got = rag_service.order_note_chunks_for_listing(None, chunks)
    assert [c["id"] for c in got] == [12, 11, 22, 21]


def test_compose_user_note_overview_format():
    chunks = rag_service.order_note_chunks_for_listing(None, [
        _note_chunk(1, 2, "玻璃切割 / 配置", "## 配置\n- 松下总线"),
        _note_chunk(2, 3, "玻璃切割 / 2026-11-28 新问题标题", "## 2026-11-28 新问题标题\n现象：报警88.0"),
        _note_chunk(3, 4, "玻璃切割 / 2026-12-16 新问题标题", "## 2026-12-16 新问题标题\n现象：画圆不圆"),
    ])
    user = rag_service._compose_user("易高", chunks)
    assert "项目顺序固定为：易高-玻璃切割" in user
    assert "未标日期（旧记录）" in user
    assert "### 未标日期（旧记录）" in user
    assert "三级标题" in user
    assert "日期从早到晚" in user
    msgs = rag_service._build_prompt("易高", chunks)
    assert "售后笔记总览" in msgs[0]["content"]
