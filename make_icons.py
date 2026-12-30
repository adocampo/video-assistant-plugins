#!/usr/bin/env python3
"""Master icon for va-prm: Prime Video's wordmark over its cyan smile.

Same house style as the other plugin icons (flat brand art, 512×512 square,
the core scales this one master to every size it uses). Drawn, not traced:
dark Amazon navy, white lowercase wordmark, the smile as a tapered Bézier
swoosh with a cyan gradient — legible even at the 24 px corner badge.
"""
from PIL import Image, ImageDraw, ImageFont

S = 512
NAVY = (35, 47, 62)          # Amazon squid-ink navy (#232F3E)
CYAN_A = (154, 226, 251)     # smile gradient, light end
CYAN_B = (0, 168, 225)       # smile gradient, Prime cyan (#00A8E1)
WHITE = (255, 255, 255)

img = Image.new("RGB", (S, S), NAVY)
d = ImageDraw.Draw(img)

font_path = "/usr/share/fonts/Adwaita/AdwaitaSans-Regular.ttf"
big = ImageFont.truetype(font_path, 84)
text = "primevideo"
tw = d.textlength(text, font=big)
d.text(((S - tw) / 2, 168), text, font=big, fill=WHITE, stroke_width=3,
       stroke_fill=WHITE)


def lerp(a, b, t):
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))


# the smile: a quadratic Bézier dipping from left to right, drawn as dots of
# growing radius so it tapers like the brand's own swoosh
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

out = "va-prm/va_prm/icon.png"
img.save(out)
print(out, img.size)
