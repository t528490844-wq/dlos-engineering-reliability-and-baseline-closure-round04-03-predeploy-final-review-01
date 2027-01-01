"""监控 app8h renderer/gpu 中 64KB 匿名 mapped RW 区段数量（每 60s），验证是否随时间累积。"""
import sys, ctypes, collections, json, time, subprocess
sys.argv = ["x"]; sys.path.insert(0, ".uishot")
import mem_region_probe as m

def scan(pid):
    h = m.k32.OpenProcess(m.PROCESS_QUERY_INFORMATION | m.PROCESS_VM_READ, False, pid)
    mbi = m.MBI64(); addr = 0
    c = collections.Counter(); tot = collections.Counter()
    while addr < m.MAX_ADDR:
        r = m.k32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi))
        if not r: break
        if mbi.State == m.MEM_COMMIT:
            t = m.TYPE_NAME.get(mbi.Type, "?"); p = m.prot_name(mbi.Protect)
            if t == "mapped" and p == "RW" and mbi.RegionSize <= 1024 * 1024:
                kb = int(mbi.RegionSize // 1024)
                c[kb] += 1; tot[kb] += mbi.RegionSize
        nxt = mbi.BaseAddress + mbi.RegionSize
        if nxt <= addr: break
        addr = nxt
    m.k32.CloseHandle(h)
    return {"n": {str(k): v for k, v in sorted(c.items())}, "mb": round(sum(tot.values()) / 1048576, 2)}

t0 = time.time()
out = open(".uishot/mapped64-mon.jsonl", "a", encoding="utf-8")
while time.time() - t0 < 15 * 60:
    rec = {"ts": time.strftime("%H:%M:%S"), "t": round(time.time() - t0, 1)}
    for role in ("renderer", "gpu"):
        pid, _ = m.pick_pid("jarvis-leak-app", role)
        rec[role] = {"pid": pid, **scan(pid)} if pid else None
    out.write(json.dumps(rec) + "\n"); out.flush()
    print(json.dumps(rec), flush=True)
    time.sleep(max(1.0, 60 - ((time.time() - t0) % 60)))
