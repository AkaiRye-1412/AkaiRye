"""框架冒烟测试：应用可创建、数据库迁移可执行、核心端点可访问。"""

from fastapi.testclient import TestClient

from app.main import create_app


def _client() -> TestClient:
    # 以上下文管理器使用，确保 lifespan（数据库迁移）执行
    return TestClient(create_app())


def test_app_boots() -> None:
    with _client() as client:
        resp = client.get("/api/system/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["db_ready"] is True
        assert "counts" in data


def test_config_masked() -> None:
    with _client() as client:
        resp = client.get("/api/config")
        assert resp.status_code == 200
        for section in ("llm", "embedding"):
            body = resp.json()[section]
            assert "api_key" not in body          # 明文密钥永不出后端（NFR-SEC-03）
            assert "api_key_set" in body


def test_brands_derived_from_db_roots() -> None:
    """产品列表由「数据库索引位置」文件夹派生，缺失的品牌「高创」继续由数据兜底。

    这是 v8 预置枚举撤掉后的新口径（2026-12-13 用户确认）：E:\\ACS → ACS、
    E:\\Agito\\Agito使用手册 → Agito；E:\\catalog 不产生产品，但其下的高创手册
    仍在 manual.brand 里，所以高创不能从列表里消失（否则下次扫描会被洗成未分类）。
    """
    with _client() as client:
        client.put("/api/config", json={
            "paths": {"db_roots": ["E:/ACS", "E:/Agito/Agito使用手册", "E:/catalog"]},
        })
        # 尚无手册：只列文件夹派生的两个
        names = [b["name"] for b in client.get("/api/brands").json()]
        assert names == ["ACS", "Agito"]
        from app.db import database
        conn = database.connect()
        try:
            conn.execute(
                "INSERT INTO manual (path, name, brand, status, updated_at)"
                " VALUES ('E:/catalog/ASD/CASD-EC.pdf', 'CASD-EC', '高创', 'ready', '2026-12-13T00:00:00Z')"
            )
            conn.commit()
        finally:
            conn.close()
        names = [b["name"] for b in client.get("/api/brands").json()]
        assert names == ["ACS", "Agito", "高创"]
