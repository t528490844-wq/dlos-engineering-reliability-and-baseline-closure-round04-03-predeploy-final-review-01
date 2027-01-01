"""从模型输出里抠出一个 JSON 对象。

本地小模型经常不听话：
- 把 JSON 包在 ```json ... ``` 里；
- 前面先来一句"好的，我来帮你规划"；
- 末尾再补一句"以上"；
- 甚至在 JSON 里嵌套字符串花括号。

所以这里不用贪婪正则 `\\{.*\\}`（多个对象时会连成一坨解析失败），
改成手写扫描：找到第一个 `{`，按括号深度走，跳过字符串内部的花括号，
深度归零即对象结束。解析不出来就返回 {}，由调用方当成"模型没给出可用方案"。
"""

from __future__ import annotations

import json
import re

_FENCE = re.compile(r"```[a-zA-Z]*\s*|\s*```")


def _strip_fence(text: str) -> str:
    return _FENCE.sub("", text).strip()


def _first_object(text: str) -> str | None:
    """返回文本里第一个括号配平的 JSON 对象子串。"""
    start = text.find("{")
    while start != -1:
        depth = 0
        in_str = False
        escaped = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start:i + 1]
        # 这个起点没有配平的右括号，换下一个 {
        start = text.find("{", start + 1)
    return None


def extract_json(text: str | None) -> dict:
    """尽最大努力从模型输出里取出一个 dict，失败返回 {}。"""
    if not text:
        return {}
    cleaned = _strip_fence(text)
    for candidate in (cleaned, _first_object(cleaned)):
        if not candidate:
            continue
        try:
            obj = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    return {}
