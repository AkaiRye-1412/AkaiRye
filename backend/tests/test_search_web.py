"""联网兜底（博查）测试：配置脱敏 / 结果归一 / 失败静默 / 只在本地零命中时触发。

不触网：`search_service._bocha` 全部打桩，只验证我们自己的契约与接线。
"""

import time

import pytest
from fastapi.testclient import TestClient

from app.db import database
from app.main import create_app
from app.services import config_service, indexer, query_expand, rag_service, search_service


def _wait_done(c, message_id: int, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        msg = c.get(f"/api/rag/messages/{message_id}").json()
        if msg["content"]:
            return msg
        time.sleep(0.05)
    raise AssertionError("回答未在超时时间内落库")


def _bocha_row(**kw) -> dict:
    return {
        "name": "ACS 控制器报警说明",
        "url": "https://example.com/acs-alarm",
        "siteName": "示例站",
        "summary": "示例站给出的摘要正文，用于测试是否被正确截断与进 prompt。",
        "snippet": "短摘要",
        "datePublished": "2026-01-02T00:00:00+08:00",
        **kw,
    }


@pytest.fixture()
def client(monkeypatch):
    """空库（无笔记）+ 强制 FTS-only：向量 KNN 恒有最近邻，测不出「零命中」。"""
    c = TestClient(create_app())
    c.__enter__()
    monkeypatch.setattr(indexer, "_embed_texts", lambda conn, texts: None)
    yield c
    c.__exit__(None, None, None)


def _conn():
    conn = database.connect()
    return conn


# ---- 配置 ------------------------------------------------------------------


def test_search_key_is_masked_and_kept_on_blank(client):
    r = client.put("/api/config", json={"search": {"enabled": True, "api_key": "sk-test-123", "count": 5}})
    assert "search" in r.json()["saved"]

    cfg = client.get("/api/config").json()["search"]
    assert cfg["api_key_set"] is True and cfg["api_key_masked"] == "******"
    assert "api_key" not in cfg            # 明文永不出后端
    assert cfg["count"] == 5 and cfg["provider"] == "bocha"

    # 前端留空/回传掩码 = 不修改密钥（与 llm 同一套语义）
    client.put("/api/config", json={"search": {"enabled": False, "api_key": ""}})
    client.put("/api/config", json={"search": {"api_key": "******"}})
    conn = _conn()
    try:
        assert config_service.get_raw(conn, "search")["api_key"] == "sk-test-123"
        assert search_service.search_params(conn)["enabled"] is False
    finally:
        conn.close()


def test_status_endpoint_reports_ready(client):
    assert client.get("/api/search/status").json()["ready"] is False
    client.put("/api/config", json={"search": {"enabled": True, "api_key": "sk-test-123"}})
    s = client.get("/api/search/status").json()
    assert s["ready"] is True and s["enabled"] is True and s["api_key_set"] is True


# ---- 搜索服务 ---------------------------------------------------------------


def test_disabled_search_never_calls_upstream(client, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("开关关闭时不该发出请求")

    monkeypatch.setattr(search_service, "_bocha", boom)
    client.put("/api/config", json={"search": {"enabled": False, "api_key": "sk-test-123"}})
    conn = _conn()
    try:
        assert search_service.search(conn, "任意问题") == []
    finally:
        conn.close()


def test_search_normalizes_rows_to_chunks(client, monkeypatch):
    long_text = "摘要正文" * 100          # 400 字，超过 200 字下限
    monkeypatch.setattr(search_service, "_bocha", lambda *a, **k: [_bocha_row(summary=long_text)])
    client.put("/api/config", json={"search": {"enabled": True, "api_key": "k", "max_chars": 200}})
    conn = _conn()
    try:
        rows = search_service.search(conn, "ACS 报警")
    finally:
        conn.close()
    assert len(rows) == 1
    c = rows[0]
    assert c["source_type"] == "web"
    assert len(c["content"]) == 200               # 按 max_chars 截断
    assert c["site_name"] == "示例站"
    assert c["url"] == "https://example.com/acs-alarm"
    assert c["published"] == "2026-01-02"
    assert c["title_path"] == "" and c["manual_id"] is None


def test_blocked_sites_are_dropped(client, monkeypatch):
    """文档分享站只有试读片段：按域名后缀过滤，别占掉有用的名额。"""
    monkeypatch.setattr(search_service, "_bocha", lambda *a, **k: [
        _bocha_row(url="https://www.docin.com/p-1.html"),
        _bocha_row(url="https://max.book118.com/html/2.htm"),
        _bocha_row(url="https://good.example.com/a"),
    ])
    client.put("/api/config", json={"search": {
        "enabled": True, "api_key": "k", "block_sites": "docin.com, book118.com",
    }})
    conn = _conn()
    try:
        rows = search_service.search(conn, "q")
    finally:
        conn.close()
    assert [r["url"] for r in rows] == ["https://good.example.com/a"]


def test_same_site_capped_to_two(client, monkeypatch):
    """同站点的城市分站（changshou.wljfa.com 之类）最多留 2 条，别把名额吃光。"""
    monkeypatch.setattr(search_service, "_bocha", lambda *a, **k: [
        _bocha_row(url="https://wljfa.com/1"),
        _bocha_row(url="https://changshou.wljfa.com/2"),
        _bocha_row(url="https://hefei.wljfa.com/3"),
        _bocha_row(url="https://good.example.com/a"),
    ])
    client.put("/api/config", json={"search": {"enabled": True, "api_key": "k", "block_sites": ""}})
    conn = _conn()
    try:
        rows = search_service.search(conn, "q")
    finally:
        conn.close()
    hosts = [r["url"] for r in rows]
    assert len([u for u in hosts if "wljfa.com" in u]) == 2
    assert "https://good.example.com/a" in hosts


def test_search_failure_is_silent(client, monkeypatch):
    def boom(*a, **k):
        raise search_service.SearchError("HTTP 429：quota exceeded")

    monkeypatch.setattr(search_service, "_bocha", boom)
    client.put("/api/config", json={"search": {"enabled": True, "api_key": "k"}})
    conn = _conn()
    try:
        assert search_service.search(conn, "任意问题") == []   # 兜底失败不能抛到问答链路
    finally:
        conn.close()


def test_probe_reports_first_hit(client, monkeypatch):
    monkeypatch.setattr(search_service, "_bocha", lambda *a, **k: [_bocha_row()])
    r = client.post("/api/search/test", json={"query": "ping", "api_key": "sk-temp"}).json()
    assert r["ok"] is True and r["count"] == 1
    assert r["first"]["site"] == "示例站"
    assert r["elapsed_ms"] >= 0


def test_probe_without_key(client):
    r = client.post("/api/search/test", json={"query": "ping"}).json()
    assert r["ok"] is False and "API Key" in r["error"]


# ---- 问答接线 ---------------------------------------------------------------


def test_web_fallback_used_when_local_empty(client, monkeypatch):
    monkeypatch.setattr(search_service, "_bocha", lambda *a, **k: [_bocha_row()])
    client.put("/api/config", json={"search": {"enabled": True, "api_key": "k"}})

    captured: dict[str, str] = {}

    def fake_llm(conn, messages):
        captured["user"] = messages[-1]["content"]
        yield "据示例站介绍，该现象可能与供电有关 [1]。"

    monkeypatch.setattr(rag_service, "_llm_stream", fake_llm)

    s = client.post("/api/rag/sessions", json={}).json()
    ask = client.post("/api/rag/ask", json={
        "session_id": s["id"], "question": "1950 年的控制器是什么型号", "scope": {"mode": "all"},
    }).json()
    msg = _wait_done(client, ask["message_id"])

    # prompt 里带上了网页正文，并明确标注「网络」
    assert "来源：网络 · 示例站" in captured["user"]
    assert "https://example.com/acs-alarm" in captured["user"]
    # 回答没有被「未找到」短路
    assert "示例站" in msg["content"]

    cits = msg["citations"]
    assert len(cits) == 1
    assert cits[0]["source_type"] == "web"
    assert cits[0]["source_name"] == "示例站"
    assert cits[0]["url"] == "https://example.com/acs-alarm"
    assert cits[0]["seq"] == 1 and cits[0]["chunk_valid"] is True


def test_web_searched_only_when_local_hit_empty(client, monkeypatch):
    called: list[int] = []

    def spy(*a, **k):
        called.append(1)
        return [_bocha_row()]

    monkeypatch.setattr(search_service, "_bocha", spy)
    client.put("/api/config", json={"search": {"enabled": True, "api_key": "k"}})

    local_chunk = {
        "id": 42, "source_type": "note", "note_path": "星河纸业-复卷机.md",
        "manual_id": None, "manual_name": None, "title_path": "现场处理",
        "page": None, "content": "张力波动大，调整 PID 后恢复。",
    }
    monkeypatch.setattr(rag_service, "retrieve", lambda *a, **k: {
        "chunks": [local_chunk], "vector_used": False, "reranked": False, "search_q": "张力",
    })
    monkeypatch.setattr(rag_service, "_llm_stream", lambda conn, m: iter(["见 [1]。"]))

    s = client.post("/api/rag/sessions", json={}).json()
    ask = client.post("/api/rag/ask", json={
        "session_id": s["id"], "question": "张力怎么调", "scope": {"mode": "all"},
    }).json()
    _wait_done(client, ask["message_id"])

    assert called == []   # 本地有命中 → 一次都不该花在联网上


def test_no_hit_message_mentions_web_when_enabled(client, monkeypatch):
    monkeypatch.setattr(search_service, "_bocha", lambda *a, **k: [])
    client.put("/api/config", json={"search": {"enabled": True, "api_key": "k"}})
    monkeypatch.setattr(rag_service, "_llm_stream", lambda conn, m: iter(["不该被调用"]))

    s = client.post("/api/rag/sessions", json={}).json()
    ask = client.post("/api/rag/ask", json={
        "session_id": s["id"], "question": "量子纠缠叠加态", "scope": {"mode": "all"},
    }).json()
    msg = _wait_done(client, ask["message_id"])
    assert "未找到" in msg["content"] and "联网搜索" in msg["content"]
    assert msg["citations"] == []


# ---- 本轮自带设备（不是承接）也要判跑题 ------------------------------------


def _acs_chunk() -> dict:
    """真实失效现场：问松下，本地只捞到 ACS 手册讲 #ENC 的段落。"""
    return {
        "id": 7, "source_type": "manual", "note_path": None,
        "manual_id": "acs-cmd", "manual_name": "ACSPL-Commands Variables-Reference",
        "manual_brand": "acs", "title_path": "3.4 Safety",
        "page": 88, "content": "ACS 控制器 #ENC 编码器故障：检查反馈接线与 SPiiPlus 参数。",
    }


def test_web_searched_when_local_chunks_are_other_device(client, monkeypatch):
    """首问自带「松下」但本地只有 ACS 段落 → 必须联网，且 ACS 段落不得进 prompt。

    旧逻辑只对「承接来的设备」判跑题，首问自带线索时不判，于是照着手册答成了 ACS。
    """
    called: list[str] = []

    def spy(query, *a, **k):
        called.append(query)
        return [_bocha_row(summary="松下 A6 系列过载报警 Err 16 的处理步骤。")]

    monkeypatch.setattr(search_service, "_bocha", spy)
    client.put("/api/config", json={"search": {"enabled": True, "api_key": "k"}})
    monkeypatch.setattr(rag_service, "retrieve", lambda *a, **k: {
        "chunks": [_acs_chunk()], "vector_used": False, "reranked": False, "search_q": "过载报警",
    })

    captured: dict[str, str] = {}

    def fake_llm(conn, messages):
        captured["user"] = messages[-1]["content"]
        yield "松下侧的过载报警要按型号查 [1]。"

    monkeypatch.setattr(rag_service, "_llm_stream", fake_llm)

    s = client.post("/api/rag/sessions", json={}).json()
    ask = client.post("/api/rag/ask", json={
        "session_id": s["id"], "question": "松下驱动器过载报警代码是什么", "scope": {"mode": "all"},
    }).json()
    msg = _wait_done(client, ask["message_id"])

    assert called, "本地片段属于别的设备，应当触发联网"
    assert "松下" in called[0]           # 查询里带上了设备线索
    assert "ACS 控制器 #ENC" not in captured["user"]   # 别的设备的段落已丢弃
    assert "来源：网络 · 示例站" in captured["user"]
    assert [c["source_type"] for c in msg["citations"]] == ["web"]


def test_off_topic_without_web_returns_not_found(client, monkeypatch):
    """本地捞错了设备、联网也没结果：首问直接说未找到，别拿别的设备的手册作答。"""
    monkeypatch.setattr(search_service, "_bocha", lambda *a, **k: [])
    client.put("/api/config", json={"search": {"enabled": True, "api_key": "k"}})
    monkeypatch.setattr(rag_service, "retrieve", lambda *a, **k: {
        "chunks": [_acs_chunk()], "vector_used": False, "reranked": False, "search_q": "过载报警",
    })

    def boom(conn, messages):
        raise AssertionError("不该调用 LLM")

    monkeypatch.setattr(rag_service, "_llm_stream", boom)

    s = client.post("/api/rag/sessions", json={}).json()
    ask = client.post("/api/rag/ask", json={
        "session_id": s["id"], "question": "松下驱动器过载报警代码是什么", "scope": {"mode": "all"},
    }).json()
    msg = _wait_done(client, ask["message_id"])
    assert "未找到" in msg["content"]
    assert msg["citations"] == []


def test_off_device_hint_reaches_prompt_with_history(client, monkeypatch):
    """多轮里捞错设备时（不能短路），要在 prompt 里点明「这些片段与本轮设备无关」。"""
    monkeypatch.setattr(search_service, "_bocha", lambda *a, **k: [])
    client.put("/api/config", json={"search": {"enabled": True, "api_key": "k"}})
    monkeypatch.setattr(rag_service, "retrieve", lambda *a, **k: {
        "chunks": [_acs_chunk()], "vector_used": False, "reranked": False, "search_q": "过载报警",
    })
    captured: dict[str, str] = {}

    def fake_llm(conn, messages):
        captured["user"] = messages[-1]["content"]
        yield "不确定 [1]。"

    monkeypatch.setattr(rag_service, "_llm_stream", fake_llm)

    s = client.post("/api/rag/sessions", json={}).json()
    first = client.post("/api/rag/ask", json={
        "session_id": s["id"], "question": "张力怎么调", "scope": {"mode": "all"},
    }).json()
    _wait_done(client, first["message_id"])      # 上一轮落库，本轮才有 history
    ask = client.post("/api/rag/ask", json={
        "session_id": s["id"], "question": "松下驱动器过载报警代码是什么", "scope": {"mode": "all"},
    }).json()
    _wait_done(client, ask["message_id"])
    assert "没有一条提到「松下」" in captured["user"]


# ---- 命中但明显不相关：精排分闸 --------------------------------------------


def _weak_gaochuang_chunk() -> dict:
    """真实失效现场：问「高创 CDHD 报 E01」，本地只有参数表讲通讯寻址，精排 0.153。"""
    return {
        "id": 17410, "source_type": "manual", "note_path": None,
        "manual_id": 7, "manual_name": "STX-参数表CDHD_DDHD_VarCom", "manual_brand": "高创",
        "title_path": "Drive Addressing", "page": 48,
        "content": "CDHD 的 RS232 接口与双旋转拨码开关地址设置，DDHD 为菊花链节点地址。",
        "rerank_score": 0.153, "rrf_score": 0.045,
    }


def test_web_searched_when_local_hit_is_weak(client, monkeypatch):
    """库里有高创手册、但没 E01 故障码 → 精排 0.15，按未命中处理去联网。"""
    called: list[str] = []

    def spy(query, *a, **k):
        called.append(query)
        return [_bocha_row(summary="高创 CDHD 驱动器 E01 为过流保护，检查电机动力线。")]

    monkeypatch.setattr(search_service, "_bocha", spy)
    client.put("/api/config", json={"search": {"enabled": True, "api_key": "k"}})

    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO manual (path, name, brand, status, updated_at) VALUES (?,?,?,?,?)",
            ("D:/manuals/CDHD.pdf", "STX-参数表CDHD_DDHD_VarCom", "高创", "ready",
             "2026-12-05T00:00:00+00:00"),
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(rag_service, "retrieve", lambda *a, **k: {
        "chunks": [_weak_gaochuang_chunk()], "vector_used": False, "reranked": True,
        "rerank_candidates": 15, "search_q": "高创 CDHD 驱动器报 E01 怎么处理",
        "catalog": [], "catalog_source": "",
    })
    captured: dict[str, str] = {}

    def fake_llm(conn, messages):
        captured["user"] = messages[-1]["content"]
        yield "E01 是过流保护 [1]。"

    monkeypatch.setattr(rag_service, "_llm_stream", fake_llm)

    s = client.post("/api/rag/sessions", json={}).json()
    ask = client.post("/api/rag/ask", json={
        "session_id": s["id"], "question": "高创 CDHD 驱动器报 E01 怎么处理",
        "scope": {"mode": "all"},
    }).json()
    msg = _wait_done(client, ask["message_id"])

    assert called, "本地只有低分无关片段，应当联网"
    assert "来源：网络 · 示例站" in captured["user"]
    assert "过流保护" in msg["content"]


def test_catalog_hits_are_not_judged_weak():
    """目录映射命中的块分数天然偏低（跨语言 0.2~0.6），不能因为分数低就丢掉。"""
    chunk = {"rerank_score": 0.22, "content": "PEG"}
    assert rag_service._weak_hit([chunk], {"reranked": True, "catalog": [{"title": "PEG"}]}) is False
    assert rag_service._weak_hit([chunk], {"reranked": True, "catalog": []}) is True
    # 没精排就没有可信分数，不做判断
    assert rag_service._weak_hit([{"rrf_score": 0.03}], {"reranked": False}) is False


# ---- 有网页引用的会话：清空 / 删除不能撞外键 --------------------------------


def _ask_with_web(client, monkeypatch, question: str = "1950 年的控制器是什么型号") -> dict:
    monkeypatch.setattr(search_service, "_bocha", lambda *a, **k: [_bocha_row()])
    client.put("/api/config", json={"search": {"enabled": True, "api_key": "k"}})
    monkeypatch.setattr(rag_service, "_llm_stream", lambda conn, m: iter(["见 [1]。"]))
    s = client.post("/api/rag/sessions", json={}).json()
    ask = client.post("/api/rag/ask", json={
        "session_id": s["id"], "question": question, "scope": {"mode": "all"},
    }).json()
    msg = _wait_done(client, ask["message_id"])
    assert [c["source_type"] for c in msg["citations"]] == ["web"]
    return s


def test_clear_messages_with_web_citations(client, monkeypatch):
    """清空前要删掉 rag_web_citation，否则 DELETE rag_message 会 FOREIGN KEY failed。

    用户实测「点了清空没反应」就是这条：接口 500，前端拿不到结果。
    """
    s = _ask_with_web(client, monkeypatch)
    r = client.delete(f"/api/rag/sessions/{s['id']}/messages")
    assert r.status_code == 200, r.text
    assert r.json()["cleared"] == 2
    assert client.get(f"/api/rag/sessions/{s['id']}/messages").json() == []


def test_delete_session_with_web_citations(client, monkeypatch):
    """删除整个会话同理：网页引用表也要先清。"""
    s = _ask_with_web(client, monkeypatch)
    r = client.delete(f"/api/rag/sessions/{s['id']}")
    assert r.status_code == 200, r.text
    assert client.get("/api/rag/sessions").json() == []


def test_clear_all_sessions_with_web_citations(client, monkeypatch):
    s = _ask_with_web(client, monkeypatch)
    r = client.delete("/api/rag/sessions")
    assert r.status_code == 200, r.text
    assert r.json()["cleared"] >= 1


# ---- 博查接口口径（对照官方文档核对过的点） --------------------------------

def test_build_query_normalizes_abbrev_to_chinese():
    """联网查询把裸缩写规范成中文（cs → CS信号）。

    实测（真 Key）：「chip select CS signal 松下驱动器怎么查看cs的实时状态」0 条松下相关，
    全是 ceph / Jetson / Oracle；改成「松下驱动器怎么查看CS信号的实时状态」有 3 条。
    """
    from app.services import topic_carry

    q = "松下驱动器怎么查看cs的实时状态"
    assert topic_carry.build_query(q, ["松下"], q, ["chip select", "CS signal"]) == \
        "松下驱动器怎么查看CS信号的实时状态"


def test_build_query_keeps_only_identifier_terms():
    """标识符型英文要保留（博查搜 E_TYPE 这类参数名很准），普通英文短语丢掉。"""
    from app.services import topic_carry

    out = topic_carry.build_query("ACS 的反馈类型怎么设置", ["ACS"], "ACS 的反馈类型怎么设置",
                                  ["E_TYPE", "feedback type"])
    assert out.startswith("E_TYPE ")
    assert "feedback type" not in out


def test_build_query_skips_terms_already_in_question():
    from app.services import topic_carry

    assert topic_carry.build_query("chip select 怎么查", [], "chip select 怎么查",
                                   ["chip select"]) == "chip select 怎么查"


def test_exclude_str_drops_non_domain_entries():
    """中文站点名（「博客园」）传给博查 exclude 会 400，只放行域名写法。"""
    assert search_service._exclude_str(["csdn.net", "博客园", "blog.csdn.net"]) == \
        "csdn.net,blog.csdn.net"
    assert search_service._exclude_str([]) == ""


def test_bocha_accepts_string_status_code(monkeypatch):
    """官方文档错误响应里 code 是字符串（"403"），成功响应也可能是 "200"。"""

    class _Resp:
        status_code = 200

        def json(self):
            return {"code": "200", "data": {"webPages": {"value": [_bocha_row()]}}}

    monkeypatch.setattr(search_service.httpx, "post", lambda *a, **k: _Resp())
    rows = search_service._bocha("q", "k", 5, "noLimit", 10)
    assert len(rows) == 1


def test_bocha_sends_exclude_and_summary(monkeypatch):
    seen: dict = {}

    class _Resp:
        status_code = 200

        def json(self):
            return {"code": 200, "data": {"webPages": {"value": []}}}

    def fake_post(url, json=None, headers=None, timeout=None):
        seen.update(json or {})
        seen["_url"] = url
        seen["_auth"] = (headers or {}).get("Authorization")
        return _Resp()

    monkeypatch.setattr(search_service.httpx, "post", fake_post)
    search_service._bocha("q", "sk-1", 9, "oneWeek", 10, "", "csdn.net")
    assert seen["query"] == "q" and seen["count"] == 9
    assert seen["freshness"] == "oneWeek" and seen["summary"] is True
    assert seen["exclude"] == "csdn.net"
    assert seen["_url"] == "https://api.bocha.cn/v1/web-search"
    assert seen["_auth"] == "Bearer sk-1"


# ---- 联网结果与设备无关时不能当依据 ----------------------------------------

def _oracle_row() -> dict:
    """真实失效现场：问「松下 CS 实时状态」，博查按计算机领域的 CS 返回 RAC 结果。"""
    return {
        "name": "Oracle RAC 集群状态检查 crs_stat",
        "url": "https://example.com/oracle-rac",
        "siteName": "CSDN",
        "summary": "使用 crs_stat -t 查看 Cluster Synchronization Services 集群状态。",
        "snippet": "crs_stat",
        "datePublished": "2026-01-02T00:00:00+08:00",
    }


def test_web_results_off_device_discarded(client, monkeypatch):
    """联网 8 条全是别的领域 → 按未搜到处理，不能喂给模型逐条否定。"""
    monkeypatch.setattr(search_service, "_bocha", lambda *a, **k: [_oracle_row()])
    client.put("/api/config", json={"search": {"enabled": True, "api_key": "k"}})
    monkeypatch.setattr(rag_service, "retrieve", lambda *a, **k: {
        "chunks": [_acs_chunk()], "vector_used": False, "reranked": False,
        "search_q": "松下驱动器怎么查看cs的实时状态", "catalog": [], "expanded": [],
    })

    def boom(conn, messages):
        raise AssertionError("不该调用 LLM：本地与联网都没有这台设备的资料")

    monkeypatch.setattr(rag_service, "_llm_stream", boom)

    s = client.post("/api/rag/sessions", json={}).json()
    ask = client.post("/api/rag/ask", json={
        "session_id": s["id"], "question": "松下驱动器怎么查看cs的实时状态",
        "scope": {"mode": "all"},
    }).json()
    msg = _wait_done(client, ask["message_id"])
    assert msg["citations"] == []
    assert "未找到" in msg["content"]


# ---- 只命中「大词」不算命中：概念覆盖判定 ----------------------------------

def _plc_chunk() -> dict:
    """真实失效现场：问「plc 的探针回零怎么使用」，6 条全是 PLC 章节概览。"""
    return {
        "id": 11, "source_type": "manual", "note_path": None,
        "manual_id": 1, "manual_name": "ACSPL-Commands-Variables-Reference",
        "manual_brand": "ACS", "title_path": "6.4.12 PLC", "page": 210,
        "content": "PLC is a terminal command that displays PLC cycle time, CPU occupancy "
                   "and program status. PLC runs independently of the motion program.",
        "rerank_score": 0.818, "rrf_score": 0.031,
    }


def test_concept_missing_when_only_big_word_hit():
    """PLC 对上了、探针/回零一个词都没有 → 概念缺失（精排 0.818 看不出来）。"""
    groups = query_expand.glossary_groups(query_expand.normalize("plc的探针回零怎么使用"))
    assert groups, "术语表应命中「回零」「探针」两组"
    assert rag_service._concept_missing([_plc_chunk()], groups) is True

    covered = [{"content": "PROBE input latches the axis position; homing method 7 then sets home.",
                "title_path": "High-Speed Probe"}]
    assert rag_service._concept_missing(covered, groups) is False


def test_concept_missing_false_without_glossary_groups():
    """术语表没认出概念（如 MOVE 这类命令名）时不做判断，避免把正常命中判成缺失。"""
    assert rag_service._concept_missing([_plc_chunk()], []) is False


def test_web_searched_when_concept_not_covered(client, monkeypatch):
    """高分但没覆盖概念 → 要联网；联网也没结果时直接说未找到，不长篇列不相关资料。"""
    called: list[str] = []

    def spy(*a, **k):
        called.append(a[0] if a else "")
        return []

    monkeypatch.setattr(search_service, "_bocha", spy)
    client.put("/api/config", json={"search": {"enabled": True, "api_key": "k"}})
    monkeypatch.setattr(rag_service, "retrieve", lambda *a, **k: {
        "chunks": [_plc_chunk()], "vector_used": False, "reranked": True,
        "rerank_candidates": 15, "search_q": "plc的探针回零怎么使用",
        "catalog": [], "catalog_source": "", "expanded": [],
    })

    def boom(conn, messages):
        raise AssertionError("本地只命中了 PLC 大词，不该拿它作答")

    monkeypatch.setattr(rag_service, "_llm_stream", boom)

    s = client.post("/api/rag/sessions", json={}).json()
    ask = client.post("/api/rag/ask", json={
        "session_id": s["id"], "question": "plc的探针回零怎么使用", "scope": {"mode": "all"},
    }).json()
    msg = _wait_done(client, ask["message_id"])
    assert called, "概念缺失应当触发联网"
    assert "未找到" in msg["content"]


def test_uncovered_local_chunks_dropped_when_web_exists(client, monkeypatch):
    """概念缺失 + 有网络结果：那几条只命中「PLC」大词的本地块不能进 prompt。"""
    monkeypatch.setattr(search_service, "_bocha",
                        lambda *a, **k: [_bocha_row(summary="探针（Probe）输入可锁存轴位置，"
                                                          "配 REGIST 与回零流程使用。")])
    client.put("/api/config", json={"search": {"enabled": True, "api_key": "k"}})
    monkeypatch.setattr(rag_service, "retrieve", lambda *a, **k: {
        "chunks": [_plc_chunk()], "vector_used": False, "reranked": True,
        "rerank_candidates": 15, "search_q": "plc的探针回零怎么使用",
        "catalog": [], "catalog_source": "", "expanded": [],
    })
    captured: dict[str, str] = {}

    def fake_llm(conn, messages):
        captured["user"] = messages[-1]["content"]
        yield "见 [1]。"

    monkeypatch.setattr(rag_service, "_llm_stream", fake_llm)

    s = client.post("/api/rag/sessions", json={}).json()
    ask = client.post("/api/rag/ask", json={
        "session_id": s["id"], "question": "plc的探针回零怎么使用", "scope": {"mode": "all"},
    }).json()
    _wait_done(client, ask["message_id"])
    assert "PLC is a terminal command" not in captured["user"]
    assert "来源：网络" in captured["user"]
