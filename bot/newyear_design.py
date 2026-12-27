"""7 Seas News, New Year look (final, approved by the owner on 27 December 2026). Every size, colour, position and movement is here.
A page function returns at(sec, ...): the finished picture (RGB uint8) after `sec` seconds on screen. Do not restyle it.
Needs Pillow, numpy, opencv-python-headless. Paths come from FONT_DIR, LOGO and MAP_DATA (defaults: the files in this repo)."""
import json, os
import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont
FONT_DIR = os.environ.get("FONT_DIR", "fonts"); LOGO = os.environ.get("LOGO", "assets/logo.png"); MAP_DATA = os.environ.get("MAP_DATA", "assets/map_data.json")
BK, R, RED2, WHITE = (8, 8, 9), (214, 8, 8), (228, 18, 18), (255, 255, 255)
RED = R
K = .408                  # slant of the "7" in the logo (dx / dy); the big logo shapes and the swipe use it
CREDIT = 18                # text size of the photo credit line
SHAPE = .16                # big logo shapes, only on the category page: 16 % red at the top, fading to 0 at the bottom
CATS = [("TOP STORIES", 3.2), ("WAR", 1.4), ("US", 1.5), ("WORLD", 1.3), ("BUSINESS", 1.0), ("TECH", .8), ("QUICK NEWS", 1.2)]  # SAMPLE lengths; real ones = real seconds
FR = 30
S2, SL = (1080, 1920), (1920, 1080)   # Shorts/TikTok, long video
_f = {}

# ---------------------------------------------------------------- drawing helpers
def F(w, s):
    s = round(s)
    if (w, s) not in _f: _f[w, s] = ImageFont.truetype(os.path.join(FONT_DIR, f"Poppins-{w}.ttf"), s)
    return _f[w, s]
def poly(im, pts, col):                    # antialiased polygon
    x0, y0 = max(0, int(min(p[0] for p in pts)) - 1), max(0, int(min(p[1] for p in pts)) - 1)
    x1, y1 = min(im.width, int(max(p[0] for p in pts)) + 2), min(im.height, int(max(p[1] for p in pts)) + 2)
    m = Image.new("L", ((x1 - x0) * 4, (y1 - y0) * 4)); ImageDraw.Draw(m).polygon([((x - x0) * 4, (y - y0) * 4) for x, y in pts], fill=255)
    m = m.resize((x1 - x0, y1 - y0), Image.LANCZOS); im.paste(Image.new("RGB", m.size, col), (x0, y0), m)
def slash(im, x, y, w, h, col): poly(im, [(x + K * h, y), (x + K * h + w, y), (x + w, y + h), (x, y + h)], col)
def logo(im, x, y, w):                     # normal white + red logo: no strip, no shadow
    w = round(w); g = Image.open(LOGO).convert("RGBA"); g = g.crop(g.getbbox()); c = Image.new("RGB", g.size, (240, 22, 22))
    c.paste(WHITE, (0, 0), g.split()[1].point(lambda v: 255 if v > 90 else 0)); c.putalpha(g.split()[3])
    c = c.resize((w, round(g.height * w / g.width)), Image.LANCZOS); im.paste(c, (round(x), round(y)), c)
def wrap(t, f, w):
    L, c = [], ""
    for x in t.split():
        n = (c + " " + x).strip()
        if f.getlength(n) <= w: c = n
        else: L.append(c); c = x
    return [l for l in L if l] + [c]
def balance(t, f, w):                      # same number of lines, but even lengths (no single word left alone)
    n, lo, hi = len(wrap(t, f, w)), w // 3, w
    while hi - lo > 4:
        m = (lo + hi) // 2; L = wrap(t, f, m)
        if len(L) <= n and max(map(f.getlength, L)) <= m: hi = m
        else: lo = m
    return wrap(t, f, hi)
def lines(im, x, y, L, f, lh, col=WHITE):
    d = ImageDraw.Draw(im)
    for l in L: d.text((x, y), l, font=f, fill=col); y += lh
    return y
def date(im, x, y, mon, day, sz):          # month white, day red
    d = ImageDraw.Draw(im); f = F("Bold", sz); d.text((x, y), mon, font=f, fill=WHITE, anchor="lt"); d.text((x + f.getlength(mon + " "), y), day, font=f, fill=RED2, anchor="lt")
def tag(im, x, y, t, sz, bg=RED, fg=WHITE): # slanted label; returns its right edge
    d = ImageDraw.Draw(im); f = F("SemiBold", sz); w = d.textlength(t, font=f); h = round(sz * 1.7); p = round(sz * .62); q = K * h
    poly(im, [(x + q, y), (x + q + w + 2 * p, y), (x + w + 2 * p, y + h), (x, y + h)], bg); d.text((x + q / 2 + p, y + h / 2 - f.getbbox("H", anchor="ls")[1] / 2), t, font=f, fill=fg, anchor="ls"); return x + w + 2 * p + q
def top_shade(ph, h, a):                   # darkens the top photo edge a little, so the logo stays readable
    m = np.zeros((ph.height, 1)); t = 1 - np.arange(min(h, ph.height)) / h; m[:len(t), 0] = a * t * t * (3 - 2 * t)
    ph = ph.copy(); ph.paste((0, 0, 0), (0, 0), Image.fromarray(np.repeat(m, ph.width, 1).astype(np.uint8))); return ph
def low_shade(ph, h, a): return top_shade(ph.transpose(Image.FLIP_TOP_BOTTOM), h, a).transpose(Image.FLIP_TOP_BOTTOM)
def shapes(im, x, y, s):                    # the two bars of the logo, big: red light at the top that fades to nothing at the bottom. No shadow, no edge
    w, h = im.size; m = Image.new("RGB", (w, h)); slash(m, x + .18 * s, y, .40 * s, s, WHITE); slash(m, x + .02 * s, y, .28 * s, s * .52, WHITE)
    top = max(0, y); t = np.clip((np.arange(h) - top) / (min(h, y + s) - top), 0, 1); o = SHAPE * (1 - t * t * (3 - 2 * t))
    k = np.asarray(m.convert("L"), float)[..., None] / 255 * o[:, None, None]; base = np.asarray(im, float); v = base * (1 - k) + np.array(RED2, float) * k
    v += (np.random.default_rng(7).random((h, w, 1)) - .5) * (k > 0)        # tiny grain, so the fade has no visible steps
    return Image.fromarray(np.clip(v + .5, 0, 255).astype(np.uint8))
def news_fit(news):                        # headline font and lines: 3 lines, or 4 smaller ones
    for z in range(78, 40, -2):
        f = F("Bold", z); L = balance(news, f, 952)
        if len(L) * z * 1.18 <= 280: return f, L, round(z * 1.18)
    return f, L, round(z * 1.18)
def ramp(n, a, b): t = np.clip((np.arange(n) - a) / (b - a), 0, 1); return t * t * (3 - 2 * t)
def vfade(a, b): return ramp(1920, a, b)[:, None, None].astype(np.float32)
NOISE = np.random.default_rng(3).random((1920, 1920, 1), dtype=np.float32) - .5
def blend(ph, k):                           # photo -> black; tiny grain, so the fade shows no steps
    a = np.asarray(ph, np.float32); n = NOISE[:a.shape[0], :a.shape[1]] * ((k > 0) & (k < 1)); return Image.fromarray((a * (1 - k) + np.array(BK, np.float32) * k + n + .5).clip(0, 255).astype(np.uint8))
def soft(x0, y0, slope, width, w=1920, h=1080):   # 1 = black. Solid up to x0 at height y0, then a very long slanted fade: no visible edge
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32); t = np.clip((xx + slope * (yy - y0) - x0) / width, 0, 1); t = t * t * t * (t * (6 * t - 15) + 10); return (1 - t ** 1.25)[..., None]
ease = lambda t: (lambda x: x * x * (3 - 2 * x))(min(1, max(0, t)))
def halfc(boxes, cy=520, ry=760, pad=14, start=.75, fade=.9, w=1920, h=1080):   # 1 = black. Half circle from the left edge, sized from THIS story's text; the light goes down slowly: the fade starts behind the text and is very long
    rx = max(x / np.sqrt(1 - ((y - cy) / ry) ** 2) for x, y0, y1 in boxes for y in (y0, y1)) + pad   # boxes = (right edge, top, bottom) of every text block
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32); d = np.sqrt((xx / rx) ** 2 + ((yy - cy) / ry) ** 2); t = np.clip((d - start) / fade, 0, 1); return (1 - t * t * (3 - 2 * t))[..., None]
def out(t): t = min(1, max(0, t)); return 1 - (1 - t) ** 3
def put(f, rgb, m, x, y, a):                # paste a layer (mask 0..1) with strength a, clipped to the frame
    x, y = round(x), round(y); H, W = f.shape[:2]; h, w = m.shape[:2]; x0, y0, x1, y1 = max(0, x), max(0, y), min(W, x + w), min(H, y + h)
    if a <= 0 or x1 <= x0 or y1 <= y0: return
    r = f[y0:y1, x0:x1]; k = m[y0 - y:y1 - y, x0 - x:x1 - x] * a; r[:] = (r * (1 - k) + rgb[y0 - y:y1 - y, x0 - x:x1 - x] * k).astype(np.uint8)
def layer(w, h, draw):                      # draw(im, white) on black -> colours + mask
    a = Image.new("RGB", (w, h)); draw(a, False); b = Image.new("RGB", (w, h)); draw(b, True); return np.asarray(a, np.float32), np.asarray(b.convert("L"), np.float32)[..., None] / 255
def textl(t, f, col=WHITE): w, h = round(f.getlength(t)) + 8, round(f.size * 1.4); return layer(w, h, lambda im, m: ImageDraw.Draw(im).text((2, 0), t, font=f, fill=WHITE if m else col))
def tagl(t, sz, bg=R, fg=WHITE):
    e = tag(Image.new("RGB", (1500, 200)), 0, 0, t, sz, bg, fg); w, h = round(e) + 3, round(sz * 1.7) + 1; a = Image.new("RGB", (w, h), bg); tag(a, 0, 0, t, sz, bg, fg); b = Image.new("RGB", (w, h)); tag(b, 0, 0, t, sz, WHITE, WHITE); return np.asarray(a, np.float32), np.asarray(b.convert("L"), np.float32)[..., None] / 255
def opentag(f, tl, x, y, sec):              # opens from the left, then a light runs over it
    rgb, m = tl; w = m.shape[1]; X = np.linspace(0, 1, w)[None, :, None]; p = ease(sec / .45) * 1.05; g = 0 if sec < .8 else np.exp(-((X - ((sec - .8) % 3) / .7) / .13) ** 2) * .55
    if sec > 0: put(f, rgb * (1 - g) + 255 * g, m * np.clip((p - X) * 30, 0, 1), x, y, 1)
def typed(f, x, y, fo, L, lh, sec, dur):
    n = sum(map(len, L)); r = int(n * sec / dur) if sec > 0 else -1
    if r < 0: return
    q = np.s_[y:y + len(L) * lh + 16]; im = Image.fromarray(f[q]); d = ImageDraw.Draw(im)
    for i, l in enumerate(L):
        part = l[:max(0, r)]; d.text((x, i * lh), part, font=fo, fill=WHITE)
        if 0 <= r < len(l): e = x + 4 + fo.getlength(part); d.rectangle((e, i * lh + .2 * fo.size, e + 8, i * lh + 1.15 * fo.size), fill=RED2)
        r -= len(l)
    f[q] = np.asarray(im)

# ---------------------------------------------------------------- moving map (assets/map_data.json, Natural Earth, public domain)
M = json.load(open(MAP_DATA))
C = [(c["n"], [np.array(p, np.float64) for p in c["p"]]) for c in M["countries"]]
USA = next(c for c, _ in C if c.startswith("United States") and "Is" not in c and "Virgin" not in c)
def mapimg(w, h, cam, ax, ay, hot):        # cam = lon, lat at the anchor point (ax, ay), and degrees across the width
    lon, lat, sp = cam; k = w / sp; ky = k / np.cos(np.radians(lat)); im = np.full((h, w, 3), (12, 12, 14), np.uint8); hotp = []
    for n, ps in C:
        for p in ps:
            q = np.stack([(p[:, 0] - lon) * k + ax, (lat - p[:, 1]) * ky + ay], 1)
            if q[:, 0].max() < 0 or q[:, 0].min() > w or q[:, 1].max() < 0 or q[:, 1].min() > h: continue
            q = np.int32(np.clip(q, -20000, 20000) * 16)
            if n == hot: hotp.append(q); continue
            cv2.fillPoly(im, [q], (38, 38, 43), cv2.LINE_AA, 4); cv2.polylines(im, [q], True, (82, 82, 90), 1, cv2.LINE_AA, 4)
    for q in hotp: cv2.fillPoly(im, [q], (122, 14, 16), cv2.LINE_AA, 4); cv2.polylines(im, [q], True, RED2, 3, cv2.LINE_AA, 4)
    return im
def gmap(size, c, an, hot, sec):
    w, h = size; lo, la, sp = c.cam(sec); im = mapimg(w, h, (lo, la, sp), *an, hot); k = w / sp; ky = k / np.cos(np.radians(la)); st = 10 if sp > 40 else 5; o = im.copy()
    for g in range(-180, 181, st): x = int((g - lo) * k + an[0]); cv2.line(o, (x, 0), (x, h), (120, 120, 130), 1)
    for g in range(-80, 81, st): y = int((la - g) * ky + an[1]); cv2.line(o, (0, y), (w, y), (120, 120, 130), 1)
    im = cv2.addWeighted(o, .16, im, .84, 0); red = im[..., 0] > 100; b = 1 + .16 * np.sin(sec * 3.2); lut = np.clip(np.arange(256) * b, 0, 255).astype(np.uint8)
    im[..., 0] = np.where(red & (im[..., 1] < 40), lut[im[..., 0]], im[..., 0]); return im
class Cam:                                  # a, b = (lon, lat, degrees across the picture): start and end of the flight
    def __init__(s, a, b, drift=.010): s.cams, s.drift = (a, b), drift
    def cam(s, sec):                       # flies in for 1.8 s, then keeps moving very slowly
        t = ease(sec / 1.8); a, b = s.cams; sp = np.exp(np.log(a[2]) * (1 - t) + np.log(b[2]) * t) * (1 - getattr(s, 'drift', .012) * max(0, sec - 1.2)); u = (a[2] - sp) / (a[2] - b[2]); u = min(1, max(0, u)); return a[0] + (b[0] - a[0]) * u, a[1] + (b[1] - a[1]) * u, sp
def frame(hot, rect, size, far=2.6, least=9, drift=.003):   # camera for one country: its main land fits exactly inside rect = (x0, y0, x1, y1)
    P = dict(C)[hot]; cs = lambda p: np.cos(np.radians((p[:, 1].min() + p[:, 1].max()) / 2)); big = max(P, key=lambda p: np.ptp(p[:, 0]) * np.ptp(p[:, 1]) * cs(p)); c = cs(big); x0, y0, x1, y1 = rect
    a, b = big[:, 0].min(), big[:, 0].max(); lo, hi = big[:, 1].min(), big[:, 1].max(); k = min((x1 - x0) / (b - a), (y1 - y0) * c / (hi - lo), size[0] / least); la, ln = (lo + hi) / 2, (a + b) / 2; sp = size[0] / k
    w, h = (b - a) * k, (hi - lo) * k / c; an = ((x0 + x1) / 2, (y0 + y1) / 2); return Cam((ln + sp * .12, la * .75, min(200, sp * far)), (ln, la, sp * 1.02), drift), an, (an[0] - w / 2, an[1] - h / 2, an[0] + w / 2, an[1] + h / 2)
def xy(cam, size, an, sec, lon, lat): lo, la, sp = cam.cam(sec); k = size[0] / sp; return (lon - lo) * k + an[0], (la - lat) * k / np.cos(np.radians(la)) + an[1]

# ---------------------------------------------------------------- photo/clip box, key facts card, place label, pin
HD = 50
def box_frame(w, h, title, credit):        # black title strip with a red dot; the clip goes under it
    im = Image.new("RGB", (w, h + HD), (4, 4, 5)); d = ImageDraw.Draw(im); slash(im, 18, 14, 8, 22, RED2); d.text((48, HD / 2), title, font=F("SemiBold", 25), fill=WHITE, anchor="lm")
    d.text((w - 18, HD / 2), credit, font=F("Medium", 20), fill=(190, 190, 196), anchor="rm"); return np.asarray(im)
def pan(photo, w, h):                      # a photo in the box: moves slowly sideways and closer
    P = np.asarray(photo)
    def g(sec): z = P.shape[1] / w / 1.22 * (1 - .014 * sec); x = (P.shape[1] - w * z) * min(1, .15 + .11 * sec); return cv2.warpAffine(P, np.float32([[z, 0, x], [0, z, (P.shape[0] - h * z) * .55]]), (w, h), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REPLICATE)
    return g
def unfold(f, x, y, fr, clip, sec):         # the box opens from a thin red line, then red corners
    h, w = fr.shape[:2]
    if sec <= 0: return
    p = out(sec / .45); b = fr.copy(); b[HD:] = clip(sec); hh = max(6, int(h * p)); c = y + h // 2; y0 = c - hh // 2; s = f[y0 + 14:y0 + 14 + hh, x + 14:x + 14 + w]; s[:] = (s * .45).astype(np.uint8)
    f[y0:y0 + hh, x:x + w] = b[(h - hh) // 2:(h - hh) // 2 + hh]
    if p < .98: f[y0:y0 + 4, x:x + w] = RED2; f[y0 + hh - 4:y0 + hh, x:x + w] = RED2
    q = round(46 * out((sec - .45) / .3))
    if q > 0:
        for cx, cy, dx, dy in ((x, y, 1, 1), (x + w, y, -1, 1), (x, y + h, 1, -1), (x + w, y + h, -1, -1)):
            for a, e in (((cx, cy), (cx + dx * q, cy + dy * 6)), ((cx, cy), (cx + dx * 6, cy + dy * q))): cv2.rectangle(f, (min(a[0], e[0]), min(a[1], e[1])), (max(a[0], e[0]) - 1, max(a[1], e[1]) - 1), RED2, -1)
def factcard(title, items, w=660):         # title + 1 to 3 facts from the story: ("26", "miners rescued") counts up; ("", "a short fact") gets the red marker
    nums = items[0][0] != ""; n = len(items); cw = (w - 40) / n; fl = F("Medium", 30 if n > 1 else 36); fn = F("Bold", 104); ft = F("SemiBold", 42)
    if nums: lab = [wrap(t, fl, cw - 24) for _, t in items]; h = 58 + 20 + 128 + max(map(len, lab)) * 40 + 24
    else: L = wrap(items[0][1], ft, w - 56); h = 58 + 26 + len(L) * 58 + 22
    im = Image.new("RGB", (w, h), (18, 18, 21)); d = ImageDraw.Draw(im); d.rectangle((0, 0, w, 57), fill=(4, 4, 5)); slash(im, 20, 17, 9, 25, RED2); d.text((50, 29), title, font=F("Bold", 28), fill=WHITE, anchor="lm"); base = np.asarray(im)
    def over(f_, x, y, sec):
        if sec <= 0: return
        a = out(sec / .4); b = base.copy()
        if nums:
            for i, ((v, _), q) in enumerate(zip(items, lab)):
                t = sec - .3 - .45 * i; e = out(t / .4)
                if e <= 0: continue
                m = "".join(c for c in v if c.isdigit()); z = v.replace(m, str(round(int(m) * out(t / .9))), 1) if m else v; xx = 28 + i * cw
                put(b, *textl(z, fn, RED2 if i == 0 else WHITE), xx - 4, 62 + 24 * (1 - e), e); [put(b, *textl(l, fl, (225, 225, 230)), xx, 206 + k * 40, e) for k, l in enumerate(q)]
                if i: b[84:h - 26, round(xx - 18):round(xx - 16)] = (70, 70, 76)
        else:
            im = Image.fromarray(b); d = ImageDraw.Draw(im); q = sum(ft.getlength(l) for l in L) * ease((sec - .4) / 1.4)
            for i, l in enumerate(L):
                t = ft.getlength(l); z = min(t, max(0, q)); yy = 58 + 24 + i * 58
                if z > 0: d.rectangle((22, yy + 4, 34 + z, yy + 57), fill=(150, 8, 10))
                q -= t; d.text((28, yy), l, font=ft, fill=WHITE)
            b = np.asarray(im)
        yy = round(y + 70 * (1 - a)); s = f_[yy + 12:yy + 12 + h, x + 12:x + 12 + w]; s[:] = (s * (1 - .5 * a)).astype(np.uint8); r = f_[yy:yy + h, x:x + w]; r[:] = cv2.addWeighted(b, a, r, 1 - a, 0); cv2.rectangle(f_, (x, yy), (x + w - 1, yy + h - 1), (70, 70, 76), 2)
    return over, h
def place(lab, sz=34):                      # black place label with a short red foot
    tl = tagl(lab, sz, (4, 4, 5)); return lambda f, x, y, sec: put(f, *tl, x - 40 * (1 - out(sec / .35)), y, out(sec / .35))
def rings(f, x, y, sec):
    o = f.copy()
    for j in range(3): t = (sec / 2.1 + j / 3) % 1; cv2.circle(o, (int(x * 16), int(y * 16)), int((14 + 100 * t) * 16), RED2, 3, cv2.LINE_AA, 4); f[:] = cv2.addWeighted(o, .75 * (1 - t), f, 1 - .75 * (1 - t), 0); o = f.copy()
    cv2.circle(f, (int(x * 16), int(y * 16)), 15 * 16, RED2, -1, cv2.LINE_AA, 4); cv2.circle(f, (int(x * 16), int(y * 16)), 6 * 16, WHITE, -1, cv2.LINE_AA, 4)

# ---------------------------------------------------------------- pages
GRAIN = 3.2                                 # strength of the grain inside a fade (brightness steps)
class St:                                    # static page: see-through part on top of a moving background
    def __init__(v, size, draw): v.b = np.asarray(draw(Image.new("RGB", size))).astype(np.uint16); v.a = np.clip(np.asarray(draw(Image.new("RGB", size, WHITE))).astype(np.int32) - v.b, 0, 255).astype(np.uint16); h, w = v.b.shape[:2]; v.n = np.where((v.a > 0) & (v.a < 255), 127 + NOISE[:h, :w] * 255 * GRAIN, 127).astype(np.int32)   # fine grain hides the rings of a slow dark fade
    def on(v, bg): return (v.b + (bg.astype(np.int32) * v.a + v.n) // 255).clip(0, 255).astype(np.uint8)
def photo_mv(P, size, h, rate=.02):
    W = size[0]
    def bg(sec): z = P.shape[1] / W * (1 - rate * sec); return cv2.warpAffine(P, np.float32([[z, 0, (P.shape[1] - W * z) / 2], [0, z, (P.shape[0] - h * z) / 2]]), size, flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REPLICATE)
    return bg
def play_spans():                          # one piece per category, as long as that category really is
    tot = sum(c[1] for c in CATS); x = 72; out = {}
    for n, wt in CATS: w = (1776 - 10 * (len(CATS) - 1)) * wt / tot; out[n] = (x, w); x += w + 10
    return out
def play_line(im, cat, part):              # part = 0..1 inside the current category
    ImageDraw.Draw(im).rectangle((0, 985, 1920, 1080), fill=(4, 4, 5)); done = True
    for n, (x, w) in play_spans().items():
        cur = n == cat; done = done and not cur; slash(im, x - 3, 1003, w, 14, RED2 if done else (72, 72, 78))
        if cur: slash(im, x - 3, 1003, max(6, w * part), 14, RED2)
        ImageDraw.Draw(im).text((x, 1050), n, font=F("SemiBold", 27), fill=WHITE if cur else (165, 165, 172), anchor="lm")
    return im
def cover(cat, h, mon, day, photo):
    k = vfade(740, 1170); st = St(S2, lambda ph: (lambda im: (logo(im, 64, 306, 380), im)[1])(blend(top_shade(ph, 560, 190), k))); bg = photo_mv(np.asarray(photo), S2, 1190)
    fd = F("Bold", 132); dw = fd.getlength(f"{mon} {day}"); sz = 60
    while tagl(cat, sz)[1].shape[1] > 1016 - dw - 34 - 56: sz -= 1
    tl = tagl(cat, sz); dl = layer(round(dw) + 6, 120, lambda im, m: date(im, 2, 6, mon, day, 132) if not m else ImageDraw.Draw(im).text((2, 6), f"{mon} {day}", font=fd, fill=WHITE, anchor="lt")); tn = tagl("TOP NEWS", 32, WHITE, RED); f = F("Bold", 60); L = [textl(l, f) for l in balance(h, f, 950)[:3]]
    def at(sec):
        fr = st.on(bg(sec)); s = sec - .05; opentag(fr, tl, 56, 1180 + (100 - tl[1].shape[0]) / 2, s); a = out((s - .2) / .4); put(fr, *dl, 1016 - dw + 80 * (1 - a), 1178, a); a = out((s - .4) / .35); put(fr, *tn, 60, 1326 + 30 * (1 - a), a)
        for i, l in enumerate(L): a = out((s - .5 - .13 * i) / .4); put(fr, *l, 60, 1398 + i * 72 + 46 * (1 - a), a)
        return fr
    return at
def shortnews(cat, h, src, cr, i, n, cam, an, hot, extra, ts):
    f, L, lh = news_fit(h); ny = 1262; q = ny + len(L) * lh + 16; k = vfade(780, 1150)
    def draw(ph):
        im = blend(top_shade(ph, 560, 205), k); d = ImageDraw.Draw(im); w = (952 - 12 * (n - 1)) / n
        for j in range(n): slash(im, 64 + j * (w + 12) - 3, 150, w - 2, 11, RED2 if j < i - 1 else (110, 110, 116))
        logo(im, 64, 200, 310); d.text((64, q), "Sources: " + src, font=F("Medium", 27), fill=(200, 200, 206)); d.text((64, q + 39), cr, font=F("Medium", CREDIT), fill=(168, 168, 174)); return im
    st = St(S2, draw); tl = tagl(cat, 48); w = (952 - 12 * (n - 1)) / n
    def at(sec, T):
        fr = st.on(gmap(S2, cam, an, hot, sec)); x = 64 + (i - 1) * (w + 12) - 3; z = max(4, (w - 2) * min(1, sec / T)); cv2.fillPoly(fr, [np.int32(np.array([[x + K * 11, 150], [x + K * 11 + z, 150], [x + z, 161], [x, 161]]) * 16)], RED2, cv2.LINE_AA, 4)
        extra(fr, sec); opentag(fr, tl, 56, 1154, sec - .1); typed(fr, 62, ny, f, L, lh, sec - .35, ts); return fr
    return at
def longhome(ph, mon, day, h):
    z = 1.5; W, H = SL; P = np.asarray(ph); k = soft(980, 330, .34, 880)
    st = St(SL, lambda p: (lambda im: (logo(im, 1000 * z, 566 * z, 236 * z), im)[1])(blend(low_shade(p, 450, 160), k)))
    big = [textl(t, F("Bold", 96 * z)) for t in ("DAILY NEWS", "SUMMARY")]; tn = tagl("TOP NEWS", 26 * z); f = F("SemiBold", 42 * z); L = [textl(l, f) for l in balance(h, f, 660)[:3]]
    ds = 100 * z; w = F("Bold", ds).getlength(f"{mon} {day}"); hh = round(ds * 1.45); sw = round(w + 72 * z + .62 * ds + K * hh)
    def dr(im, m): poly(im, [(K * hh, 0), (sw, 0), (sw, hh), (0, hh)], WHITE if m else BK); (None if m else date(im, round(sw - w - 46 * z), round((hh - ds * .7) / 2), mon, day, ds))
    ds_ = layer(sw, hh, dr); y = 146 * z
    def at(sec):
        zz = P.shape[1] / 1440 * (1 - .012 * sec); bg = cv2.warpAffine(P, np.float32([[zz, 0, (P.shape[1] - 1440 * zz) / 2 - 480 * zz], [0, zz, (P.shape[0] - H * zz) / 2]]), SL, flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REPLICATE); fr = st.on(bg)
        for i, b in enumerate(big): a = out((sec - .05 - .14 * i) / .45); put(fr, *b, 100 - 90 * (1 - a), y - 32 + i * 98 * z, a)
        a = ease((sec - .4) / .4); xw = 165 * a
        if a > 0: yy = int(y + 206 * z); cv2.fillPoly(fr, [np.int32([[105 + 6, yy], [105 + 6 + xw, yy], [105 + xw, yy + 14], [105, yy + 14]])], RED2, cv2.LINE_AA)
        opentag(fr, tn, 102, y + 258 * z, sec - .55)
        for i, l in enumerate(L): a = out((sec - .75 - .12 * i) / .4); put(fr, *l, 103, y + 318 * z + i * 78 + 40 * (1 - a), a)
        a = out((sec - .25) / .5); put(fr, *ds_, W - sw * a, y - (hh - ds * .7) / 2, 1 if a > 0 else 0); return fr
    return at
def catpage(title, bar):                     # the logo bars slide in, the title follows, the red line grows
    base = Image.new("RGB", SL, BK); logo(base, 1590, 892, 262); full_ = np.asarray(shapes(Image.new("RGB", SL, BK), 900, -120, 1200), np.float32); play_line(base, bar, 0); B = np.asarray(base, np.float32); t = textl(title, F("Bold", 210 if len(title) < 13 else 150)); add = full_ - np.array(BK, np.float32); add[985:] = 0
    def at(sec):
        a = out(sec / .7); s = round(420 * (1 - a)); m = np.float32([[1, 0, s * K], [0, 1, -s]]); fr = np.clip(B + cv2.warpAffine(add, m, SL) * a, 0, 255).astype(np.uint8); a = out((sec - .15) / .45); put(fr, *t, 104 - 120 * (1 - a), 500 - t[1].shape[0] * .53, a); a = ease((sec - .45) / .4)
        if a > 0: cv2.fillPoly(fr, [np.int32([[118, 660], [118 + 170 * a, 660], [112 + 170 * a, 674], [112, 674]])], RED2, cv2.LINE_AA)
        return fr
    return at
def slash_(f, x, y, w, h, a): cv2.fillPoly(f, [np.int32([[x + K * h, y], [x + K * h + w, y], [x + w, y + h], [x, y + h]])], tuple(int(c * a) for c in RED2), cv2.LINE_AA)
def ldraw(ph, k, src, cr, bar): im = blend(low_shade(ph.crop((0, 0, 1920, 1080)), 320, 160), k); d = ImageDraw.Draw(im); d.text((72, 892), src and "Sources: " + src, font=F("Medium", 27), fill=(205, 205, 210)); d.text((72, 932), cr, font=F("Medium", CREDIT), fill=(180, 180, 186)); logo(im, 1590, 892, 262); return play_line(im, bar, 0)
def longnews(cat, bar, h, facts, src, cr, cam, an, hot, extra, p0, p1):
    z = 66
    while len(wrap(h, F("Bold", z), 804)) > 3 and z > 50: z -= 2
    f = F("Bold", z); L = balance(h, f, 804); y0 = 246; tl = tagl(cat, 48); fm = F("Medium", 38); B = []; y = y0 + len(L) * 80 + 30
    for t in facts: q = balance(t, fm, 640); B.append((y, [textl(l, fm, (230, 230, 234)) for l in q])); y += len(q) * 50 + 20
    T_ = [(70 + f.getlength(l), y0 + i * 80, y0 + (i + 1) * 80) for i, l in enumerate(L)] + [(112 + l[1].shape[1], yy + i * 50, yy + (i + 1) * 50) for yy, q in B for i, l in enumerate(q)]
    k = halfc(T_ + [(72 + F("Medium", 27).getlength("Sources: " + src), 892, 925), (72 + F("Medium", CREDIT).getlength(cr), 932, 955)]); st = St(SL, lambda ph: ldraw(ph, k, src, cr, bar)); x, w = play_spans()[bar]
    def at(sec, T, fs):
        fr = st.on(gmap(SL, cam, an, hot, sec)); extra(fr, sec); opentag(fr, tl, 64, 128, sec - .1); typed(fr, 70, y0, f, L, 80, sec - .3, 1.3)
        for (yy, q), t0 in zip(B, fs):       # each point comes in when the voice gets there
            a = out((sec - t0) / .4)
            if a > 0: slash_(fr, 72, yy + 14, 9, 24, a); [put(fr, *l, 112 - 50 * (1 - a), yy + i * 50, a) for i, l in enumerate(q)]
        q = max(6, w * (p0 + (p1 - p0) * sec / T)); cv2.fillPoly(fr, [np.int32(np.array([[x - 3 + K * 14, 1003], [x - 3 + K * 14 + q, 1003], [x - 3 + q, 1017], [x - 3, 1017]]) * 16)], RED2, cv2.LINE_AA, 4); return fr
    return at
class Tour:                                  # quick news: one map that flies from country to country
    def __init__(s, stops): s.q = stops; s.t = [0] * len(stops)
    def cam(s, sec):
        i = max([j for j, t in enumerate(s.t) if sec >= t] or [0]); b = s.q[i][1]
        if i == 0: a = (b[0], b[1], 170); u = ease(sec / 1.2)
        else: a = s.q[i - 1][1]; u = ease((sec - s.t[i]) / 1.4)
        hop = 1 + (.9 * np.sin(np.pi * u) if i else 0); return a[0] + (b[0] - a[0]) * u, a[1] + (b[1] - a[1]) * u, np.exp(np.log(a[2]) * (1 - u) + np.log(b[2]) * u) * hop
    def hot(s, sec): return s.q[max([j for j, t in enumerate(s.t) if sec >= t - .3 or j == 0])][0]
def quick(items, tour):                      # a list; the news being read is bright with a red bar
    tl = tagl("QUICK NEWS", 48); f = F("SemiBold", 42); R_ = []; y = 262
    for h, src in items: L = balance(h, f, 780); R_.append((y, [textl(l, f) for l in L], textl(src, F("Medium", 25), (170, 170, 176)))); y += len(L) * 54 + 76
    k = halfc([(106 + max(l[1].shape[1] for l in L), yy, yy + len(L) * 54 + 40) for yy, L, _ in R_]); st = St(SL, lambda ph: ldraw(ph, k, "", "Map: Natural Earth", "QUICK NEWS")); x, w = play_spans()["QUICK NEWS"]; lab = [place(q[2]) for q in tour.q]
    def at(sec, T):
        fr = st.on(gmap(SL, tour, (1440, 520), tour.hot(sec), sec)); opentag(fr, tl, 64, 128, sec - .1); now = max([j for j, t in enumerate(tour.t) if sec >= t] or [0])
        for j, (yy, L, s) in enumerate(R_):
            a = out((sec - .3 - .15 * j) / .4); b = 1 if j == now else .42; hh = len(L) * 54 + 40
            if j == now and sec > tour.t[j]: e = int(hh * out((sec - tour.t[j]) / .35)); cv2.rectangle(fr, (72, yy + 4), (80, yy + 4 + e), RED2, -1)
            for i, l in enumerate(L): put(fr, *l, 106 - 60 * (1 - a), yy + i * 54, a * b)
            put(fr, *s, 106 - 60 * (1 - a), yy + len(L) * 54 + 4, a * b)
        s2 = sec - tour.t[now] - 1.2
        if s2 > 0: lab[now](fr, 1340, 500 if 'STATES' in tour.q[now][2] else 720, s2)
        q = max(6, w * sec / T); cv2.fillPoly(fr, [np.int32(np.array([[x - 3 + K * 14, 1003], [x - 3 + K * 14 + q, 1003], [x - 3 + q, 1017], [x - 3, 1017]]) * 16)], RED2, cv2.LINE_AA, 4); return fr
    return at
def endpage(size):
    w, h = size; lg = Image.new("RGB", (670, 130)); logo(lg, 0, 0, 660); L = np.asarray(lg, np.float32); t = textl("FOLLOW FOR MORE", F("Bold", 58))
    def at(sec):
        fr = np.full((h, w, 3), BK, np.uint8); X = np.linspace(0, 1, 670)[None, :, None]; m = np.clip((ease(sec / .6) * 1.05 - X) * 14, 0, 1) * (L.max(2, keepdims=True) > 12); put(fr, L, m, w // 2 - 330, h // 2 - 150, 1); a = ease((sec - .45) / .4)
        if a > 0: c = w // 2; cv2.fillPoly(fr, [np.int32([[c - 60 * a + 4, h // 2 + 14], [c + 60 * a + 4, h // 2 + 14], [c + 60 * a, h // 2 + 23], [c - 60 * a, h // 2 + 23]])], RED2, cv2.LINE_AA)
        a = out((sec - .6) / .4); put(fr, *t, w / 2 - t[1].shape[1] / 2, h // 2 + 48 + 40 * (1 - a), a); return fr
    return at
