"""语音输入输出。

分五个文件，各自只做一件事：

    capture.py   从麦克风拿 PCM 块
    vad.py       判断"这段是不是人在说话"，以及"他说完了没有"
    asr.py       语音转文字（sherpa-onnx）
    tts.py       文字转语音（Windows SAPI）
    pipeline.py  把上面四样串成一个状态机，并把状态推给界面

**为什么拆这么细。** 语音是最容易"整条链一起坏、但不知道坏在哪"的地方：
麦克风没开、VAD 阈值不对、模型没加载、TTS 没声音 —— 四种故障在用户看来
都是"我说话它没反应"。拆开之后，每一段都能单独测，出问题时能立刻指认
是哪一段。`pipeline.stats()` 会把每一段的就绪状态都报出来。

**零依赖原则在这里必然破例。** 录音要 PortAudio（sounddevice 自带）、
ASR 要推理运行时（sherpa-onnx 自带）。这两样没有纯标准库的替代方案：
用 ctypes 直接调 waveIn 能录，但要自己处理设备枚举、重采样、缓冲对齐，
代码量翻三倍而收益只是"少两个 wheel"。TTS 反而可以零依赖 ——
Windows 自带 SAPI，`win32com` 或 PowerShell 都能调。

依赖装不上时**整个包要能 import**。所有第三方导入都放在函数内部，
模块顶部只 import 标准库。这样 `--no-voice` 的机器上服务照常起，
只是快照里 `voice.available` 是 false。
"""

__all__: list[str] = []
