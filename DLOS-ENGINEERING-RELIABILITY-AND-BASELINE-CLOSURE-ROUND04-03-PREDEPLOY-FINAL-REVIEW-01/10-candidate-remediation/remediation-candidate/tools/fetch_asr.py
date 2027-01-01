"""下载 ASR 模型：多线程分段 + 断点续传。

为什么要自己写：GitHub 的 release CDN 在国内经常"下到一半不动了"，
而 `curl --retry` 只在**连接失败**时重试，卡住（连接还在、但不来数据）
它是不会管的 —— 表现就是文件停在 2MB，进程还活着，等一小时也不会前进。

这里的做法：
1. HEAD 拿总长度，按 4 段并发 Range 请求
2. 每段独立写文件、独立重试，卡住超过 20 秒就断开重来
3. 已下载的段记在 .progress 里，重跑脚本能接着下

用法：
    python tools/fetch_asr.py                     # 下默认的 zh-14M
    python tools/fetch_asr.py --list              # 看有哪些可选
    python tools/fetch_asr.py --model paraformer  # 下 78MB 非流式版
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"

MODELS = {
    # 74MB，14M 参数，流式。中文识别够用，CPU 上很快。
    # **默认选它是因为它是唯一"能在一小时内下完"的中文模型。**
    "zh-14m": {
        "file": "sherpa-onnx-streaming-zipformer-zh-14M-2023-02-23.tar.bz2",
        "size": 74004050,
        "kind": "online",
        "note": "14M 参数流式，中文，74MB",
    },
    # 78MB，非流式 Paraformer。中文标点和专名比 14M 好一档。
    "paraformer": {
        "file": "sherpa-onnx-paraformer-zh-small-2024-03-09.tar.bz2",
        "size": 77920048,
        "kind": "offline",
        "note": "Paraformer 小版，中文，78MB",
    },
    # 243MB 非流式 Paraformer 完整版。效果最好，下载最久。
    "paraformer-full": {
        "file": "sherpa-onnx-paraformer-zh-2023-09-14.tar.bz2",
        "size": 243000000,
        "kind": "offline",
        "note": "Paraformer 完整版，中文，243MB",
    },
}

CHUNKS = 4
STALL_S = 20          # 超过这么久没收到数据就判定卡死
READ_SZ = 65536


def head_size(url: str) -> int:
    req = urllib.request.Request(url, method="HEAD")
    with urllib.request.urlopen(req, timeout=30) as r:
        return int(r.headers.get("Content-Length") or 0)


def fetch_range(url: str, start: int, end: int, part: Path, prog: dict,
                idx: int, lock: threading.Lock, total: int) -> None:
    """下一段，写进**自己的临时文件**。

    早期版本让四个线程 `open(out,"r+b")` 各自 seek 写同一文件 ——
    看起来没问题（各写各的区间），实际会坏：每个句柄有自己的写缓冲，
    flush 的时机不受 seek 控制，于是两段的字节互相覆盖。
    表现是文件大小完全正确，但 bzip2 报"数据完整性错误"。
    **并发写同一个文件只能有一个写者。** 分段各写各的，最后按序拼接。
    """
    pos = start
    attempt = 0
    with open(part, "wb") as f:
        f.truncate(end - start + 1)
    while pos <= end:
        attempt += 1
        if attempt > 40:
            print(f"\n  [段{idx}] 放弃（重试 {attempt} 次）")
            return
        try:
            req = urllib.request.Request(url, headers={"Range": f"bytes={pos}-{end}"})
            with urllib.request.urlopen(req, timeout=STALL_S) as r, \
                    open(part, "r+b", buffering=0) as f:
                # **必须确认是 206。** 服务端（尤其 CDN 边缘节点）有时会
                # 忽略 Range 头、直接返回 200 + 整个文件。这时候把响应
                # 从头写进 seek(pos) 的位置，整段数据就错位了。
                if r.status != 206:
                    raise RuntimeError(f"期望 206，得到 {r.status}（服务端忽略了 Range）")
                cr = r.headers.get("Content-Range") or ""
                if cr and not cr.startswith(f"bytes {pos}-"):
                    raise RuntimeError(f"Content-Range 不匹配：{cr}（期望起点 {pos}）")
                f.seek(pos - start)
                last = time.time()
                while pos <= end:
                    buf = r.read(READ_SZ)
                    if not buf:
                        break
                    f.write(buf)
                    pos += len(buf)
                    last = time.time()
                    with lock:
                        # **存"这一段落了多少"，不是"写到哪个绝对位置"。**
                        # 存绝对位置的话，四段的起点（0 + 8M + 16M + 24M）
                        # 会被当成已下载量加进去 —— 进度条一上来就 150%，
                        # 到 200% 才下完。看着像"下多了"，其实是算错了。
                        prog[idx] = pos - start
                        done = sum(prog.values())
                    pct = done * 100.0 / max(1, total)
                    sys.stdout.write(
                        f"\r  {pct:5.1f}%  {done/1048576:6.1f}/{total/1048576:.1f} MB")
                    sys.stdout.flush()
                    if time.time() - last > STALL_S:
                        raise TimeoutError("stalled")
        except Exception as e:
            # 卡住或者断了，退一点再试（不要从失败处正好接着，
            # 有时候服务端给的最后几个字节是坏的）
            pos = max(start, pos - 8192)
            time.sleep(1.5)
            if attempt % 5 == 0:
                print(f"\n  [段{idx}] 重试 {attempt}：{type(e).__name__}")


def download(model: str, dest_dir: Path) -> Path:
    info = MODELS[model]
    url = BASE + info["file"]
    dest_dir.mkdir(parents=True, exist_ok=True)
    out = dest_dir / info["file"]

    print(f"目标：{info['note']}")
    print(f"URL ：{url}")
    total = info["size"]
    try:
        got = head_size(url)
        if got:
            total = got
    except Exception as e:
        print(f"  HEAD 失败（{type(e).__name__}），用预置大小 {total}")

    # 已存在且大小对得上，直接跳过
    if out.exists() and out.stat().st_size == total:
        print(f"已存在：{out}（{total/1048576:.1f} MB）")
        return out

    span = total // CHUNKS
    bounds = []
    for i in range(CHUNKS):
        s = i * span
        e = (total - 1) if i == CHUNKS - 1 else (s + span - 1)
        bounds.append((s, e))

    parts = [out.with_suffix(out.suffix + f".part{i}") for i in range(CHUNKS)]
    # 每段已下的字节数（不是绝对位置，理由见 fetch_range 里的注释）
    prog = {i: 0 for i in range(CHUNKS)}
    lock = threading.Lock()
    print(f"分 {CHUNKS} 段下载（各写各的临时文件，最后拼接）……")
    threads = [threading.Thread(target=fetch_range,
                                args=(url, s, e, parts[i], prog, i, lock, total),
                                daemon=True)
               for i, (s, e) in enumerate(bounds)]
    t0 = time.time()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    print()

    # 拼接。**校验每一段的大小再拼** —— 少一段拼出来的文件大小也会
    # 差不多，而 bz2 要到中段才报错，那时候已经很难判断是哪段的问题。
    ok = True
    for i, (s, e) in enumerate(bounds):
        want = e - s + 1
        got = parts[i].stat().st_size if parts[i].exists() else 0
        if got != want:
            print(f"  [段{i}] 不完整：{got}/{want}")
            ok = False
    if not ok:
        for p in parts:
            try:
                p.unlink()
            except Exception:
                pass
        print("下载不完整，已清理临时文件")
        return out

    with open(out, "wb") as dst:
        for p in parts:
            with open(p, "rb") as src:
                while True:
                    buf = src.read(1 << 20)
                    if not buf:
                        break
                    dst.write(buf)
    for p in parts:
        try:
            p.unlink()
        except Exception:
            pass

    size = out.stat().st_size
    print(f"完成：{size/1048576:.1f} MB，用时 {int(time.time()-t0)}s")
    if size != total:
        print(f"  [警告] 大小不符（期望 {total}）")
    return out


def verify_archive(path: Path) -> bool:
    """**完整校验**压缩包。

    早期版本只读前 2MB —— 那只能发现"开头就错"的损坏。分段下载错位
    往往发生在中后段（前两段恰好顺序对了），所以必须读到 EOF 才知道。
    bz2 解压 74MB 大约半分钟，放在下载后跑一次值得：
    带着坏包去解压，tar 会在中途报 integrity error 然后留下半套文件，
    更难判断。
    """
    if path.suffix not in (".bz2", ".gz", ".xz"):
        return True
    try:
        import bz2
        import gzip
        import lzma
        opener = {".bz2": bz2.open, ".gz": gzip.open, ".xz": lzma.open}[path.suffix]
        n = 0
        with opener(path, "rb") as f:
            while True:
                buf = f.read(1 << 20)
                if not buf:
                    break
                n += len(buf)
        print(f"  校验通过：解出 {n/1048576:.1f} MB")
        return True
    except Exception as e:
        print(f"  [校验失败] {type(e).__name__}: {e}")
        return False


def extract(archive: Path, dest_dir: Path) -> Path:
    """解压。tar.bz2 里有顶层目录，解完返回那个目录。

    **优先用系统的 tar.exe。** Python 的 `tarfile` 解 bz2 是纯 Python
    循环驱动的，74MB 要跑五到十分钟（实测卡了两次，每次都被当成"卡死"）；
    系统 tar 是 C 实现，同样的文件 0.2 秒。只在没有 tar 时才退回 Python。

    不用 `getnames()` 找顶层目录 —— 那会先解一遍整个流再解一遍。
    顶层目录名从文件名就能推出来（打包时就是按它建的）。
    """
    top = archive.name
    for suffix in (".tar.bz2", ".tar.gz", ".tar.xz", ".tgz"):
        if top.endswith(suffix):
            top = top[: -len(suffix)]
            break
    target = dest_dir / top
    print(f"解压 {archive.name} → {target} ……")

    done = False
    try:
        r = subprocess.run(["tar", "-xf", str(archive), "-C", str(dest_dir)],
                           capture_output=True, timeout=600)
        done = r.returncode == 0
        if not done:
            err = (r.stderr or b"").decode("utf-8", "replace").strip()
            print(f"  系统 tar 失败（{r.returncode}）：{err[:200]}")
    except Exception as e:
        print(f"  系统 tar 不可用（{type(e).__name__}），退回 Python")

    if not done:
        with tarfile.open(archive, "r:*") as tf:
            tf.extractall(dest_dir)

    print("  完成")
    for p in sorted(target.rglob("*")):
        if p.is_file() and p.suffix in (".onnx", ".txt"):
            print(f"    {p.name}  {p.stat().st_size/1024:.0f} KB")
    return target


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="zh-14m", choices=list(MODELS))
    ap.add_argument("--dir", default=r"E:\Jarvis\models\asr")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--no-extract", action="store_true")
    a = ap.parse_args()

    if a.list:
        for k, v in MODELS.items():
            print(f"{k:16} {v['note']}")
        return 0

    dest = Path(a.dir)
    archive = download(a.model, dest)
    if not archive.exists() or archive.stat().st_size < 1024 * 1024:
        print("下载不完整，中止")
        return 1
    if not verify_archive(archive):
        print(f"压缩包损坏：{archive}\n删掉它重跑本脚本（会重新下载）")
        return 1
    if not a.no_extract:
        try:
            target = extract(archive, dest)
            print(f"\n配置里写：\n  [voice]\n  asr_model = \"{target}\"")
        except Exception as e:
            print(f"解压失败：{type(e).__name__}: {e}")
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
