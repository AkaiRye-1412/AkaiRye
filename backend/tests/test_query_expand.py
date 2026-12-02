"""查询侧跨语言扩展（query_expand）单元测试。

背景（2026-12-02 用户反馈）：中文问「回零方式」「反馈类型」，英文手册里明明有
Homing Methods / E_TYPE，却给不出来——因为索引里没有中文对照，中文 bigram 在英文正文 0 命中。
这组测试守住三件事：术语表命中、问题归一、LLM 兜底与缓存。
"""

from app.db.database import connect
from app.services import query_expand


def test_normalize_strips_brand_and_question_words():
    """术语表匹配键要剥掉品牌与疑问词，否则「ACS 的回零方式有哪些」永远匹配不上。"""
    assert query_expand.normalize("ACS的回零方式有哪些") == "回零方式"
    assert query_expand.normalize("ACS 反馈类型") == "反馈类型"
    assert "介绍" not in query_expand.normalize("介绍一下高创的抱闸")


def test_glossary_hits_servo_concepts():
    """伺服/运动控制概念要能直接翻成手册里的英文写法。"""
    terms = query_expand.glossary_terms("回零方式")
    assert "homing" in terms and "HOMEDEF" in terms

    terms = query_expand.glossary_terms("反馈类型")
    assert "E_TYPE" in terms and "encoder type" in terms

    terms = query_expand.glossary_terms("抱闸")
    assert any(t.lower().startswith("brake") for t in terms)


def test_expand_returns_one_query_per_term(monkeypatch):
    """一个词一条 FTS 查询：拼成一句 OR 时 bm25 会偏爱「词种最多」的块，词条本体被压下去。"""
    monkeypatch.setattr(query_expand, "_cache", {})
    conn = connect()
    try:
        out = query_expand.expand(conn, "ACS中的回零方式")
        assert out["source"] == "glossary"
        assert out["queries"] and len(out["queries"]) <= query_expand.MAX_QUERIES
        # 每条查询都是单个词条，不含多词拼接
        assert out["queries"][0] == "homing"
        assert out["vec_text"]
    finally:
        conn.close()


def test_pure_english_question_is_not_expanded():
    conn = connect()
    try:
        assert query_expand.expand(conn, "homing method")["terms"] == []
    finally:
        conn.close()


def test_llm_fallback_is_cached(monkeypatch):
    """术语表没命中时走 LLM 兜底；同一问题只翻一次（缓存命中不再调用）。"""
    calls: list[str] = []

    def fake_llm(conn, text):
        calls.append(text)
        return ["tension control", "PID"]

    monkeypatch.setattr(query_expand, "_cache", {})
    monkeypatch.setattr(query_expand, "llm_terms", fake_llm)
    conn = connect()
    try:
        first = query_expand.expand(conn, "收卷张力不稳怎么调")
        assert first["source"] == "llm" and "tension control" in first["terms"]
        second = query_expand.expand(conn, "收卷张力不稳怎么调")
        assert second["terms"] == first["terms"]
        assert len(calls) == 1, "第二次应命中缓存，不再调 LLM"
    finally:
        conn.close()


def test_llm_fallback_can_be_disabled():
    conn = connect()
    try:
        out = query_expand.expand(conn, "收卷张力不稳怎么调", allow_llm=False)
        assert out["terms"] == []          # 没有术语表命中、又不许调 LLM → 不扩展
        assert out["queries"] == []
    finally:
        conn.close()


def test_parse_terms_tolerates_model_noise():
    """模型偶尔会带代码围栏 / 前后缀说明，仍要能抠出干净词条。"""
    assert query_expand._parse_terms('```json\n["homing method", "HOMEDEF"]\n```') == [
        "homing method", "HOMEDEF",
    ]
    assert query_expand._parse_terms('结果是 ["E_TYPE", "encoder type"]。') == [
        "E_TYPE", "encoder type",
    ]
    # 泛词与非法项要被剔掉
    got = query_expand._parse_terms('["the", "command", "1234", "feedback type"]')
    assert got == ["feedback type"]
