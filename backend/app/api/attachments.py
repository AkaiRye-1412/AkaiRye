"""附件（图片）上传与读取：/api/attachments/*。

只有两个动作：
- POST   上传一张图（multipart），算出内容指纹落盘，返回可直接插入的 markdown；
- GET    按文件名直出字节（内容寻址 → 可长期缓存）。

没有 DELETE：附件是内容寻址的，可能被多篇笔记同时引用，删一张图不该由调用方决定。
孤儿清理由后续的清理任务按 `attachment` 表 + 正文引用反查，进 .trash 而不是直接删。
"""

from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from sqlite3 import Connection

from app.api.deps import get_db
from app.services import attachments

router = APIRouter(prefix="/api/attachments", tags=["attachments"])

# 与正文里写的路径同形的别名路由：`_attachments/<年>/<name>`。
# 正文是给 Obsidian 看的 vault 相对路径，浏览器也会照原样去请求它；如果这里没有实体路由，
# SPA 兜底会返回 index.html（200 + text/html），`<img>` 就变成裂图——而且不报错，很难查。
# 有了这条，图片地址自己就成立：不依赖前端是否把路径改写成 /api/attachments/...，
# 也就不会因为浏览器还挂着旧版前端而失效。
raw_router = APIRouter(tags=["attachments"])


def _file_response(target: Path) -> FileResponse:
    """内容寻址 ⇒ 同名同内容，可设 immutable 长缓存。"""
    return FileResponse(
        target,
        media_type=attachments.mime_of(target),
        headers={
            "Cache-Control": "public, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("", status_code=201)
async def upload_attachment(
    file: UploadFile = File(...),
    conn: Connection = Depends(get_db),
) -> dict:
    """上传一张图片（粘贴/拖入）。

    刻意按 content_type 白名单校验而不是看后缀：后缀能随便改，content_type 由浏览器
    按真实类型给，至少拦得住「把 .html 改名成 .png」这种顺手操作。
    """
    mime = (file.content_type or "").lower().split(";")[0].strip()
    if mime not in attachments.MIME_EXT:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "unsupported_type",
                "message": f"只支持 PNG / JPEG / WebP / GIF 图片（收到 {mime or '未知类型'}）",
            },
        )

    data = await file.read()
    if not data:
        raise HTTPException(
            status_code=400, detail={"code": "empty_file", "message": "图片内容为空"}
        )
    if len(data) > attachments.MAX_BYTES:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "file_too_large",
                "message": f"图片超过 {attachments.MAX_BYTES // (1024 * 1024)}MB 上限",
            },
        )

    try:
        return attachments.save(conn, data, mime, file.filename or "")
    except (KeyError, OSError) as exc:
        # KeyError = vault_root 未配置；OSError = 目录不可写（盘满/权限/云盘占位）
        raise HTTPException(
            status_code=400,
            detail={"code": "path_invalid", "message": f"vault 路径不可用，无法保存图片：{exc}"},
        ) from exc


@router.get("/ref", include_in_schema=False)
def get_asset_by_ref(
    ref: str = Query(..., min_length=1, max_length=600),
    conn: Connection = Depends(get_db),
) -> FileResponse:
    """按 Obsidian 的写法直出 vault 内的图片。

    为什么需要它：`![[Pasted image 20260606151551.png]]` 这类引用既没有内容寻址的文件名，
    也没有固定目录（用户在 Obsidian 里把附件扔在 `00 Attachment/`、`_attachments/`
    或者和笔记同级都有）。前端只能把原始引用整串带过来，由这里按
    「vault 相对路径 → 全库按文件名」两段解析（见 attachments.resolve_ref）。

    只出图片：解析函数对后缀做了白名单，越出 vault 的路径一律不认，
    所以这个口子拿不到 .md / .py / 配置文件。
    """
    target = attachments.resolve_ref(conn, ref)
    if target is None:
        raise HTTPException(
            status_code=404, detail={"code": "attachment_not_found", "message": "图片不存在"}
        )
    # 不能和内容寻址的附件一样设 immutable：同名文件（截图重名）内容是会变的
    return FileResponse(
        target,
        media_type=attachments.mime_of(target),
        headers={
            "Cache-Control": "private, max-age=300",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/{name}")
def get_attachment(name: str, conn: Connection = Depends(get_db)) -> FileResponse:
    """按文件名直出图片。

    文件名必须是 `<16位hex>.<png|jpg|webp|gif>`（正则校验），且只在 vault 的
    `_attachments` 下查找——不接受任何路径片段，目录穿越无从谈起。
    缓存设 immutable：内容寻址意味着同名文件的内容永不改变，换图必然换名。
    """
    target: Path | None = attachments.resolve(conn, name)
    if target is None:
        raise HTTPException(
            status_code=404, detail={"code": "attachment_not_found", "message": "图片不存在"}
        )
    return _file_response(target)


@raw_router.get("/_attachments/{year}/{name}", include_in_schema=False)
def get_attachment_by_vault_path(
    year: str, name: str, conn: Connection = Depends(get_db)
) -> FileResponse:
    """`/_attachments/<年>/<name>`：正文里的相对路径原样可请求。

    年份只做形状校验（4 位数字），真正定位仍按内容寻址的文件名走磁盘，
    所以正文里即使年份写错也照样能显示——文件名全局唯一。
    """
    if not (len(year) == 4 and year.isdigit()):
        raise HTTPException(
            status_code=404, detail={"code": "attachment_not_found", "message": "图片不存在"}
        )
    target: Path | None = attachments.resolve(conn, name)
    if target is None:
        raise HTTPException(
            status_code=404, detail={"code": "attachment_not_found", "message": "图片不存在"}
        )
    return _file_response(target)
