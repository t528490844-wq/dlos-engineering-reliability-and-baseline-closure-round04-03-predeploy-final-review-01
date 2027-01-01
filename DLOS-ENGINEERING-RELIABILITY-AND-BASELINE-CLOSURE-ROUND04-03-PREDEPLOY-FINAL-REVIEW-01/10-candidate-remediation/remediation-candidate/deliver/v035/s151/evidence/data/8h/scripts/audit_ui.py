"""应用侧资源静态审计（S1.5.1 P1-1）：按文件统计各类资源创建/释放调用点。

用法: python .uishot/audit_ui.py
输出: .uishot/audit-ui.json + 控制台表
"""
import json
import re
from pathlib import Path

ROOT = Path("jarvis/ui")
FILES = sorted(list(ROOT.glob("*.js")) + list((ROOT / "shapes").glob("*.js")))

PATTERNS = [
    ("new_three", r"new\s+THREE\.[A-Za-z0-9_]+"),
    ("dispose", r"\.dispose\s*\("),
    ("addEventListener", r"addEventListener\s*\("),
    ("removeEventListener", r"removeEventListener\s*\("),
    ("setInterval", r"setInterval\s*\("),
    ("clearInterval", r"clearInterval\s*\("),
    ("setTimeout", r"setTimeout\s*\("),
    ("clearTimeout", r"clearTimeout\s*\("),
    ("rAF", r"requestAnimationFrame\s*\("),
    ("ResizeObserver", r"new\s+ResizeObserver"),
    ("MutationObserver", r"new\s+MutationObserver"),
    ("IntersectionObserver", r"new\s+IntersectionObserver"),
    ("WebSocket", r"new\s+WebSocket"),
    ("createElement", r"createElement\s*\("),
    ("removeChild", r"removeChild\s*\("),
    ("el_remove", r"\.remove\s*\(\s*\)"),
    ("innerHTML", r"innerHTML\s*="),
    ("createObjectURL", r"createObjectURL"),
    ("createBufferAttribute", r"new\s+THREE\.BufferAttribute|setAttribute\s*\("),
    ("onmessage", r"\.onmessage\s*="),
]

out = {}
for f in FILES:
    src = f.read_text(encoding="utf-8", errors="replace")
    lines = src.splitlines()
    rec = {"lines": len(lines)}
    for name, pat in PATTERNS:
        hits = []
        for i, ln in enumerate(lines, 1):
            for _ in re.finditer(pat, ln):
                hits.append(i)
        rec[name] = len(hits)
        if hits and name in ("new_three", "dispose", "setInterval", "ResizeObserver", "WebSocket", "removeChild", "el_remove"):
            rec[name + "_lines"] = hits[:60]
    out[str(f).replace("\\", "/")] = rec

json.dump(out, open(".uishot/audit-ui.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
cols = ["lines", "new_three", "dispose", "addEventListener", "removeEventListener", "setInterval", "clearInterval",
        "setTimeout", "rAF", "ResizeObserver", "WebSocket", "createElement", "removeChild", "el_remove", "innerHTML"]
print("file".ljust(38) + " ".join(c[:9].rjust(9) for c in cols))
for k, v in out.items():
    print(k.ljust(38) + " ".join(str(v.get(c, 0)).rjust(9) for c in cols))
