"""终端 PTY 输出分发（M5 / FR-TERM）：事件驱动推送，不在事件循环里阻塞。

背景：早期实现是「读线程写 queue.Queue，WS 侧每 70ms 调 read_available(timeout=0.05)」，
那个 get 是同步阻塞，跑在 asyncio 协程里会卡死整个后端 —— 实测每个 WS 连接每 70ms
阻塞 50ms，开两个标签后所有 HTTP 请求都要多等 1~2s（进终端页转圈就是这个）。
这组用例锁住新行为：订阅者拿到全量、队列满丢最旧、无订阅者时不炸。
"""

from __future__ import annotations

import asyncio

from app.services import terminal as terminal_service


def _bare_pty() -> terminal_service.PtyHandle:
    """不启动真实 ConPTY：跳过 __init__，只装订阅所需字段。"""
    pty = object.__new__(terminal_service.PtyHandle)
    pty._subs = []
    pty._loop = None
    return pty


def test_fanout_broadcasts_to_every_subscriber() -> None:
    async def run() -> None:
        pty = _bare_pty()
        q1 = pty.subscribe()
        q2 = pty.subscribe()
        pty._fanout("hello")
        assert await asyncio.wait_for(q1.get(), 1) == "hello"
        assert await asyncio.wait_for(q2.get(), 1) == "hello"
        # 退出信号也要分发（None：WS 据此发 exit 帧）
        pty._fanout(None)
        assert await asyncio.wait_for(q1.get(), 1) is None
        assert await asyncio.wait_for(q2.get(), 1) is None
        # 退订后不再收到
        pty.unsubscribe(q1)
        pty._fanout("after")
        assert q1.empty()
        assert await asyncio.wait_for(q2.get(), 1) == "after"

    asyncio.run(run())


def test_fanout_drops_oldest_when_subscriber_is_slow() -> None:
    async def run() -> None:
        pty = _bare_pty()
        q = pty.subscribe()
        cap = q.maxsize
        # 灌满再超一块：不能抛，且丢的是最旧的
        for i in range(cap + 1):
            pty._fanout(str(i))
        assert q.qsize() == cap
        assert await asyncio.wait_for(q.get(), 1) == "1"  # "0" 被丢掉

    asyncio.run(run())


def test_dispatch_without_loop_is_safe() -> None:
    """没有 WS 订阅（无事件循环）时读线程仍在跑：必须静默丢弃，不能抛。"""
    pty = _bare_pty()
    pty._dispatch("output-before-any-ws")  # 不抛即通过


def test_answers_conhost_da1_once() -> None:
    """conhost 启动发 DA1（ESC[c）必须有人答，否则它空等 3s 才吐 banner。

    实测：不答 3.022s / 答 0.029s。前端为防污染把 xterm 的自动应答过滤了，
    所以由服务端代答一次；之后的 DA1（TUI 探测能力）不能再抢答。
    """
    pty = _bare_pty()
    pty._da1_answered = False
    written: list[str] = []
    pty.write = written.append  # type: ignore[method-assign]

    pty._answer_startup_queries("\x1b[1t\x1b[c\x1b[?1004h")
    assert written == ["\x1b[?1;2c"]

    # 第二次（以及后续 TUI 的探测）不该再写，避免和 xterm 的应答重复
    pty._answer_startup_queries("\x1b[c")
    assert written == ["\x1b[?1;2c"]

    # 不含 DA1 的输出不触发任何写入
    pty_fresh = _bare_pty()
    pty_fresh._da1_answered = False
    pty_fresh.write = written.append  # type: ignore[method-assign]
    pty_fresh._answer_startup_queries("Microsoft Windows\r\n")
    assert written == ["\x1b[?1;2c"]
