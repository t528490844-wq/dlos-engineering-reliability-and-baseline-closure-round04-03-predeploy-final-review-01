"""本地推理客户端（OpenAI 兼容接口）。

两条硬约束写在这里：
1. **默认禁止访问非本机地址**。base_url 不是 localhost 就直接拒绝，
   避免哪天配置写错把对话发到云上。
2. 只做"决策"，不做"汇报"。它返回的 action/args 会被当成不可信输入，
   交给 validate_args 再校验一遍。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from urllib.parse import urlparse

from .jsonx import extract_json

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}


class LLMUnavailable(Exception):
    """本地推理服务不可用。"""


class LLMClient:
    def __init__(
        self,
        base_url: str = "http://127.0.0.1:1234/v1",
        model: str = "qwen3-8b",
        timeout: int = 60,
        allow_remote: bool = False,
        temperature: float = 0.1,
    ):
        host = (urlparse(base_url).hostname or "").lower()
        if not allow_remote and host not in LOCAL_HOSTS:
            raise ValueError(
                f"拒绝连接非本机地址 {host}。如确需远程推理，请在配置里显式设置 allow_remote = true"
            )
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.temperature = temperature

    def _post(self, payload: dict) -> dict:
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.URLError as e:
            raise LLMUnavailable(f"本地推理服务不可用：{e}") from e
        except json.JSONDecodeError as e:
            raise LLMUnavailable(f"推理服务返回了非 JSON 内容：{e}") from e

    def available(self) -> bool:
        try:
            req = urllib.request.Request(f"{self.base_url}/models", method="GET")
            with urllib.request.urlopen(req, timeout=3) as resp:
                return resp.status == 200
        except Exception:
            return False

    def chat(self, messages: list[dict], json_mode: bool = False) -> str:
        payload: dict = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "stream": False,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        data = self._post(payload)
        try:
            return data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError) as e:
            raise LLMUnavailable(f"返回结构异常：{data}") from e

    def plan(self, user_text: str, tool_doc: str, context: str = "") -> dict:
        """让模型只输出 {"action":..., "args":...}。结果不可信，必须再校验。"""
        system = (
            "你是一个严格的任务规划器。你只能从给定动作里选择，不能发明动作。\n"
            "只输出 JSON，格式：{\"action\": \"动作名\", \"args\": {参数}}\n"
            "如果没有任何动作能完成用户请求，输出 {\"action\": \"none\", \"args\": {}, "
            "\"reason\": \"简短原因\"}。\n"
            "不要输出解释、不要输出 markdown。\n\n"
            f"可用动作：\n{tool_doc}"
        )
        if context:
            system += f"\n\n已知事实：\n{context}"
        raw = self.chat(
            [{"role": "system", "content": system}, {"role": "user", "content": user_text}],
            json_mode=True,
        )
        return extract_json(raw)


# 兼容旧引用（早期版本里叫 _extract_json）
_extract_json = extract_json
