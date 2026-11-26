"""Draws app_icon.ico (multi-size, for Windows) and app_icon.png. Run: python make_icon.py"""
import os
from PIL import Image, ImageDraw

HERE = os.path.dirname(os.path.abspath(__file__))
TOP, LEFT, RIGHT = (170, 148, 255), (124, 92, 255), (84, 58, 205)
LAYER = (62, 40, 160)


def master(n, detail=True):
    k = 4  # supersample for smooth edges
    S = n * k
    bg = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    # rounded-square background with a soft vertical gradient
    grad = Image.new("RGBA", (S, S))
    gd = ImageDraw.Draw(grad)
    for y in range(S):
        t = y / S
        gd.line([(0, y), (S, y)], fill=(int(30 - 14 * t), int(34 - 16 * t), int(46 - 24 * t), 255))
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, S - 1, S - 1), radius=int(S * 0.22), fill=255)
    bg.paste(grad, (0, 0), mask)
    d = ImageDraw.Draw(bg)
    d.rounded_rectangle((k, k, S - 1 - k, S - 1 - k), radius=int(S * 0.22), outline=(60, 66, 86, 255), width=max(1, S // 128))

    cx, cy = S / 2, S / 2 + S * 0.005
    R = S * (0.35 if detail else 0.39)
    h = R * 0.8660254
    top, ur, lr, bot, ll, ul, c = (cx, cy - R), (cx + h, cy - R / 2), (cx + h, cy + R / 2), (cx, cy + R), (cx - h, cy + R / 2), (cx - h, cy - R / 2), (cx, cy)
    d.polygon([top, ur, c, ul], fill=TOP)
    d.polygon([ul, c, bot, ll], fill=LEFT)
    d.polygon([ur, lr, bot, c], fill=RIGHT)
    if detail:  # print-layer lines on the two side faces
        w = max(1, int(S * 0.0045))
        for t in (0.2, 0.4, 0.6, 0.8):
            dy = R * t
            d.line([(ul[0], ul[1] + dy), (c[0], c[1] + dy)], fill=LAYER, width=w)
            d.line([(c[0], c[1] + dy), (ur[0], ur[1] + dy)], fill=(58, 38, 150), width=w)
    return bg.resize((n, n), Image.LANCZOS)


big = master(256)
small = {s: master(s, detail=s >= 48) for s in (16, 24, 32, 48, 64, 128)}
sizes = [(s, s) for s in (16, 24, 32, 48, 64, 128, 256)]
big.save(os.path.join(HERE, "app_icon.ico"), sizes=sizes, append_images=list(small.values()))
master(512).save(os.path.join(HERE, "app_icon.png"))
print("saved app_icon.ico and app_icon.png")
