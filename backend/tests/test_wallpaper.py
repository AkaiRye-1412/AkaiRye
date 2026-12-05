"""背景图片（外观）测试：目录列举、直出、上传去重、路径安全、配置落库。

只碰 config.ui 与临时目录，不触碰真实 data/backgrounds。
"""

import base64
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


@pytest.fixture()
def client():
    tmp = Path(tempfile.mkdtemp(prefix="wb_test_wallpaper_"))
    client = TestClient(create_app())
    client.__enter__()
    # 目录配置是真实库字段：用例结束必须清回空，否则下一次打开设置页会指向临时目录
    yield client, tmp
    client.put("/api/config", json={"ui": {"wallpaper_dir": "", "wallpaper": ""}})
    client.__exit__(None, None, None)


def _upload(client, path: Path, name: str = "wall.png") -> dict:
    with path.open("rb") as fh:
        return client.post(
            "/api/wallpaper/upload", files=[("files", (name, fh, "image/png"))]
        ).json()


def test_upload_then_list_and_serve(client):
    client, tmp = client
    client.put("/api/config", json={"ui": {"wallpaper_dir": str(tmp)}})

    r = _upload(client, _png())
    assert r["saved"] == ["wall.png"]

    listing = client.get("/api/wallpaper").json()
    assert listing["exists"] is True
    assert [i["name"] for i in listing["items"]] == ["wall.png"]
    assert listing["current"] == ""

    got = client.get("/api/wallpaper/file", params={"name": "wall.png"})
    assert got.status_code == 200
    assert got.headers["content-type"] == "image/png"
    assert got.content == PNG_1PX


def test_same_name_upload_does_not_overwrite(client):
    client, tmp = client
    client.put("/api/config", json={"ui": {"wallpaper_dir": str(tmp)}})

    _upload(client, _png())
    second = _upload(client, _png())
    assert second["saved"] == ["wall-1.png"]
    names = [i["name"] for i in client.get("/api/wallpaper").json()["items"]]
    assert names == ["wall-1.png", "wall.png"]


def test_non_image_upload_rejected(client):
    client, tmp = client
    client.put("/api/config", json={"ui": {"wallpaper_dir": str(tmp)}})

    bad = client.post(
        "/api/wallpaper/upload", files=[("files", ("x.txt", b"hello", "text/plain"))]
    )
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "unsupported_type"


def test_path_traversal_blocked(client):
    client, tmp = client
    client.put("/api/config", json={"ui": {"wallpaper_dir": str(tmp)}})
    (tmp / "secret.env").write_text("KEY=1", encoding="utf-8")

    r = client.get("/api/wallpaper/file", params={"name": "../secret.env"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "bad_name"


def test_missing_file_404(client):
    client, tmp = client
    client.put("/api/config", json={"ui": {"wallpaper_dir": str(tmp)}})
    assert client.get("/api/wallpaper/file", params={"name": "nope.png"}).status_code == 404


def test_delete_removes_file_and_lists_again(client):
    client, tmp = client
    client.put("/api/config", json={"ui": {"wallpaper_dir": str(tmp)}})
    _upload(client, _png())

    r = client.delete("/api/wallpaper", params={"name": "wall.png"})
    assert r.status_code == 200
    body = r.json()
    assert body["deleted"] == "wall.png"
    assert body["cleared"] is False
    # 临时目录在 8.3 短名（ADMINI~1）下 str() 与真实路径不一致，按 resolve 比
    assert Path(body["dir"]).resolve() == tmp.resolve()
    assert not (tmp / "wall.png").exists()
    assert client.get("/api/wallpaper").json()["items"] == []


def test_delete_current_wallpaper_falls_back_to_default(client):
    client, tmp = client
    client.put("/api/config", json={"ui": {"wallpaper_dir": str(tmp), "wallpaper": "wall.png"}})
    _upload(client, _png())

    r = client.delete("/api/wallpaper", params={"name": "wall.png"})
    assert r.json()["cleared"] is True
    cfg = client.get("/api/config").json()["ui"]
    assert cfg["wallpaper"] == ""
    # 目录仍然保留，只清当前选择
    assert Path(cfg["wallpaper_dir"]).resolve() == tmp.resolve()
    assert client.get("/api/wallpaper").json()["current"] == ""


def test_delete_missing_or_illegal_name(client):
    client, tmp = client
    client.put("/api/config", json={"ui": {"wallpaper_dir": str(tmp)}})

    assert client.delete("/api/wallpaper", params={"name": "nope.png"}).status_code == 404
    bad = client.delete("/api/wallpaper", params={"name": "../secret.env"})
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "bad_name"


def test_wallpaper_saved_in_config(client):
    client, tmp = client
    client.put("/api/config", json={"ui": {"wallpaper": "wall.png"}})
    assert client.get("/api/config").json()["ui"]["wallpaper"] == "wall.png"
    assert client.get("/api/wallpaper").json()["current"] == "wall.png"


def _png() -> Path:
    """上传源图放在独立临时目录：不能落在背景目录里，否则会被列进 items 干扰断言。"""
    d = Path(tempfile.mkdtemp(prefix="wb_test_wp_src_"))
    p = d / "src.png"
    p.write_bytes(PNG_1PX)
    return p
