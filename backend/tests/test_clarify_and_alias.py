"""无实词问句反问 + 笔记表头同义词（2026-12-09）。

两个都是「问题侧」的修法，不动索引：
- 「什么问题」「问题描述」这类问句没有可检索的实词，本地必然 0 命中。旧行为是拿去联网，
  拿回词典释义/问答平台，模型再照着网页答一遍——用户以为资料里没有，其实是问题没说完。
- 用户照着自己的表头问「问题描述 / 解决方法」，笔记里的小节却叫「现象 / 排查步骤」。
"""

import time

import pytest
from fastapi.testclient import TestClient

from app.db import database
from app.main import create_app
from app.services import rag_service, search_service


def _wait_done(client: TestClient, message_id: int, limit: float = 5.0) -> dict:
    deadline = time.time() + limit
    while time.time() < deadline:
        msg = client.get(f"/api/rag/messages/{message_id}").json()
        if msg.get("content"):
            return msg
        time.sleep(0.05)
    raise AssertionError(f"回答未在 {limit}s 内落库")


@pytest.fixture()
def client():
    with TestClient(create_app()) as c:
        yield c


# ---- 无实词判定 --------------------------------------------------------------


@pytest.mark.parametrize("q", [
    "什么问题", "问题描述", "有什么问题", "什么样的问题", "现象", "ACS 什么问题", "怎么调",
])
def test_no_content_words_true(q):
    assert rag_service._no_content_words(q) is True


@pytest.mark.parametrize("q", [
    "回零", "E_TYPE 是什么", "松下a6l编码器报警代码是多少", "2.6.3 MASTER 的语法",
    "聚康 点胶机 有什么问题", "问题描述：抖动", "3314 报警",
])
def test_no_content_words_false(q):
    assert rag_service._no_content_words(q) is False


# ---- 表头同义词 --------------------------------------------------------------


@pytest.mark.parametrize("q,expect", [
    ("问题描述", "现象"),
    ("易高 问题描述", "现象"),
    ("解决方法", "处理 排查步骤"),
    ("排查过程", "排查步骤"),
    ("回零方式", ""),
])
def test_header_alias(q, expect):
    assert rag_service._header_alias(q) == expect


# ---- 反问而不联网 ------------------------------------------------------------


def test_ask_without_content_words_does_not_search(client, monkeypatch):
    client.put("/api/config", json={"search": {"enabled": True, "api_key": "k"}})
    queries: list[str] = []
    prompts: list[str] = []

    monkeypatch.setattr(rag_service, "retrieve",
                        lambda conn, q, scope, **kw: {"chunks": [], "vector_used": False,
                                                     "reranked": False, "search_q": q})
    monkeypatch.setattr(search_service, "search",
                        lambda conn, q, **k: queries.append(q) or [])

    def fake_stream(conn, messages):
        prompts.append(messages[-1]["content"])
        return iter(["您想了解哪家客户的售后记录，或哪台设备的哪个现象？"])

    monkeypatch.setattr(rag_service, "_llm_stream", fake_stream)

    s = client.post("/api/rag/sessions", json={}).json()
    r = client.post("/api/rag/ask", json={
        "session_id": s["id"], "question": "什么问题", "scope": {"mode": "all"},
    }).json()
    _wait_done(client, r["message_id"])

    assert queries == []                       # 一次都不联网
    assert "反问" in prompts[-1]               # 指令要求反问，而不是答「未找到」
    assert "不要" in prompts[-1] and "知识库中未找到相关依据" in prompts[-1]


def test_ask_with_content_words_still_searches(client, monkeypatch):
    """有实词的问句不能被反问逻辑吞掉：库外问题照旧联网。"""
    client.put("/api/config", json={"search": {"enabled": True, "api_key": "k"}})
    queries: list[str] = []

    monkeypatch.setattr(rag_service, "retrieve",
                        lambda conn, q, scope, **kw: {"chunks": [], "vector_used": False,
                                                     "reranked": False, "search_q": q})
    monkeypatch.setattr(search_service, "search",
                        lambda conn, q, **k: queries.append(q) or [])
    monkeypatch.setattr(rag_service, "_llm_stream",
                        lambda conn, m: iter(["没找到。"]))

    s = client.post("/api/rag/sessions", json={}).json()
    r = client.post("/api/rag/ask", json={
        "session_id": s["id"], "question": "郑州美食推荐", "scope": {"mode": "all"},
    }).json()
    _wait_done(client, r["message_id"])

    assert queries, "库外问题仍然要联网"
