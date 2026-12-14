"""目录映射（catalog）单元测试。

背景（2026-12-02 用户反馈）：「位置触发」「飞拍」查不到，手册里明明是
3.36 Position Event Generation (PEG) Methods。直译成 position trigger 反而 0 命中——
问题不是语言，是术语体系不同。这条路让 LLM 从手册真实章节标题里挑，而不是自己造词。

这组测试守住四件事：
1. 章节识别的口径（只认「编号 + 大写/汉字」的段，正文列表和取值说明不是章节）；
2. 父级容器（X. 挂了整本）不参与，否则选它等于全选；
3. 子词条块按编号回溯挂到父章节（`2.4.5 PEG_I` 要能被「2.4」召回）；
4. LLM 未配置/超时/返回垃圾时静默降级，绝不抛异常打断检索。
"""

from app.db.database import connect
from app.db.migrations import init_db
from app.services import catalog


def _open():
    """每个测试是新库（conftest 会删），所以要先把表建出来。"""
    init_db()
    return connect()


def _mk(conn, manual_id: int, name: str, brand: str) -> None:
    conn.execute(
        "INSERT INTO manual (id, path, name, brand, status, updated_at)"
        " VALUES (?, ?, ?, ?, 'ready', '2026-01-01T00:00:00Z')",
        (manual_id, f"/tmp/{manual_id}.pdf", name, brand),
    )


def _chunk(conn, cid: int, manual_id: int, title_path: str, page: int, content: str = "") -> None:
    body = content or f"body of {title_path}"
    conn.execute(
        "INSERT INTO chunk (id, source_type, manual_id, seq, title_path, content,"
        " content_hash, model_id, dim, page, indexed_at)"
        " VALUES (?, 'manual', ?, ?, ?, ?, ?, 'm', 8, ?, '2026-01-01T00:00:00Z')",
        (cid, manual_id, cid, title_path, body, f"h{cid}", page),
    )


# ---- 章节识别 -----------------------------------------------------------------

def test_usable_accepts_chapter_and_section():
    assert catalog._usable("2.4 PEG and MARK Commands")
    assert catalog._usable("3.36 Position Event Generation (PEG) Methods")
    assert catalog._usable("5.4.原点回零")
    assert catalog._usable("2.ACSPL+ Commands")


def test_usable_rejects_body_lists_and_values():
    """正文里的编号列表、参数取值说明都不是章节，混进目录会带偏 LLM。"""
    assert not catalog._usable("1 stop bit")
    assert not catalog._usable("0 to VLIM")
    assert not catalog._usable("1.79769e+30")
    assert not catalog._usable("2. If that's the case - Check if motor was moving")
    assert not catalog._usable("4. Don't disable the automatic measurement in this")
    assert not catalog._usable("10.0 Acontinuous/20.0Apeak")
    assert not catalog._usable("26.0 Size")


def test_usable_rejects_noise_chapters():
    assert not catalog._usable("Revision History")
    assert not catalog._usable("Index")


# ---- 构建 ---------------------------------------------------------------------

def test_build_drops_parent_container():
    """有 X.Y 时，X. 是父级容器（ACS 那本挂了 431 块），选它等于全选。"""
    conn = _open()
    try:
        _mk(conn, 901, "Test Manual", "ACS")
        _chunk(conn, 90101, 901, "2. ACSPL+ Commands", 1)
        _chunk(conn, 90102, 901, "2.4 PEG and MARK Commands", 2)
        _chunk(conn, 90103, 901, "2.4.5 PEG_I", 3)
        for i in range(12):  # 凑够 MIN_ENTRIES
            _chunk(conn, 90200 + i, 901, f"3.{i + 1} Variable Group {i}", 10 + i)
        conn.commit()
        cat = catalog.build(conn)
        secs = cat.groups[901]
        titles = [s.title for s in secs]
        assert "2.4 PEG and MARK Commands" in titles
        assert "2. ACSPL+ Commands" not in titles, "父级容器不该进目录"
        # 子词条块按编号回溯挂到 2.4 上
        peg = next(s for s in secs if s.title == "2.4 PEG and MARK Commands")
        assert 90102 in peg.ids and 90103 in peg.ids
    finally:
        conn.close()


def test_build_skips_manual_without_structure():
    """参数表/扫描件解析出来的都是碎片，硬塞进目录只会污染选择。"""
    conn = _open()
    try:
        _mk(conn, 902, "Param Table", "高创")
        for i in range(20):
            _chunk(conn, 90300 + i, 902, f"{i} Default value", i)
        conn.commit()
        cat = catalog.build(conn)
        assert 902 not in cat.groups
    finally:
        conn.close()


def test_fingerprint_changes_after_ingest():
    """目录指纹要跟着 chunk 表变，导入新手册后自动重建，不用手工刷新。"""
    conn = _open()
    try:
        before = catalog._fingerprint(conn)
        _mk(conn, 903, "New Manual", "ACS")
        _chunk(conn, 90400, 903, "1.1 Something New", 1)
        conn.commit()
        after = catalog._fingerprint(conn)
        assert before != after
    finally:
        conn.close()


# ---- 选择 ---------------------------------------------------------------------

def test_select_returns_empty_for_pure_english():
    """纯英文问题不走进这条路（LLM 选中文黑话才有价值，英文直接走 FTS）。"""
    conn = _open()
    try:
        out = catalog.select(conn, "position event generation", {"mode": "all"})
        assert out["sections"] == [] and out["source"] == ""
    finally:
        conn.close()


def test_select_is_empty_without_llm_config(monkeypatch):
    """LLM 没配或调用失败时静默降级，不能抛异常打断检索。"""
    conn = _open()
    try:
        monkeypatch.setattr(catalog, "_ask_llm", lambda conn, text: None)
        catalog.clear_cache()
        out = catalog.select(conn, "ACS位置触发", {"mode": "brand", "brands": ["ACS"]})
        assert out["sections"] == []
    finally:
        conn.close()


def test_select_maps_ids_back_to_sections(monkeypatch):
    """模型返回短 id（A1/B12），要能映射回章节；越界/非法 id 直接丢掉。"""
    conn = _open()
    try:
        catalog.clear_cache()
        _mk(conn, 905, "ACS Reference", "ACS")
        _chunk(conn, 90701, 905, "2.4 PEG and MARK Commands", 102)
        for i in range(12):
            _chunk(conn, 90800 + i, 905, f"3.{i + 1} Variable Group {i}", 200 + i)
        conn.commit()
        cat = catalog.get(conn)
        assert 905 in cat.groups
        first = cat.groups[905][0].title

        monkeypatch.setattr(catalog, "_ask_llm", lambda conn, text: ["A1", "Z99", "bad"])
        out = catalog.select(conn, "ACS位置触发", {"mode": "brand", "brands": ["ACS"]})
        assert len(out["sections"]) == 1
        assert out["sections"][0].title == first
        assert out["source"] == "llm"
    finally:
        catalog.clear_cache()
        conn.close()


def test_select_cache_invalidated_when_catalog_changes(monkeypatch):
    """目录一变，缓存里的短 id 就指向别的章节了——必须失效，不能静默错配。

    这是真实风险不是理论问题：短 id（A1、A2…）是 `_assign_sids` 按「当前目录里的
    数组下标」现编号的，而 `groups[mid]` 按块数降序排。往手册里补一大章之后，
    原来的 A1 可能变成另一节；缓存若只按 (问题, 手册集合) 记，就会一直返回旧对象。
    """
    conn = _open()
    try:
        catalog.clear_cache()
        _mk(conn, 906, "Cache Manual", "ACS")
        _chunk(conn, 91000, 906, "1.1 Original Section", 1)
        for i in range(12):
            _chunk(conn, 91001 + i, 906, f"3.{i + 1} Filler {i}", 10 + i)
        conn.commit()

        calls: list[str] = []

        def fake_llm(conn, text):
            calls.append(text)
            return ["A1"]

        monkeypatch.setattr(catalog, "_ask_llm", fake_llm)
        first = catalog.select(conn, "ACS 原始章节", {"mode": "brand", "brands": ["ACS"]})
        assert first["sections"][0].title == "1.1 Original Section"
        assert len(calls) == 1

        # 同库再问一次：应命中缓存，不再调 LLM
        again = catalog.select(conn, "ACS 原始章节", {"mode": "brand", "brands": ["ACS"]})
        assert again["sections"][0].title == "1.1 Original Section"
        assert len(calls) == 1, "指纹没变时应该走缓存"

        # 补一个块数更多的大章，A1 的位置会换人
        _chunk(conn, 91300, 906, "4.1 Huge New Section", 300)
        for i in range(12):
            _chunk(conn, 91301 + i, 906, f"4.1.{i + 1} Sub Filler {i}", 301 + i)
        conn.commit()

        after = catalog.select(conn, "ACS 原始章节", {"mode": "brand", "brands": ["ACS"]})
        assert len(calls) == 2, "目录变化后必须重新问，不能复用旧缓存"
        # 关键断言：返回的仍是「A1」在**新目录**里的含义，而不是旧目录的快照
        expected = catalog.get(conn).groups[906][0].title
        assert after["sections"][0].title == expected
    finally:
        catalog.clear_cache()
        conn.close()


def test_parse_ids_tolerates_markdown_and_prose():
    assert catalog._parse_ids('```json\n["A3","B7"]\n```') == ["A3", "B7"]
    assert catalog._parse_ids("我觉得是 A3 和 A12 这两节") == ["A3", "A12"]
    assert catalog._parse_ids("[]") == []
    assert catalog._parse_ids("完全无关") == []


def test_chunks_of_tags_section_index(tmp_path):
    """取块时要带 catalog_section，上层才能「每个选中的章节先取一条代表」。"""
    conn = _open()
    try:
        _mk(conn, 904, "Tag Manual", "ACS")
        _chunk(conn, 90501, 904, "1.1 Alpha Section", 1)
        _chunk(conn, 90502, 904, "1.2 Beta Section", 2)
        for i in range(12):
            _chunk(conn, 90600 + i, 904, f"2.{i + 1} Filler {i}", 10 + i)
        conn.commit()
        cat = catalog.build(conn)
        secs = [s for s in cat.groups[904] if s.title.endswith("Alpha Section")
                or s.title.endswith("Beta Section")]
        assert len(secs) == 2
        rows = catalog.chunks_of(conn, secs)
        idx = {r["id"]: r["catalog_section"] for r in rows}
        assert idx[90501] == 0 and idx[90502] == 1
    finally:
        conn.close()
