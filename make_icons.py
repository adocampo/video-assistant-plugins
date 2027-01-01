#!/usr/bin/env python3
"""Master icons for the plugins that ship drawn brand art.

Same house style everywhere: flat brand art, 512×512 square PNG (the policy
the core's installer enforces — see check_icons.py), drawn not traced, so a
rebrand is a code change. The core scales this one master to every size it
uses, so each design must stay legible at the 24 px corner badge.

  va-prm  Prime Video: wordmark over its cyan smile on Amazon navy
  va-hbo  HBO Max: white HBO/max wordmark on the purple gradient
"""
from PIL import Image, ImageDraw, ImageFont

S = 512
FONT = "/usr/share/fonts/Adwaita/AdwaitaSans-Regular.ttf"


def lerp(a, b, t):
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))


def draw_prm() -> Image.Image:
    NAVY = (35, 47, 62)          # Amazon squid-ink navy (#232F3E)
    CYAN_A = (154, 226, 251)     # smile gradient, light end
    CYAN_B = (0, 168, 225)       # smile gradient, Prime cyan (#00A8E1)
    WHITE = (255, 255, 255)

    img = Image.new("RGB", (S, S), NAVY)
    d = ImageDraw.Draw(img)

    big = ImageFont.truetype(FONT, 84)
    text = "primevideo"
    tw = d.textlength(text, font=big)
    d.text(((S - tw) / 2, 168), text, font=big, fill=WHITE, stroke_width=3,
           stroke_fill=WHITE)

    # the smile: a quadratic Bézier dipping from left to right, drawn as dots
    # of growing radius so it tapers like the brand's own swoosh
    p0, p1, p2 = (118, 300), (256, 424), (408, 288)
    for i in range(0, 601):
        t = i / 600
        x = (1 - t) ** 2 * p0[0] + 2 * (1 - t) * t * p1[0] + t ** 2 * p2[0]
        y = (1 - t) ** 2 * p0[1] + 2 * (1 - t) * t * p1[1] + t ** 2 * p2[1]
        r = 13 + 13 * t
        d.ellipse([x - r, y - r, x + r, y + r], fill=lerp(CYAN_A, CYAN_B, t))

    # the flick at the right end: the smile curls up, ending in a soft point
    for i in range(1, 26):
        t = i / 25
        x = 408 + 18 * t
        y = 288 - 34 * t * t
        r = 26 - 24 * t
        if r <= 0:
            break
        d.ellipse([x - r, y - r, x + r, y + r], fill=lerp(CYAN_A, CYAN_B, 1.0))
    return img


def draw_hbo() -> Image.Image:
    VIOLET_A = (74, 21, 168)     # HBO Max gradient, deep end
    VIOLET_B = (155, 47, 191)    # ... and the bright purple
    WHITE = (255, 255, 255)

    # diagonal gradient background
    img = Image.new("RGB", (S, S))
    d = ImageDraw.Draw(img)
    for y in range(S):
        for x in range(0, S, 8):
            t = (x + y) / (2 * S)
            d.line([(x, y), (min(x + 8, S - 1), y)], fill=lerp(VIOLET_A, VIOLET_B, t))

    hbo = ImageFont.truetype(FONT, 150)
    maxf = ImageFont.truetype(FONT, 96)
    w1 = d.textlength("HBO", font=hbo)
    d.text(((S - w1) / 2, 128), "HBO", font=hbo, fill=WHITE,
           stroke_width=5, stroke_fill=WHITE)
    w2 = d.textlength("max", font=maxf)
    d.text(((S - w2) / 2, 300), "max", font=maxf, fill=lerp(WHITE, VIOLET_B, 0.12))
    return img


def draw_3cat() -> Image.Image:
    """3Cat: the big white 3 over the brand's red-to-coral gradient, with
    cat under it — legible as a badge because the 3 carries the mark."""
    RED_A = (227, 6, 19)         # 3Cat red, top
    RED_B = (255, 106, 61)       # coral, bottom
    WHITE = (255, 255, 255)

    img = Image.new("RGB", (S, S), RED_A)
    d = ImageDraw.Draw(img)
    for y in range(S):
        d.line([(0, y), (S, y)], fill=lerp(RED_A, RED_B, y / S))

    three = ImageFont.truetype(FONT, 300)
    catf = ImageFont.truetype(FONT, 110)
    w1 = d.textlength("3", font=three)
    d.text(((S - w1) / 2, 40), "3", font=three, fill=WHITE,
           stroke_width=6, stroke_fill=WHITE)
    w2 = d.textlength("cat", font=catf)
    d.text(((S - w2) / 2, 340), "cat", font=catf, fill=WHITE)
    return img


def main():
    for name, draw in (("va-prm/va_prm/icon.png", draw_prm),
                       ("va-hbo/va_hbo/icon.png", draw_hbo),
                       ("va-3cat/va_3cat/icon.png", draw_3cat)):
        img = draw()
        img.save(name)
        print(name, img.size)


if __name__ == "__main__":
    main()
