"""背景图片（外观）：目录、列表、原图直出、上传、删除。

外观不属于知识库，图片就放在普通目录里：设置页填一个目录 → 把图片丢进去 →
点缩略图即时切换。当前选择存 config.ui：

    {"wallpaper_dir": "E:/AkaiRye/backgrounds", "wallpaper": "akari.jpg"}

`wallpaper` 为空 = 用前端内置的 /bg.jpg。换图只改配置，热生效不用重启。
"""

from pathlib import Path
from sqlite3 import Connection
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse

from app.api.deps import get_db
from app.core import paths
from app.services import config_service

router = APIRouter(prefix="/api/wallpaper", tags=["wallpaper"])

# 浏览器 <img> 能直接显示的位图；SVG 刻意不收（能内嵌脚本，等同放一个本地网页进来）
EXT_MIME: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".avif": "image/avif",
}
MAX_BYTES = 40 * 1024 * 1024   # 单张 40MB：再大对背景来说没有意义，只拖慢首屏


def default_dir() -> Path:
    """没设目录时用数据目录下的 backgrounds/：跟着运行数据走，不散落在源码树里。"""
    return paths.DATA_DIR / "backgrounds"


def _cfg(conn: Connection) -> dict:
    return config_service.get_raw(conn, "ui")


def _dir_of(raw: str | None) -> Path:
    s = (raw or "").strip()
    return Path(s) if s else default_dir()


def _resolve(dir_raw: str | None, name: str) -> Path:
    """把文件名安全地落到目录里：只认纯文件名，防 `../` 越界读到别处。"""
    if not name or name in (".", "..") or "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, detail={"code": "bad_name", "message": "文件名不合法"})
    base = _dir_of(dir_raw)
    target = base / name
    try:
        real = target.resolve(strict=True)
        base_real = base.resolve()
    except OSError as exc:
        raise HTTPException(
            404, detail={"code": "not_found", "message": f"背景图不存在：{name}"}
        ) from exc
    if real.parent != base_real:
        raise HTTPException(400, detail={"code": "bad_name", "message": "文件名不合法"})
    return real


def _item(path: Path) -> dict | None:
    try:
        st = path.stat()
    except OSError:
        return None
    # mtime 进 query 做缓存分片：同一文件名换了内容也不会吃到旧图
    return {
        "name": path.name,
        "url": f"/api/wallpaper/file?name={quote(path.name)}&v={int(st.st_mtime)}",
        "size": st.st_size,
        "mtime": int(st.st_mtime),
    }


@router.get("")
def list_wallpapers(
    dir_path: str | None = Query(None, alias="dir", description="预览某个目录，不落库"),
    conn: Connection = Depends(get_db),
) -> dict:
    """列出可选背景图。传 `dir` 时只看这个目录（用于「选完目录先看一眼」）。"""
    cfg = _cfg(conn)
    raw = dir_path if dir_path is not None else str(cfg.get("wallpaper_dir") or "")
    base = _dir_of(raw)
    items: list[dict] = []
    if base.is_dir():
        for p in sorted(base.iterdir(), key=lambda x: x.name.lower()):
            if not p.is_file() or p.suffix.lower() not in EXT_MIME:
                continue
            it = _item(p)
            if it:
                items.append(it)
    return {
        "dir": str(base),
        "exists": base.is_dir(),
        "default_dir": str(default_dir()),
        "current": str(cfg.get("wallpaper") or ""),
        "items": items,
    }


@router.get("/file")
def get_wallpaper_file(
    name: str = Query(..., description="目录内的文件名"),
    dir_path: str | None = Query(None, alias="dir"),
    conn: Connection = Depends(get_db),
) -> FileResponse:
    """直出背景图原图。

    `no-cache` 而不是长缓存：同名图重新上传后要能立刻看到新内容；
    FileResponse 自带 ETag / Last-Modified，浏览器复验是 304，不吃带宽。
    """
    cfg = _cfg(conn)
    target = _resolve(dir_path if dir_path is not None else str(cfg.get("wallpaper_dir") or ""), name)
    mime = EXT_MIME.get(target.suffix.lower())
    if not mime:
        raise HTTPException(400, detail={"code": "unsupported_type", "message": "不支持的图片格式"})
    return FileResponse(
        target,
        media_type=mime,
        headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
    )


@router.delete("")
def delete_wallpaper(
    name: str = Query(..., description="目录内的文件名"),
    conn: Connection = Depends(get_db),
) -> dict:
    """从背景目录里删掉一张图。

    - 只认目录内的纯文件名（`_resolve` 同一套校验），`../` 越界一律 400；
    - 删的正好是当前在用的那张 → 顺手把 config.ui.wallpaper 清空，回落到内置壁纸，
      否则下次启动会指向一个已经不在的文件，背景直接变黑；
    - 不做回收站：背景图目录就是用户自己挑的普通文件夹，删了在资源管理器里也能找回。
    """
    cfg = _cfg(conn)
    target = _resolve(str(cfg.get("wallpaper_dir") or ""), name)
    if target.suffix.lower() not in EXT_MIME:
        raise HTTPException(400, detail={"code": "unsupported_type", "message": "不支持的图片格式"})
    try:
        target.unlink()
    except OSError as exc:
        raise HTTPException(
            400, detail={"code": "delete_failed", "message": f"删除失败：{exc.strerror or exc}"}
        ) from exc

    cleared = False
    if str(cfg.get("wallpaper") or "") == target.name:
        # save_many 是「合并」：只动 wallpaper，wallpaper_dir 原样保留
        config_service.save_many(conn, {"ui": {"wallpaper": ""}})
        cleared = True
    return {"deleted": target.name, "cleared": cleared, "dir": str(target.parent)}


def _safe_name(filename: str, mime: str) -> str:
    """只保留主名 + 规范后缀：浏览器给的 filename 可能带路径、控制字符或怪后缀。"""
    stem = Path(filename or "wallpaper").stem
    stem = "".join(ch for ch in stem if ch.isalnum() or ch in "-_ .()（）").strip(" .") or "wallpaper"
    ext = next((e for e, m in EXT_MIME.items() if m == mime), "")
    if not ext:
        raw = Path(filename or "").suffix.lower()
        ext = raw if raw in EXT_MIME else ".jpg"
    return f"{stem[:60]}{ext}"


@router.post("/upload", status_code=201)
async def upload_wallpapers(
    files: list[UploadFile] = File(...),
    conn: Connection = Depends(get_db),
) -> dict:
    """把图片存进当前背景目录（目录不存在就建），返回落盘的文件名。

    刻意按 content_type 白名单校验：后缀能改，content_type 由浏览器按真实类型给。
    """
    if not files:
        raise HTTPException(400, detail={"code": "no_files", "message": "没有收到文件"})
    cfg = _cfg(conn)
    base = _dir_of(str(cfg.get("wallpaper_dir") or ""))
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise HTTPException(
            400, detail={"code": "bad_dir", "message": f"目录不可写：{base}（{exc.strerror or exc}）"}
        ) from exc

    saved: list[str] = []
    for f in files:
        mime = (f.content_type or "").lower().split(";")[0].strip()
        if mime not in EXT_MIME.values():
            raise HTTPException(
                400,
                detail={
                    "code": "unsupported_type",
                    "message": f"只支持 JPG / PNG / WebP / GIF / BMP（收到 {mime or '未知类型'}）",
                },
            )
        data = await f.read()
        if len(data) > MAX_BYTES:
            raise HTTPException(
                400, detail={"code": "too_large", "message": "单张图片超过 40MB，请先压缩"}
            )
        name = _safe_name(f.filename or "", mime)
        target = base / name
        # 重名不覆盖：加 -1 / -2 后缀，避免手滑把正在用的背景覆盖掉
        i = 1
        while target.exists():
            target = base / f"{Path(name).stem}-{i}{Path(name).suffix}"
            i += 1
        try:
            target.write_bytes(data)
        except OSError as exc:
            raise HTTPException(
                400, detail={"code": "write_failed", "message": f"写入失败：{exc.strerror or exc}"}
            ) from exc
        saved.append(target.name)
    return {"saved": saved, "dir": str(base)}
