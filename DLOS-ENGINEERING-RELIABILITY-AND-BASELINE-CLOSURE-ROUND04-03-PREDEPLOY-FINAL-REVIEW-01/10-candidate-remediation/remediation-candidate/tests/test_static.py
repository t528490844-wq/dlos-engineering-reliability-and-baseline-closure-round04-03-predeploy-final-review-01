"""静态资源的路径解析。**这是安全相关的一行，不该只靠手点。**

v0.30 把 `/ui/` 从"只认扁平文件名"改成"允许子目录"（Three.js 的
build/ 和 examples/jsm/ 是分层的），越界拦截就从"削掉目录"换成了
resolve + relative_to。换成后者必须补测试，否则一次手滑就是任意文件读取。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.server.app import page_for, static_path  # noqa: E402

ok_all = True


def check(name, cond, extra=""):
    global ok_all
    ok_all = ok_all and bool(cond)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('  ' + str(extra)) if extra else ''}")


print("=" * 66)
print("1. 正常路径")
print("=" * 66)
check("扁平 js", static_path("echo.js") is not None)
check("扁平 css", static_path("app.css") is not None)
check("子目录 three", static_path("vendor/three/build/three.module.js") is not None)
check("子目录 jsm", static_path("vendor/three/examples/jsm/postprocessing/UnrealBloomPass.js") is not None)

print()
print("=" * 66)
print("2. 越界与白名单")
print("=" * 66)
check("上跳一级", static_path("../app.py") is None)
check("上跳多级", static_path("../../etc/passwd") is None)
check("中间夹 ..", static_path("vendor/../../../app.py") is None)
check("绝对路径", static_path("/etc/passwd") is None)
check("html 不在白名单", static_path("index.html") is None)
check("不存在的文件", static_path("nope.js") is None)
check("空串", static_path("") is None)
check("目录不是文件", static_path("vendor/three/build") is None)

print()
print("=" * 66)
print("3. 扩展名")
print("=" * 66)
# 大小写那条不测：Windows 文件系统不区分大小写，Linux 区分，
# 写进去就是个跨平台必挂的测试。
check("没有扩展名", static_path("echo") is None)
check("双扩展名取最后一段", static_path("x.tar.js") is None, "文件不存在")

print()
print("=" * 66)
print("4. 页面路由（v0.35 S1.5：统一主舞台，单页三空间）")
print("=" * 66)
# 所有页面入口都落到同一个主舞台 index.html；空间由前端 stage.js 按 URL 切换。
check("根路径走主舞台", page_for("/", {}) == "index.html")
check("/index.html 走主舞台", page_for("/index.html", {}) == "index.html")
check("/life 走主舞台（前端进显形空间）", page_for("/life", {}) == "index.html")
check("/life.html 走主舞台", page_for("/life.html", {}) == "index.html")
check("/presence 走主舞台", page_for("/presence", {}) == "index.html")
check("/presence.html 走主舞台", page_for("/presence.html", {}) == "index.html")
check("/?life=1 仍走主舞台", page_for("/", {"life": ["1"]}) == "index.html")
check("未知路径不是页面", page_for("/nope", {}) is None)
check("主舞台 index.html 存在", (ROOT / "jarvis" / "ui" / "index.html").is_file())
check("旧的独立演示页 life.html 已拆除（无双轨）", not (ROOT / "jarvis" / "ui" / "life.html").exists())
check("stage.css 存在", (ROOT / "jarvis" / "ui" / "stage.css").is_file())
check("stage.js 存在", (ROOT / "jarvis" / "ui" / "stage.js").is_file())

print()
print("=" * 66)
print("全部通过" if ok_all else "有失败项")
print("=" * 66)
raise SystemExit(0 if ok_all else 1)
