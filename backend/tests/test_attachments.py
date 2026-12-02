"""附件（图片）测试：内容寻址落盘、去重、类型白名单、路径安全、与索引的隔离。"""

import base64
import re
import shutil
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

# 1x1 透明 PNG（合法图片字节，够 TestClient 与 FileResponse 走完整链路）
PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


@pytest.fixture()
def client():
    tmp = Path(tempfile.mkdtemp(prefix="wb_test_attach_"))
    (tmp / "客户售后问题").mkdir(parents=True)

    client = TestClient(create_app())
    client.__enter__()
    client.put("/api/config", json={"paths": {"vault_root": str(tmp), "notes_folder": "客户售后问题"}})
    yield client, tmp

    client.__exit__(None, None, None)
    # 配置表是真实库：改过的位置必须清回，否则污染后续用例
    client.put(
        "/api/config",
        json={
            "paths": {
                "vault_root": "",
                "notes_folder": "客户售后问题",
                "memo_roots": [],
                "after_sales_roots": [],
                "draft_roots": [],
            }
        },
    )
    shutil.rmtree(tmp, ignore_errors=True)


def test_upload_saves_content_addressed_file(client):
    c, root = client
    r = c.post("/api/attachments", files={"file": ("截图.png", PNG_1PX, "image/png")})
    assert r.status_code == 201, r.text

    row = r.json()
    # 内容寻址：文件名 = sha256 前 16 位 + 后缀
    assert len(row["name"]) == 20 and row["name"].endswith(".png")
    # 正文写 vault 相对路径（Obsidian 能直接解析），而不是 attachment:// 自定义协议
    assert re.fullmatch(rf"!\[截图\]\(_attachments/\d{{4}}/{row['name']}\)", row["md"]), row["md"]
    assert row["url"] == f"/api/attachments/{row['name']}"
    assert row["deduped"] is False

    files = list((root / "_attachments").glob(f"*/{row['name']}"))
    assert len(files) == 1 and files[0].read_bytes() == PNG_1PX
    assert files[0].parent.name.isdigit() and len(files[0].parent.name) == 4


def test_same_image_deduped(client):
    c, root = client
    a = c.post("/api/attachments", files={"file": ("a.png", PNG_1PX, "image/png")}).json()
    b = c.post("/api/attachments", files={"file": ("b.png", PNG_1PX, "image/png")}).json()

    assert a["name"] == b["name"]  # 同内容同文件名（云盘里不会产生 (1) 副本）
    assert b["deduped"] is True
    assert len(list((root / "_attachments").glob(f"*/{a['name']}"))) == 1


def test_get_serves_bytes_with_cache_header(client):
    c, _ = client
    row = c.post("/api/attachments", files={"file": ("a.png", PNG_1PX, "image/png")}).json()

    r = c.get(row["url"])
    assert r.status_code == 200
    assert r.content == PNG_1PX
    assert r.headers["content-type"] == "image/png"
    assert "immutable" in r.headers["cache-control"]
    assert r.headers["x-content-type-options"] == "nosniff"


def test_rejects_non_image_type(client):
    c, _ = client
    r = c.post("/api/attachments", files={"file": ("bad.png", b"<html>x</html>", "text/html")})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "unsupported_type"


def test_rejects_svg(client):
    """SVG 是同源可执行脚本，明确不收（避免"看起来是图、其实是页面"）。"""
    c, _ = client
    r = c.post(
        "/api/attachments",
        files={"file": ("x.svg", b"<svg xmlns='http://www.w3.org/2000/svg'/>", "image/svg+xml")},
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "unsupported_type"


def test_rejects_empty_file(client):
    c, _ = client
    r = c.post("/api/attachments", files={"file": ("a.png", b"", "image/png")})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "empty_file"


def test_get_rejects_path_traversal(client):
    c, root = client
    (root / "secret.md").write_text("机密", encoding="utf-8")

    # 白名单外的文件名（非 hex / 非图片后缀 / 不存在）一律 404
    for bad in ("secret.md", "0123456789abcdef.txt", "0123456789abcdef.png"):
        r = c.get(f"/api/attachments/{bad}")
        assert r.status_code == 404, f"{bad} 不应命中"

    # 带路径分隔的写法由文件名正则挡在服务层：拼不出 vault 外的路径
    from app.db import database
    from app.services import attachments as svc

    with database.get_conn() as conn:
        for bad in ("../secret.md", "../../secret.md", "2026/../../secret.md", "..%2Fsecret.md"):
            assert svc.find(conn, bad) is None


def test_attachments_dir_excluded_from_rescan(client):
    """_attachments 里的文件不建 note_file 行（图片不是笔记，哪怕是 .md）。"""
    from app.db import database
    from app.services import vault

    c, root = client
    deep = root / "_attachments" / "2026"
    deep.mkdir(parents=True)
    (deep / "x.md").write_text("# 不该出现在笔记列表\n", encoding="utf-8")
    (root / "客户售后问题" / "真笔记.md").write_text("# 真笔记\n正文\n", encoding="utf-8")

    with database.get_conn() as conn:
        vault.rescan_all(conn)

    with database.get_conn() as conn:
        rows = {r["path"] for r in conn.execute("SELECT path FROM note_file").fetchall()}
    assert any("真笔记.md" in p for p in rows)
    assert not any("x.md" in p and "_attachments" in p for p in rows)


def test_vault_relative_url_serves_bytes(client):
    """正文里写的 `_attachments/<年>/<name>` 必须能直接请求到图片字节。

    SPA 兜底会把这个路径当成前端路由返回 index.html（200 + text/html），
    `<img>` 于是裂图且不报错；这条别名路由就是为它兜底的。
    """
    c, root = client
    row = c.post("/api/attachments", files={"file": ("截图.png", PNG_1PX, "image/png")}).json()
    year = next(p.name for p in (root / "_attachments").iterdir() if p.is_dir())

    r = c.get(f"/_attachments/{year}/{row['name']}")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "image/png"
    assert r.content == PNG_1PX
    assert "immutable" in r.headers["cache-control"]

    # 年份形状不对 / 文件名不在白名单 → 404，而不是回落到 index.html
    assert c.get(f"/_attachments/26/{row['name']}").status_code == 404
    assert c.get(f"/_attachments/{year}/0123456789abcdef.png").status_code == 404
