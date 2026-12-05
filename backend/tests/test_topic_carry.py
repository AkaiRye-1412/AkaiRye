"""跨轮主题承接测试：省略设备名的追问要接着上一轮的设备检索/联网。

场景（用户实测）：「松下 a6l 编码器报警代码是多少」→「检测编码器位置反了，报警是什么」。
第二轮自己不带设备名，本地捞出 ACS 手册的 #ENC 段落，联网兜底又因为「本地有命中」不触发，
最后答成了别的设备。这里验证三件事：提取得准、只在同一话题上承接、捞错设备时要联网。
"""

import time

import pytest
from fastapi.testclient import TestClient

from app.db import database
from app.main import create_app
from app.services import indexer, rag_service, search_service, topic_carry

Q_PANASONIC = "松下a6l编码器报警代码是多少"
Q_FOLLOWUP = "检测编码器位置反了，报警是什么"


def _acs_chunk() -> dict:
    """本地捞错设备的典型片段：讲的是 ACS 的 #ENC，通篇没有「松下」。

    用笔记形态（chunk_id/manual_id 为空）：测试库没有手册与 chunk 行，
    带外键字段会让引用落库失败，干扰对「接了哪条来源」的断言。
    """
    return {
        "id": None, "source_type": "note", "note_path": "笔记/ACS 编码器报警.md",
        "manual_id": None, "manual_name": "ACS SPiiPlus 用户手册", "manual_brand": "ACS",
        "title_path": "现场处理", "page": None,
        "content": "ENC (Encoder Error)：该故障只在轴使能时检测，控制器会禁用出故障的轴。",
    }


def _panasonic_web() -> list[dict]:
    return [{
        "id": None, "source_type": "web", "note_path": None, "manual_id": None,
        "manual_name": None, "title_path": "", "page": None,
        "content": "松下 A6L 伺服：编码器位置方向接反时报警 Err44.0（绝对式编码器异常保护）。",
        "url": "https://example.com/panasonic-a6l-err44", "site_name": "松下示例站",
        "published": "2026-01-02",
    }]


# ---- 提取 ------------------------------------------------------------------


def test_subject_tokens_picks_vendor_and_model():
    toks = [t.lower() for t in topic_carry.subject_tokens(Q_PANASONIC)]
    assert "松下" in toks and "a6l" in toks


def test_subject_tokens_recognizes_registered_brand():
    toks = [t.upper() for t in topic_carry.subject_tokens("ACS 的 E_TYPE 反馈类型怎么设")]
    assert "ACS" in toks


def test_subject_tokens_ignores_plain_words_and_units():
    # 没有型号/厂商的普通问句不该抽出任何线索（否则每句都会「承接」）
    assert topic_carry.subject_tokens("张力波动大怎么调") == []
    assert topic_carry.subject_tokens("") == []


# ---- 承接判定 ---------------------------------------------------------------


def test_inherit_when_followup_stays_on_topic():
    ctx = f"{Q_PANASONIC}\n知识库中未找到「松下 A6L」编码器报警代码的直接依据……Err44.0……"
    toks = [t.lower() for t in topic_carry.inherit(Q_FOLLOWUP, [Q_PANASONIC], ctx)]
    assert "松下" in toks and "a6l" in toks


def test_no_inherit_when_topic_changed():
    """换了话题的新问题不能硬塞上一轮的设备，否则会搜错、还会白花一次联网钱。"""
    ctx = f"{Q_PANASONIC}\nErr44.0 是绝对式编码器异常保护……"
    assert topic_carry.inherit("张力波动大怎么调", [Q_PANASONIC], ctx) == []


def test_no_inherit_when_question_names_its_own_device():
    ctx = f"{Q_PANASONIC}\nErr44.0……"
    assert topic_carry.inherit("高创 CDHD 报警 24 是什么", [Q_PANASONIC], ctx) == []


def test_inherit_forced_for_elliptical_followup():
    """「详细介绍下」这种一个字话题都没有的追问，靠重叠判不出来，但必须承接设备。"""
    ctx = f"{Q_PANASONIC}\nErr44.0……"
    toks = [t.lower() for t in topic_carry.inherit("详细介绍下", [Q_PANASONIC], ctx, force=True)]
    assert "松下" in toks and "a6l" in toks
    # 不强制时（普通新问题）仍然不承接
    assert topic_carry.inherit("详细介绍下", [Q_PANASONIC], ctx) == []


def test_covers_detects_wrong_device():
    assert topic_carry.covers([_acs_chunk()["content"]], ["松下", "a6l"]) is False
    assert topic_carry.covers(["松下 A6L 手册第 3 章"], ["松下", "a6l"]) is True
    assert topic_carry.covers([], ["松下"]) is False


def test_wrong_device_only_drops_other_branded_chunks():
    """只在片段明确属于别的品牌时才丢；没写品牌的通用笔记要留下（可能讲的是通用做法）。"""
    assert topic_carry.wrong_device("手册《ACS SPiiPlus 用户手册》 第 88 页 ENC 报警", ["松下"]) is True
    assert topic_carry.wrong_device("编码器 A/B 相接反时先量 A+/A− 是否成对", ["松下"]) is False
    assert topic_carry.wrong_device("手册《ACS SPiiPlus 用户手册》", ["ACS", "a6l"]) is False


def test_build_query_prefixes_subject_once():
    q = topic_carry.build_query(Q_FOLLOWUP, ["松下", "a6l"])
    assert q.startswith("松下 a6l") and Q_FOLLOWUP in q
    # 已经含线索（省略式追问拼过上一轮）时不重复拼
    base = f"{Q_PANASONIC} {Q_FOLLOWUP}"
    assert topic_carry.build_query(Q_FOLLOWUP, ["松下", "a6l"], base) == base[:80]


# ---- 问答接线 ---------------------------------------------------------------


@pytest.fixture()
def client(monkeypatch):
    c = TestClient(create_app())
    c.__enter__()
    monkeypatch.setattr(indexer, "_embed_texts", lambda conn, texts: None)
    yield c
    c.__exit__(None, None, None)


def _wait_done(c, message_id: int, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        msg = c.get(f"/api/rag/messages/{message_id}").json()
        if msg["content"]:
            return msg
        time.sleep(0.05)
    raise AssertionError("回答未在超时时间内落库")


def test_followup_searches_inherited_device_and_drops_wrong_local(client, monkeypatch):
    client.put("/api/config", json={"search": {"enabled": True, "api_key": "k"}})
    queries: list[str] = []
    prompts: list[str] = []

    def fake_retrieve(conn, question, scope, **kw):
        # 第一轮（松下）刻意不命中，第二轮捞回 ACS 的段落 —— 就是出问题的那个形态
        chunks = [] if "松下" in question else [_acs_chunk()]
        return {"chunks": chunks, "vector_used": False, "reranked": False, "search_q": question}

    def fake_search(conn, query, count=None, api_key=None):
        queries.append(query)
        return _panasonic_web() if "松下" in query else []

    def fake_llm(conn, messages):
        prompts.append(messages[-1]["content"])
        yield "承接上文（松下 A6L）：编码器位置接反对应 Err44.0 [1]。"

    monkeypatch.setattr(rag_service, "retrieve", fake_retrieve)
    monkeypatch.setattr(search_service, "search", fake_search)
    monkeypatch.setattr(rag_service, "_llm_stream", fake_llm)

    s = client.post("/api/rag/sessions", json={}).json()
    first = client.post("/api/rag/ask", json={
        "session_id": s["id"], "question": Q_PANASONIC, "scope": {"mode": "all"},
    }).json()
    _wait_done(client, first["message_id"])

    second = client.post("/api/rag/ask", json={
        "session_id": s["id"], "question": Q_FOLLOWUP, "scope": {"mode": "all"},
    }).json()
    msg = _wait_done(client, second["message_id"])

    # 联网查询带上了上一轮的设备（否则搜回来还是泛结果）
    assert any("松下" in q and "a6l" in q.lower() for q in queries)
    # 跑题的本地片段被丢掉，prompt 里只剩网络来源，并声明了承接的设备
    assert "ENC (Encoder Error)" not in prompts[-1]
    assert "来源：网络 · 松下示例站" in prompts[-1]
    assert "本轮承接上一轮讨论的设备" in prompts[-1]
    # 引用只剩网页一条，seq 从 1 开始（本地被丢，不能留空号）
    cits = msg["citations"]
    assert len(cits) == 1
    assert cits[0]["source_type"] == "web" and cits[0]["seq"] == 1


def test_no_search_when_local_covers_inherited_device(client, monkeypatch):
    client.put("/api/config", json={"search": {"enabled": True, "api_key": "k"}})
    queries: list[str] = []

    # 库里确实有松下手册（库级判定「这台设备有没有资料」要求它存在，
    # 否则「片段顺带提到松下」会被当成别的品牌拿它举例）
    conn = database.connect()
    try:
        conn.execute(
            "INSERT INTO manual (path, name, brand, status, updated_at) VALUES (?,?,?,?,?)",
            ("D:/manuals/松下A6L.pdf", "松下 A6L 伺服驱动器手册", "松下", "ready",
             "2026-12-05T00:00:00+00:00"),
        )
        conn.commit()
    finally:
        conn.close()

    def fake_retrieve(conn, question, scope, **kw):
        chunk = dict(_acs_chunk(), content="松下 A6L 编码器报警：Err44.0 绝对式编码器异常保护。")
        return {"chunks": [chunk], "vector_used": False, "reranked": False, "search_q": question}

    monkeypatch.setattr(rag_service, "retrieve", fake_retrieve)
    monkeypatch.setattr(search_service, "search", lambda conn, q, **k: queries.append(q) or [])
    monkeypatch.setattr(rag_service, "_llm_stream", lambda conn, m: iter(["见 [1]。"]))

    s = client.post("/api/rag/sessions", json={}).json()
    first = client.post("/api/rag/ask", json={
        "session_id": s["id"], "question": Q_PANASONIC, "scope": {"mode": "all"},
    }).json()
    _wait_done(client, first["message_id"])
    second = client.post("/api/rag/ask", json={
        "session_id": s["id"], "question": Q_FOLLOWUP, "scope": {"mode": "all"},
    }).json()
    _wait_done(client, second["message_id"])

    assert queries == []          # 本地片段已经提到松下 → 一次都不联网
