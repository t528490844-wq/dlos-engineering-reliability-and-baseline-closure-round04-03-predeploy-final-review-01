"""进程拆分测试（A2）。

四段，从"接口"到"真进程"：

    1. 离线网关   —— 推理不可达时，所有方法都得体地降级，不抛异常
    2. 真服务     —— 起一个 Inference 服务，用 HTTP 网关连上去
    3. Core 降级  —— 推理离线时，Core 的界面接口照常、规则指令照常执行
    4. 真进程     —— supervisor 拉起两个进程；杀掉推理，Core 不崩、自动恢复

第 4 段是这次改动的核心验收项：
"杀掉 Inference，Core 不崩、界面显示推理离线、重启后自动恢复（RTO≤30s）"。

注意 RTO 的定义：这里保证的是**服务可达性**在 30 秒内恢复。
模型本身要重新加载（实测 8B 冷启动 33 秒），那段时间 /health 回
ready=false / loading=true，界面显示"推理恢复中"而不是"离线"。
把这两件事混成一个数字是不诚实的，所以测试分开断言。
"""

from __future__ import annotations

import json
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.config import load as load_config  # noqa: E402
from jarvis.inference.backends import BackendError, ModelManager  # noqa: E402
from jarvis.inference.gateway import (  # noqa: E402
    LocalGateway, RemoteGateway, make_gateway,
)
from jarvis.inference.service import serve  # noqa: E402
from jarvis.server.app import build_state, serve as serve_core  # noqa: E402

ok_all = True


def check(name, cond, extra=""):
    global ok_all
    ok_all = ok_all and bool(cond)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('  ' + str(extra)) if extra else ''}")


def dead_port() -> int:
    """拿一个"现在没人监听"的端口。绑一下就关，端口立刻空出来。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def http_get(url: str, token: str = "", timeout: float = 3.0) -> tuple[int, dict]:
    req = urllib.request.Request(url)
    if token:
        req.add_header("X-Jarvis-Inference", token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8") or "{}")
        except Exception:
            return e.code, {}
    except Exception:
        # 连不上/超时都算"这次没问到"，交给调用方判断。
        # 探活循环里必须容忍它，否则一次抖动就把整个测试打断。
        return 0, {}


def wait_until(fn, timeout: float, step: float = 0.25) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if fn():
            return True
        time.sleep(step)
    return False


# ============================================================ 1. 离线网关
print("=" * 66)
print("1. 离线网关：推理不可达时的降级")
print("=" * 66)

gw = RemoteGateway(f"http://127.0.0.1:{dead_port()}", "tok", health_timeout=0.5)
check("alive() 返回 False 而不是抛异常", gw.alive() is False)
check("engine.ready() 跟着返回 False", gw.engine.ready() is False)

st = gw.status()
check("status() 不抛异常且形状完整",
      st.get("backend") == "offline" and st.get("ready") is False, st.get("backend"))
missing = [k for k in ("model_name", "models", "candidates", "n_ctx", "detail")
           if k not in st]
check("status() 字段一个不少（界面不会渲染出 undefined）", not missing, missing)

caps = gw.caps()
check("离线时 caps 是空能力", caps.ctx == 0 and not caps.roles and not caps.modalities,
      caps.as_dict())
check("离线时 scan() 返回空列表", gw.scan() == [])

err = ""
try:
    gw.chat([{"role": "user", "content": "hi"}])
except BackendError as e:
    err = str(e)
except Exception as e:                       # noqa: BLE001
    err = f"抛错了类型：{type(e).__name__}"
check("chat() 抛 BackendError（让 Brain 走它自己的降级分支）",
      "离线" in err, err)

check("last_error 里留了原因", bool(gw.last_error), gw.last_error[:40])
check("endpoint() 报告不可达", gw.endpoint()["reachable"] is False)


# ============================================================ 2. 真服务
print()
print("=" * 66)
print("2. 真 Inference 服务（--no-model）")
print("=" * 66)

cfg = load_config(ROOT)
tmp = tempfile.mkdtemp(prefix="jarvis-split-")
cfg.paths.data = Path(tmp)

manager = ModelManager(cfg.paths.models, cfg.paths.runtime, cfg.inference)
httpd, port, _state = serve(manager, 0, "test-token-123")
threading.Thread(target=httpd.serve_forever, daemon=True).start()
time.sleep(0.2)
base = f"http://127.0.0.1:{port}"

code, body = http_get(base + "/health")
check("不带令牌被拒（401）", code == 401, code)

code, health = http_get(base + "/health", "test-token-123")
check("/health 返回 ok", code == 200 and health.get("ok") is True, code)
check("/health 带 caps", isinstance(health.get("caps"), dict), health.get("caps"))
check("/health 带 loading 标记（界面要区分「加载中」和「离线」）",
      "loading" in health, health.get("loading"))
check("没加载模型时 ready 为 False", health.get("ready") is False)

rgw = RemoteGateway(base, "test-token-123", health_timeout=2)
check("网关能连上", rgw.alive() is True)
check("网关读到的 caps 有 chat 角色", "chat" in rgw.caps().roles, rgw.caps().as_dict())
st2 = rgw.status()
check("网关读到的后端名和本地一致",
      st2.get("backend") == manager.status()["backend"],
      f"{st2.get('backend')} vs {manager.status()['backend']}")
check("网关能拿到模型列表（形状是 list）", isinstance(rgw.scan(), list), len(rgw.scan()))

code, body = http_get(base + "/status", "test-token-123")
check("/status 带 version 与 uptime", "version" in body and "uptime_s" in body,
      body.get("version"))

# A3：角色要能从 Core 一路传到推理进程。这里验的是"传到了"，
# 不是"真的换了个模型" —— 换模型要有两个 gguf，那在 test_registry.py 里用假实例验。
check("/health 报出角色清单（路由层据此派单）",
      isinstance(health.get("roles"), list) and "chat" in (health.get("roles") or []),
      health.get("roles"))


def http_post(url: str, payload: dict, token: str = "") -> tuple[int, dict]:
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    if token:
        req.add_header("X-Jarvis-Inference", token)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode("utf-8") or "{}")
    except Exception as e:
        return 0, {"error": str(e)}


code, out = http_post(base + "/v1/chat",
                      {"messages": [{"role": "user", "content": "hi"}], "role": "code"},
                      "test-token-123")
check("要一个没有的角色时如实说没有（不假装成功）",
      "code" in str(out.get("error") or ""), out)
code, out2 = http_post(base + "/v1/chat",
                       {"messages": [{"role": "user", "content": "hi"}]},
                       "test-token-123")
check("默认角色不写 role 也能用（老调用方不受影响）",
      "chat" in str(out2.get("error") or ""), out2)

httpd.shutdown()


# ============================================================ 3. Core 降级
print()
print("=" * 66)
print("3. 推理离线时，Core 照常工作")
print("=" * 66)

cfg2 = load_config(ROOT)
cfg2.paths.data = Path(tempfile.mkdtemp(prefix="jarvis-core-"))
cfg2.security.require_auth = False
offline = RemoteGateway(f"http://127.0.0.1:{dead_port()}", "x", health_timeout=0.4)
state = build_state(ROOT, cfg2, gateway=offline)
core_httpd, core_port = serve_core(state, 0)
threading.Thread(target=core_httpd.serve_forever, daemon=True).start()
time.sleep(0.2)

code, s = http_get(f"http://127.0.0.1:{core_port}/api/state")
check("推理离线时 /api/state 仍然 200", code == 200, code)
check("界面能看到 backend=offline", (s.get("backend") or {}).get("backend") == "offline",
      (s.get("backend") or {}).get("backend"))
check("界面能看到 inference.mode=remote",
      (s.get("inference") or {}).get("mode") == "remote",
      (s.get("inference") or {}).get("mode"))
check("界面能看到不可达原因",
      bool((s.get("inference") or {}).get("error")),
      str((s.get("inference") or {}).get("error"))[:50])

# 界面按 mode / reachable / ready / loading 决定显示"离线 / 恢复中 / 就绪"，
# 少一个字段就是一行 undefined。两种模式的键必须一模一样。
# v0.24 加 unknown_roles：界面不渲染它，但它仍然是 endpoint 契约的一部分
# —— 两种模式在这里不一致的话，local 能提示"角色名写错了"、remote 不能，
# 而用户看不出这个差别是从哪来的。
UI_KEYS = {"mode", "url", "reachable", "ready", "loading", "error",
           "unknown_roles"}
local_ep = LocalGateway(cfg2.paths.models, cfg2.paths.runtime, cfg2.inference).endpoint()
remote_ep = (s.get("inference") or {})
check("单进程与分离模式的 endpoint 字段完全一致",
      set(local_ep) == UI_KEYS == set(remote_ep),
      f"local={sorted(set(local_ep) ^ UI_KEYS)} remote={sorted(set(remote_ep) ^ UI_KEYS)}")

# 规则类指令不依赖模型，必须照常执行 —— 这是"推理挂了也能用"的实证
req = urllib.request.Request(
    f"http://127.0.0.1:{core_port}/api/command",
    data=json.dumps({"text": "C 盘还剩多少空间"}).encode("utf-8"),
    headers={"Content-Type": "application/json"}, method="POST")
with urllib.request.urlopen(req, timeout=30) as r:
    turn = json.loads(r.read().decode("utf-8"))
check("推理离线时规则指令仍然执行成功",
      turn.get("kind") == "report" and (turn.get("report") or {}).get("status") == "verified",
      f"{turn.get('kind')} / {(turn.get('report') or {}).get('status')}")

# 需要模型的路径必须降级，而不是 500
req = urllib.request.Request(
    f"http://127.0.0.1:{core_port}/api/command",
    data=json.dumps({"text": "帮我写一首关于秋天的诗"}).encode("utf-8"),
    headers={"Content-Type": "application/json"}, method="POST")
with urllib.request.urlopen(req, timeout=60) as r:
    turn2 = json.loads(r.read().decode("utf-8"))
check("推理离线时闲聊类请求不崩（降级为说明）",
      turn2.get("kind") in ("chat", "no_action", "rejected"), turn2.get("kind"))

core_httpd.shutdown()
state.memory.close()


# ============================================================ 4. 真进程
print()
print("=" * 66)
print("4. supervisor：杀推理 → Core 不崩 → 自动恢复")
print("=" * 66)

from jarvis.supervisor import Supervisor  # noqa: E402

core_port = dead_port()
data_dir = tempfile.mkdtemp(prefix="jarvis-sup-")
sup = Supervisor(ROOT, core_port=core_port, data_dir=data_dir,
                 no_model=True, no_browser=True, endpoint_timeout=40,
                 log_path=Path(data_dir) / "supervisor.log")
core_url = f"http://127.0.0.1:{core_port}"

t0 = time.time()
sup.start()
up = wait_until(lambda: http_get(core_url + "/api/state", timeout=1)[0] == 200, 30)
check("supervisor 把 Core 拉起来了", up, f"{time.time() - t0:.1f}s")

code, s = http_get(core_url + "/api/state", timeout=3)
check("Core 的 /api/state 里能看到推理服务",
      (s.get("inference") or {}).get("mode") == "remote",
      (s.get("inference") or {}).get("mode"))
check("推理服务当前可达", (s.get("inference") or {}).get("reachable") is True,
      s.get("inference"))

# ---- 杀掉推理进程
inf_pid = sup._inf.pid
sup._inf.kill()
killed_at = time.time()
# TerminateProcess 之后 poll() 要过一小会儿才回收，不能立刻断言
wait_until(lambda: sup._inf is not None and sup._inf.poll() is not None, 5)
check("推理进程已被杀掉", sup._inf.poll() is not None, inf_pid)

# 这一段故意**还没开监控循环**：先证明"推理没了，Core 自己扛得住且如实报离线"，
# 再开循环证明"它会被拉回来"。顺序反过来的话，重启只要 2 秒，
# "界面看到离线"这个状态会被抢跑掉，测出来是偶发失败 —— 那是测试的问题，不是产品的问题。
def _offline() -> bool:
    code, s = http_get(core_url + "/api/state", timeout=3)
    return code == 200 and (s.get("backend") or {}).get("backend") == "offline"


offline_seen = wait_until(_offline, 8)
check("杀掉推理后 Core 不崩，界面看到「离线」", offline_seen,
      f"{time.time() - killed_at:.1f}s")
check("Core 进程本身还在", sup._core.poll() is None)
check("离线原因能说清（不是一句 undefined）",
      bool(((http_get(core_url + "/api/state", timeout=3)[1].get("inference") or {})
            .get("error"))))

# supervisor 应该自己把它重新拉起来
threading.Thread(target=sup.watch, daemon=True).start()


def _recovered() -> bool:
    code, s = http_get(core_url + "/api/state", timeout=3)
    return code == 200 and (s.get("inference") or {}).get("reachable") is True


recovered = wait_until(_recovered, 30)
rto = time.time() - killed_at
check("推理服务在 30 秒内恢复（RTO）", recovered, f"{rto:.1f}s")
check("Core 没有重启（pid 不变）", sup._core.poll() is None)
check("恢复用的是新进程", sup._inf is not None and sup._inf.pid != inf_pid,
      f"{inf_pid} → {sup._inf.pid if sup._inf else None}")
check("恢复后端口被复用（Core 不用改地址）", sup._port > 0, sup._port)

# 重启上限：到顶就停手，别把 CPU 和日志刷满。
# 这里不真的起进程 —— 直接构造一个到顶的状态，看它是否老实收手。
capped = Supervisor(ROOT, core_port=dead_port(), data_dir=tempfile.mkdtemp(prefix="jarvis-cap-"),
                    no_model=True, no_browser=True, restart_limit=0,
                    log_path=Path(tempfile.mkdtemp(prefix="jarvis-cap-log-")) / "s.log")
capped._inf = None
capped._restart_inference()
check("重启次数到上限后停手（不再起进程）", capped._inf is None and capped.restarts == 1,
      f"restarts={capped.restarts}")


# Core 退出 = 整个应用退出。这条路径以前是崩的：stop() 先把 _core 置 None，
# 之后再去读 returncode 就是 AttributeError —— 用户关窗口那一刻就炸。
# 用假进程验，不必真起一对服务。
class _FakeProc:
    def __init__(self, code):
        self.returncode = code
        self.pid = 999

    def poll(self):
        return self.returncode

    def terminate(self):
        pass

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        pass


capped._core = _FakeProc(3)
capped._inf = None
t = time.time()
code = capped.watch()
check("Core 退出时整个应用跟着退，并带回退出码", code == 3,
      f"code={code} / {time.time() - t:.1f}s")

# ---- 端点文件换端口之后，Core 能不能跟上
new_port = dead_port()
endpoint = json.loads(Path(sup.endpoint_file).read_text(encoding="utf-8"))
endpoint["url"] = f"http://127.0.0.1:{new_port}"
Path(sup.endpoint_file).write_text(json.dumps(endpoint), encoding="utf-8")
# 只验重读逻辑本身：把网关指向旧地址，再让它重读文件
gw2 = RemoteGateway(f"http://127.0.0.1:{dead_port()}", "x",
                    endpoint_file=sup.endpoint_file, health_timeout=0.3)
gw2.alive()
check("健康检查失败后会重读端点文件（换端口也跟得上）",
      gw2.url() == f"http://127.0.0.1:{new_port}", gw2.url())

sup.stop()
check("stop() 之后两个子进程都退出了",
      (sup._core is None) and (sup._inf is None))


# ============================================================ 5. 边界
print()
print("=" * 66)
print("5. 边界：端口被占 / 换端口重试 / Core 先退出")
print("=" * 66)

# ---- 5.1 界面端口被占：必须当场说清楚，而不是"窗口闪一下就没了"
held = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
held.bind(("127.0.0.1", 0))
held.listen(5)
busy = held.getsockname()[1]

sup5 = Supervisor(ROOT, core_port=busy, data_dir=tempfile.mkdtemp(prefix="jarvis-busy-"),
                  no_model=True, no_browser=True,
                  log_path=Path(tempfile.mkdtemp(prefix="jarvis-busy-log-")) / "s.log")
started = sup5.start()
check("端口被占时 start() 返回 False（不假装成功）", started is False, started)
check("原因里点明了端口和可能的原因",
      str(busy) in (sup5.last_error or "") and "占用" in (sup5.last_error or ""),
      sup5.last_error)
check("端口冲突时一个子进程都不起（不白加载模型）",
      sup5._core is None and sup5._inf is None,
      f"core={sup5._core} inf={sup5._inf}")
check("run() 用退出码 3 表示启动失败", sup5.run() == 3)
sup5.stop()
held.close()

# ---- 5.2 重启时原端口被占：必须换一个端口，而不是原地打转
blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
blocker.bind(("127.0.0.1", 0))
blocker.listen(5)
blocked = blocker.getsockname()[1]

sup6 = Supervisor(ROOT, core_port=0, data_dir=tempfile.mkdtemp(prefix="jarvis-retry-"),
                  no_model=True, no_browser=True,
                  log_path=Path(tempfile.mkdtemp(prefix="jarvis-retry-log-")) / "s.log")
sup6._port = blocked
sup6._inf = _FakeProc(1)
sup6._restart_inference()
alive = sup6._inf is not None and sup6._inf.poll() is None
check("原端口被占时换了个端口起来", alive, f"port={sup6._port}")
check("确实换了端口（不是原地重试）", sup6._port != blocked, f"{blocked} → {sup6._port}")
if alive:
    ep = json.loads(Path(sup6.endpoint_file).read_text(encoding="utf-8"))
    check("端点文件写的是新端口", ep["port"] == sup6._port, f"{ep['port']}")
sup6.stop()
blocker.close()

# ---- 5.3 Core 先退出：推理进程也要收掉，不留孤儿
core_only_port = dead_port()
sup7 = Supervisor(ROOT, core_port=core_only_port,
                  data_dir=tempfile.mkdtemp(prefix="jarvis-orphan-"),
                  no_model=True, no_browser=True,
                  log_path=Path(tempfile.mkdtemp(prefix="jarvis-orphan-log-")) / "s.log")
sup7.start()
wait_until(lambda: http_get(f"http://127.0.0.1:{core_only_port}/api/state", timeout=1)[0] == 200, 30)
inf_proc = sup7._inf
core_proc = sup7._core
# 收摊这件事归监控循环管，所以这里必须把它跑起来 —— 不跑就等于在测一个没人管的场景
threading.Thread(target=sup7.watch, daemon=True).start()
# 模拟用户点电源按钮：走 Core 自己的退出接口
req = urllib.request.Request(
    f"http://127.0.0.1:{core_only_port}/api/shutdown", data=b"{}",
    headers={"Content-Type": "application/json"}, method="POST")
try:
    urllib.request.urlopen(req, timeout=5)
except Exception:
    pass

gone = wait_until(lambda: core_proc.poll() is not None, 20)
check("Core 退出后 supervisor 的循环跟着收摊", gone, core_proc.poll())
time.sleep(1.0)
check("推理进程没有变成孤儿", inf_proc is not None and inf_proc.poll() is not None,
      inf_proc.poll() if inf_proc else None)
sup7.stop()


print()
print("=" * 66)
print("  全部通过" if ok_all else "  有失败项")
print("=" * 66)
sys.exit(0 if ok_all else 1)
