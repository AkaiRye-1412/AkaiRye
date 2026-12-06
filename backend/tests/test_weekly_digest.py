"""本周整理：日期小节 / 新建卡片保底 / 客户分行 / 图片剥离 / 落 txt 进草稿箱。"""

import tempfile
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


def _weekday(d: date) -> str:
    return ("周一", "周二", "周三", "周四", "周五", "周六", "周日")[d.weekday()]


@pytest.fixture()
def client(monkeypatch):
    tmp = Path(tempfile.mkdtemp(prefix="wb_test_weekly_"))
    notes_dir = tmp / "客户售后问题"
    notes_dir.mkdir(parents=True)
    memo_dir = tmp / "个人笔记"
    memo_dir.mkdir(parents=True)
    today = date.today()
    monday = today - timedelta(days=today.weekday())
    # 本周内取一天（周一；若今天就是周一则用今天），再取一个下周的日期排除
    in_week = monday
    outside = monday + timedelta(days=14)

    (notes_dir / "甲客户-贴标机.md").write_bytes(
        (
            "---\nname: 甲客户\nproject: 贴标机\nstatus: 进行中\n"
            f"start_date: {monday.isoformat()}\nupdated: {today.isoformat()}\n---\n\n"
            "# 贴标机\n\n## 现象\n建项时写的现象，不该被算进日期小节\n\n"
            f"## {in_week.isoformat()} 报警\n"
            "**现象**：\n标签偏移 3mm\n![截图](_attachments/2026/a.png)\n"
            "**排查**：\n检查传感器\n"
            "**处理**：\n更换传感器\n"
            "**结果**：\n偏移恢复\n"
            "**待跟进**：\n观察两天\n\n"
            f"## {outside.isoformat()} 下周的事\n"
            "**现象**：\n这条属于下周，不该出现\n"
            "**处理**：\n无需处理\n"
        ).encode("utf-8")
    )
    (notes_dir / "乙客户-封箱机.md").write_bytes(
        (
            "---\nname: 乙客户\nproject: 封箱机\nstatus: 进行中\n"
            f"start_date: {monday.isoformat()}\nupdated: {today.isoformat()}\n---\n\n"
            "# 封箱机\n\n"
            f"## {in_week.isoformat()} 异响\n"
            "**现象**：\n运行时有异响\n"
            "**处理**：\n紧固皮带\n"
        ).encode("utf-8")
    )

    client = TestClient(create_app())
    client.__enter__()
    client.put(
        "/api/config",
        json={
            "paths": {
                "vault_root": str(tmp),
                "notes_folder": "客户售后问题",
                "memo_roots": [str(memo_dir)],
            }
        },
    )
    client.get("/api/notes")  # 触发一次扫描，让 note_file 有数据
    yield client, tmp
    client.__exit__(None, None, None)


@pytest.fixture()
def bare_client(monkeypatch):
    """本周新建但还没写任何日期小节的卡片（炬光-新项目 那种形态）。"""
    tmp = Path(tempfile.mkdtemp(prefix="wb_test_weekly_bare_"))
    notes_dir = tmp / "客户售后问题"
    notes_dir.mkdir(parents=True)
    memo_dir = tmp / "个人笔记"
    memo_dir.mkdir(parents=True)
    today = date.today()
    monday = today - timedelta(days=today.weekday())

    # 只有一个主段落（配置/现象/排查步骤），没有日期小节
    (notes_dir / "丙客户-新项目.md").write_bytes(
        (
            "---\nname: 丙客户\nproject: 新项目\nstatus: 进行中\n"
            f"start_date: {monday.isoformat()}\nupdated: {today.isoformat()}\n---\n\n"
            "# 新项目\n\n> 售后支持卡片 |\n"
            "## 配置\n- AGD155-EC\n- AXD280-100-AB\n"
            "## 现象\n- 使用探针回零，失败\n"
            "## 排查步骤\n- 通过 PCSuite 加载回零程序，LockSrc 一直是 32\n"
            "## 后续：\n"
        ).encode("utf-8")
    )
    # 老按日卡片：开始日期在几个月前，本周只被扫描刷新了 updated —— 不该翻上来
    (notes_dir / "丁客户-旧卡片.md").write_bytes(
        (
            "---\nname: 丁客户\nproject: 旧项目\nstatus: 已归档\n"
            f"start_date: {(monday - timedelta(days=60)).isoformat()}\n"
            f"updated: {today.isoformat()}\n---\n\n"
            "# 旧项目\n\n## 现象\n几个月前的老记录\n## 处理\n早就完事了\n"
        ).encode("utf-8")
    )
    # 刚点「插入今日小节」还没写字：空壳小节不占一行
    (notes_dir / "戊客户-空壳.md").write_bytes(
        (
            "---\nname: 戊客户\nproject: 空壳\nstatus: 进行中\n"
            f"start_date: {monday.isoformat()}\nupdated: {today.isoformat()}\n---\n\n"
            "# 空壳\n\n"
            f"## {monday.isoformat()} 待补充\n"
            "**现象**：\n\n**处理**：\n\n**结果**：\n\n**待跟进**：\n"
        ).encode("utf-8")
    )

    client = TestClient(create_app())
    client.__enter__()
    client.put(
        "/api/config",
        json={
            "paths": {
                "vault_root": str(tmp),
                "notes_folder": "客户售后问题",
                "memo_roots": [str(memo_dir)],
            }
        },
    )
    client.get("/api/notes")
    yield client, tmp
    client.__exit__(None, None, None)


def test_digest_only_counts_dated_sections(client):
    c, _ = client
    body = c.get("/api/weekly/digest").json()
    text = body["content"]
    assert body["count"] == 2  # 两篇各一个小节在本周（建项段与下周小节都不算）
    assert "建项时写的现象" not in text
    assert "这条属于下周" not in text
    # 图片剥掉，只留文字
    assert "![" not in text and "_attachments" not in text
    # 处理 + 结果 两段都要在
    assert "更换传感器" in text and "偏移恢复" in text
    assert "待跟进" not in text  # 未完成事项不写进「处理结果」


def test_digest_falls_back_to_start_date_when_no_sections(bare_client):
    """整篇没有日期小节的本周新建卡片，按开始日期补一条主段落摘要。"""
    c, _ = bare_client
    body = c.get("/api/weekly/digest").json()
    text = body["content"]
    monday = date.today() - timedelta(days=date.today().weekday())

    assert body["count"] == 1  # 丙客户补 1 条；丁（老卡片）、戊（空壳）都不算
    line = next(ln for ln in text.splitlines() if ln.startswith("- 丙客户"))
    assert "丙客户" in line
    assert "问题描述：使用探针回零，失败" in line
    # 没写「处理/结果」时退回「排查步骤」，且标题词不进正文
    assert "处理结果：通过 PCSuite 加载回零程序，LockSrc 一直是 32" in line
    # 老卡片即使 updated 是今天也不该被翻出来
    assert "丁客户" not in text and "几个月前的老记录" not in text
    # 配置型号不能被当成「现象」带进来
    assert "AGD155" not in text


def test_digest_skips_empty_section(bare_client):
    """刚插入还没写的日期小节不输出「问题描述：未记录」。"""
    c, _ = bare_client
    text = c.get("/api/weekly/digest").json()["content"]
    assert "未记录" not in text
    assert "戊客户" not in text


def test_digest_format_and_seven_days(client):
    c, _ = client
    text = c.get("/api/weekly/digest").json()["content"]
    monday = date.today() - timedelta(days=date.today().weekday())
    # 标题不带日期区间，每天的行也不带日期/项目名（用户要求：整理稿只留周一~周日 + 客户）
    assert text.splitlines()[0] == "本周整理"
    assert "（" not in text.splitlines()[0]
    assert "贴标机" not in text and "封箱机" not in text
    # 七天都要有一行（未来几天是「无记录」，方便看哪天没跟进）
    for i in range(7):
        d = monday + timedelta(days=i)
        assert any(ln.startswith(f"{_weekday(d)}") for ln in text.splitlines())
    # 同一天多个客户：星期字样只出现一次（独占一行当小标题），客户各占一个列表项
    assert any(ln == f"{_weekday(monday)}：" for ln in text.splitlines())
    items = [ln for ln in text.splitlines() if ln.startswith("- ")]
    assert len(items) == 2
    assert all("问题描述：" in ln and "处理结果：" in ln for ln in items)
    assert any("甲客户" in ln for ln in items) and any("乙客户" in ln for ln in items)
    # 不再有全角空格续行：折行交给渲染器，列表项自带悬挂缩进
    assert not any(ln.startswith("　") for ln in text.splitlines())
    # 正文里不再出现任何日期（文件名的日期足够定位这一周）
    assert monday.strftime("%m-%d") not in text
    assert date.today().strftime("%Y-%m-%d") not in text


def test_long_entry_keeps_one_line_per_customer():
    """超长一条也只占一行：不再按列硬折。

    用户 2026-12-06 反馈：按 112 列预折后，尾部剩下「LockSrc=31；」「IO重新初始化后正常；」
    这种极短残行，看着像又开了一条记录。现在一条记录就是一行，折行交给渲染器（草稿箱是
    Markdown 渲染，列表项的续行自动悬挂缩进）。
    """
    from app.services import weekly_digest as wd

    monday = date(2026, 11, 30)
    days = [monday + timedelta(days=i) for i in range(7)]
    entries = [
        {
            "day": monday, "weekday": "周一", "customer": "聚康", "project": "3D打印",
            "problem": "打印的圆不圆，反复调参无效，" * 4,
            "handling": "惯量比要做好适配，不然 pid 很难调，即使换各种模型效果也不明显；" * 3,
            "path": "聚康-3D打印.md",
        },
        {
            "day": monday, "weekday": "周一", "customer": "易高", "project": "玻璃切割",
            "problem": "驱动器报警 55.1", "handling": "重新换相后正常",
            "path": "易高-玻璃切割.md",
        },
    ]
    text, _ = wd.render(days, entries)
    lines = text.splitlines()

    # 两个客户 → 两个列表项，长度不限（短的那条也照样单独一行）
    items = [ln for ln in lines if ln.startswith(wd._BULLET)]
    assert len(items) == 2
    assert all(ln.endswith("；") for ln in items)
    # 问题描述与处理结果留在同一条里，不会被切成两行的「半条记录」
    assert all("问题描述：" in ln and "处理结果：" in ln for ln in items)
    # 没有任何续行（顶格的和全角缩进的都不该出现）
    assert not any(ln.startswith(("　", " ")) for ln in lines if ln)


def test_client_digest_fallback_format():
    """按客户汇总：`1、客户：问题（处理）；问题（处理）。`，客户按本周首次出现排序。

    LLM 不可用时用规则版兜底（不编造，只压缩原文），格式必须一致。
    """
    from app.services import weekly_digest as wd

    monday = date(2026, 11, 30)
    entries = [
        {"day": monday, "customer": "易高", "problem": "报警A3", "handling": "换风扇后正常"},
        {"day": monday, "customer": "聚康", "problem": "打印不圆", "handling": "适配惯量比"},
        {"day": monday, "customer": "易高", "problem": "回零异常", "handling": "改回零方式后正常"},
    ]
    order = wd.customer_order(entries)
    assert order == ["易高", "聚康"]
    assert wd._fallback_rows(entries, order) == [
        "1、易高：报警A3（换风扇后正常）；回零异常（改回零方式后正常）。",
        "2、聚康：打印不圆（适配惯量比）。",
    ]


def test_render_appends_client_digest_after_stats():
    """汇总段接在「—— 共 N 条」之后；整周没记录时整段不出现。"""
    from app.services import weekly_digest as wd

    monday = date(2026, 11, 30)
    days = [monday + timedelta(days=i) for i in range(7)]
    entries = [
        {"day": monday, "weekday": "周一", "customer": "易高", "project": "p",
         "problem": "报警A3", "handling": "换风扇后正常", "path": "a.md"},
    ]
    text, _ = wd.render(days, entries, "按客户汇总\n\n1、易高：报警A3（换风扇后正常）。")
    assert text.index("—— 共") < text.index("按客户汇总")
    assert text.rstrip().endswith("1、易高：报警A3（换风扇后正常）。")

    empty, _ = wd.render(days, [])
    assert "按客户汇总" not in empty


def test_digest_writes_txt_into_drafts(client):
    c, tmp = client
    resp = c.post("/api/weekly/digest")
    assert resp.status_code == 200
    body = resp.json()
    path = Path(body["path"])
    assert path.suffix == ".txt"
    assert path.name == f"本周整理 {date.today().isoformat()}.txt"
    assert path.is_file()
    assert path.read_bytes().decode("utf-8") == body["content"]

    # 草稿箱列表要能列出这份 txt，并能按路径打开
    items = c.get("/api/drafts").json()
    assert any(i["path"] == body["path"] for i in items)
    got = c.get("/api/drafts/content", params={"path": body["path"]})
    assert got.status_code == 200
    assert got.json()["content"] == body["content"]

    # 同一天再点一次：覆盖同一个文件，不产生副本
    again = c.post("/api/weekly/digest").json()
    assert again["path"] == body["path"]
    assert len([p for p in Path(body["path"]).parent.glob("*.txt")]) == 1


def test_txt_draft_can_be_saved_without_rename(client):
    """txt 保存要写回原文件：不能按一级标题改成 .md 名字。"""
    c, _ = client
    path = c.post("/api/weekly/digest").json()["path"]
    resp = c.put("/api/drafts", json={"path": path, "content": "# 手改的标题\n\n正文\n"})
    assert resp.status_code == 200
    assert resp.json()["path"] == path
    assert Path(path).read_bytes().decode("utf-8").startswith("# 手改的标题")
