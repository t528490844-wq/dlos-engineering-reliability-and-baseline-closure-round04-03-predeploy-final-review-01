"""每 60s 记录 fix1 实例 renderer/gpu 的区域尺寸分类计数（mapped RW / private RW 小段 / 大段 / ws 分类），直到指定分钟数。
用法: python .uishot/fix1_classes.py <profile_sub> <minutes> <out.jsonl>
"""
import sys, json, time, ctypes, collections
sys.path.insert(0, ".uishot")
import mem_region_probe as m
k32 = m.k32

def classes(pid):
    h = k32.OpenProcess(m.PROCESS_QUERY_INFORMATION | m.PROCESS_VM_READ, False, pid)
    if not h:
        return None
    mbi = m.MBI64(); addr = 0
    cnt = collections.Counter(); tot = collections.Counter()
    while addr < m.MAX_ADDR:
        r = k32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi))
        if not r:
            break
        if mbi.State == m.MEM_COMMIT:
            t = m.TYPE_NAME.get(mbi.Type, "?"); p = m.prot_name(mbi.Protect)
            sz = mbi.RegionSize
            if t == "mapped" and p == "RW":
                if sz < 1024 * 1024:
                    cnt["mR_" + str(sz // 1024) + "K"] += 1; tot["mR_" + str(sz // 1024) + "K"] += sz
                else:
                    k = "mR_" + str(sz // (1024 * 1024)) + "M"
                    cnt[k] += 1; tot[k] += sz
            elif t == "private" and p == "RW":
                if sz < 65536:
                    cnt["pRW_lt64K"] += 1; tot["pRW_lt64K"] += sz
                elif sz == 65536:
                    cnt["pRW_64K"] += 1; tot["pRW_64K"] += sz
                elif sz <= 262144:
                    cnt["pRW_le256K"] += 1; tot["pRW_le256K"] += sz
                elif sz <= 1048576:
                    cnt["pRW_le1M"] += 1; tot["pRW_le1M"] += sz
                else:
                    k = "pRW_big"
                    cnt[k] += 1; tot[k] += sz
        nxt = mbi.BaseAddress + mbi.RegionSize
        if nxt <= addr:
            break
        addr = nxt
    k32.CloseHandle(h)
    return cnt, tot

def main():
    prof, minutes, out = sys.argv[1], float(sys.argv[2]), sys.argv[3]
    t0 = time.time()
    with open(out, "a", encoding="utf-8") as f:
        while time.time() - t0 < minutes * 60:
            row = {"t": round(time.time() - t0, 1)}
            for role in ("renderer", "gpu"):
                pid, p = m.pick_pid(prof, role)
                if not pid:
                    continue
                c, tt = classes(pid)
                row[role] = {"pid": pid, "ws": p["ws"], "priv": p["priv"], "cnt": dict(c), "mb": {k: round(v / 1048576.0, 2) for k, v in tt.items()}}
            f.write(json.dumps(row, ensure_ascii=False) + "\n"); f.flush()
            time.sleep(60)

if __name__ == "__main__":
    main()
