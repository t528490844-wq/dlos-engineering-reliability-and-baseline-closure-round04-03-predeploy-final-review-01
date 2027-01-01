"""一键准备运行时与模型。

做的事：
1. 从 GitHub 下载 llama.cpp 的 Windows 预编译包（默认 Vulkan 版，适配 A 卡）
2. 解压到 runtime/
3. 从 ModelScope 下载一个 GGUF 模型到 models/（国内速度比 HF 快 20 倍）

用法：
    python tools/setup.py --check
    python tools/setup.py --runtime
    python tools/setup.py --model qwen3-8b
    python tools/setup.py --all
"""

from __future__ import annotations

import argparse
import os
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / "runtime"
MODELS = ROOT / "models"

LLAMA_TAG = "b12977"
LLAMA_ASSETS = {
    "vulkan": f"llama-{LLAMA_TAG}-bin-win-vulkan-x64.zip",
    "cpu": f"llama-{LLAMA_TAG}-bin-win-cpu-x64.zip",
    "rocm": f"llama-{LLAMA_TAG}-bin-win-rocm-10.0-x64.zip",
}
GH_BASE = f"https://github.com/ggml-org/llama.cpp/releases/download/{LLAMA_TAG}"
MS_BASE = "https://www.modelscope.cn/models"

# 模型别名 → (ModelScope 仓库, 文件名, 大致体积)
CATALOG = {
    "qwen3-8b": ("Qwen/Qwen3-8B-GGUF", "Qwen3-8B-Q4_K_M.gguf", 5.0),
    "qwen2.5-0.5b": ("Qwen/Qwen2.5-0.5B-Instruct-GGUF",
                     "qwen2.5-0.5b-instruct-q4_k_m.gguf", 0.4),
}


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


def download(url: str, dest: Path, label: str) -> bool:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    start = tmp.stat().st_size if tmp.exists() else 0
    req = urllib.request.Request(url)
    if start:
        req.add_header("Range", f"bytes={start}-")
        print(f"  续传 {label}，已有 {human(start)}")
    t0, last = time.time(), 0.0
    try:
        with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "ab") as f:
            total = int(r.headers.get("Content-Length") or 0) + start
            while True:
                chunk = r.read(1024 * 256)
                if not chunk:
                    break
                f.write(chunk)
                got = f.tell()
                now = time.time()
                if now - last > 2:
                    speed = got / max(now - t0, 0.1)
                    pct = f"{got / total * 100:5.1f}%" if total else "  ?  "
                    print(f"\r  {label}  {pct}  {human(got)} / {human(total)}  "
                          f"{human(speed)}/s   ", end="", flush=True)
                    last = now
        print()
        tmp.replace(dest)
        return True
    except Exception as e:
        print(f"\n  下载失败：{type(e).__name__}: {e}")
        print(f"  可手动下载后放到：{dest}")
        return False


def install_runtime(flavor: str = "vulkan") -> bool:
    asset = LLAMA_ASSETS.get(flavor)
    if not asset:
        print(f"未知运行时类型 {flavor}，可选：{list(LLAMA_ASSETS)}")
        return False
    RUNTIME.mkdir(parents=True, exist_ok=True)
    exe = RUNTIME / "llama-server.exe"
    if exe.exists():
        print(f"  已存在 {exe}，跳过")
        return True

    print(f"[1/2] 下载 llama.cpp 运行时（{flavor}）")
    zip_path = RUNTIME / asset
    if not zip_path.exists():
        if not download(f"{GH_BASE}/{asset}", zip_path, asset):
            return False

    print("[2/2] 解压")
    with zipfile.ZipFile(zip_path) as z:
        names = z.namelist()
        z.extractall(RUNTIME)
    # 官方包会解到子目录里，把关键文件提上来
    for p in list(RUNTIME.rglob("llama-server.exe")):
        if p.parent != RUNTIME:
            for item in p.parent.iterdir():
                target = RUNTIME / item.name
                if not target.exists():
                    item.replace(target)
            break
    if not (RUNTIME / "llama-server.exe").exists():
        print(f"  解压后没找到 llama-server.exe，文件清单：{names[:8]}")
        return False
    print(f"  完成：{RUNTIME / 'llama-server.exe'}")
    return True


def install_model(alias: str) -> bool:
    if alias not in CATALOG:
        print(f"未知模型 {alias}，可选：{list(CATALOG)}")
        return False
    repo, fname, size = CATALOG[alias]
    MODELS.mkdir(parents=True, exist_ok=True)
    dest = MODELS / fname
    if dest.exists() and dest.stat().st_size > size * 1024**3 * 0.9:
        print(f"  已存在 {dest.name}，跳过")
        return True
    print(f"[模型] {alias}  约 {size}GB  →  {dest}")
    return download(f"{MS_BASE}/{repo}/resolve/master/{fname}", dest, fname)


def check() -> None:
    print("环境检查")
    print(f"  Python      : {sys.version.split()[0]}")
    print(f"  项目目录    : {ROOT}")
    exe = RUNTIME / "llama-server.exe"
    print(f"  llama-server: {'已就绪 ' + str(exe) if exe.exists() else '缺失，运行 --runtime'}")
    found = list(MODELS.glob("*.gguf"))
    print(f"  模型        : {len(found)} 个")
    for p in found:
        print(f"    - {p.name}  {human(p.stat().st_size)}")
    try:
        import llama_cpp  # noqa: F401
        print("  llama-cpp-python: 已安装（可进程内推理）")
    except Exception:
        print("  llama-cpp-python: 未安装（将使用 llama-server 子进程模式）")


def main() -> int:
    ap = argparse.ArgumentParser(description="Jarvis 依赖安装")
    ap.add_argument("--check", action="store_true", help="只检查环境")
    ap.add_argument("--runtime", nargs="?", const="vulkan",
                    choices=list(LLAMA_ASSETS), help="下载 llama.cpp 运行时")
    ap.add_argument("--model", help="下载模型，如 qwen3-8b")
    ap.add_argument("--all", action="store_true", help="运行时 + 默认模型")
    args = ap.parse_args()

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    if args.check or not any([args.runtime, args.model, args.all]):
        check()
        return 0

    ok = True
    if args.all:
        ok &= install_runtime("vulkan")
        ok &= install_model("qwen3-8b")
    else:
        if args.runtime:
            ok &= install_runtime(args.runtime)
        if args.model:
            ok &= install_model(args.model)

    print()
    check()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
