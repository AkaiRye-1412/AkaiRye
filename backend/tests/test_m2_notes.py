"""M2 售后笔记读写测试：扫描缓存 / 新建 / 冲突三选 / 状态变更 / 路径越界。"""

import shutil
from datetime import date
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def client(monkeypatch):
    """临时 vault + 配置注入；测试结束恢复配置。"""
    tmp = Path(tempfile.mkdtemp(prefix="wb_test_vault_"))
    notes_dir = tmp / "客户售后问题"
    notes_dir.mkdir(parents=True)
    # 预置一份存量笔记（含完整头部；字节写入避免 Windows 换行翻译）
    (notes_dir / "星河纸业-复卷机张力控制异常.md").write_bytes(
        ("---\nname: 星河纸业\nproject: 复卷机张力控制异常\nstatus: 进行中\n"
         "start_date: 2026-10-28\nupdated: 2026-11-24\n---\n\n# 复卷机张力控制异常\n\n正文。\n").encode("utf-8")
    )
    # 预置一份缺头部字段的笔记（head_ok=0）
    (notes_dir / "无头笔记.md").write_bytes("# 只有正文\n".encode("utf-8"))
    # 预置一份真实形态的售后卡片（v2 兼容口径：name/time/tags/description，无 project/status/start_date）
    (notes_dir / "20260818.md").write_bytes(
        ("---\nname: 长峰机电210\ntime: 2026-08-18-Tue 19:17\ntags:\n  - NBA2000\n  - mphase\n"
         "description: 直线电机不同位置mphase不同\nProperty: 售后卡\n---\n\n"
         "# mphase变化\n\n## 现象\n\n在不同位置，换相角度一直变。\n").encode("utf-8")
    )

    client = TestClient(create_app())
    client.__enter__()

    client.put("/api/config", json={"paths": {"vault_root": str(tmp), "notes_folder": "客户售后问题"}})
    yield client, notes_dir

    client.__exit__(None, None, None)
    client.put("/api/config", json={"paths": {"vault_root": "", "notes_folder": "客户售后问题"}})
    shutil.rmtree(tmp, ignore_errors=True)


def test_list_notes_scans_vault(client):
    c, _ = client
    resp = c.get("/api/notes")
    assert resp.status_code == 200
    notes = {n["path"]: n for n in resp.json()}
    assert "星河纸业-复卷机张力控制异常.md" in notes
    assert notes["星河纸业-复卷机张力控制异常.md"]["customer"] == "星河纸业"
    assert notes["星河纸业-复卷机张力控制异常.md"]["status"] == "active"
    assert notes["星河纸业-复卷机张力控制异常.md"]["head_ok"] == 1
    assert notes["无头笔记.md"]["head_ok"] == 0
    assert "name" in notes["无头笔记.md"] or notes["无头笔记.md"]["customer"] is None


def test_create_note_template_and_conflict(client):
    c, notes_dir = client
    resp = c.post("/api/notes", json={"customer": "华瑞包装", "project_name": "涂布机伺服报警E-07"})
    assert resp.status_code == 201
    row = resp.json()
    assert row["path"] == "华瑞包装-涂布机伺服报警E-07.md"
    assert row["customer"] == "华瑞包装"
    assert row["status"] == "active"
    # FR-NOTE-10：模板带固定头部 + 日期小节
    text = (notes_dir / "华瑞包装-涂布机伺服报警E-07.md").read_text(encoding="utf-8")
    assert text.startswith("---\nname: 华瑞包装\nproject: 涂布机伺服报警E-07\nstatus: 进行中\n")
    # 正文与 vault 既有售后卡片同构：`# 标题` + 引用行 + `## 小节`（不能用 **粗体** + --- 的扁平写法）
    # 小节顺序：配置 → 现象 → 排查 → 处理 → 待跟进（2026-12-04 用户把「排查步骤/注意/后续」改名）
    assert "# 涂布机伺服报警E-07\n\n> 售后支持卡片 |\n## 配置\n\n## 现象\n\n## 排查\n" in text
    for label in ("现象", "配置", "排查", "处理", "待跟进"):
        assert f"\n## {label}\n" in text
    assert "---\n\n..." not in text
    # 重名 409 path_conflict
    dup = c.post("/api/notes", json={"customer": "华瑞包装", "project_name": "涂布机伺服报警E-07"})
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "path_conflict"


def test_save_and_conflict_three_choices(client):
    c, notes_dir = client
    info = c.get("/api/notes/星河纸业-复卷机张力控制异常.md").json()
    base_hash = info["content_hash"]

    # 1) 正常保存（base_hash 一致）
    new_content = info["content"].replace("正文。", "正文已更新。")
    resp = c.put("/api/notes/星河纸业-复卷机张力控制异常.md", json={"content": new_content, "base_hash": base_hash})
    assert resp.status_code == 200
    assert resp.json()["saved"] is True
    on_disk = (notes_dir / "星河纸业-复卷机张力控制异常.md").read_text(encoding="utf-8")
    assert "正文已更新。" in on_disk

    # 2) 外部修改后再保存（旧 hash）→ 409 edit_conflict（FR-NOTE-05 禁止静默覆盖）
    (notes_dir / "星河纸业-复卷机张力控制异常.md").write_bytes("---\nname: 外部\nproject: 外部改\nstatus: 进行中\nstart_date: 2026-01-01\nupdated: 2026-11-25\n---\n外部改动\n".encode("utf-8"))
    conflict = c.put("/api/notes/星河纸业-复卷机张力控制异常.md", json={"content": new_content, "base_hash": base_hash})
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "edit_conflict"

    # 3) ?force=true = 用我的覆盖
    forced = c.put("/api/notes/星河纸业-复卷机张力控制异常.md?force=true", json={"content": new_content, "base_hash": base_hash})
    assert forced.status_code == 200

    # 4) ?reload=true = 重新加载，返回服务器当前内容
    reloaded = c.put("/api/notes/星河纸业-复卷机张力控制异常.md?reload=true", json={"content": "x"})
    assert reloaded.status_code == 200
    # 保存时 frontmatter 的 updated 字段自动刷新为当天（FR-NOTE-03 最近更新语义）
    assert "正文已更新。" in reloaded.json()["content"]
    assert f"updated: {date.today().isoformat()}" in reloaded.json()["content"]

    # 5) 另存副本：不动原文件，冲突时自动加后缀
    sa = c.post("/api/notes/星河纸业-复卷机张力控制异常.md/save-as", json={"content": new_content})
    assert sa.status_code == 201
    assert sa.json()["path"].endswith("-副本.md") or sa.json()["path"] != "星河纸业-复卷机张力控制异常.md"
    assert (notes_dir / "星河纸业-复卷机张力控制异常.md").exists()


def test_project_status_patch(client):
    c, notes_dir = client
    resp = c.patch("/api/projects/星河纸业-复卷机张力控制异常.md", json={"status": "archived"})
    assert resp.status_code == 200
    text = (notes_dir / "星河纸业-复卷机张力控制异常.md").read_text(encoding="utf-8")
    assert "status: 已归档" in text
    assert "正文" in text  # FR-NOTE-09 只改头部不碰正文

    # 项目列表聚合
    projects = c.get("/api/projects").json()
    target = [p for p in projects if p["project_name"] == "复卷机张力控制异常"]
    assert target and target[0]["status"] == "archived" and target[0]["customer"] == "星河纸业"

    bad = c.patch("/api/projects/星河纸业-复卷机张力控制异常.md", json={"status": "x"})
    assert bad.status_code == 422


def test_path_outside_root(client):
    c, _ = client
    # 服务层直测：越界路径必须被拒绝（api-rules 第 6 节）
    import pytest as _pytest

    from app.services import vault as _vault

    conn = _vault.config_service.get_raw  # noqa: F841 —— 仅确认模块可用
    from app.db.database import connect as _connect

    conn = _connect()
    try:
        with _pytest.raises(_vault.PathOutsideRoot):
            _vault.safe_rel_path(conn, "../secret.md")
        with _pytest.raises(_vault.PathOutsideRoot):
            _vault.safe_rel_path(conn, "a/../../secret.md")
    finally:
        conn.close()
    # API 层：另存副本携带越界建议路径 → 400
    resp = c.post(
        "/api/notes/星河纸业-复卷机张力控制异常.md/save-as",
        json={"content": "x", "suggested_path": "../evil.md"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "path_outside_root"


def test_history_endpoint(client):
    c, notes_dir = client
    c.get("/api/notes")  # 触发重扫，建立缓存基线
    resp = c.get("/api/notes/星河纸业-复卷机张力控制异常.md/history")
    assert resp.status_code == 200
    body = resp.json()
    assert body["externally_modified"] is False
    # 外部修改后检测为 True
    (notes_dir / "星河纸业-复卷机张力控制异常.md").write_text("changed", encoding="utf-8")
    resp2 = c.get("/api/notes/星河纸业-复卷机张力控制异常.md/history")
    assert resp2.json()["externally_modified"] is True


def test_card_note_fields(client):
    """真实售后卡片口径（v2）：name/time/tags/description，无 project/status/start_date。

    - head_ok 必须为 1（卡片只要求 name，不再判「缺头」）；
    - 标题取正文 H1，摘要取 description，标签拆成列表，日期由文件名推断。
    """
    c, _ = client
    note = {n["path"]: n for n in c.get("/api/notes").json()}["20260818.md"]
    assert note["head_ok"] == 1
    assert note["note_mode"] == "card"
    assert note["customer"] == "长峰机电210"
    assert note["note_title"] == "mphase变化"
    assert note["summary"] == "直线电机不同位置mphase不同"
    assert note["tags"] == "NBA2000, mphase"
    assert note["start_date"] == "2026-08-18"
    assert note["status"] == "active"  # 无 status 视为进行中


def test_meta_patch_head_fields(client):
    """FR-NOTE-03/11：改头部字段不动正文；冲突 409；非法值 400。"""
    c, notes_dir = client
    path = "20260818.md"
    target = notes_dir / path
    info = c.get(f"/api/notes/{path}").json()
    body_before = info["content"].split("---\n", 2)[-1]

    resp = c.patch(
        f"/api/notes/{path}/meta",
        json={"customer": "长峰机电", "status": "archived", "base_hash": info["content_hash"]},
    )
    assert resp.status_code == 200
    after = target.read_text(encoding="utf-8")
    assert "name: 长峰机电" in after
    assert "status: 已归档" in after
    assert "tags:\n  - NBA2000" in after  # 列表字段原样保留
    # 正文逐字不变（头部改写不影响 body）
    assert after.split("---\n", 2)[-1].strip() == body_before.strip()

    # 头部字段缓存同步：状态与客户已更新
    note = {n["path"]: n for n in c.get("/api/notes").json()}[path]
    assert note["status"] == "archived" and note["customer"] == "长峰机电"

    # 旧 hash → 409（禁止静默覆盖）
    stale = c.patch(f"/api/notes/{path}/meta", json={"customer": "别人家的", "base_hash": info["content_hash"]})
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "edit_conflict"

    # force=true 覆盖
    forced = c.patch(
        f"/api/notes/{path}/meta",
        json={"customer": "长峰机电", "force": True, "base_hash": info["content_hash"]},
    )
    assert forced.status_code == 200

    # 非法状态 / 空客户 → 400
    bad = c.patch(f"/api/notes/{path}/meta", json={"status": "done"})
    assert bad.status_code == 400
    empty = c.patch(f"/api/notes/{path}/meta", json={"customer": "   "})
    assert empty.status_code == 400


def test_project_rename_syncs_h1_title(client):
    """项目名改名要同步正文 H1：列表标题取 H1，只改 frontmatter 会出现「名字没变」。"""
    c, notes_dir = client
    path = "星河纸业-复卷机张力控制异常.md"
    info = c.get(f"/api/notes/{path}").json()
    assert info["note_title"] == "复卷机张力控制异常"

    resp = c.patch(
        f"/api/notes/{path}/meta",
        json={"project_name": "卷绕机张力控制", "base_hash": info["content_hash"]},
    )
    assert resp.status_code == 200
    # 文件按规范一并改名（客户-项目名.md）
    path = resp.json()["path"]
    assert path == "星河纸业-卷绕机张力控制.md"
    text = (notes_dir / path).read_text(encoding="utf-8")
    assert "project: 卷绕机张力控制" in text
    assert "# 卷绕机张力控制\n" in text
    assert "正文。" in text  # 其余正文逐字保留

    note = {n["path"]: n for n in c.get("/api/notes").json()}[path]
    assert note["project_name"] == "卷绕机张力控制"
    assert note["note_title"] == "卷绕机张力控制"


def test_project_rename_keeps_custom_h1(client):
    """H1 与旧项目名不一致（自定义标题）时不改正文，避免误改用户措辞。"""
    c, notes_dir = client
    path = "聚康-点胶机.md"
    (notes_dir / path).write_bytes(
        ("---\nname: 聚康\nproject: 点胶机\nstatus: 进行中\nstart_date: 2026-12-01\n"
         "updated: 2026-12-01\n---\n\n# 点胶机调试记录\n\n正文。\n").encode("utf-8")
    )
    info = c.get(f"/api/notes/{path}").json()
    resp = c.patch(
        f"/api/notes/{path}/meta",
        json={"project_name": "3D打印", "base_hash": info["content_hash"]},
    )
    assert resp.status_code == 200
    text = (notes_dir / resp.json()["path"]).read_text(encoding="utf-8")
    assert "project: 3D打印" in text
    assert "# 点胶机调试记录" in text  # 自定义标题保持原样


def test_rename_project_moves_file_and_references(client):
    """改项目名：文件按 {客户}-{项目名}.md 重命名，note_file / chunk / 品牌标签路径一起迁移。"""
    import sqlite3

    from app.core import paths

    c, notes_dir = client
    old = "星河纸业-复卷机张力控制异常.md"
    new = "星河纸业-绕组张力控制.md"
    info = c.get(f"/api/notes/{old}").json()

    db = sqlite3.connect(paths.db_path())
    db.execute(
        "INSERT INTO chunk (source_type, note_path, seq, title_path, content, content_hash,"
        " model_id, dim, status, indexed_at)"
        " VALUES ('note', ?, 0, '复卷机张力控制异常', '内容', 'h', 'stub', 8, 'ready', '2026-12-04T00:00:00+00:00')",
        (old,),
    )
    db.execute(
        "INSERT INTO note_brand (note_path, brand, source, updated_at) VALUES (?, 'ACS', 'manual', '2026-12-04')",
        (old,),
    )
    db.commit()
    db.close()

    resp = c.patch(
        f"/api/notes/{old}/meta",
        json={"project_name": "绕组张力控制", "base_hash": info["content_hash"]},
    )
    assert resp.status_code == 200
    assert resp.json()["path"] == new
    assert resp.json()["renamed_from"] == old
    assert not (notes_dir / old).exists() and (notes_dir / new).is_file()

    listed = [n["path"] for n in c.get("/api/notes").json()]
    assert new in listed and old not in listed

    db = sqlite3.connect(paths.db_path())
    assert db.execute("SELECT count(*) FROM chunk WHERE note_path=?", (old,)).fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM chunk WHERE note_path=?", (new,)).fetchone()[0] == 1
    assert db.execute("SELECT brand FROM note_brand WHERE note_path=?", (new,)).fetchone() == ("ACS",)
    db.close()


def test_rename_skips_custom_filename(client):
    """文件名不是「客户-项目名」规范时，改项目名只改头部，不动文件。"""
    c, notes_dir = client
    path = "20260818.md"  # 卡片：按日期命名，无 project 字段
    info = c.get(f"/api/notes/{path}").json()
    resp = c.patch(
        f"/api/notes/{path}/meta",
        json={"customer": "长峰机电", "base_hash": info["content_hash"]},
    )
    assert resp.status_code == 200
    assert resp.json()["path"] == path
    assert "renamed_from" not in resp.json()
    assert (notes_dir / path).is_file()


def test_rename_skips_when_target_exists(client):
    """目标文件名已存在时不改名（绝不覆盖别人的笔记）。"""
    c, notes_dir = client
    (notes_dir / "星河纸业-目标名.md").write_bytes(
        "---\nname: 星河纸业\nproject: 目标名\nstatus: 进行中\nstart_date: 2026-12-01\nupdated: 2026-12-01\n---\n\n# 目标名\n"
        .encode("utf-8")
    )
    old = "星河纸业-复卷机张力控制异常.md"
    info = c.get(f"/api/notes/{old}").json()
    resp = c.patch(
        f"/api/notes/{old}/meta",
        json={"project_name": "目标名", "base_hash": info["content_hash"]},
    )
    assert resp.status_code == 200
    assert resp.json()["path"] == old  # 头部字段改了，文件名字保持
    assert (notes_dir / old).is_file()
    assert "project: 目标名" in (notes_dir / old).read_text(encoding="utf-8")


def test_status_patch_adds_missing_field(client):
    """卡片没有 status 字段时，归档自动补写该键（不要求先跑存量整理）。"""
    c, notes_dir = client
    assert "status:" not in (notes_dir / "20260818.md").read_text(encoding="utf-8")
    resp = c.patch("/api/projects/20260818.md", json={"status": "archived"})
    assert resp.status_code == 200
    text = (notes_dir / "20260818.md").read_text(encoding="utf-8")
    assert "status: 已归档" in text
    assert "# mphase变化" in text  # 正文仍在

    # 恢复
    back = c.patch("/api/projects/20260818.md", json={"status": "active"})
    assert back.status_code == 200
    assert "status: 进行中" in (notes_dir / "20260818.md").read_text(encoding="utf-8")


def test_apply_head_updates_preserves_layout():
    """头部改写单元测试：缺键追加、有键替换、正文与空行习惯保持不变。"""
    from app.services import vault

    original = "---\nname: A\ntags:\n  - x\n---\n\n# 标题\n\n正文\n"
    out = vault._apply_head_updates(original, {"status": "进行中", "name": "B"})
    assert out.startswith("---\nname: B\ntags:\n  - x\nstatus: 进行中\n---\n\n# 标题")
    assert out.endswith("\n\n正文\n")

    no_head = "# 只有正文\n"
    out2 = vault._apply_head_updates(no_head, {"name": "C"})
    assert out2 == "---\nname: C\n---\n\n# 只有正文\n"


def test_delete_note_moves_to_trash(client):
    """FR-NOTE-12：删除 = 移入 vault 根目录 .trash/，文件可还原，缓存与索引同步清理。"""
    c, notes_dir = client
    assert c.get("/api/notes").status_code == 200

    resp = c.delete("/api/notes/无头笔记.md")
    assert resp.status_code == 200
    body = resp.json()
    assert body["deleted"] is True
    assert body["path"] == "无头笔记.md"
    assert body["trashed_to"].startswith(".trash/")

    # 原文件消失、列表不再出现、再读 404
    assert not (notes_dir / "无头笔记.md").exists()
    assert "无头笔记.md" not in {n["path"] for n in c.get("/api/notes").json()}
    assert c.get("/api/notes/无头笔记.md").status_code == 404

    # 回收目录里留着同名后缀的副本（可拖回原目录还原），内容不变
    trash = notes_dir.parent / ".trash"
    kept = list(trash.glob("*-无头笔记.md"))
    assert len(kept) == 1
    assert kept[0].read_text(encoding="utf-8") == "# 只有正文\n"


def test_delete_note_missing_and_outside(client):
    """删除不存在 / 越界路径的语义与其它接口一致：404、400。"""
    c, _ = client
    assert c.delete("/api/notes/不存在.md").status_code == 404
    # 编码后的 ../ 才能到达路由（httpx 会先归一化裸路径），越界由 safe_rel_path 拦下
    outside = c.delete("/api/notes/..%2F..%2Fetc%2Fpasswd.md")
    assert outside.status_code in (400, 404)


def test_create_note_in_custom_folder(client):
    """随手笔记扩展：folder 指定 vault 内自定义子目录，笔记写入该目录并出现在列表。"""
    c, notes_dir = client
    # 无斜杠条目 = 售后目录下的子目录（相对路径主键，直接进售后列表）
    resp = c.post(
        "/api/notes",
        json={"customer": "随手记", "project_name": "会议纪要", "folder": "随手笔记"},
    )
    assert resp.status_code == 201
    row = resp.json()
    assert row["path"] == "随手笔记/随手记-会议纪要.md"

    # 文件确实落在 vault_root/客户售后问题/随手笔记/ 下
    target = notes_dir / "随手笔记" / "随手记-会议纪要.md"
    assert target.exists()
    assert target.read_text(encoding="utf-8").startswith("---\nname: 随手记\n")

    # 出现在售后笔记列表（售后目录内的笔记都属于「我的笔记」）
    paths = {n["path"] for n in c.get("/api/notes").json()}
    assert row["path"] in paths

    # 含斜杠条目 = vault 根下相对路径（绝对路径主键，走外部知识库白名单）
    resp2 = c.post(
        "/api/notes",
        json={"customer": "随手记", "project_name": "灵感", "folder": "日常/灵感"},
    )
    assert resp2.status_code == 201
    row2 = resp2.json()
    assert row2["path"].endswith("日常/灵感/随手记-灵感.md")
    # 该 vault 内目录已被自动纳入白名单
    wl = c.get("/api/kb/whitelist").json()
    assert "日常/灵感" in wl["folders"]
    # 不在「售后笔记索引位置」内的笔记不进售后列表（只做知识库索引）
    paths2 = {n["path"] for n in c.get("/api/notes").json()}
    assert row2["path"] not in paths2

    # 越界：vault 之外的绝对目录被拦截
    bad = c.post("/api/notes", json={"customer": "X", "project_name": "Y", "folder": "../逃逸目录"})
    assert bad.status_code == 400


def test_create_memo_anywhere(client):
    """随手笔记：写到电脑任意绝对路径（不受 vault_root 限制），独立列表，不污染售后列表。"""
    import shutil
    import tempfile

    c, _ = client
    memo_dir = Path(tempfile.mkdtemp(prefix="wb_test_memo_")).resolve()

    # 创建随手记到 vault 之外的任意目录
    resp = c.post("/api/memos", json={"title": "会议要点", "body": "今天讨论了 A 方案", "folder": str(memo_dir)})
    assert resp.status_code == 201, resp.text
    row = resp.json()
    assert row["note_type"] == "memo"
    assert Path(row["path"]).parent == memo_dir

    # 文件确实落到该目录，简单格式（含 note_type: memo 标记）
    target = Path(row["path"])
    assert target.exists()
    content = target.read_text(encoding="utf-8")
    assert content.startswith("---\nnote_type: memo\n---")
    assert "# 会议要点" in content
    assert "今天讨论了 A 方案" in content

    # 出现在随手笔记列表
    memo_paths = {m["path"] for m in c.get("/api/memos").json()}
    assert row["path"] in memo_paths

    # 不出现在售后笔记列表
    notes_paths = {n["path"] for n in c.get("/api/notes").json()}
    assert row["path"] not in notes_paths

    # 能读取（复用 /api/notes/{path} 的 path-based 接口）
    get_resp = c.get(f"/api/notes/{row['path']}")
    assert get_resp.status_code == 200

    # 删除（软删除到 vault .trash）
    del_resp = c.delete(f"/api/notes/{row['path']}")
    assert del_resp.status_code == 200

    # 目录已被自动纳入白名单
    wl = c.get("/api/kb/whitelist").json()
    assert memo_dir.as_posix() in wl["folders"]

    shutil.rmtree(memo_dir, ignore_errors=True)


def test_create_memo_requires_folder(client):
    """随手笔记：folder 省略时写「随手笔记索引位置」的第 1 个（主位置）。"""
    c, _ = client
    resp = c.post("/api/memos", json={"title": "无目录随手记", "body": "正文"})
    assert resp.status_code == 201, resp.text
    row = resp.json()
    assert row["note_type"] == "memo"
    assert Path(row["path"]).name.startswith("无目录随手记")
    # 默认主位置 = vault_root/随手笔记
    assert "随手笔记" in Path(row["path"]).as_posix()


def test_promote_draft_to_memo(client):
    """草稿转存：写成 note_type=memo 的个人笔记、原草稿删除、同名冲突不覆盖且不删草稿。"""
    c, tmp = client
    memo_dir = Path(tempfile.mkdtemp(prefix="wb_test_promote_")).resolve()
    try:
        draft = c.post("/api/drafts", json={"content": "# 转存测试\n\n第一段。\n\n## 小节\n- 一\n"}).json()
        assert Path(draft["path"]).name.startswith("转存测试")

        resp = c.post(
            "/api/drafts/promote",
            json={"path": draft["path"], "title": "转存测试", "folder": str(memo_dir)},
        )
        assert resp.status_code == 200, resp.text
        row = resp.json()["note"]
        assert row["note_type"] == "memo"

        target = Path(row["path"])
        assert target.parent == memo_dir
        text = target.read_text(encoding="utf-8")
        assert text.startswith("---\nnote_type: memo\n---")
        # 标题只出现一次（原草稿的 H1 被去掉，用弹窗标题重建）
        assert text.count("# 转存测试") == 1
        assert "第一段。" in text and "## 小节" in text

        # 草稿已删除，历史列表里也没有
        assert not Path(draft["path"]).exists()
        assert draft["path"] not in {d["path"] for d in c.get("/api/drafts").json()}
        # 进个人笔记列表，不进售后列表
        assert row["path"] in {m["path"] for m in c.get("/api/memos").json()}
        assert row["path"] not in {n["path"] for n in c.get("/api/notes").json()}

        # 同名再转：409，且草稿必须留着（失败不能把纸吃掉）
        draft2 = c.post("/api/drafts", json={"content": "# 转存测试\n\n第二张"}).json()
        dup = c.post(
            "/api/drafts/promote",
            json={"path": draft2["path"], "title": "转存测试", "folder": str(memo_dir)},
        )
        assert dup.status_code == 409
        assert dup.json()["error"]["code"] == "path_conflict"
        assert Path(draft2["path"]).exists()
        c.delete("/api/drafts", params={"path": draft2["path"]})
    finally:
        shutil.rmtree(memo_dir, ignore_errors=True)


def test_promote_draft_plain_title_line(client):
    """草稿首行没写 `#`、只是标题文字：转存后正文里不再重复同一行。"""
    c, _ = client
    memo_dir = Path(tempfile.mkdtemp(prefix="wb_test_promote2_")).resolve()
    try:
        draft = c.post("/api/drafts", json={"content": "纯标题行\n\n正文一句"}).json()
        resp = c.post(
            "/api/drafts/promote",
            json={"path": draft["path"], "title": "纯标题行", "folder": str(memo_dir)},
        )
        assert resp.status_code == 200, resp.text
        text = Path(resp.json()["note"]["path"]).read_text(encoding="utf-8")
        assert text.count("纯标题行") == 1
        assert "正文一句" in text
    finally:
        shutil.rmtree(memo_dir, ignore_errors=True)
