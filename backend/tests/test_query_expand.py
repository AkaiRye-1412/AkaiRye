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


def test_glossary_position_trigger_and_full_closed_loop():
    """两组必须在术语表里（2026-12-13 评测集发现的两个真实失败）：

    - 「位置触发 / 飞拍」不在表里时 LLM 每次给的英文都不同（position trigger /
      touch probe / PSW），探针语义会把 PEG 的召回带偏，同一题两次结果不一样；
    - 「全闭环」以前并进「闭环」那组，会被扩成 velocity/current/position loop
      三路英文召回，把讲配置步骤的【3-7】全闭环讲义挤出候选池。
    """
    terms = query_expand.glossary_terms("位置触发怎么配置")
    assert "PEG" in terms, terms
    terms = query_expand.glossary_terms("ACS 全闭环怎么配置")
    assert "dual loop" in terms, terms
    # 全闭环不能再展开成通用的环路词（那是「速度环/电流环」的语义）
    assert "velocity loop" not in terms and "position loop" not in terms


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
