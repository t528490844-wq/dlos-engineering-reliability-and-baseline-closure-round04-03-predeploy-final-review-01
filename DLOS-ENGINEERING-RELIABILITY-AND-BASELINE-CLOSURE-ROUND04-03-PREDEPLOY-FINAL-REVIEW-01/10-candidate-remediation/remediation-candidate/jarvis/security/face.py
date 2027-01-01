"""人脸因子：YuNet 检测 + 关键点对齐 + LBP 直方图特征。

流水线：
    摄像头/图片 → YuNet 检测（含 5 个关键点）→ 按两眼位置做相似变换对齐
    → 灰度 + 直方图均衡 + 高斯平滑 → LBP → 网格直方图（Hellinger 归一化）

为什么必须对齐：
两张同一个人的人脸，如果一张头歪 15 度、一张正着，
像素级和纹理级特征都会大幅偏移，相似度直接掉到认不出的程度。
按眼睛连线转正，把"姿态"这个最大的干扰变量消掉，
剩下的才是"你是谁"。

为什么用 LBP 而不是原始像素：
LBP 比较的是每个像素和邻居的相对大小，绝对亮度被消掉了。
换个灯泡、开个台灯，原始像素相似度会崩，LBP 基本不动。

安全边界（必须说清楚）：
这是**二维照片级**验证。能防"别人坐到你电脑前"，防不住
"拿你的高清照片对着摄像头"。抗欺骗需要红外/结构光/活体检测，
那是硬件层面的事，软件补不了。所以它只作为密码之上的第二因子。
"""

from __future__ import annotations

import time
from pathlib import Path

from .deps import deps_dir, ensure_deps

ensure_deps()

import numpy as np  # noqa: E402

try:
    import cv2  # noqa: E402
except Exception:  # pragma: no cover
    cv2 = None

if cv2 is not None:
    # 没有摄像头时 VideoCapture 会往 stderr 刷 WARN，没必要让它污染日志
    try:
        cv2.setLogLevel(0)
    except Exception:
        pass

FACE_SIZE = 128
GRID = 6
BINS = 59
DEFAULT_THRESHOLD = 0.86

YUNET = deps_dir() / "yunet.onnx"
HAAR = deps_dir() / "cv2" / "data" / "hf.xml"

# 摄像头探测要开三次设备，结果缓存 5 秒，避免每次刷新界面都去敲门
_cam_cache: tuple[float, int | None] = (0.0, None)
CAM_CACHE_S = 5.0


class FaceError(Exception):
    pass


# ------------------------------------------------------------------ 可用性

def opencv_available() -> bool:
    return cv2 is not None


def detector_kind() -> str:
    if cv2 is None:
        return "none"
    if hasattr(cv2, "FaceDetectorYN") and YUNET.exists():
        return "yunet"
    if hasattr(cv2, "CascadeClassifier") and HAAR.exists():
        return "haar"
    return "none"


def camera_index(force: bool = False) -> int | None:
    global _cam_cache
    if cv2 is None:
        return None
    now = time.time()
    if not force and (now - _cam_cache[0]) < CAM_CACHE_S:
        return _cam_cache[1]
    found: int | None = None
    for i in range(3):
        cap = None
        try:
            cap = cv2.VideoCapture(i, cv2.CAP_DSHOW)
            if cap.isOpened():
                ok, frame = cap.read()
                if ok and frame is not None and frame.size > 0:
                    found = i
                    break
        except Exception:
            pass
        finally:
            if cap is not None:
                cap.release()
    _cam_cache = (now, found)
    return found


def camera_available() -> bool:
    return camera_index() is not None


def status() -> dict:
    idx = camera_index()
    kind = detector_kind()
    return {
        "opencv": opencv_available(),
        "opencv_version": getattr(cv2, "__version__", "") if cv2 else "",
        "detector": kind,
        "camera": idx is not None,
        "camera_index": idx,
        "ready": kind != "none" and idx is not None,
    }


# ------------------------------------------------------------------ 采集

def capture(index: int | None = None) -> np.ndarray:
    if cv2 is None:
        raise FaceError("opencv 未安装")
    idx = index if index is not None else camera_index()
    if idx is None:
        raise FaceError("没有检测到可用摄像头。请插入 USB 摄像头后重试")
    cap = cv2.VideoCapture(idx, cv2.CAP_DSHOW)
    try:
        if not cap.isOpened():
            raise FaceError(f"摄像头 {idx} 打不开，可能被其它程序占用")
        for _ in range(6):  # 丢掉前几帧等自动曝光稳定
            cap.read()
        ok, frame = cap.read()
        if not ok or frame is None:
            raise FaceError("摄像头没有返回画面")
        return frame
    finally:
        cap.release()


def load_image(path: str | Path) -> np.ndarray:
    """从文件读图：无摄像头时用于离线注册/验证，也用于自动化测试。"""
    if cv2 is None:
        raise FaceError("opencv 未安装")
    img = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if img is None:
        raise FaceError(f"读不出图片：{path}")
    return img


# ------------------------------------------------------------------ 检测与对齐

def _detect_yunet(frame: np.ndarray) -> np.ndarray | None:
    """返回最大人脸的 15 维数组：[x,y,w,h, 5 个关键点(10), score]。"""
    h, w = frame.shape[:2]
    det = cv2.FaceDetectorYN.create(str(YUNET), "", (w, h), 0.85, 0.3, 5000)
    det.setInputSize((w, h))
    _, faces = det.detect(frame)
    if faces is None or len(faces) == 0:
        return None
    return max(faces, key=lambda f: f[2] * f[3])


def _detect_haar(frame: np.ndarray) -> tuple[int, int, int, int] | None:
    det = cv2.CascadeClassifier(str(HAAR))
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
    faces = det.detectMultiScale(gray, scaleFactor=1.15, minNeighbors=5, minSize=(80, 80))
    if len(faces) == 0:
        return None
    return tuple(max(faces, key=lambda f: f[2] * f[3]))


def _align(frame: np.ndarray, face: np.ndarray) -> np.ndarray:
    """按两眼连线转正，把眼睛放到固定位置，输出 FACE_SIZE 见方。"""
    re_x, re_y = float(face[4]), float(face[5])   # 右眼
    le_x, le_y = float(face[6]), float(face[7])   # 左眼
    cx, cy = (re_x + le_x) / 2.0, (re_y + le_y) / 2.0
    angle = float(np.degrees(np.arctan2(le_y - re_y, le_x - re_x)))

    m = cv2.getRotationMatrix2D((cx, cy), angle, 1.0)
    m[0, 2] += FACE_SIZE * 0.50 - cx
    m[1, 2] += FACE_SIZE * 0.40 - cy
    return cv2.warpAffine(frame, m, (FACE_SIZE, FACE_SIZE),
                          flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)


def crop_face(frame: np.ndarray) -> np.ndarray:
    """检测 + 对齐，返回 FACE_SIZE×FACE_SIZE 的人脸。

    检测不到就报错，**绝不拿整张图凑数** —— 用背景当人脸特征，
    会让任何人通过验证，这是最危险的一种"降级"。
    """
    if cv2 is None:
        raise FaceError("opencv 未安装")

    kind = detector_kind()
    if kind == "none":
        raise FaceError("没有可用的人脸检测模型（yunet.onnx 或 hf.xml）")

    if kind == "yunet":
        face = _detect_yunet(frame)
        if face is None:
            raise FaceError("画面里没有检测到人脸，请正对镜头、保证光线充足")
        return _align(frame, face)

    box = _detect_haar(frame)
    if box is None:
        raise FaceError("画面里没有检测到人脸，请正对镜头、保证光线充足")
    x, y, w, h = box
    pad = int(w * 0.12)
    x0, y0 = max(0, x - pad), max(0, y - pad)
    x1, y1 = min(frame.shape[1], x + w + pad), min(frame.shape[0], y + h + pad)
    face_img = frame[y0:y1, x0:x1]
    return cv2.resize(face_img, (FACE_SIZE, FACE_SIZE), interpolation=cv2.INTER_AREA)


# ------------------------------------------------------------------ 特征

def _uniform_map() -> np.ndarray:
    """256 种 LBP 模式 → 59 类（58 种 uniform + 1 类其它）。"""
    table = np.zeros(256, dtype=np.int32)
    nxt = 1
    for code in range(256):
        bits = [(code >> i) & 1 for i in range(8)]
        transitions = sum(bits[i] != bits[(i + 1) % 8] for i in range(8))
        if transitions <= 2:
            table[code] = nxt
            nxt += 1
        else:
            table[code] = 0
    return table


_UNIFORM = _uniform_map()


def _lbp(gray: np.ndarray) -> np.ndarray:
    g = gray.astype(np.int16)
    h, w = g.shape
    center = g[1:-1, 1:-1]
    code = np.zeros((h - 2, w - 2), dtype=np.uint8)
    offsets = [(-1, -1), (-1, 0), (-1, 1), (0, 1), (1, 1), (1, 0), (1, -1), (0, -1)]
    for i, (dy, dx) in enumerate(offsets):
        neigh = g[1 + dy:h - 1 + dy, 1 + dx:w - 1 + dx]
        code |= ((neigh >= center).astype(np.uint8) << i)
    return _UNIFORM[code]


def embed_from_face(face_bgr: np.ndarray) -> np.ndarray:
    """对齐后的人脸 → 归一化特征向量（GRID×GRID×BINS 维）。

    直方图开方（Hellinger 核）是必须的：原始 LBP 直方图极稀疏，
    直接算余弦会得到"两张不同的脸都是 0.93"这种假相似。
    开方后点积等于 Bhattacharyya 系数，判别力才出得来。
    """
    if cv2 is None:
        raise FaceError("opencv 未安装")
    gray = cv2.cvtColor(face_bgr, cv2.COLOR_BGR2GRAY) if face_bgr.ndim == 3 else face_bgr
    gray = cv2.resize(gray, (FACE_SIZE, FACE_SIZE), interpolation=cv2.INTER_AREA)
    gray = cv2.equalizeHist(gray)
    gray = cv2.GaussianBlur(gray, (3, 3), 0)

    lbp = _lbp(gray)
    cell = lbp.shape[0] // GRID
    parts = []
    for gy in range(GRID):
        for gx in range(GRID):
            block = lbp[gy * cell:(gy + 1) * cell, gx * cell:(gx + 1) * cell]
            hist, _ = np.histogram(block, bins=np.arange(BINS + 1), range=(0, BINS))
            hist = np.sqrt(hist.astype(np.float32))
            s = np.linalg.norm(hist)
            parts.append(hist / s if s > 0 else hist)

    feat = np.concatenate(parts)
    n = np.linalg.norm(feat)
    if n < 1e-8:
        raise FaceError("人脸特征过弱，请换个光线重试")
    return (feat / n).astype(np.float32)


def embed(frame_bgr: np.ndarray) -> np.ndarray:
    return embed_from_face(crop_face(frame_bgr))


def similarity(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.clip(np.dot(a, b), -1.0, 1.0))


def to_bytes(vec: np.ndarray) -> bytes:
    return vec.astype(np.float32).tobytes()


def from_bytes(raw: bytes) -> np.ndarray:
    return np.frombuffer(raw, dtype=np.float32).copy()
