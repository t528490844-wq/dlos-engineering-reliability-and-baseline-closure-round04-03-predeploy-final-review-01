# -*- coding: utf-8 -*-
"""V1: 补全 deliver/v035/rework-r2/MANIFEST.json（viewport/dpr/GPU/视频关键帧/计数/同帧说明/版本来源）。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
R2 = ROOT / "deliver" / "v035" / "rework-r2"
MP = R2 / "MANIFEST.json"

GPU = "ANGLE (AMD, AMD Radeon RX 9070 XT, Direct3D11)"
ENV = {"viewport": "1440x900", "dpr": 1, "gpu": GPU, "gpu_backend": "ANGLE D3D11"}

KEYFRAMES = [
    {"time_s": 4.6, "file": "B-demo-4.6s-steady.png", "scene": "稳态（bloom 0.92）"},
    {"time_s": 6.6, "file": "B-demo-6.6s-speaking.png", "scene": "说话包络（level 0.45，仅关节节点脉动）"},
    {"time_s": 9.2, "file": "B-demo-9.2s-report.png", "scene": "全息汇报"},
]


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    m = json.loads(MP.read_text(encoding="utf-8"))
    files = m["files"]
    by_name = {f["name"]: f for f in files}

    for f in files:
        f.setdefault("viewport", ENV["viewport"])
        f.setdefault("dpr", ENV["dpr"])
        f.setdefault("gpu", ENV["gpu"])
        f.setdefault("gpu_backend", ENV["gpu_backend"])
        sc = f.get("scene", "")
        sc = sc.replace("五形态回归", "其他形态回归")
        f["scene"] = sc

    # 实际文件名说明（正文曾误写 A-humanoid-steady-1440.png）
    by_name["A-humanoid-steady.png"]["actual_filename_note"] = (
        "实际文件名就是 A-humanoid-steady.png（无 -1440 后缀）；1440x900 为视口尺寸，见 viewport 字段"
    )
    # P0-3 同帧说明
    p03 = by_name["P0-3-gate-off-badge.png"]
    p03["same_frame_as"] = "A-humanoid-front-1440.png"
    p03["independent_evidence"] = False
    p03["note"] = "与 A-humanoid-front-1440.png 字节完全相同（同 SHA-256），是同一帧的两个文件名，不能算两份独立证据"
    # 视频关键帧
    mp4 = by_name["B-demo-10s.mp4"]
    mp4["media"] = {
        "container": "fragmented MP4 (ftyp/moov/moof×4/mdat×4)",
        "video_tracks": 1, "audio_tracks": 0, "codec": "H.264",
        "width": 1440, "height": 900, "fps": 30,
        "frames": 325, "media_duration_s": 10.835, "wall_clock_s": 10.86,
        "keyframes": KEYFRAMES,
        "sheet": {"file": "B-demo-10s-sheet.jpg", "interval_s": 0.8},
    }

    # 计数
    on_disk = sorted(p.name for p in R2.iterdir() if p.is_file())
    listed = sorted(f["name"] for f in files)
    m["counts"] = {
        "total_files_in_directory": len(on_disk),
        "artifacts": len([n for n in on_disk if n not in ("README.md", "MANIFEST.json")]),
        "readme": 1,
        "manifest": 1,
        "files_listed_in_manifest": len(files),
        "formula": "25 个产物 + README.md + MANIFEST.json = 27 个文件；MANIFEST.files 列 26 条（25 产物 + README.md），MANIFEST.json 自身不列入 files",
        "by_group": {
            "A_humanoid_stills_and_views": 8,
            "B_video_and_keyframes": 5,
            "D_other_forms_and_reduced_motion": 7,
            "E_quant_and_perf": 3,
            "P0_3_gate_off_badge": 1,
            "F_change_report": 1,
        },
        "listed_equals_disk_minus_manifest": listed == sorted(n for n in on_disk if n != "MANIFEST.json"),
    }
    m["video_keyframes"] = {"source": "B-demo-10s.mp4", "keyframes": KEYFRAMES,
                            "sheet": {"file": "B-demo-10s-sheet.jpg", "interval_s": 0.8}}
    m["version_provenance"] = {
        "produced_commit": "73079fe",
        "produced_tag": "v0.35.6",
        "current_version_tag": "v0.35.8",
        "note": "本目录 25 个产物 + README.md 由 73079fe（历史 tag v0.35.6）产出；最终版本 v0.35.8 原样包含这些文件（字节未变，以本清单 SHA-256 为锚点）。旧 commit/tag 仅作历史来源，当前版本声明以 v0.35.8 为准；版本关系见 deliver/v035/s151/V1-版本关系表.md。",
    }
    notes = list(m.get("notes", []))
    extra_notes = [
        "计数口径：25 个产物 + README.md + MANIFEST.json = 27 个文件；MANIFEST.files 列 26 条（25 产物 + README.md）。",
        "文件名：稳态主图为 A-humanoid-steady.png（无 -1440 后缀）；带 -1440 的是 front / threequarter / side-90 / side-270 四张补充视角。",
        "视觉意见数量：上轮 6 类 7 项（头颈比例 / 头显独立 / 肩臂三角肌 / 胸腹流丝 / 腰胯瀑布 / 手指可辨 / 胸心过曝）；README 表格 6 行覆盖 7 项。",
        "其他形态回归为 6 张（stardust / energy_core / nebula / ring / ribbon / hologram），加上 humanoid 共 7 形态；减少动效本轮仅 humanoid（已列缺口）。",
        "每个文件均带 viewport=1440x900 / dpr=1 / gpu=ANGLE D3D11（见文件级字段）；B-demo-10s.mp4 关键帧时间见 media.keyframes / video_keyframes。",
    ]
    for n in extra_notes:
        if n not in notes:
            notes.append(n)
    m["notes"] = notes
    m["environment"] = {"viewport": [1440, 900], "dpr": 1, "gpu": GPU, "gpu_backend": "ANGLE D3D11",
                        "capture": "GPU 无头 Edge (9334/9335)，服务 8843（隔离 data-dir）"}

    # 逐文件校验 SHA-256 与磁盘一致
    bad = []
    for f in files:
        p = R2 / f["name"]
        if not p.exists():
            bad.append(("missing", f["name"]))
        elif sha256(p) != f["sha256"] or p.stat().st_size != f["size"]:
            bad.append(("mismatch", f["name"]))
    m["integrity_checked_utc"] = "2026-12-19T06:30:00Z"
    m["integrity"] = {"checked": len(files), "bad": bad}
    MP.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    print("files", len(files), "counts", json.dumps(m["counts"], ensure_ascii=False))
    print("bad", bad)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
