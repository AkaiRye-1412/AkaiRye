"""品牌别名识别与问答范围解析测试。"""

import sqlite3

from app.services import branding, rag_service


def test_detect_brand_from_product_family():
    cases = {
        "C:/kb/ACSPL-Commands-Variables-Reference-Guide.pdf": "ACS",
        "C:/kb/SPiiPlus.NET-Library-Programmers-Guide.pdf": "ACS",
        "C:/kb/STX-参数表CDHD_DDHD_VarCom_fw1.41.2.pdf": "高创",
        "C:/kb/CASD-Command.pdf.pdf": "高创",
        "C:/kb/ZBasic编程手册V3.3.0.pdf": "正运动",
        "C:/kb/AGE900-用户手册.pdf": "正运动",
        "C:/kb/Agito-用户手册.pdf": "Agito",
        "C:/kb/高创/CDHD-User-Guide.pdf": "高创",
    }
    for path, expected in cases.items():
        assert branding.detect_brand(path) == expected, path


def test_asd_does_not_steal_acspl():
    # 旧记录在 Desktop/ASD/ 下，但文件名是 ACSPL：更具体的 acspl 必须优先
    assert branding.detect_brand("C:/Users/me/Desktop/ASD/ACSPL-Guide.pdf") == "ACS"
    # asd 作为独立型号词仍归高创
    assert branding.detect_brand("C:/kb/ASD-1000 用户手册.pdf") == "高创"


def test_detect_brand_ascii_boundary():
    assert branding.detect_brand("C:/kb/based-on-servo.pdf") is None
    assert branding.detect_brand("C:/kb/unknown.pdf") is None


def test_brands_in_question():
    assert branding.brands_in_text("ACS 的 SETTLEA 取值范围") == ["ACS"]
    assert branding.brands_in_text("CDHD 参数怎么设") == ["高创"]
    assert branding.brands_in_text("正运动 AGE900 的通信协议") == ["正运动"]
    assert set(branding.brands_in_text("ACS 和高创的 JOG 区别")) == {"ACS", "高创"}
    assert branding.brands_in_text("不同品牌的 JOG 怎么写") == []


def test_resolve_scope():
    resolved = branding.resolve_scope({"mode": "all"}, "ACS 的 SETTLEA 怎么设")
    assert resolved["mode"] == "brand"
    assert resolved["brands"] == ["ACS"]
    assert resolved["brand_source"] == "question"

    # 当前笔记没有实际上下文（前端显式传 null）→ 允许被品牌收窄
    no_ctx = {"mode": "current", "customer": None, "project": None, "notePath": None}
    assert branding.resolve_scope(no_ctx, "高创 CDHD 参数")["mode"] == "brand"

    # 当前笔记有项目 → 尊重前端范围
    with_ctx = {"mode": "current", "project": "复卷机"}
    assert branding.resolve_scope(with_ctx, "ACS 的 SETTLEA") == with_ctx

    # 对比意图 → 不收窄
    cross = {"mode": "all"}
    assert branding.resolve_scope(cross, "ACS 和高创的 JOG 有什么区别") == cross

    # 显式品牌范围优先
    explicit = {"mode": "brand", "brands": ["高创"]}
    assert branding.resolve_scope(explicit, "ACS 的 SETTLEA") == explicit


def test_resolve_scope_carries_session_brand():
    """品牌粘性：本会话指定过品牌后，后续不点名品牌也留在该品牌里。"""
    carried = branding.resolve_scope({"mode": "all"}, "详细介绍下", carry=["高创"])
    assert carried["mode"] == "brand"
    assert carried["brands"] == ["高创"]
    assert carried["brand_source"] == "history"

    # 本轮点名了别的品牌 → 以本轮为准
    switched = branding.resolve_scope({"mode": "all"}, "详细介绍下acs的", carry=["高创"])
    assert switched["brands"] == ["ACS"]
    assert switched["brand_source"] == "question"

    # 对比/各品牌 → 不收窄，也不沿用
    cross = branding.resolve_scope({"mode": "all"}, "介绍一下各品牌的jog", carry=["ACS"])
    assert cross == {"mode": "all"}

    # 当前笔记有实际上下文 → 尊重前端范围，不被沿用品牌覆盖
    with_ctx = {"mode": "current", "project": "复卷机"}
    assert branding.resolve_scope(with_ctx, "详细介绍下", carry=["ACS"]) == with_ctx

    # 没有历史品牌 → 保持原样
    assert branding.resolve_scope({"mode": "all"}, "详细介绍下") == {"mode": "all"}


def test_strip_brand_names_keeps_model_numbers():
    assert "高创" not in branding.strip_brand_names("高创的 CDHD 参数")
    assert "CDHD" in branding.strip_brand_names("高创的 CDHD 参数")
    assert "ACS-2600i" in branding.strip_brand_names("ACS-2600i 报警怎么处理")


def test_focus_query_strips_brand_when_no_command():
    assert "高创" not in rag_service._focus_query("高创的驱动器怎么调")
    assert rag_service._focus_query("ACS 的 SETTLEA 取值范围") == "SETTLEA"


def test_brand_scope_predicate():
    pred = rag_service._scope_predicate(None, {"mode": "brand", "brands": ["ACS"]})
    assert pred({"manual_id": 4, "manual_brand": "ACS"})
    assert not pred({"manual_id": 7, "manual_brand": "高创"})
    assert not pred({"manual_id": None, "customer": "某客户"})


def test_brand_scope_predicate_notes():
    """笔记侧（v9）：整篇标签命中 或 该块正文命中别名；客户名不再当品牌。"""
    pred = rag_service._scope_predicate(None, {"mode": "brand", "brands": ["高创"]})
    # 路径/标签整篇命中：正文没提品牌也算
    assert pred({"manual_id": None, "note_brands": ["高创"], "content": "换相步骤第一步"})
    # 混合售后笔记：块正文写了型号就算
    assert pred({"manual_id": None, "note_brands": [], "content": "CDHD 报警 E01 的处理顺序"})
    # 假命中：emacs 不是 ACS
    assert not pred({"manual_id": None, "note_brands": [], "content": "git config core.editor emacs"})
    # 客户名不作品牌依据
    assert not pred({"manual_id": None, "customer": "高创", "content": "普通记录"})


def _note_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE brand (name TEXT PRIMARY KEY, sort INTEGER, enabled INTEGER)")
    conn.executemany(
        "INSERT INTO brand VALUES (?, ?, 1)",
        [("高创", 0), ("ACS", 1), ("正运动", 2), ("Agito", 3)],
    )
    conn.execute("CREATE TABLE note_file (path TEXT PRIMARY KEY, tags TEXT)")
    conn.execute("CREATE TABLE chunk (id INTEGER PRIMARY KEY, note_path TEXT, content TEXT)")
    conn.execute(
        "CREATE TABLE note_brand (note_path TEXT, brand TEXT, source TEXT, updated_at TEXT,"
        " PRIMARY KEY (note_path, brand, source))"
    )
    return conn


def test_tag_note_by_path_tag_and_content():
    conn = _note_conn()
    # 1) 文件夹归类 → path 整篇命中
    conn.execute("INSERT INTO note_file VALUES ('D:/Notes/高创/换相.md', NULL)")
    conn.executemany(
        "INSERT INTO chunk (note_path, content) VALUES (?, ?)",
        [("D:/Notes/高创/换相.md", "换相步骤第一步"), ("D:/Notes/高创/换相.md", "第二步")],
    )
    assert ("高创", "path") in branding.tag_note(conn, "D:/Notes/高创/换相.md")

    # 2) tags 里显式写品牌 → tag 整篇命中
    conn.execute("INSERT INTO note_file VALUES ('D:/Notes/memo.md', 'ACS, 调试')")
    conn.execute("INSERT INTO chunk (note_path, content) VALUES ('D:/Notes/memo.md', '无关正文')")
    assert ("ACS", "tag") in branding.tag_note(conn, "D:/Notes/memo.md")

    # 3) 混合笔记：ACS 段多、CDHD 只一段 → 只标 ACS 的内容标签
    conn.execute("INSERT INTO note_file VALUES ('D:/Notes/售后/20260825.md', NULL)")
    conn.executemany(
        "INSERT INTO chunk (note_path, content) VALUES (?, ?)",
        [("D:/Notes/售后/20260825.md", "ACS 状态字读取") for _ in range(5)]
        + [("D:/Notes/售后/20260825.md", "CDHD 参数恢复默认")],
    )
    tags = branding.tag_note(conn, "D:/Notes/售后/20260825.md")
    assert ("ACS", "content") in tags
    assert ("高创", "content") not in tags

    # 4) 短笔记：只有 1 块也算
    conn.execute("INSERT INTO note_file VALUES ('D:/Notes/短.md', NULL)")
    conn.execute("INSERT INTO chunk (note_path, content) VALUES ('D:/Notes/短.md', 'DDHD 上电报警')")
    assert ("高创", "content") in branding.tag_note(conn, "D:/Notes/短.md")

    # 5) 假命中（emacs）不达标
    conn.execute("INSERT INTO note_file VALUES ('D:/Notes/数据库.md', NULL)")
    conn.executemany(
        "INSERT INTO chunk (note_path, content) VALUES (?, ?)",
        [("D:/Notes/数据库.md", "core.editor emacs 配置") for _ in range(4)]
        + [("D:/Notes/数据库.md", "索引结构与范式") for _ in range(6)],
    )
    assert branding.tag_note(conn, "D:/Notes/数据库.md") == []
    conn.close()


def test_manual_brands_survive_retag():
    conn = _note_conn()
    path = "D:/Notes/ACS/读写变量.md"
    conn.execute("INSERT INTO note_file VALUES (?, NULL)", (path,))
    conn.execute("INSERT INTO chunk (note_path, content) VALUES (?, 'ACS 变量读写')", (path,))
    branding.tag_note(conn, path)
    branding.set_manual_brands(conn, path, ["高创"])
    before = set(branding.note_brands_of(conn, path))
    assert {"ACS", "高创"} <= before
    # 重算后人工标签仍在
    branding.tag_note(conn, path)
    after = set(branding.note_brands_of(conn, path))
    assert "高创" in after and "ACS" in after
    # 清空人工标签只影响 manual
    branding.set_manual_brands(conn, path, [])
    assert "高创" not in set(branding.note_brands_of(conn, path))
    conn.close()


def test_retag_all_updates_manual_only():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE brand (name TEXT PRIMARY KEY, sort INTEGER, enabled INTEGER)")
    conn.executemany(
        "INSERT INTO brand VALUES (?, ?, 1)",
        [("高创", 0), ("ACS", 1), ("正运动", 2), ("Agito", 3)],
    )
    conn.execute("CREATE TABLE manual (id INTEGER PRIMARY KEY, path TEXT, brand TEXT, status TEXT, updated_at TEXT)")
    conn.executemany(
        "INSERT INTO manual VALUES (?, ?, NULL, 'ready', NULL)",
        [
            (1, "C:/kb/SPiiPlus.NET-Library.pdf"),
            (2, "C:/kb/ZBasic编程手册.pdf"),
            (3, "C:/kb/unknown.pdf"),
        ],
    )
    result = branding.retag_all(conn)
    assert result["updated"] == 2
    rows = {r["id"]: r["brand"] for r in conn.execute("SELECT id, brand FROM manual")}
    assert rows == {1: "ACS", 2: "正运动", 3: None}
    conn.close()
