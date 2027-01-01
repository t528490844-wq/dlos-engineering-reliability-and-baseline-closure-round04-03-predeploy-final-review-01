"""从录屏抽帧并拼验收图。用法: python .uishot/rec_frames.py <mp4> <tag> <间隔秒> [列数]"""
import sys
sys.path.insert(0, "E:/0/pydeps")
import cv2
import numpy as np

mp4, tag = sys.argv[1], sys.argv[2]
step = float(sys.argv[3]) if len(sys.argv) > 3 else 0.5
cols = int(sys.argv[4]) if len(sys.argv) > 4 else 6
cap = cv2.VideoCapture(mp4)
fps = cap.get(cv2.CAP_PROP_FPS) or 30
n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
dur = n / fps
print(f"fps={fps:.2f} frames={n} dur={dur:.2f}s")
frames = []
t = 0.0
while t < dur - 0.05:
    cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
    ok, fr = cap.read()
    if not ok:
        break
    fr = cv2.resize(fr, (480, 300), interpolation=cv2.INTER_AREA)
    cv2.putText(fr, f"{t:.1f}s", (10, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 255, 255), 2)
    frames.append(fr)
    t += step
cap.release()
if not frames:
    raise SystemExit("no frames")
rows = (len(frames) + cols - 1) // cols
sheet = np.zeros((rows * 300, cols * 480, 3), dtype=np.uint8)
for i, fr in enumerate(frames):
    r, c = divmod(i, cols)
    sheet[r * 300:(r + 1) * 300, c * 480:(c + 1) * 480] = fr
out = f".uishot/{tag}-sheet.jpg"
cv2.imwrite(out, sheet, [cv2.IMWRITE_JPEG_QUALITY, 82])
print("saved", out, sheet.shape)
