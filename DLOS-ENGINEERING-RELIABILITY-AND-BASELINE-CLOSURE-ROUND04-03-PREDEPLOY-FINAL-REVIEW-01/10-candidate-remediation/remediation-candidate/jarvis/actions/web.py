"""浏览器与网页类动作：打开网址、搜索、抓正文。

这一组动作和别的动作有个本质区别：**它会把数据送到本机之外**。

- `open_url` / `web_search` 只发一个 URL/关键词出去，内容仍是本地浏览器渲染；
- `fetch_page` 是 Jarvis 自己发 HTTP 请求，响应会进到本地内存。

所以三条规矩：

1. `web_search` 的关键词会被送到第三方搜索引擎 —— 摘要里必须写清楚，
   让用户在点确认之前知道"这句话要出门"。默认仍需确认。
2. `fetch_page` 不跟随到非 http(s) 协议，不读 `file:`，不接受内嵌凭证
   （这条在 `core/review.py` 里还有一道独立检查）。
3. 抓到的正文只做纯文本提取，**不执行任何脚本**，也不落盘 —— 只回给上层。

抓正文用标准库 `html.parser`，不引入 requests/bs4：后端零第三方依赖是
这个项目的硬约束，多一个包就多一份供应链风险。
"""

from __future__ import annotations

import re
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from html.parser import HTMLParser

from ..core.policy import Risk
from . import (
    ActionContext,
    ActionError,
    ActionResult,
    ActionSpec,
    ParamSpec,
    VerifyResult,
    register,
)

_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Jarvis/0.6"
_MAX_BYTES = 1024 * 1024        # 单页最多读 1MB
_MAX_TEXT = 4000                # 回给上层最多 4000 字符
_SEARCH_ENGINES = {
    "bing": "https://www.bing.com/search?q={q}",
    "baidu": "https://www.baidu.com/s?wd={q}",
    "google": "https://www.google.com/search?q={q}",
}


def _check_url(url: str) -> str:
    u = url.strip()
    if not u:
        raise ActionError("网址为空")
    parsed = urllib.parse.urlparse(u)
    if parsed.scheme not in ("http", "https"):
        raise ActionError(f"只支持 http/https，收到 {parsed.scheme or '（无协议）'}")
    if not parsed.netloc:
        raise ActionError(f"网址缺少主机名：{u}")
    return u


# ---------------------------------------------------------------------- open_url

def _open_url_handler(args: dict, ctx: ActionContext) -> ActionResult:
    url = _check_url(args["url"])
    try:
        accepted = webbrowser.open(url, new=2)
    except Exception as e:
        raise ActionError(f"无法唤起浏览器：{e}") from e
    return ActionResult(
        ok=bool(accepted),
        detail=f"已交给系统默认浏览器：{url}",
        data={"url": url, "accepted": bool(accepted)},
    )


def _open_url_verify(args: dict, res: ActionResult, ctx: ActionContext) -> VerifyResult:
    # 只能验证"请求被系统接受"，不能验证"窗口真的出现了" —— 不吹这个牛。
    if not res.data.get("url"):
        return VerifyResult(False, "没有记录到目标网址")
    if not res.data.get("accepted"):
        return VerifyResult(False, "系统未接受打开请求（可能没有默认浏览器）")
    return VerifyResult(True, "打开请求已被系统接受")


register(
    ActionSpec(
        name="open_url",
        desc="用系统默认浏览器打开一个网址",
        params={"url": ParamSpec(str, "完整网址")},
        risk=Risk.MEDIUM,
        handler=_open_url_handler,
        verifier=_open_url_verify,
        summarize=lambda a: f"用浏览器打开 {a.get('url')}",
    )
)


# -------------------------------------------------------------------- web_search

def _web_search_handler(args: dict, ctx: ActionContext) -> ActionResult:
    q = args["query"].strip()
    if not q:
        raise ActionError("搜索词为空")
    engine = (args.get("engine") or "bing").lower()
    tpl = _SEARCH_ENGINES.get(engine)
    if tpl is None:
        raise ActionError(f"不支持的搜索引擎 {engine}，可选 {sorted(_SEARCH_ENGINES)}")
    url = tpl.format(q=urllib.parse.quote(q))
    try:
        accepted = webbrowser.open(url, new=2)
    except Exception as e:
        raise ActionError(f"无法唤起浏览器：{e}") from e
    return ActionResult(
        ok=bool(accepted),
        detail=f"已在 {engine} 搜索「{q}」",
        data={"query": q, "engine": engine, "url": url, "accepted": bool(accepted)},
    )


def _web_search_verify(args: dict, res: ActionResult, ctx: ActionContext) -> VerifyResult:
    if not res.data.get("accepted"):
        return VerifyResult(False, "系统未接受打开请求")
    if not res.data.get("url", "").startswith("http"):
        return VerifyResult(False, "生成的搜索地址非法")
    return VerifyResult(True, f"已在 {res.data.get('engine')} 发起搜索")


register(
    ActionSpec(
        name="web_search",
        desc="用默认浏览器搜索关键词（关键词会发送给搜索引擎）",
        params={
            "query": ParamSpec(str, "搜索词"),
            "engine": ParamSpec(str, "搜索引擎", required=False,
                                choices=("bing", "baidu", "google")),
        },
        risk=Risk.MEDIUM,
        handler=_web_search_handler,
        verifier=_web_search_verify,
        summarize=lambda a: f"搜索「{a.get('query')}」（关键词将发送给 {a.get('engine') or 'bing'}）",
    )
)


# --------------------------------------------------------------------- fetch_page

class _TextExtractor(HTMLParser):
    """只要正文文字。script/style/nav 全部丢掉。"""

    _SKIP = {"script", "style", "noscript", "svg", "head", "iframe"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title = ""
        self._in_title = False
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip_depth:
            self._skip_depth -= 1
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data
            return
        if self._skip_depth:
            return
        t = data.strip()
        if t:
            self.parts.append(t)

    def text(self) -> str:
        joined = " ".join(self.parts)
        return re.sub(r"\s{2,}", " ", joined).strip()


def _fetch_page_handler(args: dict, ctx: ActionContext) -> ActionResult:
    url = _check_url(args["url"])
    timeout = int(args.get("timeout") or 10)
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            ctype = resp.headers.get("Content-Type", "")
            raw = resp.read(_MAX_BYTES)
    except urllib.error.HTTPError as e:
        raise ActionError(f"服务器返回 {e.code}：{url}") from e
    except urllib.error.URLError as e:
        raise ActionError(f"无法访问 {url}：{e.reason}") from e
    except TimeoutError as e:
        raise ActionError(f"访问 {url} 超时（{timeout}s）") from e

    charset = "utf-8"
    m = re.search(r"charset=([\w-]+)", ctype, re.I)
    if m:
        charset = m.group(1)
    try:
        html = raw.decode(charset, "replace")
    except LookupError:
        html = raw.decode("utf-8", "replace")

    if "html" not in ctype.lower() and not html.lstrip().lower().startswith("<"):
        # 不是 HTML（纯文本 / JSON），直接给原文
        text, title = html, ""
    else:
        ex = _TextExtractor()
        try:
            ex.feed(html)
        except Exception:
            pass
        text, title = ex.text(), ex.title.strip()

    return ActionResult(
        ok=status == 200,
        detail=f"HTTP {status} · {len(text)} 字符" + (f" · 《{title[:40]}》" if title else ""),
        data={
            "url": url,
            "status": status,
            "title": title,
            "text": text[:_MAX_TEXT],
            "truncated": len(text) > _MAX_TEXT,
            "bytes": len(raw),
        },
    )


def _fetch_page_verify(args: dict, res: ActionResult, ctx: ActionContext) -> VerifyResult:
    if res.data.get("status") != 200:
        return VerifyResult(False, f"HTTP 状态 {res.data.get('status')}")
    if not res.data.get("text"):
        return VerifyResult(False, "抓到的正文为空")
    return VerifyResult(True, f"正文 {len(res.data['text'])} 字符")


register(
    ActionSpec(
        name="fetch_page",
        desc="抓取网页并提取正文（只取纯文本，不执行脚本，不落盘）",
        params={
            "url": ParamSpec(str, "完整网址"),
            "timeout": ParamSpec(int, "超时秒数", required=False, minimum=3, maximum=60),
        },
        risk=Risk.MEDIUM,
        handler=_fetch_page_handler,
        verifier=_fetch_page_verify,
        summarize=lambda a: f"抓取网页正文 {a.get('url')}（会向该站点发起请求）",
    )
)
