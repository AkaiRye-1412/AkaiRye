"""本周整理：/api/weekly/*。

点侧栏「本周整理」→ 扫本周（周一~周日）售后笔记的日期小节 → 写一份 txt 进草稿箱，
前端拿到 path 后直接把草稿箱面板切到这份文件上。

为什么落 .txt 而不是 .md：用户要的是「一份可以直接发出去的整理」，纯文本不会被
Markdown 渲染改写；草稿箱为此放开了 .txt 的读取（列表/打开/保存都支持）。
"""

from datetime import date, datetime
from sqlite3 import Connection

from fastapi import APIRouter, Depends, HTTPException

from app.api.deps import get_db
from app.services import vault
from app.services import weekly_digest

router = APIRouter(prefix="/api/weekly", tags=["weekly"])


def _draft_root(conn: Connection):
    try:
        return vault.draft_dir(conn)
    except (KeyError, OSError) as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "path_invalid", "message": "vault 路径未配置，无法写入草稿箱"},
        ) from exc


@router.get("/digest")
def preview_digest(conn: Connection = Depends(get_db)) -> dict:
    """只生成不落盘：给「先看看这周有什么」用，也方便排查口径问题。"""
    text, meta = weekly_digest.build(conn, date.today())
    return {"content": text, **meta}


@router.post("/digest")
def make_digest(conn: Connection = Depends(get_db)) -> dict:
    """生成并写入草稿箱：文件名固定「本周整理 YYYY-MM-DD.txt」，同一天再点覆盖。"""
    text, meta = weekly_digest.build(conn, date.today())
    root = _draft_root(conn)
    root.mkdir(parents=True, exist_ok=True)
    target = root / f"本周整理 {date.today().isoformat()}.txt"
    target.write_bytes(text.encode("utf-8"))
    return {
        "path": target.as_posix(),
        "content": text,
        "updated_at": datetime.fromtimestamp(target.stat().st_mtime).astimezone().isoformat(
            timespec="seconds"
        ),
        **meta,
    }
