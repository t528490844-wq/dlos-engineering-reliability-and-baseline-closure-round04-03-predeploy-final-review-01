"""Mock 引擎 —— 骨架期的测试底座。

为什么需要它：真模型测不了失败分支。想验证"参数越界被拦""验证不通过标
unverified""用户拒绝确认后一个文件都没动"，用 27B 是做不到的 —— 它不会
按你的剧本稳定输出。Mock 可以。

用法：

    eng = MockEngine(['{"action":"disk_free"}'])
    assert eng.complete([]) == '{"action":"disk_free"}'
    assert len(eng.calls) == 1

    eng = MockEngine(error="模型超时")        # 走错误分支
    eng = MockEngine(delay=0.05)              # 走慢速分支

它同时也是"接口冻结"的活体检查：如果哪天认知层偷偷依赖了 llama.cpp 的
某个具体行为，这个 mock 就会跑不通。
"""

from __future__ import annotations

import time
from typing import Iterator

from ..contracts import Caps, Chunk, stream_from_text


class MockEngine:
    """按剧本返回，不加载任何模型。"""

    name = "mock"

    def __init__(
        self,
        replies: list[str] | None = None,
        *,
        caps: Caps | None = None,
        error: str | None = None,
        delay: float = 0.0,
        default: str = "",
    ) -> None:
        self._replies = list(replies or [])
        self._i = 0
        self._caps = caps or Caps(ctx=8192, modalities=frozenset({"text"}),
                                  roles=frozenset({"chat"}), devices=1,
                                  model="mock-8b")
        self._error = error
        self._delay = delay
        self._default = default
        self.calls: list[list[dict]] = []
        # 最近一次调用带过来的 task_id / call_id / metadata。
        # 初始为空 —— 没调用过的时候读它应该得到空值，而不是 AttributeError。
        self.last_meta: dict = {"task_id": "", "call_id": "", "metadata": {}}

    @property
    def caps(self) -> Caps:
        return self._caps

    def ready(self) -> bool:
        return True

    def complete(self, messages: list[dict], *, max_tokens: int = 512,
                 task_id: str = "", call_id: str = "",
                 metadata: dict | None = None) -> str:
        self.calls.append(list(messages))
        # 记下最近一次调用带过来的三个可选字段。测试要能断言
        # "上层确实把 task_id / call_id 透传下来了" —— 否则这三个字段
        # 就只是签名上的装饰，接错了也没人发现。
        self.last_meta = {"task_id": task_id, "call_id": call_id,
                          "metadata": dict(metadata or {})}
        if self._delay:
            time.sleep(self._delay)
        if self._error:
            from .backends import BackendError

            raise BackendError(self._error)
        if self._i < len(self._replies):
            out = self._replies[self._i]
            self._i += 1
            return out
        return self._default

    def stream(self, messages: list[dict], *, max_tokens: int = 512,
               task_id: str = "", call_id: str = "",
               metadata: dict | None = None) -> Iterator[Chunk]:
        return stream_from_text(self.complete(
            messages, max_tokens=max_tokens,
            task_id=task_id, call_id=call_id, metadata=metadata))

    # ------------------------------------------------------------- 断言辅助
    @property
    def called(self) -> int:
        return len(self.calls)

    def last_user_text(self) -> str:
        if not self.calls:
            return ""
        for m in reversed(self.calls[-1]):
            if m.get("role") == "user":
                return str(m.get("content", ""))
        return ""

    def reset(self) -> None:
        self._i = 0
        self.calls.clear()


class NoVisionMock(MockEngine):
    """模拟一个只会看文字的 8B：用来验证上层确实按 caps 降级了，
    而不是偷偷假设"所有模型都能看图"。"""

    def __init__(self, *a, **kw) -> None:
        kw.setdefault("caps", Caps(ctx=8192, modalities=frozenset({"text"}),
                                   roles=frozenset({"chat"}), devices=1,
                                   model="mock-8b-textonly"))
        super().__init__(*a, **kw)
