"""代码仓库只读（M6 / FR-GIT · 三期 · 04 文档 7 章落位：/api/repos）。

- GET    /api/repos                列表（普通在前、隐藏在后；hidden 默认不返回）
- POST   /api/repos/refresh        扫描 + 刷新状态（发现仓库、读 git 只读状态）
- PATCH  /api/repos?path=          隐藏 / 恢复显示（display: normal|hidden）
- DELETE /api/repos?path=          从列表移除（软删；磁盘不动）
- POST   /api/repos/open-folder?path=  用系统文件管理器打开仓库目录
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlite3 import Connection

from app.api.deps import get_db
from app.services import git_service

router = APIRouter(prefix="/api/repos", tags=["repos"])


class RepoPatch(BaseModel):
    display: str  # normal | hidden


@router.get("")
def list_repos(include_hidden: bool = False, conn: Connection = Depends(get_db)) -> list[dict]:
    return git_service.list_repos(conn, include_hidden=include_hidden)


@router.post("/refresh")
def refresh(conn: Connection = Depends(get_db)) -> dict:
    try:
        return git_service.refresh(conn)
    except git_service.GitUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": "git_unavailable", "message": str(exc)},
        ) from exc


@router.patch("")
def patch_repo(
    path: str = Query(..., description="仓库绝对路径"),
    body: RepoPatch = None,
    conn: Connection = Depends(get_db),
) -> dict:
    # 用查询参数传 path，避免 {path:path} 贪婪匹配吞掉 /refresh 静态路由（曾导致 405）
    try:
        return git_service.set_display(conn, path, body.display)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "bad_request", "message": str(exc)},
        ) from exc
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail={"code": "resource_not_found", "message": "仓库不存在，请先刷新"},
        ) from exc


@router.delete("")
def delete_repo(
    path: str = Query(..., description="仓库绝对路径"),
    conn: Connection = Depends(get_db),
) -> dict:
    """从仓库列表移除（软删除）：记录标记为 removed，列表任何模式都不再返回。

    不删 git_repo 行、不碰磁盘——一删行，下次 30 分钟的自动刷新就把它当新仓库加回来了。
    """
    try:
        return git_service.remove_repo(conn, path)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail={"code": "resource_not_found", "message": "仓库不存在，请先刷新"},
        ) from exc


@router.post("/open-folder")
def open_folder(
    path: str = Query(..., description="仓库绝对路径"),
    conn: Connection = Depends(get_db),
) -> dict:
    """用系统文件管理器打开仓库目录（资源管理器 / Finder / xdg-open）。

    只允许打开已入库的仓库路径，防止借接口打开任意目录。
    """
    try:
        return git_service.open_folder(conn, path)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail={"code": "resource_not_found", "message": "仓库目录不存在，请先刷新"},
        ) from exc
    except OSError as exc:
        raise HTTPException(
            status_code=500,
            detail={"code": "internal_error", "message": f"打开文件夹失败：{exc}"},
        ) from exc
