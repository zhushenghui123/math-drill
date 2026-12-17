"""tests/server_harness.py —— 在**线程**里起一个真的 uvicorn 服务（真端口、真 HTTP）。

## 为什么不用 `fastapi.testclient.TestClient`

`TestClient` 走的是 ASGI 直连（没有真 TCP、没有 h11 解析、没有 uvicorn 的响应头处理）。
而这一面的契约恰恰有大量**线缆级**的东西要验：`Content-Length`、`HEAD` 只回头不回 body、
`Set-Cookie` 的五属性、302 不自动跟随、HTTP/2 多行 `Cookie`、chunked 请求体。
这些在 ASGI 直连下都被"顺手做对"了 —— 那是测试替被测实现把活干了（假绿）。

所以：真进程内线程 + 真 socket。`uvicorn.Server` 支持在非主线程里 run
（信号处理器在 `serve()` 里有 `capture_signals` 兜底），启动完成看 `server.started`，
端口是内核分配的空闲端口（`port=0`）—— 不占 8081、不与并行用例抢端口。

## 关停

`should_exit = True` + `join()`：uvicorn 会走正常关停，**lifespan 的 shutdown 会跑**
（也就是说 `create_app` 里挂的 `Store.close()` 会被真的执行到）。
"""

from __future__ import annotations

import threading
import time
from typing import Any

import uvicorn


class LiveServer:
    """起/停一个真 uvicorn 服务（`with LiveServer(app) as srv: srv.port`）。"""

    def __init__(self, app: Any, *, host: str = "127.0.0.1", ready_timeout: float = 30.0) -> None:
        self._config = uvicorn.Config(app, host=host, port=0, log_config=None,
                                      access_log=False)
        self._server = uvicorn.Server(self._config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self.port = 0

    def start(self) -> "LiveServer":
        self._thread.start()
        deadline = time.time() + 30.0
        while time.time() < deadline:
            if not self._thread.is_alive():
                raise RuntimeError("uvicorn 线程提前退出（起服失败）")
            if self._server.started:
                break
            time.sleep(0.01)
        else:
            raise RuntimeError("uvicorn 在 30s 内没起来")
        self.port = self._server.servers[0].sockets[0].getsockname()[1]
        return self

    def stop(self) -> None:
        if not self._thread.is_alive():
            return
        self._server.should_exit = True
        self._thread.join(timeout=15.0)

    # 上下文管理（顺手）
    def __enter__(self) -> "LiveServer":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()
