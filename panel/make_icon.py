"""生成面板图标：深色圆角底 + 16×16 像素大眼睛（青眼、白高光、粉腮红、底部频谱）。"""
import os, subprocess, sys
from PIL import Image, ImageDraw
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
from stage import Canvas
from eyes import draw_eyes
cv = Canvas()
draw_eyes(cv, eyes="open")
SPEC = [(90, 0, 160), (0, 110, 255), (0, 230, 200)]
for x, h in enumerate([1, 2, 3, 2, 1, 2, 3, 3, 2, 1, 2, 3, 2, 1, 2, 1]):
    for k in range(h):
        cv.set(x, 15 - k, SPEC[k])
S = 1024
im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(im)
d.rounded_rectangle([40, 40, S - 40, S - 40], radius=200, fill=(22, 22, 30, 255))
cell, pad = 46, (S - 46 * 16) // 2
for i, c in enumerate(cv.pixels()):
    if c != (0, 0, 0):
        x, y = i % 16, i // 16
        d.rounded_rectangle([pad + x * cell + 3, pad + y * cell + 3, pad + (x + 1) * cell - 3,
                             pad + (y + 1) * cell - 3], radius=8, fill=c)
iconset = os.path.join(HERE, "build", "AppIcon.iconset")
os.makedirs(iconset, exist_ok=True)
for n in (16, 32, 128, 256, 512):
    im.resize((n, n), Image.LANCZOS).save(f"{iconset}/icon_{n}x{n}.png")
    im.resize((n * 2, n * 2), Image.LANCZOS).save(f"{iconset}/icon_{n}x{n}@2x.png")
im.save(os.path.join(HERE, "icon.png"))
subprocess.run(["iconutil", "-c", "icns", iconset, "-o", os.path.join(HERE, "build", "AppIcon.icns")], check=True)
print("图标已生成")
