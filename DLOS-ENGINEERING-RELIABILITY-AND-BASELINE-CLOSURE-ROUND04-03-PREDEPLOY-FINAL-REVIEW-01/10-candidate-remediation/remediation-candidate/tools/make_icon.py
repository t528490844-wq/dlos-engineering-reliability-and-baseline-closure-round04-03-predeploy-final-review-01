"""把 assets/icon-*.png 打包成多尺寸 jarvis.ico。

不依赖 Pillow：ICO 从 Vista 起允许每个条目直接内嵌 PNG，
所以只要按 ICONDIR 格式把 PNG 数据塞进去就行。

用法：
    python tools/make_icon.py
"""

from __future__ import annotations

import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
SIZES = [256, 128, 64, 48, 32, 16]


def build(sizes: list[int], out: Path) -> int:
    entries = []
    for s in sizes:
        p = ASSETS / f"icon-{s}.png"
        if not p.exists():
            raise SystemExit(f"缺少 {p}，先跑 .shots/icon.js 渲染")
        entries.append((s, p.read_bytes()))

    # ICONDIR
    header = struct.pack("<HHH", 0, 1, len(entries))
    offset = 6 + 16 * len(entries)
    dirs = b""
    body = b""
    for s, data in entries:
        # 256 在字段里写 0（一个字节装不下 256）
        w = 0 if s >= 256 else s
        dirs += struct.pack("<BBBBHHII", w, w, 0, 0, 1, 32, len(data), offset)
        body += data
        offset += len(data)

    out.write_bytes(header + dirs + body)
    return out.stat().st_size


def main() -> int:
    out = ASSETS / "jarvis.ico"
    n = build(SIZES, out)
    print(f"写入 {out}  ({n} 字节, {len(SIZES)} 个尺寸)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
