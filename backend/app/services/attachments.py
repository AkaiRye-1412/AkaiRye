"""附件（图片）：vault 内 `_attachments/` 的内容寻址存储。

为什么是文件，不是 BLOB：
- 笔记正文本身就是磁盘上的 .md（vault 是唯一真相源），图片跟正文同处一棵目录树，
  云盘同步 / 换电脑 / 备份时一起走，不会出现「正文在、图在库里」的分裂；
- 内容寻址天然幂等：两台机器各贴同一张图，算出的文件名一样，云盘自动合并，
  不会产出「截图 (1).png」这种冲突副本。

md 里写 `![](<vault 相对路径>)`，即 `_attachments/2026/<sha>.webp`：
- **Obsidian 认得**：它按「相对当前笔记 → 再按 vault 根路径」两段解析，
  路径带 `_attachments/` 前缀就能在整棵树里定位到唯一的那个文件；
  写 `attachment://` 这类自定义协议则只有本站渲染器认识，外部编辑器一律裂图。
- **不写「相对当前笔记」的 `../..`**：草稿转笔记（`vault.promote_draft`）会移动文件
  并按标题改名，层级一变 `../..` 就指错；vault 根相对路径与位置无关。
- 文件名本身是内容寻址（sha256 前 16 位），全局唯一，所以本站渲染时只取 basename
  换成 `/api/attachments/<name>` 即可，不需要知道它落在哪一年。

DB 的 `attachment` 表只做元数据（孤儿清理、统计），**读取不依赖它**：
换机器只搬 vault 不搬库，图片照样能显示。

目录名用下划线开头（`_attachments`）而不是 `.attachments`：部分云盘客户端会把
点开头的目录当隐藏项跳过，「图片同步不过去」属于最难排查的那类问题。
"""

import hashlib
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from app.services import vault

ATTACH_DIR_NAME = "_attachments"
MAX_BYTES = 20 * 1024 * 1024  # 单张 20MB 上限：超了基本是抓屏工具存了整屏 bmp

# 只收内联图片必需的四种；刻意不收 svg——SVG 能在同源下执行脚本，
# 这是唯一一种"看起来是图片、其实是页面"的格式，不值得为它开口子。
MIME_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}

# 文件名格式（内容寻址：sha256 前 16 位 + 白名单后缀）。GET 用它挡目录穿越。
NAME_RE = re.compile(r"^[0-9a-f]{16}\.(?:png|jpg|webp|gif)$")

MIME_BY_EXT = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}


def attach_root(conn) -> Path:
    """附件根目录：`<vault>/_attachments`（随 vault 走，和笔记同生命周期）。

    vault_root 为空时**必须报错**而不是落到 cwd：`Path('')` 会静默解析成当前目录，
    在 backend 下跑起来就会把图存到程序目录里，事后没人找得到。
    """
    root = vault.vault_root(conn)
    if not str(root).strip() or str(root) == str(Path.cwd().resolve()):
        raise KeyError("vault_root 未配置")
    return (root / ATTACH_DIR_NAME).resolve()


def short_id(data: bytes) -> str:
    """内容指纹：sha256 前 16 位（64 bit，几十万张图内撞不了），够短，写进 md 不碍眼。"""
    return hashlib.sha256(data).hexdigest()[:16]


def mime_of(path: Path) -> str:
    return MIME_BY_EXT.get(path.suffix.lower(), "application/octet-stream")


def find(conn, name: str) -> Path | None:
    """按文件名找已存在的附件（磁盘优先，不查库）。

    先看年度子目录，再看根目录——后者是早期无年份分层的兼容位。
    vault 未配置时返回 None（读取侧按"图片不存在"处理，不抛光 500）。
    """
    if not NAME_RE.match(name):
        return None
    try:
        root = attach_root(conn)
    except (KeyError, OSError):
        return None
    if not root.is_dir():
        return None
    for p in root.glob(f"*/{name}"):
        if p.is_file():
            return p
    p = root / name
    return p if p.is_file() else None


# ---- 按 Obsidian 的引用写法找图（`![[Pasted image 1.png]]` / `![](00 Attachment/a.png)`）----
#
# 用户在 Obsidian 里粘贴的图，文件名是「Pasted image 20260606151551.png」这种自由文本，
# 落在 `00 Attachment/` 之类的目录，既不是内容寻址、也不一定知道自己在哪。
# Obsidian 的解析口径是「先按 vault 根相对路径找，找不到再按文件名全库匹配（取层级最浅的）」，
# 这里照抄，才能让老笔记不改一个字就显示出来。

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}

# 全库按文件名找图时跳过的目录：都是几千上万个非图片文件，走一遍纯浪费。
SKIP_DIRS = {".git", ".obsidian", ".trash", "node_modules", "__pycache__", ".venv"}

# 文件名 → 绝对路径。只在进程内缓存，vault 换了根就重建；
# 命中不到时再重建一次，覆盖「刚拖进去一张图」的情况。
_NAME_INDEX: dict[str, Path] = {}
_NAME_INDEX_ROOT: Path | None = None


def _build_name_index(root: Path) -> dict[str, Path]:
    index: dict[str, Path] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for fn in filenames:
            if Path(fn).suffix.lower() not in IMAGE_SUFFIXES:
                continue
            p = Path(dirpath) / fn
            key = fn.lower()
            prev = index.get(key)
            # 同名多份（截图重名很常见）：取层级最浅的，与 Obsidian「shortest path」一致
            if prev is None or len(p.parts) < len(prev.parts):
                index[key] = p
    return index


def _name_index(root: Path, refresh: bool = False) -> dict[str, Path]:
    global _NAME_INDEX, _NAME_INDEX_ROOT
    if refresh or _NAME_INDEX_ROOT != root:
        _NAME_INDEX = _build_name_index(root)
        _NAME_INDEX_ROOT = root
    return _NAME_INDEX


def resolve_ref(conn, ref: str) -> Path | None:
    """把正文里的图片引用解析成磁盘路径（只解析图片，永不返回别的文件）。

    接受两种写法，都按 Obsidian 的规则：
    - vault 相对路径：`00 Attachment/a.png`、`./a.png`；
    - 裸文件名：`Pasted image 20260606151551.png`（全库按名找）。
    解析结果必须仍在 vault 内 —— 越界、非图片、不存在一律 None（按 404 处理）。
    """
    ref = (ref or "").strip().strip('"').strip("'").replace("\\", "/")
    while ref.startswith("./"):
        ref = ref[2:]
    ref = ref.lstrip("/")
    if not ref or ref.startswith("#"):
        return None
    try:
        root = vault.vault_root(conn).resolve()
    except (KeyError, OSError):
        return None
    if not root.is_dir():
        return None

    def _ok(p: Path) -> Path | None:
        try:
            real = p.resolve()
        except OSError:
            return None
        if not real.is_file() or real.suffix.lower() not in IMAGE_SUFFIXES:
            return None
        return real if real.is_relative_to(root) else None

    direct = _ok(root / ref)
    if direct is not None:
        return direct

    name = ref.rsplit("/", 1)[-1].lower()
    if not name:
        return None
    hit = _name_index(root).get(name)
    if hit is not None:
        found = _ok(hit)
        if found is not None:
            return found
    # 可能是刚拖进来的图：重建一次索引再试，避免要重启服务才看得到
    hit = _name_index(root, refresh=True).get(name)
    return _ok(hit) if hit is not None else None


def _alt_of(orig_name: str) -> str:
    """图片 alt：取原文件名主干，去掉会截断 markdown 的字符。

    剪贴板来的 File.name 往往是一串 sha（Chrome 给 blob 起的名字），
    直接当 alt 会在 Obsidian/WPS 里显示成一行乱码，这种情况换成「截图」。
    """
    stem = Path(orig_name or "").stem
    stem = re.sub(r"[\[\]()\r\n]+", " ", stem).strip()
    if re.fullmatch(r"[0-9a-f]{16,}", stem, re.I):
        stem = "截图"
    return stem[:40] or "图片"


def _rel_to_vault(conn, path: Path) -> str:
    """vault 根相对路径（posix）。正文里写它：Obsidian 按 vault 根能解析，本站渲染再换接口地址。"""
    try:
        return path.relative_to(vault.vault_root(conn)).as_posix()
    except (ValueError, KeyError, OSError):
        return path.as_posix()


def _record(conn, name: str, target: Path, mime: str, size: int, orig_name: str) -> None:
    """记元数据（幂等）。表只用于统计与孤儿清理，缺行不影响图片显示。"""
    rel = _rel_to_vault(conn, target)
    conn.execute(
        "INSERT OR IGNORE INTO attachment (name, rel_path, mime, size, orig_name, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            name,
            rel,
            mime,
            size,
            (orig_name or "")[:200],
            datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        ),
    )
    conn.commit()


def save(conn, data: bytes, mime: str, orig_name: str = "") -> dict:
    """落盘（内容寻址 + 去重）。返回前端直接用的 {name, url, md, ...}。

    - 同内容已存在 → 不重写文件，只补元数据（云盘里同一张图反复粘贴不会涨体积）；
    - 先写 `.part` 再原子改名：云盘/杀软/索引线程永远读不到半截 PNG。
    """
    ext = MIME_EXT[mime]
    name = short_id(data) + ext
    existing = find(conn, name)
    deduped = existing is not None

    if existing is None:
        root = attach_root(conn)
        folder = root / datetime.now().strftime("%Y")
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / name
        tmp = folder / f".{name}.part"
        tmp.write_bytes(data)
        tmp.replace(target)
    else:
        target = existing

    _record(conn, name, target, mime, len(data), orig_name)
    alt = _alt_of(orig_name)
    # 正文写 vault 相对路径而非 attachment://：同一份 md 在 Obsidian 里也能直接显示。
    # 文件名全局唯一，本站渲染时只取 basename 就能换成 /api/attachments/<name>。
    return {
        "name": name,
        "url": f"/api/attachments/{name}",
        "md": f"![{alt}]({_rel_to_vault(conn, target)})",
        "mime": mime,
        "size": len(data),
        "deduped": deduped,
    }


def resolve(conn, name: str) -> Path | None:
    """读取用：只认白名单格式 + vault 内真实存在的文件。"""
    return find(conn, name)
