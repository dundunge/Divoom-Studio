"""小狐狸角色：用开源像素素材替代原来的橙色方块宠物。

素材：Fox (animated) by HDST，CC0 1.0
  https://opengameart.org/content/fox-animated  （作者希望署名 HDST，非强制）
  文件在 assets/fox/：foxidle1~9.png（17×16），foxrun1~8.png（19×16）。

draw_fox() 与 stage.draw_pet() 参数一致，编舞状态机不用改：
  arms  side → 待机动画循环；up → 跑步帧（兴奋扑腾）；
        wave_l / wave_r → 转身朝左 / 朝右；down → 趴下（压扁两行）
  eyes  open / closed / sleepy / happy / wide / dizzy，gaze 让眼珠左右偏 1 格
  squash → 抽掉身体中间一行；oy<0 → 整体上移（跳起）
"""
import os

from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
DIR = os.path.join(HERE, "assets", "fox")
N = 16
EYE = (66, 66, 66)
EYE_DARK = (0, 0, 0)


def _load(name):
    im = Image.open(os.path.join(DIR, name)).convert("RGBA")
    w, h = im.size
    return [[im.getpixel((x, y)) for x in range(w)] for y in range(h)]


IDLE = [_load(f"foxidle{i}.png") for i in range(1, 10)]
RUN = [_load(f"foxrun{i}.png") for i in range(1, 9)]


def _eyes(spr):
    """眼睛 = 竖着成对的深灰像素（单个的那颗是鼻子）。返回每只眼睛的 (x, 上沿 y)。"""
    h, w = len(spr), len(spr[0])
    out = []
    for y in range(min(h - 1, 12)):
        for x in range(w):
            if spr[y][x][:3] == EYE and spr[y + 1][x][:3] == EYE and spr[y][x][3] > 128:
                out.append((x, y))
    return out


def _fur(spr, x, y):
    """眼睛周围的毛色（取左边像素），用来盖掉原眼睛。"""
    for xx in (x - 1, x + 1):
        if 0 <= xx < len(spr[0]) and spr[y][xx][3] > 128 and spr[y][xx][:3] != EYE:
            return spr[y][xx]
    return (255, 160, 0, 255)


def _edit_eyes(spr, eyes, gaze):
    spr = [row[:] for row in spr]
    found = _eyes(spr)
    for x, y in found:
        fur = _fur(spr, x, y)
        spr[y][x] = fur
        spr[y + 1][x] = fur
    w = len(spr[0])
    for x, y in found:
        e = (*EYE_DARK, 255)

        def put(px, py):
            if 0 <= px < w and 0 <= py < len(spr) and spr[py][px][3] > 128:
                spr[py][px] = e

        if eyes == "open":
            gx = x + gaze if 0 <= x + gaze < w and spr[y][x + gaze][3] > 128 else x
            put(gx, y); put(gx, y + 1)
        elif eyes in ("closed", "sleepy"):
            put(x, y + 1)
        elif eyes == "happy":            # 只留上沿，像弯弯的笑眼
            put(x, y)
        elif eyes == "wide":
            put(x, y); put(x, y + 1); put(x - 1, y); put(x - 1, y + 1)
        elif eyes == "dizzy":
            put(x - 1, y); put(x, y + 1)  # 斜着的一道，配合左右晃像晕乎乎
    return spr


def _squash(spr, rows=1):
    """把身体中间（约第 10 行）抽掉几行，上半身往下压。"""
    spr = [row[:] for row in spr]
    for _ in range(rows):
        k = 10
        blank = [(0, 0, 0, 0)] * len(spr[0])
        spr = [blank] + spr[:k] + spr[k + 1:]
    return spr


def draw_fox(cv, oy=0, dx=0, squash=False, arms="side", eyes="open", gaze=0, tick=0):
    oy = max(oy, -1)                     # 狐狸有 16 行高，跳 2 格会把耳朵裁掉
    if arms == "up":
        spr = RUN[tick % len(RUN)]
    elif arms == "down":
        spr = IDLE[0]
    else:
        spr = IDLE[tick % len(IDLE)]
    face_left = arms == "wave_l"
    if face_left:
        gaze = -gaze
    spr = _edit_eyes(spr, eyes, gaze)
    if arms == "down":
        spr = _squash(spr, 2)
    elif squash:
        spr = _squash(spr, 1)
    if face_left:
        spr = [row[::-1] for row in spr]
    w = len(spr[0])
    ox = 0 if face_left else N - w       # 头那一侧贴屏幕边，尾巴尖可以被裁掉
    top = None
    for y, row in enumerate(spr):
        for x, p in enumerate(row):
            if p[3] > 128:
                sx, sy = x + ox + dx, y + oy
                cv.set(sx, sy, p[:3])
                if top is None or sy < top:
                    top = sy
    return top if top is not None else 0
