"""舞台：把音乐特征变成 16×16 画面。

三层叠加：
  1. 背景：底部 3 行 16 段频谱柱（柱顶白色峰值点慢慢回落）+ 强拍时整屏微光闪
           + 重拍冲击环（从宠物中心往外扩散 3 帧）
  2. 小宠物：程序化绘制，可组合 —— 跳起高度 / 下蹲压扁 / 左右摇摆 /
     手臂（两侧、双手举高、单手挥、垂下）/ 眼睛（睁眼、开心弯眼、闭眼、瞪大、
     半睁犯困、x 形晕眩），睁眼时瞳孔看向最响的那段频谱
  3. 粒子与气泡：强拍火花（带拖尾）、狂欢时头顶冒爱心、惊醒时冒"!"、睡觉飘 Zz

编舞（Choreo）：
  - 底鼓 → 跳（越强跳越高，强拍举双手），下一帧落地压扁；重拍出冲击环
  - 军鼓/拍手 → 单手挥，左右交替，眼睛瞪大
  - 拍与拍之间 → 跟着拍子左右摇摆，每 2~5 秒随机眨眼
  - 持续高能量 → 狂欢模式：开心弯眼、举手、火花、爱心气泡；
    狂欢太久（约 7 秒）→ 晕一下：x 形眼睛、身体左右晃 2 秒
  - 安静→突然很响（drop）→ 惊讶瞪眼 + 大跳 + 背景闪光 + 火花爆发 + 冲击环
  - 安静 2 秒 → 犯困半睁眼；5 秒 → 打盹点头；8 秒 → 闭眼趴下睡觉飘 Zz
  - 睡着/犯困时来声音 → 先惊醒瞪眼冒"!"，再接着跳
注：不画嘴（用户明确不要）。

大眼睛（pet="eyes"）和橙色方块（pet="block"）都是"干净模式"：用户嫌眼睛以外的像素太杂，所以不画频谱、火花、冲击环、
背景闪光，只留眼睛、腮红、睡觉的 Zz 和惊醒的"!"；热闹全靠眼睛自己动：
  - 每拍轮换动作：原地跳 → 往左蹦 → 原地跳 → 往右蹦（眼神跟着蹦的方向）
  - 拍间不再傻站：有音乐时左右轻晃 + 每 8 拍随机换一下看的方向
"""
import random

N = 16
BLACK = (0, 0, 0)
ORANGE = (255, 105, 0)
EYE = (0, 0, 0)
SPARK = [(255, 230, 80), (255, 255, 255), (120, 220, 255)]
ZCOL = (140, 160, 255)
SPEC = [(90, 0, 160), (0, 110, 255), (0, 230, 200)]     # 频谱柱从下到上
PEAK = (200, 200, 200)
FLASH = (45, 15, 0)
RING = [(255, 200, 60), (170, 90, 20), (80, 35, 5)]    # 冲击环逐帧变暗
HEART = (255, 40, 90)
BANG = (255, 255, 255)


def dim(c, k):
    return tuple(int(v * k) for v in c)


class Canvas:
    def __init__(self, bg=BLACK):
        self.px = [[bg] * N for _ in range(N)]

    def set(self, x, y, c):
        if 0 <= x < N and 0 <= y < N:
            self.px[y][x] = c

    def pixels(self):
        return [c for row in self.px for c in row]


# ---------------- 小宠物 ----------------
def draw_pet(cv, oy=0, dx=0, squash=False, arms="side", eyes="open", gaze=0):
    """oy<0 表示离地跳起；dx 左右平移；gaze -1/0/1 睁眼时瞳孔往左/中/右看。"""
    G = 12 + oy                       # 脚底所在行
    legs = 2 if squash else 3
    h = 6 if squash else 7
    bottom = G - legs
    top = bottom - h + 1
    x0, x1 = (1, 14) if squash else (2, 13)
    for y in range(top, bottom + 1):
        for x in range(x0, x1 + 1):
            cv.set(x + dx, y, ORANGE)
    # 腿
    for lx in (3, 5, 10, 12):
        for y in range(bottom + 1, bottom + 1 + legs):
            cv.set(lx + dx, y, ORANGE)
    # 眼睛（原图第 5-6 行 → top+2, top+3）
    ey = top + 2
    for ex in (5, 10):
        x = ex + dx
        if eyes == "open":
            cv.set(x + gaze, ey, EYE); cv.set(x + gaze, ey + 1, EYE)
        elif eyes == "closed":
            cv.set(x, ey + 1, EYE); cv.set(x - 1, ey + 1, EYE)
        elif eyes == "sleepy":           # 半睁：只剩下半个瞳孔
            cv.set(x, ey + 1, EYE)
        elif eyes == "happy":            # ^ ^
            cv.set(x - 1, ey + 1, EYE); cv.set(x, ey, EYE); cv.set(x + 1, ey + 1, EYE)
        elif eyes == "wide":             # 2×2 瞪大
            for a in (0, 1):
                for b in (0, 1):
                    cv.set(x + a - (1 if ex == 5 else 0), ey + b, EYE)
        elif eyes == "dizzy":            # x 形
            for a, b in ((-1, 0), (1, 0), (0, 1), (-1, 2), (1, 2)):
                cv.set(x + a, ey - 1 + b, EYE)
    # 手臂
    ay = top + 3
    L, R = x0 - 1, x1 + 1

    def side(sx, d):
        cv.set(sx + dx, ay, ORANGE); cv.set(sx + d + dx, ay, ORANGE)

    def up(sx, d):                       # 斜举过头顶
        cv.set(sx + dx, top + 1, ORANGE)
        cv.set(sx + d + dx, top, ORANGE)
        cv.set(sx + d + dx, top - 1, ORANGE)

    left = {"side": "side", "up": "up", "wave_l": "up", "wave_r": "side", "down": "down"}[arms]
    right = {"side": "side", "up": "up", "wave_l": "side", "wave_r": "up", "down": "down"}[arms]
    for which, sx, d in (("L", L, -1), ("R", R, 1)):
        mode = left if which == "L" else right
        if mode == "side":
            side(sx, d)
        elif mode == "up":
            up(sx, d)
        else:                            # 垂下
            cv.set(sx + dx, ay + 1, ORANGE); cv.set(sx + dx, ay + 2, ORANGE)
    return top


def draw_spectrum(cv, bars, peaks):
    """bars: 16 个 0~3 的高度，画在最底下 3 行；peaks 高于柱子时画白点。"""
    for x, h in enumerate(bars):
        for k in range(int(h)):
            cv.set(x, 15 - k, SPEC[k])
        p = int(peaks[x])
        if p > h:
            cv.set(x, 16 - p, PEAK)


def draw_ring(cv, r, c, cx=7.5, cy=7.0):
    """空心圆环（半径 r，线宽约 1），画在宠物身后，只在四周露出来。"""
    for y in range(13):                  # 不压频谱
        for x in range(N):
            d = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5
            if abs(d - r) < 0.6:
                cv.set(x, y, c)


SPRITES = {
    "Z": ["XXX", ".X.", "XXX"],
    "heart": ["X.X", "XXX", ".X."],
    "bang": ["X", "X", ".", "X"],
}


def draw_sprite(cv, name, x, y, c):
    for j, row in enumerate(SPRITES[name]):
        for i, ch in enumerate(row):
            if ch == "X":
                cv.set(x + i, y + j, c)


# ---------------- 编舞状态机 ----------------
class Choreo:
    def __init__(self, seed=0, pet="eyes"):
        self.pet = pet                   # "eyes" 全屏大眼睛 / "fox" 开源小狐狸 / "block" 橙色方块
        self.tick = 0
        self.rng = random.Random(seed)
        self.queue = []                  # 待播放的动作帧（dict）
        self.beat_n = 0
        self.wave_n = 0
        self.sway = 1
        self.sparks = []                 # [x, y, life, color]
        self.energy = 0.0                # 约 3 秒的能量均值
        self.prev_quiet = 0.0
        self.last_sound = None
        self.flash = 0
        self.peaks = [0.0] * N           # 频谱峰值点
        self.ring = -1                   # 冲击环帧号，-1 表示没有
        self.focus = 7.5                 # 平滑后的"最响频段"位置
        self.next_blink = 3.0
        self.party_since = None
        self.dizzy_until = 0.0
        self.dizzy_cool = 0.0
        self.heart = 0                   # 爱心气泡剩余帧
        self.bang = 0                    # 惊醒"!"剩余帧
        self.was_sleepy = False
        self.drop_cool = 0.0
        self.look = 0                    # 大眼睛平时看的方向

    def _burst(self, n):
        for _ in range(n):
            self.sparks.append([self.rng.randrange(N), self.rng.randrange(0, 13),
                                self.rng.choice((2, 3)), self.rng.choice(SPARK)])

    def _eyes_beat(self, s, party):
        """大眼睛每拍的动作：原地跳 / 左蹦 / 原地跳 / 右蹦 轮换，越强跳越高。"""
        e = "happy" if party else "open"
        hi = -2 if s > 0.8 else -1
        move = self.beat_n % 4
        if self.beat_n % 8 == 0:
            self.look = self.rng.choice((-1, 0, 0, 1))
        if move in (1, 3):
            d = -1 if move == 1 else 1
            self.queue = [dict(oy=-1, dx=2 * d, gaze=d, eyes=e, arms="up" if s > 0.8 else "side"),
                          dict(squash=True, dx=d, gaze=d, eyes=e)]
        else:
            self.queue = [dict(oy=hi, arms="up" if s >= 0.7 else "side", eyes=e),
                          dict(squash=True, eyes=e)]
        self.flash = 1 if s > 0.97 else 0    # 只用来触发星星眼，不画背景
        if party and self.heart == 0 and self.rng.random() < 0.3:
            self.heart = 4

    def step(self, now, f):
        """f：本帧的特征 dict
            beat: 本帧期间最强底鼓强度或 None；snare: 军鼓强度或 None
            rms: 0~1 归一化响度；mid: 0~1 中频（人声）；bars: 16 段频谱；silent: bool
        返回 256 个 RGB。"""
        if self.last_sound is None:
            self.last_sound = now        # 刚启动不算"安静很久"
            self.next_blink = now + 3.0
        if not f["silent"]:
            self.last_sound = now
        quiet_for = now - self.last_sound
        self.energy = 0.94 * self.energy + 0.06 * f["rms"]
        party = self.energy > 0.55
        drop = False
        if f["beat"] is not None:
            # 之前安静/很弱，现在突然一个强拍 = drop
            drop = (self.prev_quiet > 0.0 and f["beat"] > 0.8 and (now - self.prev_quiet) < 1.5
                    and now > self.drop_cool)
            if drop:
                self.drop_cool = now + 6.0  # 6 秒内只算一次 drop
        if self.energy < 0.2:
            self.prev_quiet = now

        # 狂欢太久 → 晕一下（晕完 8 秒内不再晕）
        if party:
            if self.party_since is None:
                self.party_since = now
            if now - self.party_since > 7 and now > self.dizzy_cool:
                self.dizzy_until = now + 2.0
                self.dizzy_cool = now + 10.0
                self.party_since = None
                self.queue = []
        else:
            self.party_since = None
        dizzy = now < self.dizzy_until

        # 眼神：平滑跟随最响的频段
        bars = f["bars"]
        if max(bars) > 0:
            hot = max(range(N), key=lambda i: (bars[i], -abs(i - self.focus)))
            self.focus += 0.35 * (hot - self.focus)
        gaze = -1 if self.focus < 5 else (1 if self.focus > 10 else 0)

        clean = self.pet in ("eyes", "block")
        if clean:                        # 大眼睛：眼神由动作决定，不跟频谱（低频总在左边，会一直往左看）
            gaze = self.look
        base = {"oy": 0, "squash": False, "arms": "side", "eyes": "open", "dx": 0}

        # --- 犯困/睡着时来声音 → 惊醒 ---
        if not f["silent"] and self.was_sleepy:
            self.queue = [dict(oy=-1, eyes="wide", arms="up"), dict(eyes="wide")]
            self.bang = 3
        self.was_sleepy = quiet_for > 2

        # --- 事件 → 动作队列 ---
        if dizzy:
            pass
        elif f["beat"] is not None:
            s = f["beat"]
            self.beat_n += 1
            self.sway = -self.sway
            if drop:
                self.queue = [dict(oy=-2, arms="up", eyes="wide"),
                              dict(oy=-2, arms="up", eyes="happy"),
                              dict(squash=True, eyes="happy")]
                self.flash = 2
                self.ring = 0
                self._burst(10)
            elif clean:
                self._eyes_beat(s, party)
            elif s >= 0.7 or party:
                self.queue = [dict(oy=-2 if s > 0.85 else -1, arms="up",
                                   eyes="happy" if party else "open"),
                              dict(squash=True, eyes="happy" if party else "open")]
                self.flash = 1 if s > 0.97 else 0
                if s > 0.9 and self.ring < 0 and self.beat_n % 4 == 0:
                    self.ring = 0
                self._burst(4 if party else 2)
                if party and self.heart == 0 and self.rng.random() < 0.3:
                    self.heart = 4
            elif s >= 0.35:
                arm = "wave_l" if self.beat_n % 2 else "wave_r"
                self.queue = [dict(oy=-1, arms=arm), dict(squash=True)]
            else:                        # 弱拍：原地踩一下
                self.queue = [dict(squash=True, dx=self.sway)]
        elif f["snare"] is not None and not self.queue:
            self.wave_n += 1
            self.queue = [dict(arms="wave_l" if self.wave_n % 2 else "wave_r", eyes="wide",
                               dx=self.sway)]

        if dizzy:
            self.sway = -self.sway
            pose = {**base, "eyes": "dizzy", "dx": self.sway, "arms": "down",
                    "squash": int(now / 0.36) % 2 == 0}
        elif self.queue:
            pose = {**base, **self.queue.pop(0)}
        elif quiet_for > 8:              # 睡觉
            pose = {**base, "squash": True, "arms": "down", "eyes": "closed"}
        elif quiet_for > 5:              # 打盹点头
            nod = int(now / 0.9) % 2 == 0
            pose = {**base, "squash": nod, "arms": "down",
                    "eyes": "closed" if nod else "sleepy"}
        elif quiet_for > 2:              # 犯困
            pose = {**base, "arms": "down", "eyes": "sleepy"}
        elif clean and self.energy > 0.15:   # 干净模式拍间：左右轻晃，不站死
            pose = {**base, "dx": (0, 1, 0, -1)[self.tick % 4],
                    "eyes": "happy" if party else "open"}
        else:                            # 拍间：摇摆
            pose = {**base, "dx": self.sway if self.energy > 0.15 else 0,
                    "eyes": "happy" if party else "open"}

        # 随机眨眼（只在睁眼时）
        if pose["eyes"] == "open" and now >= self.next_blink:
            pose["eyes"] = "closed"
            self.next_blink = now + self.rng.uniform(2.0, 5.0)
        pose.setdefault("gaze", gaze)
        if self.pet == "eyes":           # 大眼睛：爱心气泡改成爱心眼，drop 后变星星眼
            if self.heart and pose["eyes"] in ("open", "happy"):
                pose["eyes"] = "heart"
            elif self.flash > 0 and pose["eyes"] == "happy":
                pose["eyes"] = "star"

        if party and self.rng.random() < 0.5 and not clean:
            self._burst(1)

        # 频谱峰值点：被柱子顶上去，每帧回落 0.5 格
        for i in range(N):
            self.peaks[i] = max(float(bars[i]), self.peaks[i] - 0.5)

        # --- 合成画面 ---
        cv = Canvas(FLASH if self.flash > 0 and not clean else BLACK)
        self.flash = max(0, self.flash - 1)
        if clean:                        # 干净模式：背景特效全不画
            self.sparks, self.ring = [], -1
        if quiet_for <= 2 and not clean:
            draw_spectrum(cv, bars, self.peaks)
        if self.ring >= 0:               # 冲击环画在最后面
            draw_ring(cv, 6.5 + 1.6 * self.ring, RING[self.ring])
            self.ring = self.ring + 1 if self.ring < 2 else -1
        for sp in self.sparks:           # 火花画在宠物身后；最后一帧变暗当拖尾
            cv.set(sp[0], sp[1], sp[3] if sp[2] > 1 else dim(sp[3], 0.35))
            sp[2] -= 1
        if self.heart and clean:         # 干净模式不画爱心气泡（大眼睛改成爱心眼）
            self.heart -= 1
        elif self.heart:                 # 爱心气泡在头顶右上，宠物的手会盖住它
            hx = 1 if self.pet == "fox" else 12   # 狐狸耳朵在右上，爱心放左上
            draw_sprite(cv, "heart", hx, 0 if self.heart > 2 else 1, HEART)
            self.heart -= 1
        self.tick += 1
        if self.pet == "eyes":
            from eyes import draw_eyes
            top = draw_eyes(cv, tick=self.tick, **pose)
        elif self.pet == "fox":
            from fox import draw_fox
            top = draw_fox(cv, tick=self.tick, **pose)
        else:
            top = draw_pet(cv, **pose)
        self.sparks = [sp for sp in self.sparks if sp[2] > 0]
        if self.bang:
            draw_sprite(cv, "bang", 2 if self.pet == "fox" else 14, 0 if self.pet == "fox" else max(0, top - 3), BANG)
            self.bang -= 1
        if quiet_for > 8:
            phase = int(now / 0.6) % 4   # Zz 往右上飘
            zx = 6 if self.pet == "fox" else 11
            draw_sprite(cv, "Z", zx + (phase > 1), 3 - phase, ZCOL)
        return cv.pixels()
