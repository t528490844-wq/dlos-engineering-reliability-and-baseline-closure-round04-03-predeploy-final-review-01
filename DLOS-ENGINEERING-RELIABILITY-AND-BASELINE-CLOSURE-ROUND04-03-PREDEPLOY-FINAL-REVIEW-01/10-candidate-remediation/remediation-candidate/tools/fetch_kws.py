"""下载离线唤醒（KWS）模型。

复用 `fetch_asr.py` 那套"分段 + 断点 + 卡住重试"的下载器 —— GitHub release
的 CDN 在国内经常下到一半不动了，而 `curl --retry` 只认连接失败，不认卡住。
这里只换一个 release 目录（`kws-models`）和一份模型清单，其余照旧。

用法：
    python tools/fetch_kws.py              # 下默认的中文模型（3.3M，32MB）
    python tools/fetch_kws.py --list
    python tools/fetch_kws.py --model en   # 英文模型（Nova / Echo 这种词用它）

下完会把解压出来的目录放到 `E:/Jarvis/models/kws/`（配置里的 models 目录），
并在模型目录里写一份 `keywords.txt` 模板 —— **这个文件必须自己改**，
它决定"喊什么词才算叫醒它"。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import fetch_asr as fa  # noqa: E402

KWS_BASE = "https://github.com/k2-fsa/sherpa-onnx/releases/download/kws-models/"

MODELS = {
    # 3.3M 参数，32MB。**选它是因为够小** —— 常开聆听要一直跑，
    # 模型大一点就是电费和风扇。
    "zh": {
        "file": "sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01.tar.bz2",
        "size": 32654866,
        "note": "中文 KWS，3.3M 参数，32MB。关键词用拼音（带声调）",
    },
    # 英文版：Nova / Echo 这种词必须用这个，中文模型的词表里没有它们。
    "en": {
        "file": "sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01.tar.bz2",
        "size": 0,
        "note": "英文 KWS，3.3M 参数。关键词用 BPE 子词",
    },
}

# keywords.txt 的模板。**格式是最容易踩坑的地方**：
# 每个词写成「一串发音 token + 空格 + @ + 显示文本」，token 之间用空格分开。
#   · 中文模型用带声调的拼音：j iǎ w éi s ī @贾维斯
#   · 英文模型用 BPE 子词（大小写敏感）：N O V A @NOVA
# 写错 token 不会崩，只是永远唤不醒 —— 所以模板里两个例子都留着。
TEMPLATE_ZH = """\
# 每行一个唤醒词：发音 token 用空格分开，最后用 @ 接显示文本。
# 中文模型吃拼音（带声调），改词只改这一行。
# 注释行会被自动剥掉 —— sherpa 自己不认识 # ，由 KwsSpotter 读的时候过滤。
j iǎ w éi s ī @贾维斯
x iǎo j iǎ @小贾
# 英文名要写中文音译：n uò w á @Nova（诺娃） / à i k ě @Echo（艾可）
"""

TEMPLATE_EN = """\
# 每行一个唤醒词：发音 token 用空格分开，最后用 @ 接显示文本。
# 英文模型吃 BPE 子词，大小写要和模型词表一致。
N O V A @NOVA
E C H O @ECHO
"""


def default_dir() -> Path:
    """模型放哪。跟着 config.toml 的 [paths].models 走，取不到就用项目下 models/。"""
    try:
        from jarvis.config import load
        return Path(load(ROOT).paths.models) / "kws"
    except Exception:
        return ROOT / "models" / "kws"


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="下载离线唤醒模型")
    ap.add_argument("--model", default="zh", choices=sorted(MODELS))
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--dir", default="")
    args = ap.parse_args(argv[1:])

    if args.list:
        for k, v in MODELS.items():
            print(f"  {k:4s} {v['note']}")
            print(f"       {KWS_BASE}{v['file']}")
        return 0

    info = MODELS[args.model]
    dest = Path(args.dir) if args.dir else default_dir()

    # 只换 release 目录和清单，下载逻辑一个字都不改
    fa.BASE = KWS_BASE
    fa.MODELS = MODELS

    arc = fa.download(args.model, dest)
    if not arc.exists() or arc.stat().st_size == 0:
        print("下载失败，见上面的输出")
        return 1
    if not fa.verify_archive(arc):
        print("压缩包损坏，删掉重跑一次")
        return 1

    top = fa.extract(arc, dest)
    print(f"模型目录：{top}")

    # 写一份 keywords.txt 模板（已存在就不覆盖 —— 用户可能改过了）
    kw = Path(top) / "keywords.txt"
    if kw.exists():
        print(f"已存在 {kw.name}，保留不动")
    else:
        kw.write_text(TEMPLATE_EN if args.model == "en" else TEMPLATE_ZH,
                      encoding="utf-8")
        print(f"已写入 {kw}")

    print("\n接下来：把 config.toml 里 [voice] 的这三行填上，然后重启")
    print(f'  kws = true')
    print(f'  kws_model = "{Path(top).as_posix()}"')
    print(f'  kws_keywords = "{kw.as_posix()}"')
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
