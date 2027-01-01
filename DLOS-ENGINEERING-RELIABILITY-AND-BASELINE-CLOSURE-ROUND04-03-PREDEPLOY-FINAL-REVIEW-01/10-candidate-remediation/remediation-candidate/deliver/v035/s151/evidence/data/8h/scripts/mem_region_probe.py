"""P0-1 归因探针（只读）：对运行中的 Edge 进程做 Windows 级内存区域分类。

目的：memory-infra tracing 在 Edge 159 headless 下带 memoryDumpConfig 会令浏览器崩溃（已实测），
      改用 VirtualQueryEx + QueryWorkingSetEx + GetMappedFileNameW 对 app8h 的 renderer / gpu-process
      做**只读**分类采样：私有提交 vs 共享映射 vs 映像；工作集里 private / shared 页各多少；
      MEM_MAPPED 大区段的名字（命名共享内存 / pagefile-backed）。采样开销 ~几十 ms/次，不扰动被测实例。

用法: python .uishot/mem_region_probe.py <profile_sub> <role> <minutes> [interval_s] [out_tag]
  profile_sub 例: jarvis-leak-app（app8h）  role: renderer（WS 最大者）| gpu | browser
输出: .uishot/region-<out_tag|profile-role>.json + 控制台首末对比
"""
import ctypes
import ctypes.wintypes as wt
import json
import subprocess
import sys
import time

PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010
MEM_COMMIT = 0x1000
MEM_PRIVATE, MEM_MAPPED, MEM_IMAGE = 0x20000, 0x40000, 0x1000000
PAGE_GUARD = 0x100
PAGE_NOCACHE = 0x200
PAGE_WRITECOMBINE = 0x400
TYPE_NAME = {MEM_PRIVATE: "private", MEM_MAPPED: "mapped", MEM_IMAGE: "image", 0: "free"}

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
psapi = ctypes.WinDLL("psapi", use_last_error=True)


class MBI64(ctypes.Structure):
    _fields_ = [("BaseAddress", ctypes.c_ulonglong), ("AllocationBase", ctypes.c_ulonglong),
                ("AllocationProtect", wt.DWORD), ("__a1", wt.DWORD),
                ("RegionSize", ctypes.c_ulonglong), ("State", wt.DWORD),
                ("Protect", wt.DWORD), ("Type", wt.DWORD), ("__a2", wt.DWORD)]


class WSExInfo(ctypes.Structure):
    _fields_ = [("VirtualAddress", ctypes.c_void_p), ("VirtualAttributes", ctypes.c_size_t)]


k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
k32.OpenProcess.restype = wt.HANDLE
k32.CloseHandle.argtypes = [wt.HANDLE]
k32.VirtualQueryEx.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.POINTER(MBI64), ctypes.c_size_t]
k32.VirtualQueryEx.restype = ctypes.c_size_t
k32.K32GetMappedFileNameW.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.LPWSTR, wt.DWORD]
k32.K32GetMappedFileNameW.restype = wt.DWORD
psapi.QueryWorkingSetEx.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD]
psapi.QueryWorkingSetEx.restype = wt.BOOL

MAX_ADDR = 0x7FFFFFFF0000


def prot_name(p):
    p &= 0xFF
    base = {0x01: "NOACCESS", 0x02: "R", 0x04: "RW", 0x08: "WCOPY", 0x10: "X", 0x20: "RX",
            0x40: "RWX", 0x80: "WC"}.get(p, hex(p))
    return base


def ps(cmd, timeout=30):
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
                           capture_output=True, text=True, timeout=timeout)
        return (r.stdout or "").strip()
    except Exception as e:
        return "ERR " + str(e)


def find_procs(profile_sub):
    out = ps(
        "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | ForEach-Object { "
        "$c=$_.CommandLine; $p=''; if ($c -match '--user-data-dir=([^ ]+)') { $p=$Matches[1] }; "
        "$t='browser'; if ($c -match '--type=([a-z-]+)') { $t=$Matches[1] }; "
        "try { $pr = Get-Process -Id $_.ProcessId -ErrorAction Stop; "
        "$ws=[math]::Round($pr.WorkingSet64/1MB,1); $pv=[math]::Round($pr.PrivateMemorySize64/1MB,1) } catch { $ws=-1; $pv=-1 }; "
        "\"{0}|{1}|{2}|{3}|{4}|{5}\" -f $_.ProcessId,$_.ParentProcessId,$t,$p,$ws,$pv }")
    procs = []
    for ln in out.splitlines():
        parts = ln.split("|")
        if len(parts) == 6:
            try:
                procs.append({"pid": int(parts[0]), "ppid": int(parts[1]), "type": parts[2],
                              "prof": parts[3], "ws": float(parts[4]), "priv": float(parts[5])})
            except ValueError:
                pass
    root = next((p["pid"] for p in procs if p["type"] == "browser" and profile_sub in p["prof"]), None)
    tree = [p for p in procs if root and (p["pid"] == root or p["ppid"] == root)]
    return root, tree


def pick_pid(profile_sub, role):
    root, tree = find_procs(profile_sub)
    if not tree:
        return None, None
    if role == "browser":
        p = next((x for x in tree if x["type"] == "browser"), None)
    elif role == "gpu":
        p = next((x for x in tree if x["type"] == "gpu-process"), None)
    else:
        rs = sorted([x for x in tree if x["type"] == "renderer"], key=lambda x: -x["ws"])
        p = rs[0] if rs else None
    return (p["pid"] if p else None), p


def mapped_name(h, addr):
    buf = ctypes.create_unicode_buffer(520)
    n = k32.K32GetMappedFileNameW(h, ctypes.c_void_p(addr), buf, 520)
    return buf.value if n else ""


def snapshot(pid, top_n=30, min_region=256 * 1024):
    h = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
    if not h:
        raise OSError(f"OpenProcess({pid}) failed: {ctypes.get_last_error()}")
    committed = {}       # "type:prot" -> bytes
    committed_n = {}
    regions = []         # (base, size, type, prot) committed
    big = []             # mapped/image/private regions >= min_region
    addr = 0
    mbi = MBI64()
    while addr < MAX_ADDR:
        r = k32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi))
        if not r:
            break
        if mbi.State == MEM_COMMIT:
            t = TYPE_NAME.get(mbi.Type, hex(mbi.Type))
            p = prot_name(mbi.Protect)
            k = f"{t}:{p}"
            committed[k] = committed.get(k, 0) + mbi.RegionSize
            committed_n[k] = committed_n.get(k, 0) + 1
            regions.append((mbi.BaseAddress, mbi.RegionSize, t, p))
            if mbi.RegionSize >= min_region and t in ("mapped", "private"):
                big.append((mbi.BaseAddress, mbi.RegionSize, t, p))
        nxt = mbi.BaseAddress + mbi.RegionSize
        if nxt <= addr:
            break
        addr = nxt

    # 工作集分类：按区域类型 + shared 位 + ShareCount
    ws_type = {"private": 0, "mapped": 0, "image": 0}
    ws_shared = 0
    ws_priv_only = 0
    ws_valid_pages = 0
    CH = 8192
    arr = (WSExInfo * CH)()
    for base, size, t, p in regions:
        off = 0
        while off < size:
            n = min(CH, (size - off) // 4096)
            if n <= 0:
                break
            for i in range(n):
                arr[i].VirtualAddress = base + off + i * 4096
                arr[i].VirtualAttributes = 0
            ok = psapi.QueryWorkingSetEx(h, ctypes.byref(arr), n * ctypes.sizeof(WSExInfo))
            if not ok:
                # 退化为逐页
                for i in range(n):
                    one = WSExInfo(base + off + i * 4096, 0)
                    if psapi.QueryWorkingSetEx(h, ctypes.byref(one), ctypes.sizeof(WSExInfo)):
                        a = one.VirtualAttributes
                        if a & 1:
                            ws_valid_pages += 1
                            ws_type[t] += 4096
                            if (a >> 15) & 1:
                                ws_shared += 4096
                            elif ((a >> 1) & 7) <= 1:
                                ws_priv_only += 4096
            else:
                for i in range(n):
                    a = arr[i].VirtualAttributes
                    if a & 1:
                        ws_valid_pages += 1
                        ws_type[t] += 4096
                        if (a >> 15) & 1:
                            ws_shared += 4096
                        elif ((a >> 1) & 7) <= 1:
                            ws_priv_only += 4096
            off += n * 4096

    big_sorted = sorted(big, key=lambda x: -x[1])[:top_n]
    big_out = []
    for base, size, t, p in big_sorted:
        nm = mapped_name(h, base) if t == "mapped" else ""
        big_out.append({"base": hex(base), "size_mb": round(size / 1048576, 2), "type": t, "prot": p, "name": nm})

    k32.CloseHandle(h)
    return {
        "pid": pid,
        "committed": {k: round(v / 1048576, 2) for k, v in sorted(committed.items())},
        "committed_n": committed_n,
        "committed_total_mb": round(sum(committed.values()) / 1048576, 2),
        "ws_total_mb": round(sum(ws_type.values()) / 1048576, 2),
        "ws_by_type_mb": {k: round(v / 1048576, 2) for k, v in ws_type.items()},
        "ws_shared_mb": round(ws_shared / 1048576, 2),
        "ws_private_only_mb": round(ws_priv_only / 1048576, 2),
        "ws_valid_pages": ws_valid_pages,
        "big_regions": big_out,
    }


def main():
    profile_sub = sys.argv[1] if len(sys.argv) > 1 else "jarvis-leak-app"
    role = sys.argv[2] if len(sys.argv) > 2 else "renderer"
    minutes = float(sys.argv[3]) if len(sys.argv) > 3 else 5.0
    interval = float(sys.argv[4]) if len(sys.argv) > 4 else 60.0
    tag = sys.argv[5] if len(sys.argv) > 5 else f"{profile_sub}-{role}"
    out_path = f".uishot/region-{tag}.json"

    samples = []
    pid0 = None
    t0 = time.time()
    while time.time() - t0 < minutes * 60:
        pid, pinfo = pick_pid(profile_sub, role)
        if not pid:
            print("no target proc", role, profile_sub, flush=True)
            time.sleep(5)
            continue
        if pid0 is None:
            pid0 = pid
        elif pid != pid0:
            print(f"  pid changed {pid0} -> {pid}，重新采样新进程", flush=True)
            pid0 = pid
        try:
            s = snapshot(pid)
        except Exception as e:
            print("snapshot err:", e, flush=True)
            time.sleep(5)
            continue
        s["t"] = round(time.time() - t0, 1)
        s["ts"] = time.strftime("%H:%M:%S")
        samples.append(s)
        print(f"  [{s['t']:6.0f}s] pid={pid} ws={s['ws_total_mb']} (priv={s['ws_by_type_mb']['private']} mapped={s['ws_by_type_mb']['mapped']} image={s['ws_by_type_mb']['image']} shared={s['ws_shared_mb']}) commit={s['committed_total_mb']}", flush=True)
        if len(samples) == 1:
            print("   committed:", json.dumps(s["committed"], ensure_ascii=False), flush=True)
            for b in s["big_regions"][:8]:
                print("   big:", json.dumps(b, ensure_ascii=False), flush=True)
        while time.time() - t0 < len(samples) * interval and time.time() - t0 < minutes * 60:
            time.sleep(0.5)

    json.dump({"tag": tag, "profile": profile_sub, "role": role, "minutes": minutes, "interval": interval,
               "samples": samples}, open(out_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("saved:", out_path, "samples:", len(samples))
    if len(samples) >= 2:
        a, b = samples[0], samples[-1]
        dt_h = max(1e-6, (b["t"] - a["t"]) / 3600.0)
        print(f"\n=== Δ over {b['t']-a['t']:.0f}s ({dt_h:.2f}h) ===")
        print(f"ws_total {a['ws_total_mb']} -> {b['ws_total_mb']}  Δ{b['ws_total_mb']-a['ws_total_mb']:+.2f} MB  ({(b['ws_total_mb']-a['ws_total_mb'])/dt_h:+.1f} MB/h)")
        for k in ("private", "mapped", "image"):
            print(f"ws_{k:7s} {a['ws_by_type_mb'][k]} -> {b['ws_by_type_mb'][k]}  Δ{b['ws_by_type_mb'][k]-a['ws_by_type_mb'][k]:+.2f} MB  ({(b['ws_by_type_mb'][k]-a['ws_by_type_mb'][k])/dt_h:+.1f} MB/h)")
        print(f"ws_shared {a['ws_shared_mb']} -> {b['ws_shared_mb']}  Δ{b['ws_shared_mb']-a['ws_shared_mb']:+.2f}")
        print(f"ws_priv_only {a['ws_private_only_mb']} -> {b['ws_private_only_mb']}  Δ{b['ws_private_only_mb']-a['ws_private_only_mb']:+.2f}")
        print(f"committed_total {a['committed_total_mb']} -> {b['committed_total_mb']}  Δ{b['committed_total_mb']-a['committed_total_mb']:+.2f} MB  ({(b['committed_total_mb']-a['committed_total_mb'])/dt_h:+.1f} MB/h)")
        keys = sorted(set(a["committed"]) | set(b["committed"]))
        for k in keys:
            x, y = a["committed"].get(k, 0), b["committed"].get(k, 0)
            if abs(y - x) >= 0.05:
                print(f"  committed[{k:16s}] {x:9.2f} -> {y:9.2f}  Δ{y-x:+8.2f} MB ({(y-x)/dt_h:+.1f} MB/h)")


if __name__ == "__main__":
    main()
