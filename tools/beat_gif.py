"""给 LedFx「节拍图」（keybeat2d）生成 16×16 的节拍动画（原创像素包）。

keybeat2d 每来一拍就从关键帧开始、按节拍相位往后播到下一个关键帧；不给图时会把自带的
骷髅 GIF 缩到 16×16，糊成一团。这里按原尺寸逐像素画：每拍 8 帧，第 0 帧是打击帧，
之后逐渐衰减；每套都是 4 拍、关键帧 = 0,8,16,24，所以换图不用改关键帧。

图案（--list 看全部）：心跳、光环、星星、音符、闪电、小猫、烟花、隧道，
外加两套「混搭」：每一拍换一个图案（可爱：心/星/音符/猫；动感：闪电/烟花/隧道/光环）。

    .venv-ledfx/bin/python -IB tools/beat_gif.py --list
    .venv-ledfx/bin/python -IB tools/beat_gif.py --use star          # 换节拍图（LedFx 正在放节拍图就当场换）
    .venv-ledfx/bin/python -IB tools/beat_gif.py --style all --sheet 预览.png
    .venv-ledfx/bin/python -IB tools/beat_gif.py --style cat --preview 预览.gif   # 放大的 120 BPM 动图
    .venv-ledfx/bin/python -IB tools/beat_gif.py [--style 名字] [--out 路径]
"""
import argparse
import contextlib
import json
import math
import os
import sys
import tempfile
import urllib.request

import numpy as np
from PIL import Image

N = 16
PER_BEAT = 8
BEATS = 4
HUES = [(255, 40, 160), (0, 200, 255), (255, 140, 0), (150, 70, 255)]   # 品红、青、橙、紫
BEAT_FRAMES = ",".join(str(i * PER_BEAT) for i in range(BEATS))
ASSET_NAME = "divoom_beat.gif"
STYLE_FILE = "divoom_beat_style.json"            # --use 记下的选择：素材坏了重画时照它画
DEFAULT_STYLE = "heart"                         # 用户选的：心跳
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CFG_DIR = os.path.join(HERE, "ledfx_config")
API = "http://127.0.0.1:8888/api"
VID = "divoom"

_y, _x = np.mgrid[0:N, 0:N] + 0.5
_R = np.hypot(_x - N / 2, _y - N / 2)
_SQ = np.maximum(np.abs(_x - N / 2), np.abs(_y - N / 2))   # 到中心的方形距离：0.5, 1.5 … 7.5


def _bm(rows):
    """字符画 → 0/1 数组（X = 亮）。"""
    return np.array([[1.0 if ch == "X" else 0.0 for ch in r] for r in rows])


# 8×7 像素心形，放大时按整数倍取样，保持像素边缘清晰
_HEART = np.array([
    [0, 1, 1, 0, 0, 1, 1, 0],
    [1, 1, 1, 1, 1, 1, 1, 1],
    [1, 1, 1, 1, 1, 1, 1, 1],
    [1, 1, 1, 1, 1, 1, 1, 1],
    [0, 1, 1, 1, 1, 1, 1, 0],
    [0, 0, 1, 1, 1, 1, 0, 0],
    [0, 0, 0, 1, 1, 0, 0, 0],
], dtype=float)

_STAR_BIG = _bm([
    "......X......",
    ".....XXX.....",
    ".....XXX.....",
    "....XXXXX....",
    "XXXXXXXXXXXXX",
    ".XXXXXXXXXXX.",
    "..XXXXXXXXX..",
    "...XXXXXXX...",
    "...XXXXXXX...",
    "..XXXXXXXXX..",
    "..XXXX.XXXX..",
    ".XXX.....XXX.",
    ".X.........X.",
])
_STAR = _bm([
    "....X....",
    "...XXX...",
    "XXXXXXXXX",
    ".XXXXXXX.",
    "..XXXXX..",
    "..XXXXX..",
    ".XXX.XXX.",
    ".X.....X.",
])
_NOTE = _bm([
    "....XX...",
    "....XXXX.",
    "....X.XXX",
    "....X..XX",
    "....X...X",
    "....X....",
    "....X....",
    ".XXXX....",
    "XXXXX....",
    "XXXXX....",
    ".XXX.....",
])
_BOLT = _bm([
    ".....XXXX",
    "....XXXX.",
    "....XXX..",
    "...XXX...",
    "...XXX...",
    "..XXXXXXX",
    "..XXXXXX.",
    ".....XXX.",
    "....XXX..",
    "....XX...",
    "...XX....",
    "...X.....",
    "..X......",
])
_CAT = _bm([
    ".X..........X.",
    ".XX........XX.",
    ".XXX......XXX.",
    ".XXXXXXXXXXXX.",
    "XXXXXXXXXXXXXX",
    "XXXXXXXXXXXXXX",
    "XXXXXXXXXXXXXX",
    "XXXXXXXXXXXXXX",
    "XXXXXXXXXXXXXX",
    "XXXXXXXXXXXXXX",
    ".XXXXXXXXXXXX.",
    "..XXXXXXXXXX..",
])
_CAT_EYES_OPEN = [(5, 3), (5, 4), (6, 3), (6, 4), (5, 9), (5, 10), (6, 9), (6, 10)]
_CAT_EYES_HAPPY = [(6, 2), (5, 3), (6, 4), (6, 9), (5, 10), (6, 11)]       # ^ ^
_CAT_NOSE = [(8, 6), (8, 7)]
_NOSE_C = (255, 190, 210)


def _mix(rgb, a, base=None):
    """按每像素强度 a（0..1）把颜色叠到黑底（或 base）上。"""
    out = np.zeros((N, N, 3)) if base is None else base.astype(float)
    return np.clip(out + a[..., None] * np.array(rgb, dtype=float), 0, 255)


def _whiten(rgb, k):
    return tuple(c + (255 - c) * k for c in rgb)


def _place(bm, top, left):
    """把字符画摆到 16×16 的 (top, left)，出界部分裁掉。返回 0/1 强度图。"""
    a = np.zeros((N, N))
    h, w = bm.shape
    for r in range(h):
        y = top + r
        if 0 <= y < N:
            for c in range(w):
                x = left + c
                if 0 <= x < N and bm[r, c]:
                    a[y, x] = 1.0
    return a


def _dots(pts, val=1.0, a=None):
    a = np.zeros((N, N)) if a is None else a
    for y, x in pts:
        if 0 <= y < N and 0 <= x < N:
            a[y, x] = max(a[y, x], val)
    return a


# ---------------- 原有两款：光环、心跳（画法不变，真机已看过） ----------------
def ring_frame(rgb, t):
    """光环：打击时中心一团亮光，随后一圈光环向外扩散、变暗。"""
    fade = (1 - t) ** 0.6                         # LED 上偏暗就看不见，衰减放慢
    radius = 3 + t * 8.5
    ring = np.clip(1.6 - np.abs(_R - radius) / 0.9, 0, 1) * fade
    trail = np.clip(1.2 - np.abs(_R - radius * 0.55) / 0.9, 0, 1) * fade * 0.45
    core = np.clip(1.3 - _R / max(5 * (1 - t) ** 2.5, 0.01), 0, 1) * (1 - t) ** 1.5
    img = _mix(rgb, ring + trail)
    return _mix(_whiten(rgb, 0.6), core, img)


def heart_frame(rgb, t):
    """心跳：打击帧心形最大、带白色高光，之后缩回并伴一圈淡光晕。"""
    scale = 2 if t < 0.25 else 1
    h = np.kron(_HEART, np.ones((scale, scale)))
    hh, hw = h.shape
    a = np.zeros((N, N))
    top, left = (N - hh) // 2 + (0 if scale == 2 else 1), (N - hw) // 2
    a[top:top + hh, left:left + hw] = h
    lvl = 1.0 - 0.6 * t if t < 0.25 else 0.85 - 0.45 * t   # 两帧大心亮度不同：GIF 会把相同的相邻帧合并，关键帧就错位了
    halo = np.clip(1 - np.abs(_R - (5 + t * 2.5)) / 1.0, 0, 1) * (1 - t) * 0.5 * (a == 0) * (t >= 0.25)   # 大心不带光晕；不出屏，免得四角残点
    img = _mix(_whiten(rgb, 0.35 if t < 0.25 else 0), a * lvl + halo)
    if t < 0.25:                                   # 左上角一点高光
        img[top + 2:top + 4, left + 2:left + 4] = 255
    return img


# ---------------- 新图案：全部整像素字符画，块面大、颜色少，16×16 LED 上看得清 ----------------
def _fade(f, start=0.95, step=0.06, floor=0.45):
    """静止段每帧略暗一点：既有「余韵」，也保证相邻帧不同（GIF 会合并相同帧）。"""
    return max(floor, start - step * f)


def star_frame(rgb, t):
    """星星：打击时大星发白光，随后缩回小星，四角轮流闪小亮点。"""
    f = round(t * PER_BEAT)
    if f < 2:
        a = _place(_STAR_BIG, 1, 1)
        return _mix(_whiten(rgb, 0.45 if f == 0 else 0.15), a * (1.0 if f == 0 else 0.92))
    img = _mix(rgb, _place(_STAR, 4, 3) * _fade(f - 2))
    corners = ((1, 1), (1, 14), (14, 14), (14, 1))
    y, x = corners[(f - 2) % 4]
    tw = 1.0 - 0.1 * (f - 2)
    spark = _dots([(y, x)], tw)
    if f < 6:                                     # 前几帧亮点带十字光芒
        spark = _dots([(y - 1, x), (y + 1, x), (y, x - 1), (y, x + 1)], tw * 0.45, spark)
    return _mix(_whiten(rgb, 0.7), spark, img)


def note_frame(rgb, t):
    """音符：一拍跳起再落下，右边冒出两道声波弧。"""
    f = round(t * PER_BEAT)
    lift = (3, 2, 1, 0, 0, 0, 0, 0)[f]
    lvl = 1.0 if f == 0 else _fade(f, 0.95, 0.06)
    img = _mix(_whiten(rgb, 0.4 if f == 0 else 0), _place(_NOTE, 4 - lift, 2) * lvl)
    arcs = np.zeros((N, N))
    if f <= 5:                                    # 声波弧：先近后远
        near = [(6, 12), (7, 13), (8, 13), (9, 13), (10, 12)]
        far = [(5, 14), (6, 15), (7, 15), (8, 15), (9, 15), (10, 15), (11, 14)]
        dy = -lift
        if f <= 3:
            arcs = _dots([(y + dy, x) for y, x in near], 1.0 - 0.2 * f, arcs)
        if 1 <= f <= 5:
            arcs = _dots([(y + dy, x) for y, x in far], 0.9 - 0.15 * (f - 1), arcs)
    return _mix(_whiten(rgb, 0.5), arcs * 0.85, img)


def bolt_frame(rgb, t):
    """闪电：打击帧整屏一闪、闪电发白，第 3 帧再闪一下（像真闪电的余闪），之后渐暗。"""
    f = round(t * PER_BEAT)
    lvl = (1.0, 0.95, 0.55, 0.95, 0.78, 0.64, 0.52, 0.42)[f]
    white = (0.85, 0.35, 0.0, 0.3, 0.0, 0.0, 0.0, 0.0)[f]
    a = _place(_BOLT, 1, 3)
    bg = np.full((N, N), 0.16) * (a == 0) if f == 0 else None
    img = _mix(rgb, bg) if bg is not None else None
    return _mix(_whiten(rgb, white), a * lvl, img)


def cat_frame(rgb, t):
    """小猫：打击时整只往上一蹦、眯成 ^ ^ 笑眼，落回后睁眼，慢慢暗下来。"""
    f = round(t * PER_BEAT)
    top = (1, 2, 3, 3, 3, 3, 3, 3)[f]
    happy = f < 3
    lvl = 1.0 if f == 0 else _fade(f, 0.97, 0.06, 0.5)
    body = _place(_CAT, top, 1)
    for y, x in (_CAT_EYES_HAPPY if happy else _CAT_EYES_OPEN):
        body[top + y, 1 + x] = 0.0                 # 眼睛挖空成黑色
    img = _mix(_whiten(rgb, 0.3 if f == 0 else 0), body * lvl)
    for y, x in _CAT_NOSE:
        img[top + y, 1 + x] = np.array(_NOSE_C) * lvl
    return img


def burst_frame(rgb, t):
    """烟花：打击帧中心炸开一团白光，12 颗火星向外飞散、带一格拖尾，略往下坠。"""
    f = round(t * PER_BEAT)
    c = N / 2 - 0.5
    if f == 0:
        core = _dots([(y, x) for y in range(6, 10) for x in range(6, 10)], 1.0)
        rays = _dots([(round(c + 2.6 * math.sin(k * math.pi / 4)), round(c + 2.6 * math.cos(k * math.pi / 4)))
                      for k in range(8)], 0.9)
        return _mix(_whiten(rgb, 0.4), rays, _mix((255, 255, 255), core))
    r = 2.2 + f * 0.85
    fall = 0.07 * f * f
    head, tail = np.zeros((N, N)), np.zeros((N, N))
    lv = (1 - f / PER_BEAT) ** 0.45
    for k in range(12):
        ang = k * math.pi / 6
        hy, hx = round(c + r * math.sin(ang) + fall), round(c + r * math.cos(ang))
        ty, tx = round(c + (r - 1.4) * math.sin(ang) + fall * 0.7), round(c + (r - 1.4) * math.cos(ang))
        _dots([(hy, hx)], lv, head if k % 2 == 0 else tail)   # 偶数火星本色、奇数偏白，画面不单调
        _dots([(ty, tx)], lv * 0.5, head if k % 2 == 0 else tail)
    img = _mix(rgb, head)
    return _mix(_whiten(rgb, 0.55), tail, img)


def tunnel_frame(rgb, t):
    """隧道：一圈方框从中心冲出来，后面跟两圈渐暗的方框，像往里飞。"""
    f = round(t * PER_BEAT)
    lv = 1.0 - 0.06 * f
    front = ((_SQ <= 1.5) if f == 0 else np.isclose(_SQ, 0.5 + f)) * lv   # 打击帧中心一块实心亮方块
    trail = np.isclose(_SQ, f - 1.5) * lv * 0.45 + np.isclose(_SQ, f - 3.5) * lv * 0.2
    img = _mix(rgb, trail)
    return _mix(_whiten(rgb, 0.6 if f < 2 else 0.15), front, img)


# 每个图案：(中文名, 画法, 4 拍的配色)。混搭：每拍 (画法, 颜色) 各不相同。
STYLES = {
    "heart": ("心跳", heart_frame, HUES),
    "ring": ("光环", ring_frame, HUES),
    "star": ("星星", star_frame, [(255, 200, 0), (255, 90, 170), (0, 200, 255), (120, 255, 60)]),
    "note": ("音符", note_frame, [(0, 200, 255), (120, 255, 60), (255, 40, 160), (255, 140, 0)]),
    "bolt": ("闪电", bolt_frame, [(255, 220, 0), (0, 200, 255), (150, 70, 255), (255, 90, 40)]),
    "cat": ("小猫", cat_frame, [(255, 140, 0), (255, 110, 180), (0, 190, 255), (150, 90, 255)]),
    "burst": ("烟花", burst_frame, [(255, 60, 60), (255, 200, 0), (0, 200, 255), (150, 70, 255)]),
    "tunnel": ("隧道", tunnel_frame, [(150, 70, 255), (0, 200, 255), (255, 40, 160), (120, 255, 60)]),
}
MIXES = {
    "mix_cute": ("可爱混搭（心/星/音符/猫）", ["heart", "star", "note", "cat"]),
    "mix_party": ("动感混搭（闪电/烟花/隧道/光环）", ["bolt", "burst", "tunnel", "ring"]),
}
ALL_STYLES = tuple(STYLES) + tuple(MIXES)


def label(style):
    return STYLES[style][0] if style in STYLES else MIXES[style][0]


def _beats(style):
    """4 拍各用的 (画法, 颜色)。"""
    if style in MIXES:
        return [(STYLES[s][1], STYLES[s][2][0]) for s in MIXES[style][1]]
    if style not in STYLES:
        raise ValueError(f"没有这个图案：{style}（可选 {', '.join(ALL_STYLES)}）")
    _, draw, pal = STYLES[style]
    return [(draw, rgb) for rgb in pal]


def frames(style=DEFAULT_STYLE):
    out = []
    for draw, rgb in _beats(style):
        for f in range(PER_BEAT):
            px = draw(rgb, f / PER_BEAT).round().astype(np.uint8)
            out.append(Image.fromarray(px, "RGB"))
    return out


def verify_gif(path, expected_frames=BEATS * PER_BEAT):
    """重新打开读回校验：帧数对、每帧能解码且 16×16、没有透明像素、相邻帧不完全相同、关键帧都在范围内。
    不合格抛 ValueError（读不了的坏文件由 Pillow 抛 OSError 等）；通过返回帧数。"""
    with Image.open(path) as im:
        n = getattr(im, "n_frames", 1)
        if n != expected_frames:
            raise ValueError(f"帧数 {n}，应为 {expected_frames}（相同的相邻帧被合并了？）")
        prev = None
        for i in range(n):
            im.seek(i)
            if im.size != (N, N):
                raise ValueError(f"第 {i} 帧尺寸 {im.size}，应为 {(N, N)}")
            rgba = im.convert("RGBA")
            if rgba.getextrema()[3] != (255, 255):
                raise ValueError(f"第 {i} 帧有透明像素")
            cur = rgba.tobytes()
            if cur == prev:
                raise ValueError(f"第 {i - 1}、{i} 帧解码后完全相同")
            prev = cur
    bad = [k for k in (int(k) for k in BEAT_FRAMES.split(",")) if not 0 <= k < n]
    if bad:
        raise ValueError(f"关键帧 {bad} 超出 0..{n - 1}")
    return n


def save_gif(path, style=DEFAULT_STYLE):
    """写到同目录唯一临时文件，读回校验通过才替换 path；任何一步失败都删掉临时文件，原素材不动。"""
    fs = frames(style)
    for i in range(1, len(fs)):                    # Pillow 存 GIF 会合并相同的相邻帧，帧数一少关键帧就对不上拍
        if fs[i].tobytes() == fs[i - 1].tobytes():
            raise ValueError(f"第 {i - 1}、{i} 帧完全相同，存成 GIF 会被合并")
    fp = tempfile.NamedTemporaryFile(dir=os.path.dirname(os.path.abspath(path)), prefix=".beat_gif_",
                                     suffix=".gif.tmp", delete=False)
    try:
        with fp:
            fs[0].save(fp, format="GIF", save_all=True, append_images=fs[1:], duration=60, loop=0,
                       optimize=False, disposal=1)
        verify_gif(fp.name, len(fs))
        os.replace(fp.name, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(fp.name)
    return len(fs)


def save_sheet(path, style=DEFAULT_STYLE, px=12):
    """预览：每行一拍，每格一帧，放大 px 倍。style="all" 时每个图案一行（只画第 1 拍）。"""
    if style == "all":
        rows = [frames(s)[:PER_BEAT] for s in STYLES]
    else:
        fs = frames(style)
        rows = [fs[i:i + PER_BEAT] for i in range(0, len(fs), PER_BEAT)]
    gap = 2
    w = PER_BEAT * (N * px + gap) + gap
    h = len(rows) * (N * px + gap) + gap
    sheet = Image.new("RGB", (w, h), (40, 40, 40))
    for r, row in enumerate(rows):
        for c, f in enumerate(row):
            sheet.paste(f.resize((N * px, N * px), Image.NEAREST),
                        (gap + c * (N * px + gap), gap + r * (N * px + gap)))
    sheet.save(path)


def save_preview(path, style=DEFAULT_STYLE, px=16, bpm=120):
    """放大的预览动图：按 bpm 均匀播完 4 拍（真机上跟着鼓点走，这里只是看个样子）。"""
    fs = [f.resize((N * px, N * px), Image.NEAREST) for f in frames(style)]
    ms = round(60000 / bpm / PER_BEAT)
    fs[0].save(path, format="GIF", save_all=True, append_images=fs[1:], duration=ms, loop=0, disposal=1)


# ---------------- 换图：写默认素材 + 记下选择 + LedFx 正在放节拍图就当场重载 ----------------
def chosen_style(cfg_dir=None):
    """--use 记下的图案；没记过或记的不认识 → 默认心跳。"""
    cfg_dir = CFG_DIR if cfg_dir is None else cfg_dir
    try:
        with open(os.path.join(cfg_dir, STYLE_FILE), encoding="utf-8") as fp:
            s = json.load(fp).get("style")
        return s if s in ALL_STYLES else DEFAULT_STYLE
    except (OSError, ValueError, AttributeError):
        return DEFAULT_STYLE


def _write_json(path, obj):
    fp = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=os.path.dirname(path),
                                     prefix=".beat_style_", suffix=".tmp", delete=False)
    try:
        with fp:
            json.dump(obj, fp, ensure_ascii=False)
        os.replace(fp.name, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(fp.name)


def _api(method, path, body=None, timeout=3):
    req = urllib.request.Request(API + path, method=method,
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def use_style(style, cfg_dir=None, reload=True, api=_api):
    """把默认节拍图素材换成 style。返回：
    reloaded  LedFx 正在放节拍图（用的是默认素材），已当场换上
    saved     素材已换好；LedFx 没开 / 当前不是节拍图，下次选「节拍图」就是它
    custom    当前节拍图用的是你自己选的图，没去覆盖（素材已换好）
    素材写失败直接抛异常（原素材不动）。"""
    if style not in ALL_STYLES:
        raise ValueError(f"没有这个图案：{style}（可选 {', '.join(ALL_STYLES)}）")
    cfg_dir = CFG_DIR if cfg_dir is None else cfg_dir
    assets = os.path.join(cfg_dir, "assets")
    os.makedirs(assets, exist_ok=True)
    save_gif(os.path.join(assets, ASSET_NAME), style)
    _write_json(os.path.join(cfg_dir, STYLE_FILE), {"style": style})
    if not reload:
        return "saved"
    try:
        r = api("GET", f"/virtuals/{VID}")
        v = r.get(VID) if isinstance(r, dict) else None
        eff = (v or {}).get("effect") or {}
        if not isinstance(v, dict) or v.get("active") is not True or eff.get("type") != "keybeat2d":
            return "saved"
        conf = dict(eff.get("config") or {})
        if conf.get("image_location") not in (None, "", ASSET_NAME):
            return "custom"
        conf.update(image_location=ASSET_NAME, beat_frames=BEAT_FRAMES)
        # 每次 POST 都会新建效果实例，keybeat2d 会重新读 GIF；和面板点「节拍图」是同一个请求
        api("POST", f"/virtuals/{VID}/effects", {"type": "keybeat2d", "config": conf})
        return "reloaded"
    except (OSError, ValueError):
        return "saved"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--style", choices=ALL_STYLES + ("all",), default=None,
                    help=f"图案（默认 {DEFAULT_STYLE}；all 只用于 --sheet）")
    ap.add_argument("--out", help="GIF 输出路径")
    ap.add_argument("--sheet", help="另存一张放大的逐帧预览 PNG")
    ap.add_argument("--preview", help="另存一张放大的预览动图 GIF（按 120 BPM 播）")
    ap.add_argument("--use", choices=ALL_STYLES, metavar="图案", help="换成这个节拍图（写进 ledfx_config）")
    ap.add_argument("--list", action="store_true", help="列出全部图案")
    a = ap.parse_args(argv)
    if a.list:
        cur = chosen_style()
        for s in ALL_STYLES:
            print(f"{'*' if s == cur else ' '} {s:<10} {label(s)}")
        return 0
    if not (a.out or a.sheet or a.preview or a.use):
        ap.error("至少给 --use、--out、--sheet、--preview、--list 之一")
    style = a.style or DEFAULT_STYLE
    if style == "all" and (a.out or a.preview):
        ap.error("--style all 只能配 --sheet")
    if a.use:
        res = use_style(a.use)
        print({"reloaded": f"已换成「{label(a.use)}」，LedFx 正在放节拍图，屏幕上已经换好",
               "saved": f"已换成「{label(a.use)}」，下次在面板选「节拍图」就是它",
               "custom": f"已换好「{label(a.use)}」素材，但当前节拍图用的是你自己选的图，没去覆盖"}[res])
    if a.out:
        n = save_gif(a.out, style)
        print(f"已写 {a.out}：{n} 帧，关键帧 {BEAT_FRAMES}")
    if a.sheet:
        save_sheet(a.sheet, style)
        print(f"已写预览 {a.sheet}")
    if a.preview:
        save_preview(a.preview, style)
        print(f"已写预览动图 {a.preview}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
