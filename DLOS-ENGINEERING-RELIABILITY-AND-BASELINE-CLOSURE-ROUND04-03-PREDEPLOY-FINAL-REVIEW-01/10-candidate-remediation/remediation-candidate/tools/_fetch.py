import sys
import time
import urllib.request
import zipfile
from pathlib import Path

URL = ("https://github.com/ggml-org/llama.cpp/releases/download/b12977/"
       "llama-b12977-bin-win-vulkan-x64.zip")
ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "runtime" / "llama-vulkan.zip"
N = 38599391


def resume_download(dest: Path, attempts: int = 40) -> bool:
    dest.parent.mkdir(parents=True, exist_ok=True)
    for k in range(attempts):
        have = dest.stat().st_size if dest.exists() else 0
        if have >= N:
            return True
        req = urllib.request.Request(URL)
        if have:
            req.add_header("Range", f"bytes={have}-")
        try:
            with urllib.request.urlopen(req, timeout=60) as r, open(dest, "ab") as f:
                while True:
                    chunk = r.read(131072)
                    if not chunk:
                        break
                    f.write(chunk)
                    if f.tell() >= N:
                        break
        except Exception as e:
            have2 = dest.stat().st_size if dest.exists() else 0
            print(f"  第{k+1}次中断（{type(e).__name__}），已 {have2/1048576:.1f}MB", flush=True)
            time.sleep(1.5)
            continue
        have2 = dest.stat().st_size if dest.exists() else 0
        print(f"  第{k+1}次完成，已 {have2/1048576:.1f}MB", flush=True)
    return dest.exists() and dest.stat().st_size >= N


def main():
    if not resume_download(OUT):
        print("下载未完成")
        return 1
    print(f"下载完成 {OUT.stat().st_size} bytes")
    with zipfile.ZipFile(OUT) as z:
        bad = z.testzip()
        print("zip 校验:", "OK" if bad is None else f"损坏 {bad}")
        if bad is not None:
            return 1
        z.extractall(OUT.parent)
    print("解压完成")
    for p in sorted(OUT.parent.iterdir()):
        if p.suffix in (".exe", ".dll") or p.name.startswith("llama"):
            print(f"  {p.name}  {p.stat().st_size/1048576:.1f}MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
