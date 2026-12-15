"""pytest 全局配置：测试数据目录隔离。

必须在导入 app 之前设置 WORKBENCH_DATA_DIR，使 DB/备份/日志全部落到本次
pytest 会话的独立临时目录——否则 TestClient 会读写真实 data/workbench.db，
测试 teardown（如清空 paths 配置）将污染运行中的真实数据（2026-11-25 事故：
跑测试清掉了用户已保存的 vault_root 配置）。
"""

import os
import tempfile
import time

os.environ.setdefault("WORKBENCH_DATA_DIR", tempfile.mkdtemp(prefix="wb_test_data_"))

import pytest  # noqa: E402

# Windows 上后台线程（git 刷新、索引、入库）可能还握着上一个测试的库句柄，
# 立刻 unlink 会 WinError 32。这里有限重试：应用关闭时会 join 这些线程
# （git_service.stop_periodic_refresh），正常情况下 1~2 次就能删掉。
_UNLINK_RETRIES = 20
_UNLINK_DELAY = 0.1


def _unlink_with_retry(path, retries: int = _UNLINK_RETRIES, delay: float = _UNLINK_DELAY) -> None:
    """删文件；被占用时重试，最后一次仍失败就抛出（别静默吞掉）。"""
    for attempt in range(retries):
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            if attempt == retries - 1:
                raise
            time.sleep(delay)


@pytest.fixture(autouse=True)
def _fresh_db():
    """每个测试用全新数据库（会话共享目录下按测试重置，杜绝跨测试残留）。"""
    from pathlib import Path

    from app.core import paths
    from app.services import vault

    for suffix in ("", "-wal", "-shm"):
        _unlink_with_retry(Path(str(paths.DB_PATH) + suffix))
    # 实例级配置（数据库存放位置等）也必须逐测试重置，否则上一个测试切换的库位置会污染后续用例
    _unlink_with_retry(paths.INSTANCE_FILE)

    # 模块级节流状态同样要重置：vault._rescan_at 是全局的 2 秒窗口，
    # 上一个测试刚扫完库后，本测试的 rescan_all(throttle=True) 会直接返回
    # 旧计数、根本不扫本测试新建的临时 vault —— 表现为看板/列表统计停在上一测试的数字。
    vault._rescan_at = 0.0
    vault._rescan_count = 0
    yield
