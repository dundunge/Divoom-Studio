"""全屏大眼睛角色（EMO / Cozmo 式思路，原创画法）。

整块屏就是一双青色大眼睛 + 粉色腮红，底部 3 行留给频谱。
draw_eyes() 与 stage.draw_pet() 参数一致，编舞状态机不用改：
  oy<0   跳 → 眼睛上移并拉长变窄；squash → 压扁变宽（鼓点落地）
  dx     左右晃；gaze -1/0/1 → 眼睛整体往左/右看 2 格
  arms   up → 再往上弹一格；wave_l / wave_r → 眨左眼 / 右眼（wink）；down → 眼睛下垂
  eyes   open / closed（眨眼一条线）/ sleepy（上眼皮压下来）/ happy（∩ 笑眼）/
         wide（瞪大）/ dizzy（x）/ heart（爱心眼）/ star（星星眼）
"""
N = 16
EYE = (90, 230, 255)
SHINE = (255, 255, 255)
CHEEK = (255, 60, 120)
HEART = (255, 30, 60)
STAR = (255, 220, 40)

SHAPES = {
    "happy": [".XX.", "X..X", "X..X"],
    "dizzy": ["X..X", ".XX.", ".XX.", "X..X"],
    "heart": ["XX.XX", "XXXXX", "XXXXX", ".XXX.", "..X.."],
    "star": ["..X..", ".XXX.", "XXXXX", ".XXX.", ".X.X."],
}


def _blob(cv, x0, y0, w, h, c, shine=True):
    """圆角矩形眼睛，左上角点一颗高光。"""
    for y in range(y0, y0 + h):
        for x in range(x0, x0 + w):
            if w > 2 and h > 2 and x in (x0, x0 + w - 1) and y in (y0, y0 + h - 1):
                continue
            cv.set(x, y, c)
    if shine and w >= 3 and h >= 4:
        cv.set(x0 + 1, y0 + 1, SHINE)


def _shape(cv, name, x0, y0, c):
    for j, row in enumerate(SHAPES[name]):
        for i, ch in enumerate(row):
            if ch == "X":
                cv.set(x0 + i, y0 + j, c)


def draw_eyes(cv, oy=0, dx=0, squash=False, arms="side", eyes="open", gaze=0, tick=0):
    if arms == "up":
        oy -= 1
    if arms == "down":
        oy += 1
    oy = max(oy, -2)                     # 再高眼睛顶会出屏
    sx = dx + 2 * gaze
    top = 4 + oy
    # 尺寸：平时 4×7；跳起拉长 3×9；落地压扁 6×4
    if squash:
        w, h, top = 6, 4, top + 3
    elif oy < 0:
        w, h, top = 3, 9, top - 1
    else:
        w, h = 4, 7
        if tick % 10 >= 8:               # 偶尔"呼吸"缩一格，静止时也有生气
            h, top = 6, top + 1
    ww = 5 if eyes == "wide" else w      # 左右平移不让眼睛出屏
    sx = max(ww // 2 - 4, min(sx, 4 + ww // 2 - ww))
    centers = (4 + sx, 12 + sx)          # 左右眼中心 x（再左偏半格）
    for k, cx in enumerate(centers):
        x0 = cx - w // 2
        wink = (arms == "wave_l" and k == 0) or (arms == "wave_r" and k == 1)
        e = "closed" if wink and eyes in ("open", "wide", "happy") else eyes
        if e == "open":
            _blob(cv, x0, top, w, h, EYE)
        elif e == "wide":
            _blob(cv, cx - 3 + k, max(0, 3 + oy), 5, 8, EYE)   # 固定 5×8，不再叠加拉长
        elif e == "closed":
            for x in range(x0, x0 + w):
                cv.set(x, top + h - 2, EYE)
        elif e == "sleepy":              # 上眼皮压下来，只剩下半截
            for x in range(x0, x0 + w):  # 平的上眼皮 + 下半个圆
                cv.set(x, top + h - 3, EYE)
                cv.set(x, top + h - 2, EYE)
                if x not in (x0, x0 + w - 1):
                    cv.set(x, top + h - 1, EYE)
        elif e in ("happy", "dizzy"):
            _shape(cv, e, cx - 2, top + 2, EYE)
        elif e == "heart":
            _shape(cv, "heart", cx - 3 + k, top + 1, HEART)
        elif e == "star":
            _shape(cv, "star", cx - 3 + k, top + 1, STAR)
    if eyes in ("open", "happy", "heart", "wide", "star") and not squash:
        cy = 12 + min(0, oy)             # 腮红
        cs = max(-1, min(1, sx))         # 腮红跟着眼睛走，但不出屏
        for x in (1, 2, 13, 14):
            cv.set(x + cs, cy, CHEEK)
    return max(0, top)
