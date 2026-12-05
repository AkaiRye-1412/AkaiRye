"""联网搜索（博查 Web Search）：连通性测试 / 当前状态。

为什么单独开一个路由：
- 设置页要能**不保存先测**（填了 Key 直接点「测试连接」），所以这里接受表单里的临时
  api_key / base_url，空值回落到已存配置（密钥永不出后端的同一套语义）；
- 问答链路自己不调这些接口——rag_service 内部直接走 search_service.search()，
  少一次 HTTP 自调用。

契约：
- POST /api/search/test → 200 {ok, provider, count, elapsed_ms, first} 或 {ok:false, error}；
  失败也返回 200（与 /config/test-llm 一致：连通性测试不是业务错误）。
"""

import logging
from sqlite3 import Connection

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.api.deps import get_db
from app.services import search_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/search", tags=["search"])


class SearchTestIn(BaseModel):
    query: str = ""
    api_key: str = ""
    base_url: str = ""


@router.get("/status")
def status(conn: Connection = Depends(get_db)) -> dict:
    """当前联网兜底状态（设置页首屏用，不触发任何外部调用）。"""
    p = search_service.search_params(conn)
    return {
        "enabled": p["enabled"],
        "ready": bool(p["enabled"] and p["api_key"]),
        "provider": p["provider"],
        "api_key_set": bool(p["api_key"]),
        "count": p["count"],
        "max_chars": p["max_chars"],
        "freshness": p["freshness"],
    }


@router.post("/test")
def test(body: SearchTestIn, conn: Connection = Depends(get_db)) -> dict:
    """测试博查连通（不落库）。api_key / base_url 留空 = 用已保存配置。"""
    key = body.api_key.strip()
    if key == "******":
        key = ""
    result = search_service.probe(
        conn, body.query, api_key=key or None, base_url=body.base_url.strip() or None,
    )
    if not result.get("ok"):
        logger.info("联网搜索测试失败：%s", str(result.get("error"))[:160])
    return result
