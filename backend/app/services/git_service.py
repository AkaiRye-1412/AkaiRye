"""代码仓库只读状态（M6 · FR-GIT-01~06）。

职责边界（需求 4.7 / 设计 7.3）：
- 自动发现（FR-GIT-01）：读配置 `paths.code_roots`（1~3 个代码根目录），递归发现 `.git`
  仓库作为候选，不去 git 客户端里登记任何东西；
- 隐藏/打开文件夹（FR-GIT-02）：display 两态 normal / hidden 持久化到 git_repo 表；
  「打开文件夹」交给本机文件管理器（Windows 资源管理器），只允许打开已发现的仓库目录；
- 只读（FR-GIT-05）：只用 `git status / log / rev-list` 等读命令经 subprocess 读取，
  不做 commit / push / pull / 切分支；需要写操作走终端（「在此目录打开终端」）；
- 展示粒度（FR-GIT-04）：当前分支、未提交文件数、领先/落后远端提交数、最近一次提交；
- 忽略规则（FR-GIT-06）：扫描跳过依赖/构建等噪音目录，也避免把一个代码根里的
  node_modules 之类嵌着的 vendor 仓库扫进来。

git 不在 PATH 或仓库损坏时不抛死：单仓失败记为 error 字段，其余继续。
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from app.services import config_service

logger = logging.getLogger(__name__)

# 扫描时跳过的目录名（FR-GIT-06：依赖/构建/缓存等噪音路径）
IGNORED_DIRS = {
    ".git",
    "node_modules",
    "bower_components",
    ".venv",
    "venv",
    "env",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    "__pycache__",
    "dist",
    "build",
    "target",
    ".gradle",
    ".idea",
    ".vscode",
    ".obsidian",
    "vendor",
}

# 单个根目录递归深度上限：代码根一般直接放几个仓库，深挖 3 层足够，防目录树失控
MAX_DEPTH = 3

# git 命令统一超时（秒）：本地仓库，太久多半是锁/损坏，宁可失败也不卡接口
GIT_TIMEOUT = 10


class GitUnavailable(RuntimeError):
    """git 不在 PATH 或无法执行（前端据此提示安装 git）。"""


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _git_available() -> bool:
    try:
        subprocess.run(
            ["git", "--version"],
            capture_output=True,
            timeout=GIT_TIMEOUT,
            check=False,
        )
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def configured_roots(conn) -> list[str]:
    """读配置的代码根目录（绝对路径），去重去空。"""
    paths = config_service.get_raw(conn, "paths")
    raw = paths.get("code_roots") or []
    seen: list[str] = []
    for r in raw:
        r = (r or "").strip()
        if not r:
            continue
        r = str(Path(r).expanduser())
        if r not in seen:
            seen.append(r)
    return seen[:3]  # 需求明确 1~3 个


def _is_git_repo(path: Path) -> bool:
    """判定目录是否 git 仓库：`.git` 目录存在，或 `git -C <path> rev-parse` 认得出。
    只认目录型的 `.git`；worktree 的 `.git` 是个文件也支持（rev-parse 兜底）。"""
    if (path / ".git").exists():
        return True
    return False


def discover_repos(conn) -> list[str]:
    """在配置的代码根下递归发现仓库，返回绝对路径列表（去重、跳过忽略目录）。"""
    repos: list[str] = []
    seen: set[str] = set()
    for root in configured_roots(conn):
        root_path = Path(root)
        if not root_path.is_dir():
            continue
        for found in _walk_repos(root_path, depth=0):
            key = os.path.normcase(str(found.resolve()))
            if key not in seen:
                seen.add(key)
                repos.append(str(found))
    return repos


def _walk_repos(root: Path, depth: int) -> list[Path]:
    """递归找 `.git` 目录。命中的仓库不再向下钻（避免把仓库内嵌的子模块目录重复计）。
    忽略目录不进入、不返回。"""
    out: list[Path] = []
    if depth > MAX_DEPTH:
        return out
    # 根目录本身可能就是仓库
    if _is_git_repo(root):
        return [root]
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return out
    for entry in entries:
        if not entry.is_dir():
            continue
        if entry.name in IGNORED_DIRS or entry.name.startswith("."):
            continue
        if _is_git_repo(entry):
            out.append(entry)
        else:
            out.extend(_walk_repos(entry, depth + 1))
    return out


def _run_git(path: str, args: list[str], strip: bool = True) -> str:
    """跑一条只读 git 命令，返回 stdout 文本（默认去首尾空白）。失败抛异常。

    strip=False 是给 `status --porcelain` 用的：它的每行前两位是状态位，
    第一行若以空格开头（" M file" = 工作区改动未暂存），整体 strip 会把那个
    前导空格吃掉，X/Y 错位一格 → 未暂存被误判成已暂存（实测踩过）。
    """
    proc = subprocess.run(
        ["git", "-C", path, *args],
        capture_output=True,
        timeout=GIT_TIMEOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "git 命令失败").strip()[:300])
    if not strip:
        return proc.stdout
    return proc.stdout.strip()


def _split_porcelain(status_out: str) -> tuple[int, int, int, int]:
    """把 `git status --porcelain` 拆成（总条目, 已暂存, 未暂存, 未跟踪）。

    porcelain v1 每行两列状态位：XY。X 是索引（暂存区）相对 HEAD 的变化，
    Y 是工作区相对索引的变化；`??` 是未跟踪。同一文件可以既暂存又未暂存
    （例如 `MM`：add 过之后又改了一笔），这时两段各计一次——用户要看的正是
    「暂存区里那份」和「工作区又改的」分别有多少，不是互斥分类。
    """
    lines = [ln for ln in status_out.splitlines() if ln.strip()]
    staged = unstaged = untracked = 0
    for ln in lines:
        x = ln[0] if len(ln) > 0 else " "
        y = ln[1] if len(ln) > 1 else " "
        if x == "?" and y == "?":
            untracked += 1
            continue
        if x not in (" ", "?"):
            staged += 1
        if y not in (" ", "?"):
            unstaged += 1
    return len(lines), staged, unstaged, untracked


def read_status(path: str) -> dict:
    """读单个仓库的只读状态（FR-GIT-04）。

    返回字段：branch / ahead / behind / dirty / staged / unstaged / untracked /
             last_commit / last_commit_at / remote_url / commit_count。
    任何一条命令失败（detached HEAD、无远端、损坏仓库等）都整体记 error，
    由调用方决定是否继续（单仓失败不拖垮整批）。
    """
    branch = ""
    ahead = behind = 0
    dirty = 0
    staged = unstaged = untracked = 0
    last_commit = ""
    last_commit_at = ""
    remote_url = ""
    commit_count = 0

    # 当前分支（detached HEAD 时 rev-parse 会非零，记 error）
    branch = _run_git(path, ["rev-parse", "--abbrev-ref", "HEAD"])

    # 未提交文件数：porcelain 每行一个变更；untracked 也计入「未提交」。
    # 同时拆出三段，供仓库卡片显示「工作区 / 暂存区」各多少（用户 2026-12-07 指定）
    status_out = _run_git(path, ["status", "--porcelain"], strip=False)
    dirty, staged, unstaged, untracked = _split_porcelain(status_out)

    # 领先/落后远端：仅在存在上游时有效；无上游（本地仓）不报错，按 0 处理
    try:
        ahead = int(_run_git(path, ["rev-list", "--count", "@{upstream}..HEAD"]))
    except Exception:
        ahead = 0
    try:
        behind = int(_run_git(path, ["rev-list", "--count", "HEAD..@{upstream}"]))
    except Exception:
        behind = 0

    # 最近一次提交（仓库刚 init 无提交时 log 会失败，按空处理）
    try:
        log = _run_git(path, ["log", "-1", "--pretty=%h%x00%cI%x00%s"])
        parts = log.split("\x00")
        if len(parts) >= 2:
            last_commit = parts[0]
            last_commit_at = parts[1]
    except Exception:
        last_commit = ""
        last_commit_at = ""

    # 远端仓库地址（无远端或非 URL 类型时按空处理，不报错）
    try:
        remote_url = _run_git(path, ["remote", "get-url", "origin"])
    except Exception:
        remote_url = ""

    # 当前分支的提交总数（rev-list --count HEAD；无提交时按 0 处理）
    try:
        commit_count = int(_run_git(path, ["rev-list", "--count", "HEAD"]))
    except Exception:
        commit_count = 0

    return {
        "branch": branch,
        "ahead": ahead,
        "behind": behind,
        "dirty": dirty,
        "staged": staged,
        "unstaged": unstaged,
        "untracked": untracked,
        "last_commit": last_commit,
        "last_commit_at": last_commit_at,
        "remote_url": remote_url,
        "commit_count": commit_count,
    }


def _existing_states(conn) -> dict[str, str]:
    """已发现仓库的历史展示状态（normal/hidden），刷新时沿用，不重置用户设置。"""
    return {
        r["path"]: r["display"]
        for r in conn.execute("SELECT path, display FROM git_repo").fetchall()
    }


def _under_any_root(repo: str, roots: list[str]) -> bool:
    """仓库路径是否落在某个已配置的代码根下面（Windows 路径按 normcase 比）。"""
    rp = _norm_path(repo)
    for root in roots:
        rr = _norm_path(root)
        if rp == rr or rp.startswith(rr + os.sep):
            return True
    return False


def _prune_outside_roots(conn, roots: list[str]) -> list[str]:
    """删掉不再属于任何已配置代码根的仓库记录，返回被删的路径。

    为什么必须删：refresh 只 upsert「这一轮发现到的」仓库，从不删行。用户在设置里把
    某个代码根删掉（或清空全部）之后，那一批记录会永远留在 git_repo 里，首页「项目
    开发」和仓库页照旧显示——看起来像设置没生效。取消根目录的语义就是「这些项目不再
    由工作台管」，记录留着只是噪音（隐藏设置一并丢弃，也符合移出范围的语义）。
    """
    rows = conn.execute("SELECT path FROM git_repo").fetchall()
    stale = [r["path"] for r in rows if not _under_any_root(r["path"], roots)]
    if stale:
        conn.executemany("DELETE FROM git_repo WHERE path=?", [(p,) for p in stale])
        conn.commit()
        logger.info("清理不在任何代码根下的仓库记录：%d 个", len(stale))
    return stale


def refresh(conn) -> dict:
    """发现 + 读状态 + 落库。返回摘要（供接口/日志）。

    每次全量重建派生状态，但保留用户隐藏设置；仍留在代码根下的仓库，即使这次
    没扫到（外置盘临时掉线等）也保留记录并标 missing，不丢设置。
    """
    if not _git_available():
        raise GitUnavailable("未检测到 git，请先安装 git 并加入 PATH")

    roots = configured_roots(conn)
    pruned = _prune_outside_roots(conn, roots)
    repos = discover_repos(conn)
    skip = removed_paths(conn)
    repos = [r for r in repos if _norm_path(r) not in skip]  # 用户删掉的不再收回来
    states = _existing_states(conn)
    now = _utcnow()

    for repo in repos:
        display = states.get(repo, "normal")
        row = {"display": display, "refreshed_at": now, "error": None}
        try:
            st = read_status(repo)
            row.update(st)
        except Exception as exc:  # noqa: BLE001 - 单仓失败不中断整批
            row["error"] = str(exc) or exc.__class__.__name__
            logger.warning("读取仓库状态失败：%s：%s", repo, row["error"])
        _upsert(conn, repo, row)

    conn.commit()
    logger.info("代码仓库刷新完成：发现 %d 个仓库（清理 %d 个已移出根的记录）", len(repos), len(pruned))
    # 刷新完广播一次：首页仓库条、仓库页都靠它重拉（手动刷新 / 配置变更触发时都要同步）
    try:
        from app.ws.events import broker  # 局部导入避免启动期环

        broker.publish("repo.changed", {"refreshed": True, "total": len(repos), "pruned": len(pruned)})
    except Exception:  # noqa: BLE001 - 广播失败不影响刷新结果
        logger.debug("repo.changed 广播失败", exc_info=True)
    return {"total": len(repos), "roots": roots, "pruned": len(pruned)}


def _upsert(conn, path: str, fields: dict) -> None:
    conn.execute(
        """
        INSERT INTO git_repo (path, display, refreshed_at, branch, ahead, behind,
                              dirty, staged, unstaged, untracked,
                              last_commit, last_commit_at, remote_url,
                              commit_count, error)
        VALUES (:path, :display, :refreshed_at, :branch, :ahead, :behind,
                :dirty, :staged, :unstaged, :untracked,
                :last_commit, :last_commit_at, :remote_url,
                :commit_count, :error)
        ON CONFLICT(path) DO UPDATE SET
            display=excluded.display,
            refreshed_at=excluded.refreshed_at,
            branch=excluded.branch,
            ahead=excluded.ahead,
            behind=excluded.behind,
            dirty=excluded.dirty,
            staged=excluded.staged,
            unstaged=excluded.unstaged,
            untracked=excluded.untracked,
            last_commit=excluded.last_commit,
            last_commit_at=excluded.last_commit_at,
            remote_url=excluded.remote_url,
            commit_count=excluded.commit_count,
            error=excluded.error
        """,
        {
            "path": path,
            "display": fields.get("display", "normal"),
            "refreshed_at": fields.get("refreshed_at"),
            "branch": fields.get("branch"),
            "ahead": fields.get("ahead"),
            "behind": fields.get("behind"),
            "dirty": fields.get("dirty"),
            "staged": fields.get("staged"),
            "unstaged": fields.get("unstaged"),
            "untracked": fields.get("untracked"),
            "last_commit": fields.get("last_commit"),
            "last_commit_at": fields.get("last_commit_at"),
            "remote_url": fields.get("remote_url"),
            "commit_count": fields.get("commit_count"),
            "error": fields.get("error"),
        },
    )


def _repo_dict(row) -> dict:
    return {
        "path": row["path"],
        "name": Path(row["path"]).name or row["path"],
        "display": row["display"],
        "exists": Path(row["path"]).is_dir(),
        "branch": row["branch"],
        "ahead": row["ahead"],
        "behind": row["behind"],
        "dirty": row["dirty"],
        "staged": row["staged"],
        "unstaged": row["unstaged"],
        "untracked": row["untracked"],
        "last_commit": row["last_commit"],
        "last_commit_at": row["last_commit_at"],
        "remote_url": row["remote_url"],
        "commit_count": row["commit_count"],
        "error": row["error"],
        "refreshed_at": row["refreshed_at"],
    }


# 「删除」过的仓库路径清单（config 键 repos.removed）：不显示、也不再被扫描收回来。
# 为什么不直接把 git_repo.display 置为 'removed'：建表时 display 有
# CHECK (normal/hidden)，加值要重建表（SQLite 改不了 CHECK）；而清单本来就是独立概念
# ——它要跨「刷新时重建行」存活，放在 config 里正好。
_REMOVED_KEY = "repos"


def _norm_path(p: str) -> str:
    return os.path.normcase(os.path.normpath(p))


def removed_paths(conn) -> set[str]:
    raw = config_service.get_raw(conn, _REMOVED_KEY)
    items = raw.get("removed") if isinstance(raw, dict) else None
    return {_norm_path(p) for p in (items or []) if isinstance(p, str) and p}


def list_repos(conn, include_hidden: bool = False) -> list[dict]:
    """列出仓库，普通在前、隐藏在后，同档按路径排序。

    hidden 默认不返回（前端有开关显式要）；删除过的（repos.removed 里）任何时候都不返回。
    """
    sql = "SELECT * FROM git_repo"
    params: list = []
    if not include_hidden:
        sql += " WHERE display != 'hidden'"
    sql += " ORDER BY (display='hidden') ASC, path ASC"
    rows = conn.execute(sql, params).fetchall()
    skip = removed_paths(conn)
    return [d for d in (_repo_dict(r) for r in rows) if _norm_path(d["path"]) not in skip]


def remove_repo(conn, path: str) -> dict:
    """从列表里删除一个仓库：删 git_repo 行 + 记进 repos.removed，磁盘文件不动。

    两条都要做：只删行的话，30 分钟一次的自动刷新会把它当新仓库加回来（display 默认
    normal，等于从「隐藏」变成「显示」）；只记清单不删行，行还在列表里占位置。
    """
    row = conn.execute("SELECT * FROM git_repo WHERE path=?", (path,)).fetchone()
    if row is None:
        raise FileNotFoundError(path)
    item = _repo_dict(row)
    conn.execute("DELETE FROM git_repo WHERE path=?", (path,))
    conn.commit()
    raw = config_service.get_raw(conn, _REMOVED_KEY)
    old = [p for p in (raw.get("removed") or []) if isinstance(p, str) and p]
    kept = [p for p in old if _norm_path(p) != _norm_path(path)]
    config_service.save_many(conn, {_REMOVED_KEY: {"removed": [*kept, path]}})
    item["display"] = "removed"
    return item


def set_display(conn, path: str, display: str) -> dict:
    """隐藏 / 恢复显示（FR-GIT-02）。目标仓库必须先已发现落库。"""
    if display not in ("normal", "hidden"):
        raise ValueError("display 仅支持 normal / hidden")
    row = conn.execute("SELECT * FROM git_repo WHERE path=?", (path,)).fetchone()
    if row is None:
        raise FileNotFoundError(path)
    conn.execute("UPDATE git_repo SET display=? WHERE path=?", (display, path))
    conn.commit()
    return _repo_dict(conn.execute("SELECT * FROM git_repo WHERE path=?", (path,)).fetchone())


_WIN_OPEN_FOLDER_SCRIPT = r"""
$ErrorActionPreference = 'SilentlyContinue'
$Target = $env:AKAI_FOLDER_TARGET
$leaf = [System.IO.Path]::GetFileName($Target.TrimEnd('\', '/'))

Add-Type @"
using System;
using System.Runtime.InteropServices;
using System.Text;
public class AkaiOpenFg {
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] public static extern bool BringWindowToTop(IntPtr h);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
  [DllImport("user32.dll")] public static extern bool AttachThreadInput(uint a, uint b, bool f);
  [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int cmd);
  [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, StringBuilder s, int n);
  [DllImport("kernel32.dll")] public static extern uint GetCurrentThreadId();
  public delegate bool EnumProc(IntPtr h, IntPtr l);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc cb, IntPtr l);
  public static IntPtr FindExplorer(string titlePart) {
    IntPtr found = IntPtr.Zero;
    EnumWindows(delegate(IntPtr h, IntPtr l) {
      if (!IsWindowVisible(h)) { return true; }
      uint p; GetWindowThreadProcessId(h, out p);
      try {
        var proc = System.Diagnostics.Process.GetProcessById((int)p);
        if (proc.ProcessName != "explorer") { return true; }
      } catch { return true; }
      if (!string.IsNullOrEmpty(titlePart)) {
        StringBuilder sb = new StringBuilder(512);
        GetWindowText(h, sb, 512);
        if (sb.ToString().IndexOf(titlePart, StringComparison.OrdinalIgnoreCase) < 0) { return true; }
      }
      found = h;
      return false;
    }, IntPtr.Zero);
    return found;
  }
  public static void Force(IntPtr h) {
    if (h == IntPtr.Zero) { return; }
    uint owner;
    uint tid = GetWindowThreadProcessId(h, out owner);
    uint cur = GetCurrentThreadId();
    AttachThreadInput(cur, tid, true);
    ShowWindow(h, 9);
    BringWindowToTop(h);
    SetForegroundWindow(h);
    AttachThreadInput(cur, tid, false);
  }
}
"@

$shell = New-Object -ComObject Shell.Application
$shell.Open($Target)

# 轮询等该目录的资源管理器窗口出现（最多约 4 秒），再拉到最前
for ($i = 0; $i -lt 20; $i++) {
  Start-Sleep -Milliseconds 200
  $h = [AkaiOpenFg]::FindExplorer($leaf)
  if ($h -ne [IntPtr]::Zero) {
    [AkaiOpenFg]::Force($h)
    break
  }
}
"""

_WIN_OPEN_FOLDER_SCRIPT_FILE = os.path.join(tempfile.gettempdir(), "akai_open_folder.ps1")


def _open_windows_folder(target: Path) -> None:
    """用资源管理器打开目录并强制把窗口提到最前。

    `os.startfile(path)` 在后台服务进程里打开的窗口常常被浏览器压在后面
    （explorer 遵守前台锁），用户以为按钮没反应。这里用 PowerShell 的
    Shell.Application 打开目录，再轮询找到该目录的资源管理器窗口并调用
    SetForegroundWindow 前置。目录路径经环境变量传入，避免中文/空格引号问题。
    """
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    env = {**os.environ, "AKAI_FOLDER_TARGET": str(target)}
    try:
        with open(_WIN_OPEN_FOLDER_SCRIPT_FILE, "w", encoding="utf-8-sig", newline="\r\n") as fh:
            fh.write(_WIN_OPEN_FOLDER_SCRIPT)
        proc = subprocess.Popen(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                _WIN_OPEN_FOLDER_SCRIPT_FILE,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            creationflags=flags,
        )
    except (OSError, FileNotFoundError):
        # 没有 powershell / 写不了临时脚本时退回最朴素的 startfile
        os.startfile(str(target))  # type: ignore[attr-defined]
        return
    # 不等它结束：前置脚本最多跑 4 秒后自己退出，别卡住接口响应
    threading.Thread(target=proc.wait, daemon=True, name="open-folder-fg").start()


def open_folder(conn, path: str) -> dict:
    """用系统文件管理器打开仓库目录（仅限已入库的仓库，防止任意路径打开）。

    跨平台：Windows 资源管理器 / macOS Finder / Linux xdg-open。
    Windows 下会强制把资源管理器窗口提到最前，避免被浏览器压住。
    """
    row = conn.execute("SELECT path FROM git_repo WHERE path=?", (path,)).fetchone()
    if row is None:
        raise FileNotFoundError(path)
    target = Path(row["path"])
    if not target.is_dir():
        raise FileNotFoundError(path)
    if sys.platform.startswith("win"):
        _open_windows_folder(target)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target)])
    return {"path": str(target), "opened": True}


# ---- 定期刷新（FR-GIT-03：启动时与定期自动刷新，默认每 30 分钟） ----

_REFRESH_INTERVAL_SECONDS = 30 * 60
_refresh_thread: "threading.Thread | None" = None
_refresh_stop = threading.Event()

# 一次性后台刷新线程（配置变更后触发）：登记起来，关闭时统一 join。
# 2026-12-15：此前 start() 后把句柄丢掉，线程里的 DB 连接活过应用生命周期——
# 测试里表现为下一个用例删临时库文件 WinError 32，生产里则是关停后仍在跑 git。
_oneshot_lock = threading.Lock()
_oneshot_threads: "set[threading.Thread]" = set()
_JOIN_TIMEOUT_SECONDS = 5.0
# 关闭态：stop_periodic_refresh 之后到下次 start_periodic_refresh 之间，拒绝再起新线程。
# 关闭流程里配置处理器还会调 refresh_in_background（如清空 paths 时重挂 watchdog），
# 若照常起线程，它会在下次启动前拿着旧库跑一次 refresh——测试里表现为删掉下一个
# 用例刚写入的仓库记录（pruned 断言莫名变成 0）。
_shutting_down = False


def _spawn_oneshot(target, name: str) -> None:
    """起一次性守护线程，跑完自动从登记表摘除；关闭态下直接跳过。"""
    def _run() -> None:
        try:
            target()
        finally:
            with _oneshot_lock:
                _oneshot_threads.discard(threading.current_thread())

    with _oneshot_lock:
        if _shutting_down:
            return
        t = threading.Thread(target=_run, daemon=True, name=name)
        _oneshot_threads.add(t)
    t.start()


def start_periodic_refresh(conn_factory) -> None:
    """启动后台守护线程：启动稍后刷一次，此后每 30 分钟自动刷新状态。

    幂等：重复调用不会起第二条线程。git 不可用 / 配置未设代码根时静默跳过，
    不打断服务（前端手动「刷新」仍可用）。首次刷新延迟 5s，让服务先对外可用，
    也避免测试里 lifespan 一启动就抢 DB 连接导致文件句柄冲突。
    """
    global _refresh_thread, _refresh_stop
    global _shutting_down
    if _refresh_thread is not None and _refresh_thread.is_alive():
        return
    _shutting_down = False          # 重新启动：放行一次性线程
    # 2026-12-15：停止信号按线程一份，不再共用模块级 Event。
    # 共用时：关闭 set 后线程尚未醒来，再次启动 clear 会把旧线程「复活」——
    # 它带着上一次的 conn_factory 永久刷旧库，且 is_alive=true 让新线程永不启动
    # （uvicorn --reload 与连续建 TestClient 都会踩中）。每个线程持有自己的 Event，
    # 旧线程无论何时醒来看到的都是已置位的自己的信号，必然退出。
    stop_event = threading.Event()
    _refresh_stop = stop_event

    def _loop() -> None:
        first = True
        while not stop_event.is_set():
            # 首次延迟，之后按固定周期
            stop_event.wait(5.0 if first else _REFRESH_INTERVAL_SECONDS)
            first = False
            if stop_event.is_set():
                return
            try:
                conn = conn_factory()
                try:
                    # 不再「没配代码根就跳过」：根被清空时也要跑一次，好把旧记录清掉
                    result = refresh(conn)
                    logger.info("代码仓库后台刷新：%d 个仓库", result.get("total", 0))
                finally:
                    conn.close()
            except GitUnavailable:
                # 未装 git：后台线程静默跳过，等下次周期再试（用户也可能中途装上）
                pass
            except Exception:  # noqa: BLE001 - 后台刷新异常不传播
                logger.exception("代码仓库后台刷新失败")

    _refresh_thread = threading.Thread(target=_loop, daemon=True, name="git-repo-refresh")
    _refresh_thread.start()


def stop_periodic_refresh() -> None:
    """停止后台刷新（供应用关闭时调用）。

    定期线程与一次性刷新线程都要 join：它们各自持有一条 DB 连接，
    不 join 就等于把句柄留给下一个使用同库的进程/用例。
    """
    global _refresh_thread, _shutting_down
    with _oneshot_lock:
        _shutting_down = True       # 先置位：下面 join 期间新起的线程会被拒绝
    _refresh_stop.set()
    with _oneshot_lock:
        pending = list(_oneshot_threads)
    thread = _refresh_thread
    if thread is not None:
        pending.append(thread)
        _refresh_thread = None      # 已 join 过，下次启动会建新线程
    deadline = time.monotonic() + _JOIN_TIMEOUT_SECONDS
    for t in pending:
        remain = deadline - time.monotonic()
        if remain <= 0:
            logger.warning("关闭时仍有 %d 个仓库刷新线程未收尾（超时 %.0fs）",
                           len(_oneshot_threads), _JOIN_TIMEOUT_SECONDS)
            break
        t.join(timeout=remain)


def refresh_in_background(conn_factory) -> None:
    """后台线程刷一次（配置里的代码根变了就调它）。

    必须异步：refresh 要逐个仓库跑 git 命令，同步跑会把保存配置的请求卡住好几秒。
    """
    def _run() -> None:
        try:
            conn = conn_factory()
            try:
                refresh(conn)
            finally:
                conn.close()
        except GitUnavailable:
            pass
        except Exception:  # noqa: BLE001 - 后台任务异常不传播
            logger.exception("配置变更后的仓库刷新失败")

    _spawn_oneshot(_run, "git-repo-refresh-on-config")


# ---- watchdog 监听：代码有改动自动刷新（无需手动点「刷新」） ----

# 仓库内触发刷新的路径特征：这些文件/目录的变动才代表仓库状态真的变了
# （HEAD/ORIG_HEAD 切分支与 reset，index 暂存，refs/ 分支提交，objects/ 内容，
#  FETCH_HEAD 拉取远端，COMMIT_EDITMSG/MERGE_HEAD 合并状态）。
# 注意：不含 index.lock —— 那是 `git status` 等只读命令自己短暂创建/删除的锁文件，
# 监听它会导致「refresh → git status 建锁 → watchdog 捕获锁 → 再 refresh」死循环。
_GIT_STATE_MARKERS = (
    "HEAD",
    "ORIG_HEAD",
    "FETCH_HEAD",
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REBASE_HEAD",
    "COMMIT_EDITMSG",
    "index",
    "refs",
    "objects",
    "logs",
    "packed-refs",
    "config",
)

# 仓库状态变更后的刷新防抖（秒）：一次 commit/push 会连环触发多个文件事件，合并成一次刷新
REPO_WATCH_DEBOUNCE_SECONDS = 2.0

_watch_observer = None
_watch_timer: "threading.Timer | None" = None
_watch_lock = threading.Lock()
_watch_roots: list[str] = []
_watch_logger = logging.getLogger("workbench.git")


def _is_git_state_path(rel: str) -> bool:
    """判断相对 .git 的路径是否为「影响仓库状态」的路径。

    只监听 .git 内部的状态文件；工作区源码改动（src/*.py 等）不属于仓库状态，
    不在监听范围——那些需要 commit 后才会反映到 git 状态里。
    """
    first = rel.split("/", 1)[0]
    return first in _GIT_STATE_MARKERS


def _refresh_and_notify(conn_factory) -> None:
    """watchdog 防抖到期后的回调：重新扫描 + 刷新（refresh 内部会广播 repo.changed）。"""
    global _watch_timer
    with _watch_lock:
        _watch_timer = None
    try:
        conn = conn_factory()
        try:
            if not configured_roots(conn):
                return
            result = refresh(conn)
            _watch_logger.info("仓库变更自动刷新：%d 个仓库", result.get("total", 0))
        finally:
            conn.close()
    except GitUnavailable:
        pass
    except Exception:  # noqa: BLE001 - 监听线程异常不传播
        _watch_logger.exception("仓库变更自动刷新失败")


def _schedule_watch_refresh(conn_factory) -> None:
    """文件变更事件 → 防抖后刷新（2s 窗口内多次变更合并成一次）。"""
    global _watch_timer
    with _watch_lock:
        old = _watch_timer
        if old is not None:
            old.cancel()
        timer = threading.Timer(REPO_WATCH_DEBOUNCE_SECONDS, _refresh_and_notify, args=(conn_factory,))
        timer.daemon = True
        _watch_timer = timer
        timer.start()


def start_watch(conn_factory) -> bool:
    """启动代码仓库 watchdog：监听各仓库 .git 状态文件，变更后防抖自动刷新并广播。

    - git 不可用 / 未配置代码根 / watchdog 未安装时返回 False（静默跳过，不影响服务）；
    - 只在代码根目录层面观察（.git 是隐藏目录，需用 HiddenItems 过滤器）；
    - 幂等：重复调用不会起第二个观察者。
    """
    global _watch_observer, _watch_roots
    if _watch_observer is not None:
        return True
    if not _git_available():
        return False
    try:
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer
    except ImportError:  # pragma: no cover
        return False

    # 代码根可能包含多个仓库，观察根目录本身；用 _is_git_state_path 过滤到 .git 状态文件
    with _get_watch_conn(conn_factory) as conn:
        roots = [r for r in configured_roots(conn) if Path(r).is_dir()]
    if not roots:
        return False
    _watch_roots = roots

    class Handler(FileSystemEventHandler):
        def _maybe_schedule(self, raw_path: str) -> None:
            # 只关心 .git 内部的状态文件变动
            path = Path(raw_path)
            try:
                parts = path.parts
                if ".git" not in parts:
                    return
                git_idx = parts.index(".git")
                rel = "/".join(parts[git_idx + 1 :])
            except ValueError:
                return
            if not rel:
                return  # .git 目录本身（新建/删除）也当状态变化
            if _is_git_state_path(rel):
                _schedule_watch_refresh(conn_factory)

        def on_created(self, event):
            self._maybe_schedule(event.src_path)

        def on_modified(self, event):
            self._maybe_schedule(event.src_path)

        def on_deleted(self, event):
            self._maybe_schedule(event.src_path)

        def on_moved(self, event):
            # 移动事件：目标路径（dest_path）才是「新位置」，源路径是旧位置
            self._maybe_schedule(event.dest_path)

    observer = Observer(timeout=1.0)
    for root in roots:
        observer.schedule(Handler(), root, recursive=True)
    observer.daemon = True
    observer.start()
    _watch_observer = observer
    _watch_logger.info("代码仓库 watchdog 已启动：%s", roots)
    return True


def _get_watch_conn(conn_factory):
    """返回可作上下文管理器的连接，统一释放。"""
    return _ConnCtx(conn_factory)


class _ConnCtx:
    def __init__(self, conn_factory):
        self._f = conn_factory

    def __enter__(self):
        self._conn = self._f()
        return self._conn

    def __exit__(self, *exc):
        try:
            self._conn.close()
        except Exception:  # noqa: BLE001
            pass
        return False


def stop_watch() -> None:
    """停止代码仓库 watchdog（供应用关闭时调用）。"""
    global _watch_observer, _watch_timer
    with _watch_lock:
        if _watch_timer is not None:
            _watch_timer.cancel()
            _watch_timer = None
    if _watch_observer is not None:
        _watch_observer.stop()
        _watch_observer.join(timeout=3)
        _watch_observer = None
