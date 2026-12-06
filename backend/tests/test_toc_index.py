"""目录索引（toc_index）单元测试：标题判定 / 页码区间 / 问题匹配。

不依赖真实手册库：建内存表，手工塞 manual + manual_toc + manual_page，
覆盖「讲义类目录没编号」「假命中（2-gram 撞车）」「封面页不能当正文」三种坑。
"""
import sqlite3

from app.services import toc_index


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    toc_index.ensure_schema(conn)
    conn.execute(
        "CREATE TABLE manual (id INTEGER PRIMARY KEY, name TEXT, brand TEXT, pages INT, status TEXT)"
    )
    conn.execute(
        "CREATE TABLE manual_page (manual_id INT, page INT, title TEXT, chars INT, content TEXT)"
    )
    return conn


def _manual(conn, mid=109, name="【2-6-回零】Homing Methods", brand="ACS", pages=24):
    conn.execute("INSERT INTO manual VALUES (?,?,?,?, 'ready')", (mid, name, brand, pages))
    conn.execute("INSERT INTO manual VALUES (901, 'ZBasic编程手册', '正运动', 651, 'ready')")


def _toc(conn, mid, seq, level, title, page, page_end, source="heading"):
    conn.execute(
        "INSERT INTO manual_toc VALUES (?,?,?,?,?,?,?,?)",
        (mid, seq, level, title, title, page, page_end, source),
    )


# ---- 标题判定 -----------------------------------------------------------------

def test_heading_rejects_body_sentences_but_keeps_titles():
    ok = toc_index._ok_heading
    name = "【2-5-电子换相】ACS 电机换相原理及特殊处理"
    assert ok("Home at Current Position", name)
    assert ok("3.6 分配位置环的反馈来源", name)
    assert ok("什么是ACSPL+?", name)          # 疑问句是真章节，剥掉 ? 后保留
    # 正文行 / 步骤 / 文件名残片都不该进目录
    assert not ok("set FPOS(axis) = 0", name)
    assert not ok("电源是直流的，电枢电流却", name)
    assert not ok("及特殊处理", name)
    assert not ok("XCURI(axis) = 5", name)


def test_finalize_computes_page_end_by_next_same_level():
    entries = [
        {"level": 1, "title": "Home at Current Position", "page": 4},
        {"level": 2, "title": "使能电机(ENABLE)", "page": 7},
        {"level": 1, "title": "Home to Limit Switch", "page": 9},
        {"level": 1, "title": "Home to Home Switch", "page": 10},
    ]
    out = toc_index._finalize(entries, total_pages=24)
    span = {e["title"]: (e["page"], e["page_end"]) for e in out}
    assert span["Home at Current Position"] == (4, 8)   # 到下一同级（p9）前一页
    assert span["使能电机(ENABLE)"] == (7, 8)
    assert span["Home to Limit Switch"] == (9, 9)
    assert span["Home to Home Switch"] == (10, 24)      # 最后一节到手册末页


# ---- 问题 → 章节 ---------------------------------------------------------------

def test_lookup_hits_english_section_from_chinese_question():
    conn = _db()
    _manual(conn)
    _toc(conn, 109, 0, 1, "Homing Methods", 1, 3)
    _toc(conn, 109, 1, 1, "Home at Current Position", 4, 8)
    _toc(conn, 901, 0, 3, "DATUM -- 回零", 149, 153)
    hits = toc_index.lookup(conn, "ACS 回零", limit=3)
    assert hits, "中文『回零』应通过术语表扩成 homing 命中英文目录"
    top = hits[0]
    assert top["manual_id"] == 109            # 品牌收窄：不选正运动的 DATUM
    assert top["title"] == "Homing Methods"


def test_lookup_rejects_weak_ngram_collision():
    """「位置触发」的 2-gram「位置」撞上『关闭对位置误差检测』——不是真命中，必须丢。"""
    conn = _db()
    _manual(conn)
    _toc(conn, 109, 0, 2, "Home at Current Position / 关闭对位置误差检测的默认响应", 7, 8)
    assert toc_index.lookup(conn, "位置触发怎么配置") == []


def test_lookup_opens_deep_levels_only_for_identifiers():
    conn = _db()
    _manual(conn)
    _toc(conn, 109, 0, 1, "Homing Methods", 1, 3)
    _toc(conn, 109, 1, 3, "RSNAP", 436, 436)
    # 概念问题只到 1~2 级：不该把词条级 RSNAP 当章节
    assert all(h["level"] <= 2 for h in toc_index.lookup(conn, "ACS 回零"))
    # 标识符问题才放开到词条级
    hits = toc_index.lookup(conn, "RSNAP")
    assert hits and hits[0]["title"] == "RSNAP"


# ---- 章节 → 整页 ---------------------------------------------------------------

def test_pages_of_skips_cover_and_toc_pages():
    conn = _db()
    _manual(conn)
    conn.execute("INSERT INTO manual_page VALUES (109, 1, 'Homing Methods', 14, 'Homing Methods')")
    conn.execute(
        "INSERT INTO manual_page VALUES (109, 2, 'Homing', 285, ?)",
        ("回零对于几乎所有的运动控制系统都是很重要的步骤\n"
         "机械系统种类繁多，根据机械情况的不同，有许多不同的方法可以做系统回零" * 3,),
    )
    conn.execute(
        "INSERT INTO manual_page VALUES (109, 3, '目录', 400, ?)",
        ("1. Introduction ........ 3\n2. Homing ........ 9\n3. PEG ........ 21\n"
         "4. Mark ........ 33\n5. Limit ........ 41\n",),
    )
    sec = {"manual_id": 109, "title": "Homing Methods", "page": 1, "page_end": 4}
    pages = toc_index.pages_of(conn, sec, max_pages=3)
    got = [p["page"] for p in pages]
    assert 1 not in got, "封面（一行书名）不能当正文"
    assert 3 not in got, "点线目录页不能当正文"
    assert 2 in got
