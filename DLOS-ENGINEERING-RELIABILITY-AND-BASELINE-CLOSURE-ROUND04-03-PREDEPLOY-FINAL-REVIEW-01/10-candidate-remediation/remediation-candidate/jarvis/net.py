"""监听套接字的公共部分。

只有一件事值得单独成文件：**端口独占**。

`http.server.HTTPServer` 默认 `allow_reuse_address = 1`，会设 `SO_REUSEADDR`。
在 Unix 上这个选项只影响 TIME_WAIT 的端口能不能立刻重绑，语义温和；
**在 Windows 上它是另一个意思** —— 它允许两个 socket 绑同一个端口，
后绑的那个会分走一部分连接。

后果不是"第二个实例启动失败"，而是"两个 Jarvis 同时绑 8765，各自拿到一半请求，
两个进程同时写同一个 SQLite"。表现是数据时不时错乱、界面状态莫名其妙地回退，
而没有任何一条日志会说"端口冲突"。这种错没人查得出来。

Windows 上"这个端口归我"的正确表达是 `SO_EXCLUSIVEADDRUSE`：
设置之后别人（无论设没设 SO_REUSEADDR）都绑不上，绑定冲突会当场报错。

代价是：服务端 socket 关闭后，如果端口上还有 TIME_WAIT 的连接，
立刻重绑会失败。这个代价可以接受 —— 我们杀进程用的是 TerminateProcess，
连接被 RST 直接销毁、不进 TIME_WAIT；真撞上了也有"换端口重试"这条退路。
"""

from __future__ import annotations

import socket
from http.server import ThreadingHTTPServer


class LoopbackServer(ThreadingHTTPServer):
    """只监听回环、且独占端口的 HTTP 服务。

    地址仍然由调用方传（统一是 127.0.0.1），这里只管端口独占这一件事。
    """

    allow_reuse_address = False
    daemon_threads = True
    # socketserver 默认 listen backlog 只有 5。页面一次加载要并行拉
    # app.js/stage.js/css、/api/state、/api/history 并升级 /ws，刷新或
    # WS 重连时并发连接轻松超过 5 —— 溢出后 Windows 直接对 SYN 回 RST，
    # 浏览器报 `ERR_CONNECTION_REFUSED`（服务明明活着）。调到 128。
    request_queue_size = 128

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            # 必须在 bind 之前设，bind 之后再设是无效的。
            self.socket.setsockopt(
                socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()
