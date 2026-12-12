"""智能场景（只给 LedFx 桥接用，经 panel_hooks.Hooks.render 调）：静音时的大眼睛 / 时钟，AI 状态图标。

control.json 的 scene：
    music（默认）一直是 LedFx 律动
    auto          静音 10 秒 → 慢速大眼睛（60 秒起犯困），120 秒 → 16×16 时钟；一有声音立即回律动
    clock         一直显示时钟
只用标准库（桥接跑在 .venv-ledfx，dance.py 跑在 .venv），画法全部原创；大眼睛复用 eyes.py 的画法。
"""
N = 16
BLACK = (0, 0, 0)
EYES_AFTER = 10.0
SLEEPY_AFTER = 60.0
CLOCK_AFTER = 120.0

HOUR_C = (255, 170, 60)
MIN_C = (90, 200, 255)
SEC_C = (70, 70, 70)
BUSY_C, BUSY_TAIL = (70, 150, 255), (25, 55, 110)
CONFIRM_C = (255, 170, 0)
OK_C = (40, 220, 90)
FAIL_C = (255, 40, 40)
ZZZ_C = (60, 90, 160)


def pick_scene(mode, silent_for):
    """mode：music/auto/clock；silent_for：静音秒数，有声音时为 None。"""
    if mode == "clock":
        return "clock"
    if mode != "auto" or silent_for is None:
        return "music"
    if silent_for >= CLOCK_AFTER:
        return "clock"
    if silent_for >= EYES_AFTER:
        return "eyes"
    return "music"


class Canvas:
    def __init__(self):
        self.px = [BLACK] * (N * N)

    def set(self, x, y, c):
        if 0 <= x < N and 0 <= y < N:
            self.px[y * N + x] = c


# ---------------- 慢速大眼睛 ----------------
# 9 秒一圈：看前方 → 眨眼 → 往左看 → 回正 → 往右看 → 回正。犯困时半闭眼，偶尔慢慢合上，左上角飘个 z。
_AWAKE = ((2.8, "open", 0), (3.0, "closed", 0), (5.0, "open", -1), (6.5, "open", 0),
          (8.5, "open", 1), (9.0, "open", 0))
_SLEEPY = ((5.0, "sleepy", 0), (6.0, "closed", 0))
_Z = ("XXX", ".X.", "XXX")       # 3×3 的小 z（上下横 + 中间一点）


def _draw_eyes(cv, eyes, gaze):
    try:
        from eyes import draw_eyes
    except ImportError:            # 兜底：两块圆角方眼
        for cx in (4 + 2 * gaze, 12 + 2 * gaze):
            for y in range(4, 11) if eyes == "open" else (9, 10):
                for x in range(cx - 2, cx + 2):
                    cv.set(x, y, (90, 230, 255))
        return
    draw_eyes(cv, eyes=eyes, gaze=gaze)


def eyes_pose(t, sleepy=False):
    seq = _SLEEPY if sleepy else _AWAKE
    t %= seq[-1][0]
    for end, eyes, gaze in seq:
        if t < end:
            return eyes, gaze
    return seq[-1][1], seq[-1][2]


def eyes_frame(t, sleepy=False):
    """t：进入大眼睛场景后的秒数。画面每段才变一次，自然限频。"""
    eyes, gaze = eyes_pose(max(0.0, t), sleepy)
    cv = Canvas()
    _draw_eyes(cv, eyes, gaze)
    if sleepy and int(t // 2) % 2 == 0:
        for j, row in enumerate(_Z):
            for i, ch in enumerate(row):
                if ch == "X":
                    cv.set(1 + i, 0 + j, ZZZ_C)
    return cv.px


# ---------------- 时钟：上两位小时，下两位分钟（5×7 字），最底一行是秒进度 ----------------
DIGITS = {
    "0": (".XXX.", "X...X", "X...X", "X...X", "X...X", "X...X", ".XXX."),
    "1": ("..X..", ".XX..", "..X..", "..X..", "..X..", "..X..", ".XXX."),
    "2": (".XXX.", "X...X", "....X", "...X.", "..X..", ".X...", "XXXXX"),
    "3": ("XXXX.", "....X", "....X", ".XXX.", "....X", "....X", "XXXX."),
    "4": ("...X.", "..XX.", ".X.X.", "X..X.", "XXXXX", "...X.", "...X."),
    "5": ("XXXXX", "X....", "XXXX.", "....X", "....X", "X...X", ".XXX."),
    "6": ("..XX.", ".X...", "X....", "XXXX.", "X...X", "X...X", ".XXX."),
    "7": ("XXXXX", "....X", "...X.", "..X..", ".X...", ".X...", ".X..."),
    "8": (".XXX.", "X...X", "X...X", ".XXX.", "X...X", "X...X", ".XXX."),
    "9": (".XXX.", "X...X", "X...X", ".XXXX", "....X", "...X.", ".XX.."),
}
CLOCK_X = (3, 9)
CLOCK_Y = (0, 8)
STRIP_Y = 15


def _digit(cv, ch, x0, y0, c):
    for j, row in enumerate(DIGITS[ch]):
        for i, b in enumerate(row):
            if b == "X":
                cv.set(x0 + i, y0 + j, c)


def clock_frame(hour, minute, sec=0):
    cv = Canvas()
    hh, mm = f"{int(hour) % 24:02d}", f"{int(minute) % 60:02d}"
    for k in range(2):
        _digit(cv, hh[k], CLOCK_X[k], CLOCK_Y[0], HOUR_C)
        _digit(cv, mm[k], CLOCK_X[k], CLOCK_Y[1], MIN_C)
    cv.set(min(N - 1, int(sec) * N // 60), STRIP_Y, SEC_C)    # 约 4 秒挪一格
    return cv.px


# ---------------- AI 状态：右上角 4×4 小图标（时钟场景改用最底一行） ----------------
_RING = ((0, 0), (1, 0), (2, 0), (3, 0), (3, 1), (3, 2), (3, 3), (2, 3), (1, 3), (0, 3), (0, 2), (0, 1))
_BANG = (".XX.", ".XX.", "....", ".XX.")
BADGE_X, BADGE_STEP = 12, 0.5                # 动画 2 次/秒


def apply_badge(frame, kind, now, scene="music"):
    """kind：busy（转圈）/ confirm（闪烁的 !）。返回新列表，不改原帧。"""
    out = list(frame)
    step = int(now // BADGE_STEP)
    if scene == "clock":
        row = STRIP_Y * N
        for x in range(N):
            out[row + x] = BLACK
        if kind == "busy":
            head = step % N
            out[row + head] = BUSY_C
            out[row + (head - 1) % N] = BUSY_TAIL
        elif step % 2 == 0:
            for x in range(N):
                out[row + x] = CONFIRM_C
        return out
    for y in range(4):                       # 左边留一列黑边，和底下的画面分开
        for x in range(BADGE_X - 1, N):
            out[y * N + x] = BLACK
    if kind == "busy":
        head = step % len(_RING)
        for k, c in ((0, BUSY_C), (1, BUSY_TAIL), (2, BUSY_TAIL)):
            x, y = _RING[(head - k) % len(_RING)]
            out[y * N + BADGE_X + x] = c
    elif step % 2 == 0:
        for y, row in enumerate(_BANG):
            for x, ch in enumerate(row):
                if ch == "X":
                    out[y * N + BADGE_X + x] = CONFIRM_C
    return out


# ---------------- 短暂提示：整屏对勾 / 叉 / 问号 ----------------
def _thick_line(cv, a, b, c):
    (x0, y0), (x1, y1) = a, b
    n = max(abs(x1 - x0), abs(y1 - y0))
    for i in range(n + 1):
        x = round(x0 + (x1 - x0) * i / n)
        y = round(y0 + (y1 - y0) * i / n)
        cv.set(x, y, c)
        cv.set(x, y + 1, c)


_QUESTION = ("..XXXX..", ".XX..XX.", "......XX", ".....XX.", "....XX..", "...XX...",
             "...XX...", "........", "...XX...", "...XX...")


def prompt_frame(kind):
    cv = Canvas()
    if kind == "success":
        _thick_line(cv, (2, 8), (5, 11), OK_C)
        _thick_line(cv, (5, 11), (13, 3), OK_C)
    elif kind == "failure":
        _thick_line(cv, (3, 3), (12, 12), FAIL_C)
        _thick_line(cv, (12, 3), (3, 12), FAIL_C)
    else:                                    # confirm：问号
        for j, row in enumerate(_QUESTION):
            for i, ch in enumerate(row):
                if ch == "X":
                    cv.set(4 + i, 3 + j, CONFIRM_C)
    return cv.px


def to_image(fr, scale=12):
    """调试用：帧 → 放大的 PIL 图（需要 pillow）。"""
    from PIL import Image
    im = Image.new("RGB", (N, N))
    im.putdata(list(fr))
    return im.resize((N * scale, N * scale), Image.NEAREST)


if __name__ == "__main__":                   # 生成一张预览联系表：python scenes.py out.png
    import sys
    import os
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # -I 下也能找到同目录的 eyes.py
    from PIL import Image
    frames = [eyes_frame(0), eyes_frame(2.9), eyes_frame(4), eyes_frame(7), eyes_frame(1, True),
              clock_frame(9, 41, 30), clock_frame(23, 58, 59),
              apply_badge(eyes_frame(0), "busy", 0), apply_badge(clock_frame(12, 34), "confirm", 0, "clock"),
              prompt_frame("success"), prompt_frame("failure"), prompt_frame("confirm")]
    sheet = Image.new("RGB", (len(frames) * 200, 196), (50, 50, 50))
    for k, fr in enumerate(frames):
        sheet.paste(to_image(fr), (k * 200 + 2, 2))
    sheet.save(sys.argv[1] if len(sys.argv) > 1 else "scenes_preview.png")
