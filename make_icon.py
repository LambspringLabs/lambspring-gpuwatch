"""Draw the gpuwatch icon: a graphics card (bracket, two fans, gold PCIe edge) under a VRAM fill bar.

Large sizes are drawn on a 1024 canvas and downsampled. 16/24/32 px get a simplified drawing on a
small canvas so strokes stay on whole pixels.
"""
import math
import sys
from PIL import Image, ImageDraw

BG = (12, 15, 20, 255)
BG_EDGE = (38, 48, 62, 255)
BODY = (27, 36, 48, 255)
TEAL = (79, 209, 168, 255)
TEAL_DIM = (40, 104, 86, 255)
TRACK = (40, 52, 68, 255)
METAL = (150, 163, 178, 255)
GOLD = (214, 167, 44, 255)
AMBER = (240, 190, 70, 255)


def detailed(size):
    S = 1024
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((24, 24, S - 24, S - 24), radius=200, fill=BG, outline=BG_EDGE, width=14)

    # VRAM bar: track, green fill, amber cap segment
    x0, x1, y0, y1 = 170, 870, 196, 276
    d.rounded_rectangle((x0, y0, x1, y1), radius=40, fill=TRACK)
    fill_to = x0 + int((x1 - x0) * 0.72)
    d.rounded_rectangle((x0, y0, fill_to, y1), radius=40, fill=TEAL)
    d.rectangle((fill_to - 40, y0, fill_to, y1), fill=TEAL)
    d.rectangle((fill_to + 14, y0 + 0, fill_to + 70, y1), fill=AMBER)

    # bracket (metal plate on the left)
    d.rounded_rectangle((120, 330, 196, 800), radius=18, fill=METAL)
    for yy in (400, 500, 600, 700):
        d.rounded_rectangle((140, yy, 176, yy + 50), radius=12, fill=BG)

    # card body
    d.rounded_rectangle((210, 350, 900, 730), radius=56, fill=BODY, outline=TEAL, width=26)

    # PCIe gold fingers with a key notch
    d.rectangle((330, 730, 820, 800), fill=GOLD)
    d.rectangle((455, 730, 485, 800), fill=BG)
    for xx in range(345, 815, 36):
        if 450 < xx < 490:
            continue
        d.line((xx, 745, xx, 790), fill=(170, 128, 26, 255), width=8)

    # two fans with blades
    for cx in (395, 715):
        cy = 540
        r = 140
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(18, 24, 32, 255), outline=TEAL, width=22)
        for k in range(7):
            a = k * (2 * math.pi / 7)
            pts = []
            for t in range(0, 11):
                f = t / 10
                ang = a + f * 1.1
                rad = 38 + f * (r - 46)
                pts.append((cx + rad * math.cos(ang), cy + rad * math.sin(ang)))
            d.line(pts, fill=TEAL_DIM, width=20, joint="curve")
        d.ellipse((cx - 38, cy - 38, cx + 38, cy + 38), fill=TEAL)
    return im.resize((size, size), Image.LANCZOS)


def bold(size):
    """Blade-free, thick-stroke drawing for 24 and 32 px."""
    S = 1024
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, S, S), radius=180, fill=BG)
    d.rectangle((150, 150, 880, 280), fill=TRACK)
    d.rectangle((150, 150, 640, 280), fill=TEAL)
    d.rectangle((680, 150, 760, 280), fill=AMBER)
    d.rectangle((80, 340, 170, 880), fill=METAL)
    d.rectangle((170, 340, 950, 760), fill=BODY, outline=TEAL, width=64)
    for cx in (385, 735):
        r = 150
        d.ellipse((cx - r, 550 - r, cx + r, 550 + r), outline=TEAL, width=52)
        d.ellipse((cx - 50, 500, cx + 50, 600), fill=TEAL)
    d.rectangle((330, 760, 820, 880), fill=GOLD)
    return im.resize((size, size), Image.LANCZOS)


PIX16 = [
    "................",
    "................",
    "..TTTTTTTAkkkk..",
    "..TTTTTTTAkkkk..",
    "................",
    ".MTTTTTTTTTTTTT.",
    ".MTBdddBBBdddBT.",
    ".MTdBBBdBdBBBdT.",
    ".MTdBTBdBdBTBdT.",
    ".MTdBBBdBdBBBdT.",
    ".MTBdddBBBdddBT.",
    ".MTTTTTTTTTTTTT.",
    ".M...GGGGGGG....",
    ".M...GGGGGGG....",
    "................",
    "................",
]


def pixel16():
    im = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, 15, 15), radius=3, fill=BG)
    colors = {"T": TEAL, "A": AMBER, "k": TRACK, "M": METAL, "B": BODY, "d": TEAL_DIM, "G": GOLD}
    for y, row in enumerate(PIX16):
        assert len(row) == 16, (y, row)
        for x, ch in enumerate(row):
            if ch in colors:
                im.putpixel((x, y), colors[ch])
    return im


def simple(size):
    return pixel16() if size == 16 else bold(size)


def main(out_ico, preview_png):
    sizes = [16, 24, 32, 48, 64, 128, 256]
    imgs = {}
    for sz in sizes:
        imgs[sz] = simple(sz) if sz <= 32 else detailed(sz)
    imgs[256].save(out_ico, format="ICO", sizes=[(s, s) for s in sizes],
                   append_images=[imgs[s] for s in sizes if s != 256])
    # preview sheet: each size at native and zoomed
    sheet = Image.new("RGBA", (900, 300), (45, 45, 45, 255))
    sheet.paste(imgs[256], (10, 22), imgs[256])
    x = 290
    for sz in (64, 48, 32, 24, 16):
        z = imgs[sz].resize((sz * (128 // sz) if sz < 128 else sz,) * 2, Image.NEAREST)
        sheet.paste(z, (x, 22), z)
        sheet.paste(imgs[sz], (x, 200), imgs[sz])
        x += z.size[0] + 14
    sheet.save(preview_png)
    print("wrote", out_ico, preview_png)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
