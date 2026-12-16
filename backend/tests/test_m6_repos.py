"""M6 代码仓库：发现 / 只读状态 / 隐藏 / 打开文件夹（FR-GIT-01~05）。"""

import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from app.services import git_service


def _git(*args, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, check=True)


def _init_repo(path: Path, branch: str = "main") -> None:
    path.mkdir(parents=True)
    _git("init", "-b", branch, cwd=path)
    _git("config", "user.name", "t", cwd=path)
    _git("config", "user.email", "t@t.t", cwd=path)
    (path / "README.md").write_text("# hi\n", encoding="utf-8")
    _git("add", ".", cwd=path)
    _git("commit", "-m", "init", cwd=path)


@pytest.fixture()
def code_root():
    tmp = Path(tempfile.mkdtemp(prefix="wb_test_git_"))
    a = tmp / "repo-a"
    b = tmp / "repo-b"
    _init_repo(a)
    _init_repo(b)
    # repo-b 有一个未提交变更（dirty=1）
    (b / "README.md").write_text("# hi\n\nmore\n", encoding="utf-8")
    # 噪音目录里嵌一个仓库：应被忽略规则跳过
    noise = tmp / "node_modules" / "pkg"
    _init_repo(noise)
    yield tmp
    shutil.rmtree(tmp, ignore_errors=True)


def test_discover_skips_noise(code_root):
    from app.db import database, migrations
    from app.services import config_service

    migrations.init_db()
    with database.get_conn() as conn:
        config_service.save_many(conn, {"paths": {"code_roots": [str(code_root)]}})
        repos = git_service.discover_repos(conn)

    names = sorted(Path(r).name for r in repos)
    assert names == ["repo-a", "repo-b"]  # node_modules 里的被忽略


def test_read_status_dirty_and_branch(code_root):
    b = code_root / "repo-b"
    st = git_service.read_status(str(b))
    assert st["branch"] == "main"
    assert st["dirty"] == 1
    assert st["last_commit"]


def test_refresh_and_display(code_root):
    from app.db import database, migrations
    from app.services import config_service

    migrations.init_db()
    with database.get_conn() as conn:
        config_service.save_many(conn, {"paths": {"code_roots": [str(code_root)]}})
        result = git_service.refresh(conn)
        assert result["total"] == 2

        repos = git_service.list_repos(conn)
        assert len(repos) == 2

        # 隐藏 repo-b（不再支持置顶）
        a = next(r for r in repos if r["name"] == "repo-a")
        b = next(r for r in repos if r["name"] == "repo-b")
        git_service.set_display(conn, b["path"], "hidden")

        visible = git_service.list_repos(conn)
        assert [r["name"] for r in visible] == ["repo-a"]
        assert visible[0]["display"] == "normal"

        with_hidden = git_service.list_repos(conn, include_hidden=True)
        assert {r["name"] for r in with_hidden} == {"repo-a", "repo-b"}

        with pytest.raises(ValueError):
            git_service.set_display(conn, a["path"], "pin")


def test_open_folder_rejects_unknown_path(code_root):
    """打开文件夹只允许已入库仓库，未知路径 404；不能借接口打开任意目录。"""
    from app.db import database, migrations
    from app.services import config_service

    migrations.init_db()
    with database.get_conn() as conn:
        config_service.save_many(conn, {"paths": {"code_roots": [str(code_root)]}})
        git_service.refresh(conn)

        with pytest.raises(FileNotFoundError):
            git_service.open_folder(conn, str(code_root / "not-a-repo"))


def test_migration_v22_drops_pin(code_root):
    """v22（合并自远端 v19）：旧库里的 pin 归为 normal，display CHECK 收紧为 normal/hidden。"""
    from app.db import database, migrations

    migrations.init_db()
    with database.get_conn() as conn:
        # 模拟 v21 旧库：表定义仍是三态 CHECK，且存在一条 pin 记录
        conn.execute("DROP TABLE git_repo")
        conn.execute(
            """
            CREATE TABLE git_repo (
                path TEXT PRIMARY KEY,
                display TEXT NOT NULL DEFAULT 'normal' CHECK (display IN ('pin','normal','hidden')),
                refreshed_at TEXT, branch TEXT, ahead INTEGER, behind INTEGER, dirty INTEGER,
                last_commit TEXT, last_commit_at TEXT, error TEXT,
                remote_url TEXT, commit_count INTEGER,
                staged INTEGER, unstaged INTEGER, untracked INTEGER
            )
            """
        )
        conn.execute(
            "INSERT INTO git_repo (path, display) VALUES (?, 'pin')",
            (str(code_root / "repo-a"),),
        )
        conn.execute("DELETE FROM schema_migrations WHERE version=22")
        conn.commit()

        migrations.apply_migrations(conn)

        row = conn.execute("SELECT display FROM git_repo WHERE path=?", (str(code_root / "repo-a"),)).fetchone()
        assert row["display"] == "normal"
        with pytest.raises(Exception):
            conn.execute("UPDATE git_repo SET display='pin' WHERE path=?", (str(code_root / "repo-a"),))
            conn.commit()


def test_clearing_roots_clears_repo_list(code_root):
    """设置里取消「项目开发索引位置」后，仓库记录必须一起清掉。

    否则 refresh 只 upsert 不删，旧记录一直挂在 git_repo 里 → 首页「项目开发」
    和仓库页照旧显示已经不管的项目（用户实测反馈）。
    """
    from app.db import database, migrations
    from app.services import config_service

    migrations.init_db()
    with database.get_conn() as conn:
        config_service.save_many(conn, {"paths": {"code_roots": [str(code_root)]}})
        assert git_service.refresh(conn)["total"] == 2

        config_service.save_many(conn, {"paths": {"code_roots": []}})
        result = git_service.refresh(conn)
        assert result["total"] == 0
        assert result["pruned"] == 2
        assert git_service.list_repos(conn, include_hidden=True) == []
        # 只清登记，磁盘上的仓库原样在
        assert (code_root / "repo-a" / ".git").exists()


def test_remove_hides_forever_even_after_refresh(code_root):
    """「删除」= 删行 + 记进 repos.removed：任何列表都不返回，且 30 分钟一次的自动刷新
    也不能把它重新收回来。"""
    from app.db import database, migrations
    from app.services import config_service

    migrations.init_db()
    with database.get_conn() as conn:
        config_service.save_many(conn, {"paths": {"code_roots": [str(code_root)]}})
        git_service.refresh(conn)

        b = next(r for r in git_service.list_repos(conn) if r["name"] == "repo-b")
        git_service.remove_repo(conn, b["path"])
        assert [r["name"] for r in git_service.list_repos(conn)] == ["repo-a"]
        assert [r["name"] for r in git_service.list_repos(conn, include_hidden=True)] == ["repo-a"]

        # 再刷一次：removed 状态要沿用，不能被重新发现成 normal
        git_service.refresh(conn)
        assert "repo-b" not in [r["name"] for r in git_service.list_repos(conn, include_hidden=True)]

        # 磁盘上仍然在（只是列表里不显示）
        assert (code_root / "repo-b" / ".git").exists()
