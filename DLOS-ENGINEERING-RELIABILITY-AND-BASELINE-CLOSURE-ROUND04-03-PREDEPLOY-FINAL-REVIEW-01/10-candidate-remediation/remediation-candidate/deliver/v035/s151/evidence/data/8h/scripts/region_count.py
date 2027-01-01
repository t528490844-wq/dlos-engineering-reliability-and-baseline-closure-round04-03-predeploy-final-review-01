import sys, collections
sys.path.insert(0, ".uishot")
import mem_region_probe as m
from ctypes import wintypes

def count(pid):
    k32 = m.k32
    h = k32.OpenProcess(0x0400 | 0x0010, False, pid)
    if not h:
        return None
    # walk regions
    MEM_COMMIT = 0x1000
    addr = 0
    mbi = m.MEMORY_BASIC_INFORMATION() if hasattr(m, "MEMORY_BASIC_INFORMATION") else None
    return h

if __name__ == "__main__":
    for role in ("renderer", "gpu"):
        pid = m.pick_pid(sys.argv[1], role)
        s = m.snapshot(pid)
        cm = s["committed"]
        ws = s["ws_by_type_mb"]
        print(role, pid, "mapped:RW=%.1f" % cm.get("mapped:RW", 0), "private:RW=%.1f" % cm.get("private:RW", 0),
              "ws_shared=%.1f" % s.get("ws_shared_mb", 0), "ws_total=%.1f" % s.get("ws_total_mb", 0),
              "ws_mapped=%.1f" % ws.get("mapped", 0), "ws_private=%.1f" % ws.get("private", 0))
