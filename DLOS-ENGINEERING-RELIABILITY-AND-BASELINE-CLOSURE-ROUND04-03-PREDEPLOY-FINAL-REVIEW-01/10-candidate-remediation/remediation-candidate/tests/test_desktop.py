"""桌面悬浮球的状态判定与接口（F-1）。

球是**另一个进程**：它没有浏览器会话，也没法直接问浏览器"主窗口还开着吗"。
所以这块的难点不在画，在判断 —— 三件事必须分清：

    关掉窗口  → 球该出来（这是球存在的全部理由）
    最小化    → 球不该出来（窗口还在，只是收起来了）
    刷新页面  → 球不该闪（pagehide 也走"我要关了"那条路）

这三种情况在服务端看来都是"心跳没了"，只能靠界面额外报的 hidden / gone
来区分。混在一起，用户就会遇到"我只是最小化了一下，桌面上冒出一颗球"，
或者"我关掉窗口，球过了十几秒才出来"。这一份就是盯着这件事。

分两段：
    1. 判定  —— 纯逻辑，直接摆弄时间戳，不碰网络
    2. 接口  —— 真起服务，**门禁打开**，证明球在锁屏时也够得着
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.config import load as load_config          # noqa: E402
from jarvis.server.app import (                        # noqa: E402
    BALL_STATES, UI_ALIVE_HIDDEN, UI_ALIVE_WINDOW, UI_GONE_GRACE,
    build_state, serve,
)

ok_all = True


def check(name, cond, extra=""):
    global ok_all
    ok_all = ok_all and bool(cond)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('  ' + str(extra)) if extra else ''}")


cfg = load_config(ROOT)
tmp = tempfile.mkdtemp(prefix="jarvis-ball-")
cfg.paths.data = Path(tmp)
cfg.security.require_auth = True        # 这一段就是要证明：门禁开着，球也够得着

state = build_state(ROOT, cfg)


def elapse(seconds: float) -> None:
    """把两个时间戳一起往回拨 —— 模拟"时间过去了这么多秒"。

    只拨其中一个是不对的：那样会让"我关了"看起来发生在最后一次心跳
    **之前**，而真实顺序永远是心跳在前、关窗口在后。
    """
    state.ui_seen -= seconds
    state.ui_gone_ts -= seconds


# ================================================================== 1. 判定
print("=" * 66)
print("1. 主窗口在不在")
print("=" * 66)

check("从没收到心跳 → 认为没开", state.ui_alive() is False)
check("没开的时候球是休眠态", state.ball_state() == "idle", state.ball_state())

state.ball_seen("listen")
check("心跳一次 → 认为开着", state.ui_alive() is True)
check("界面说在聆听，球就是聆听", state.ball_state() == "listen", state.ball_state())

state.ball_seen("think")
check("界面说在思考，球就是思考", state.ball_state() == "think", state.ball_state())

state.ball_seen("不存在的状态")
check("认不出的状态回落成休眠", state.ball_state() == "idle", state.ball_state())

state.ball_seen("confirm")
check("界面说等确认，球就是橙色", state.ball_state() == "confirm", state.ball_state())

# 心跳停了：把时间戳往回拨，模拟"窗口关了"
state.ball_seen("listen")
state.ui_seen = time.time() - (UI_ALIVE_WINDOW + 1)
check("心跳超时 → 认为关了", state.ui_alive() is False)
check("关了之后不能还亮着聆听", state.ball_state() == "idle", state.ball_state())


# ---- 最小化：定时器被压到 1 次/分，不能按 6s 判死
state.ball_seen("talk", hidden=True)
state.ui_seen = time.time() - (UI_ALIVE_WINDOW + 4)
check("最小化后心跳变慢，仍算开着", state.ui_alive() is True,
      f"{UI_ALIVE_WINDOW + 4:.0f}s 没心跳")
state.ui_seen = time.time() - (UI_ALIVE_HIDDEN + 1)
check("最小化也不是永远开着", state.ui_alive() is False,
      f"{UI_ALIVE_HIDDEN + 1:.0f}s 没心跳")


# ---- 关窗口：界面主动喊的那一声
state.ball_seen("idle", hidden=False)
state.ball_seen(gone=True)
check("喊了'我关了'，grace 内先当它还开着（可能是刷新）",
      state.ui_alive() is True)
elapse(UI_GONE_GRACE + 0.1)
check("过了 grace，认定关了", state.ui_alive() is False)
check("认定关了之后球回休眠", state.ball_state() == "idle", state.ball_state())

state.ball_seen("listen")
check("刷新后新心跳能把它救回来", state.ui_alive() is True)
check("救回来之后状态也跟着回来", state.ball_state() == "listen", state.ball_state())


# ---- 窗口关着、但有事等确认：球必须变成橙色
state.ui_seen = 0.0
state.ui_gone_ts = 0.0
check("窗口关着且没事 → 休眠", state.ball_state() == "idle", state.ball_state())

tok = state.put_pending({"action": "rename_batch", "risk": "medium"})
check("窗口关着但有操作等确认 → 橙色", state.ball_state() == "confirm",
      state.ball_state())
state.pop_pending(tok)
check("确认掉了就回休眠", state.ball_state() == "idle", state.ball_state())

# 界面开着的时候，pending 由界面自己报 —— 服务端不该越过它改颜色
state.put_pending({"action": "x", "risk": "medium"})
state.ball_seen("think")
check("窗口开着时以界面自报为准", state.ball_state() == "think", state.ball_state())
state.pending.clear()

check("六档状态表是完整的", BALL_STATES == {"idle", "listen", "talk",
                                            "think", "confirm", "degraded"},
      sorted(BALL_STATES))


# ================================================================== 2. 接口
print()
print("=" * 66)
print("2. 接口（门禁开着）")
print("=" * 66)

httpd, port = serve(state, 0)
threading.Thread(target=httpd.serve_forever, daemon=True).start()
time.sleep(0.2)
BASE = f"http://127.0.0.1:{port}"


def get(path: str):
    try:
        with urllib.request.urlopen(BASE + path, timeout=3) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, None


def post(path: str, body: dict):
    req = urllib.request.Request(
        BASE + path, data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, None


state.ui_seen = 0.0
state.ui_gone_ts = 0.0
state.pending.clear()

code, body = get("/api/ball/state")
check("锁屏时也能问球的状态", code == 200, code)
check("只回两个键，不多说一个字",
      body is not None and set(body) == {"state", "app_alive"},
      body)
check("窗口关着时报 app_alive=false",
      body is not None and body["app_alive"] is False, body)

code, body = post("/api/ball/ping", {"state": "listen"})
check("锁屏时也能发心跳", code == 200, code)

code, body = get("/api/ball/state")
check("心跳之后球变成聆听", body is not None and body["state"] == "listen", body)
check("心跳之后 app_alive=true", body is not None and body["app_alive"] is True, body)

code, _ = post("/api/ball/ping", {"state": "'; DROP TABLE"})
code, body = get("/api/ball/state")
check("乱报的状态不会把球卡住", body is not None and body["state"] == "idle", body)

code, _ = post("/api/ball/ping", {"gone": True})
elapse(UI_GONE_GRACE + 0.1)
code, body = get("/api/ball/state")
check("喊了'关了'之后球回休眠",
      body is not None and body["app_alive"] is False, body)

# 对照：门没有被开大。球的两个接口公开，别的一律不行。
code, _ = get("/api/state")
check("对照：/api/state 仍然要解锁", code == 401, code)
code, _ = get("/api/audit")
check("对照：/api/audit 仍然要解锁", code == 401, code)
code, _ = post("/api/command", {"text": "列一下桌面"})
check("对照：/api/command 仍然要解锁", code == 401, code)

httpd.shutdown()

import shutil  # noqa: E402
shutil.rmtree(tmp, ignore_errors=True)


print()
print("=" * 66)
print("  全部通过" if ok_all else "  有失败项")
print("=" * 66)
sys.exit(0 if ok_all else 1)
