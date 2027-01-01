import io

p = "deliver/v035/s151/P1-1-工作集增长排查.md"
s = io.open(p, encoding="utf-8").read()
assert "【FIX2-DATA】" in s
fix2 = """**fix2 补跑（22:12:41–23:24:41，完整 1.2h / 4,320 s，`end` 行已写出，`errs 0`；v0.35.6；同负载同参数，端口 9349，profile `jarvis-leak-fix2`）**：
     - **64 KB 区段**：`fix2-classes.jsonl`（71 样本 / 4,266 s）——renderer `mapped:RW 64KB` **恒 6**（min 6 / max 6）、gpu **恒 9**（min 9 / max 9）；128K / 1M / 4M / 16M 区段数量全程恒定（renderer 10 / 2 / 2 / 2，gpu 4–5 / 4–5 / 2 / 2）。
     - **区域采样（`region-fix2-renderer.json` / `region-fix2-gpu.json`，15 样本 / 70 min，300 s）**：renderer `ws_shared` 70.1–72.2（斜率 +1.2 MB/h）、`ws_mapped` 11.1（−0.6 MB/h）、committed `mapped:RW` 29.7（1 s，warm-up）→ **49.7（301 s 起全程恒定）**、`private:RW` 77–92 摆动（−5.3 MB/h）、`ws_total` 157 → 135（min 131.5 / max 159.1，−23.9 MB/h，含 30 min 处 Windows trim）；gpu `ws_shared` 54.4–56.7（+1.2 MB/h）、`ws_mapped` 9.3–10.4、committed `mapped:RW` 30.1 → **52.1（301 s 起恒定）**、`private:RW` 430–457 摆动（+3.4 MB/h）、`ws_total` 130.5 → 89.7（−50.9 MB/h，trim 后平台）。
     - **页面**：2,160 样本 / 4,320 s；`end`：frames 251,864、sum_ms 4,320,395.6、**errs 0**、hitches 1,390；`fps_mean 58.298`（p50 58.7 / p05 55.9 / min 47.4；<59 占 52%——fix2 与 `app8h2`/`blank8h2` 及 3 个探针并发，宿主 CPU 被 4 个 Edge 实例分摊，见 §7.5 说明；`fix1` 单跑时 59.78）、`frame_fps 58.3`、renderMs max 0.56 ms、frameMax 21.1 ms、calls 恒 19、mem 恒 4/15/14/3、canvas 恒 4、hc {0,7}、DOM 552→657、JS 堆 19.04–25.8（强制 GC 19.43→20.42→20.62）、切换 179 / 打断 35、hitch 19.31/min（p50 27.8 / p90 38.8 / max 209.9；>33 ms 267；>50 ms 4；占 0.55%）、监听器 2 次与启动完全一致。
     - 注：`fix2` 的 `leak_soak.py` 进程级 `proc` 行因与 `app8h2`/`blank8h2` 及多个系统查询轮询并发，`proc_tree` 的子进程查询超时返回空（15 行 `proc` 全空），进程级数据以区域探针 JSON 为准（上条）。"""
s = s.replace("【FIX2-DATA】", fix2, 1)
io.open(p, "w", encoding="utf-8", newline="\n").write(s)

p2 = "deliver/v035/s151/S1.5.1-整改总结.md"
t = io.open(p2, encoding="utf-8").read()
assert "【FIX2-STATUS】" in t
t = t.replace("【FIX2-STATUS】", "完整 1.2h / 4,320 s 跑完，`errs 0`，64 KB 区段 renderer 恒 6 / gpu 恒 9（min=max），committed `mapped:RW` 在 301 s 后全程恒定（renderer 49.7 / gpu 52.1 MB），`ws_shared` +1.2 MB/h 平，`ws_total` 因 Windows trim 回落（renderer 157→135、gpu 130→90），fps_mean 58.30（与 `app8h2`/`blank8h2` 并发所致，`fix1` 单跑 59.78），详见 P1-1 §5.6。", 1)
io.open(p2, "w", encoding="utf-8", newline="\n").write(t)
print("ok")
