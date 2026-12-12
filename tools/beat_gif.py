"""给 LedFx「节拍图」（keybeat2d）生成 16×16 的节拍动画。

keybeat2d 每来一拍就从关键帧开始、按节拍相位往后播到下一个关键帧；不给图时会把自带的
骷髅 GIF 缩到 16×16，糊成一团。这里按原尺寸逐像素画：每拍 8 帧，第 0 帧是打击帧，
之后逐渐衰减；4 拍轮换 4 种颜色，关键帧 = 0,8,16,24。

    .venv-ledfx/bin/python -IB tools/beat_gif.py [--style heart|ring] [--out 路径] [--sheet 预览.png]
"""
import argparse
import contextlib
import os
import sys
import tempfile

import numpy as np
from PIL import Image

N = 16
PER_BEAT = 8
HUES = [(255, 40, 160), (0, 200, 255), (255, 140, 0), (150, 70, 255)]   # 品红、青、橙、紫
BEAT_FRAMES = ",".join(str(i * PER_BEAT) for i in range(len(HUES)))
ASSET_NAME = "divoom_beat.gif"
DEFAULT_STYLE = "heart"                         # 用户选的：心跳（另有 ring 光环）

_y, _x = np.mgrid[0:N, 0:N] + 0.5
_R = np.hypot(_x - N / 2, _y - N / 2)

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


def _mix(rgb, a, base=None):
    """按每像素强度 a（0..1）把颜色叠到黑底（或 base）上。"""
    out = np.zeros((N, N, 3)) if base is None else base.astype(float)
    return np.clip(out + a[..., None] * np.array(rgb, dtype=float), 0, 255)


def _whiten(rgb, k):
    return tuple(c + (255 - c) * k for c in rgb)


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


def frames(style=DEFAULT_STYLE):
    draw = ring_frame if style == "ring" else heart_frame
    out = []
    for rgb in HUES:
        for f in range(PER_BEAT):
            px = draw(rgb, f / PER_BEAT).round().astype(np.uint8)
            out.append(Image.fromarray(px, "RGB"))
    return out


def verify_gif(path, expected_frames=len(HUES) * PER_BEAT):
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
    """预览：每行一拍，每格一帧，放大 px 倍。"""
    fs = frames(style)
    gap = 2
    w = PER_BEAT * (N * px + gap) + gap
    h = len(HUES) * (N * px + gap) + gap
    sheet = Image.new("RGB", (w, h), (40, 40, 40))
    for i, f in enumerate(fs):
        r, c = divmod(i, PER_BEAT)
        sheet.paste(f.resize((N * px, N * px), Image.NEAREST),
                    (gap + c * (N * px + gap), gap + r * (N * px + gap)))
    sheet.save(path)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--style", choices=("heart", "ring"), default=DEFAULT_STYLE)
    ap.add_argument("--out", help="GIF 输出路径")
    ap.add_argument("--sheet", help="另存一张放大的逐帧预览 PNG")
    a = ap.parse_args(argv)
    if not (a.out or a.sheet):
        ap.error("至少给 --out 或 --sheet")
    if a.out:
        n = save_gif(a.out, a.style)
        print(f"已写 {a.out}：{n} 帧，关键帧 {BEAT_FRAMES}")
    if a.sheet:
        save_sheet(a.sheet, a.style)
        print(f"已写预览 {a.sheet}")


if __name__ == "__main__":
    sys.exit(main())
