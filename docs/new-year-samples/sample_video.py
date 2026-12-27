"""Makes 7seas-pages.png, sample-short.mp4 and sample-long.mp4 with fixed test stories (24 December 2026).
Copy the timing from here, not the structure. newyear_design.py is now in bot/.
Run in the repo root: PYTHONPATH=bot python docs/new-year-samples/sample_video.py still short long  (needs VOICE = folder with the two Kokoro files)."""
import os, subprocess, sys
import soundfile as sf
from newyear_design import *
A = os.environ.get("SLIDES", "slides/"); OUT = os.environ.get("OUT", "./"); V = os.environ.get("VOICE", "voice/"); SR = 24000
_k = None
def say(t):
    global _k
    if _k is None: from kokoro_onnx import Kokoro; _k = Kokoro(V + "kokoro-v1.0.int8.onnx", V + "voices-v1.0.bin")
    a, _ = _k.create(t.rstrip(".") + ".", voice="am_michael", speed=1.05, lang="en-us"); i = np.where(abs(a) > .01)[0]
    a = a[max(0, i[0] - 500):i[-1] + 1500]; return a / abs(a).max() * .75
def whoosh(d=.5):
    n = int(d * SR); x = np.random.default_rng(3).normal(size=n); t = np.linspace(0, 1, n); y = np.zeros(n); s = 0; al = .06 + .4 * np.sin(np.pi * t) ** 2
    for k in range(n): s += al[k] * (x[k] - s); y[k] = s
    y *= np.sin(np.pi * t ** .8) ** 2; y /= abs(y).max(); b = int(.25 * SR); q = np.arange(b) / SR; o = int(.2 * SR)
    y[o:o + b] += .6 * np.sin(2 * np.pi * 75 * q) * np.exp(-14 * q); return y / abs(y).max() * .72
WH = whoosh()
class Video:
    def __init__(s, w, h):
        s.w, s.h, s.n, s.au, s.last = w, h, 0, [], np.zeros((h, w, 3), np.uint8); yy, xx = np.mgrid[0:h, 0:w]; s.d = (xx + K * yy).astype(np.float32)
        s.p = subprocess.Popen(["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", str(FR), "-i", "-", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-x264-params", "aq-mode=3:aq-strength=1.1:deblock=-1,-1", "-pix_fmt", "yuv420p", "v.mp4"], stdin=subprocess.PIPE)
    def put(s, f): s.last = f; s.p.stdin.write(f.tobytes()); s.n += 1
    def sound(s, a, dt=0): s.au.append((s.n / FR + dt, a))
    def swipe(s, new):                       # red edge + a second dark red edge behind it
        old = s.last; s.sound(WH, -.1); mx = float(s.d.max())
        for k in range(1, 12):
            t = k / 11; t = t * t * (3 - 2 * t); e = (mx + 130) * (1 - t) - 0; f = np.where((s.d >= e)[..., None], new, old)
            if k < 11: f[(s.d >= e - 30) & (s.d < e)] = RED2; f[(s.d >= e - 92) & (s.d < e - 62)] = (110, 6, 8)
            s.put(f.astype(np.uint8))
        s.last = new
    def play(s, at, T, first=True):
        if s.n: s.swipe(at(0))
        t0 = s.n
        for k in range(int(T * FR)): s.put(at(k / FR))
    def done(s, name):
        s.p.stdin.close(); s.p.wait(); a = np.zeros(int((s.n / FR + .1) * SR))
        for t, x in s.au: o = max(0, int(t * SR)); x = x[:len(a) - o]; a[o:o + len(x)] += x
        sf.write("a.wav", a / max(1, abs(a).max() / .95), SR)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", "v.mp4", "-i", "a.wav", "-af", "loudnorm=I=-15:TP=-1.5", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-shortest", "-movflags", "+faststart", OUT + name], check=True); print(name, round(s.n / FR, 1), "s")
# ---------------------------------------------------------------- test stories
def photo(p, box, w=None, h=None, cx=.5):    # cut a photo out of a published slide
    im = Image.open(A + p).convert("RGB").crop(box)
    if not w: return im
    s = max(w / im.width, h / im.height); im = im.resize((round(im.width * s), round(im.height * s)), Image.LANCZOS); x = round((im.width - w) * cx); y = (im.height - h) // 2; return im.crop((x, y, x + w, y + h))
PC = ("p2/04.jpg", (0, 140, 1080, 800)); PF = ("p2/10.jpg", (0, 150, 1080, 830)); PS = ("p1/07.jpg", (0, 140, 1080, 735)); PU = ("p2/11.jpg", (0, 130, 1080, 770))
TOP = "Judges rule against ICE in two cases"
COVERS = [("WAR & CONFLICT", PU, .5, "Russia and Ukraine trade holiday truce violation accusations"), ("US NEWS", PS, .62, TOP), ("WORLD NEWS", PC, .5, "Dutch court bans Meta smart glasses in the Netherlands")]
n = dict(h="Dutch court bans Meta smart glasses in the Netherlands", src="ABC News, BBC, The Guardian", cr="File photo: MartinD / Wikimedia (CC BY-SA 4.0) · Map: Natural Earth")
ST = dict(h="Christmas Eve storms bring floods and travel disruption across US", src="BBC, NBC News, Newsweek", cr="File photo: Frank Schulenburg / Wikimedia (CC BY-SA 4.0)")
HB = "Bolivian rescuers free twenty-six miners trapped underground for two days"
CLN, BXN = pan(photo(*PC), 660, 372), box_frame(660, 372, "COURTROOM", ""); CLS, BXS = pan(photo(*PF), 660, 372), box_frame(660, 372, "FLOODING", "")
CN = ("SMART GLASSES", [("7M+", "sold around the world last year")]); CB = ("THE RESCUE", [("26", "miners rescued"), ("2", "days trapped"), ("1", "miner died")]); CS = ("FLOOD WARNINGS", [("", "From the Jersey Shore to the Deep South")])
def short_pages(ts1=1.4, ts2=1.4):
    c1, a1 = Cam((9, 48, 60), (5.4, 52.2, 17)), (830, 800); l1 = place("NETHERLANDS")
    def e1(f, s): unfold(f, 64, 306, BXN, CLN, s - 1.2); l1(f, 390, 812, s - 1.7)
    c2, a2, _ = frame("Bolivia", (340, 690, 860, 1050), S2); l2 = place("SORATA, BOLIVIA"); k2, _ = factcard(*CB, 700)
    def e2(f, s):
        if s > 1.5: x, y = xy(c2, S2, a2, s, -68.65, -15.77); rings(f, x, y, s - 1.5); l2(f, x + 30, y - 29, s - 1.7)
        k2(f, 64, 306, s - 1.6)
    return shortnews("WORLD NEWS", n["h"], n["src"], n["cr"], 1, 2, c1, a1, "Netherlands", e1, ts1), shortnews("WORLD NEWS", HB, "The Guardian, UPI", "Map: Natural Earth", 2, 2, c2, a2, "Bolivia", e2, ts2)
def long_pages():
    R1, R2 = (1080, 548, 1850, 862), (1090, 400, 1810, 870)     # room for the country: under the photo box, or under the facts card
    c1, a1, b1 = frame(USA, R1, SL); l1 = place("UNITED STATES"); k1, _ = factcard(*CS)
    def e1(f, s): (unfold(f, 1190, 86, BXS, CLS, s - 1.1) if s < 7 else k1(f, 1190, 130, s - 7)); l1(f, a1[0] - 170, a1[1] - 40, s - 1.6)
    c2, a2, b2 = frame("Netherlands", R1, SL, 4, 26); l2 = place("NETHERLANDS"); k2, _ = factcard(*CN)
    def e2(f, s): (unfold(f, 1190, 86, BXN, CLN, s - 1.1) if s < 5.5 else k2(f, 1190, 130, s - 5.5)); l2(f, b2[0] - 330, a2[1] - 10, s - 1.6)
    c3, a3, b3 = frame("Bolivia", (1090, 440, 1810, 870), SL); l3 = place("SORATA, BOLIVIA"); k3, _ = factcard(*CB)
    def e3(f, s):
        if s > 1.5: x, y = xy(c3, SL, a3, s, -68.65, -15.77); rings(f, x, y, s - 1.5); l3(f, x + 30, y - 29, s - 1.7)
        k3(f, 1190, 100, s - 2.2)
    return (longnews("US NEWS", "US", ST["h"], ["Flood and wind alerts cover millions of people.", "Snow is expected across parts of the Great Lakes."], ST["src"], ST["cr"] + " · Map: Natural Earth", c1, a1, USA, e1, 0, 1),
        longnews("WORLD NEWS", "WORLD", n["h"], ["The court ordered an immediate ban on sales.", "It said the glasses put privacy at risk.", "Meta plans to appeal."], n["src"], n["cr"], c2, a2, "Netherlands", e2, 0, .5),
        longnews("WORLD NEWS", "WORLD", HB, ["Flash floods trapped them in a gold mine.", "Military divers helped in the rescue.", "One miner died."], "The Guardian, UPI", "Map: Natural Earth", c3, a3, "Bolivia", e3, .5, 1))
QI = [("Lightning strike kills six people in South Africa", "ABC News, UPI", "South Africa", (25, -29, 60), "SOUTH AFRICA"), ("Defense Secretary Pete Hegseth approves Pentagon assistance to ICE", "The Hill, The Independent", USA, (-97, 39, 158), "UNITED STATES"), ("UK announces funding for mothers and newborn babies in Gaza and the West Bank", "France 24, The Independent", "United Kingdom", (-3, 54.5, 46), "UNITED KINGDOM")]
def quickpage(): t = Tour([(q[2], q[3], q[4]) for q in QI]); return quick([(q[0], q[1]) for q in QI], t), t
covers = lambda: [cover(c, t, "DEC", "24", photo(*p, 1210, 1333, x)) for c, p, x, t in COVERS]
home = lambda: longhome(photo(*PS, 1568, 1152, .7), "DEC", "24", TOP)   # the thumbnail is this page at 3 s, made 1280 x 720
def dur(a): return len(a) / SR
if __name__ == "__main__":
    if "still" in sys.argv:
        a, b = short_pages(); L1, L2, L3 = long_pages(); qp, t = quickpage(); t.t = [0, 5, 10]; hm = home()
        sh = Image.new("RGB", (2160, 4260), (232, 232, 234)); d = ImageDraw.Draw(sh); T = F("SemiBold", 40)
        def pu(f, x, y, w, t): im = Image.fromarray(f); d.text((x, y), t, font=T, fill=(20, 20, 22)); sh.paste(im.resize((w, round(im.height * w / im.width)), Image.LANCZOS), (x, y + 64))
        for i, c in enumerate(covers()): pu(c(3), 60 + 700 * i, 40, 640, f"{i+1}. Cover: " + COVERS[i][0])
        pu(a(4, 6), 60, 1290, 640, "4. Short: photo or clip box"); pu(b(4.5, 6), 760, 1290, 640, "5. Short: key facts card"); pu(b(1.0, 6), 1460, 1290, 640, "The map while it flies in")
        pu(hm(3), 60, 2540, 990, "6. Long: home"); pu(L1(4, 12, (1, 1)), 1110, 2540, 990, "7. Long: photo or clip box"); pu(L3(5, 12, (1, 1, 1)), 60, 3190, 990, "8. Long: key facts card"); pu(qp(8, 15), 1110, 3190, 990, "9. Long: quick news"); sh = sh.crop((0, 0, 2160, 3850)); sh.save(OUT + "7seas-pages.png")
    if "short" in sys.argv:
        v = Video(1080, 1920); a = say("World news. December twenty-fourth"); v.sound(a, .15); v.play(covers()[2], max(2.4, .15 + dur(a) + .5)); A1, A2 = say(n["h"]), say(HB); P1, P2 = short_pages(min(1.4, .45 * dur(A1)), min(1.4, .45 * dur(A2)))
        for P, a in ((P1, A1), (P2, A2)): T = max(5.6, dur(a) + 1.2); v.au.append((v.n / FR + 11 / FR + .35, a)); v.play(lambda s: P(s, T), T)
        v.play(endpage(S2), 2.2); v.done("sample-short.mp4")
    if "long" in sys.argv:
        v = Video(1920, 1080); G = 11 / FR
        a = say("Daily news summary. December twenty-fourth"); v.sound(a, .2); v.play(home(), .2 + dur(a) + .6)
        def cat(t, bar, words): a = say(words); v.au.append((v.n / FR + G + .3, a)); v.play(catpage(t, bar), .3 + dur(a) + .7)
        def story(P, parts):                 # parts: title, then sentences; points appear with their sentence
            au = [say(p) for p in parts]; t = .35; ts = []
            for a in au: v.au.append((v.n / FR + G + t, a)); ts.append(t); t += dur(a) + .28
            T = t + .5; v.play(lambda s: P(s, T, ts[1:]), T)
        L1, L2, L3 = long_pages(); cat("US NEWS", "US", "US news")
        story(L1, [ST["h"], "Heavy rain brought flood warnings from the Jersey Shore to the Deep South, with millions of people under flood and wind alerts.", "Snow is expected across parts of the Great Lakes."])
        cat("WORLD NEWS", "WORLD", "World news"); story(L2, [n["h"], "The court ordered an immediate ban on sales.", "It said the devices can lead to large-scale privacy breaches.", "Meta plans to appeal."])
        story(L3, [HB, "Flash floods trapped the workers in a gold mine in Sorata.", "Military divers helped in the rescue.", "One miner died."])
        cat("QUICK NEWS", "QUICK NEWS", "Quick news"); qp, t = quickpage(); tt = .5; t.t = []
        for q in QI: a = say(q[0]); v.au.append((v.n / FR + G + tt + (.5 if t.t else 0), a)); t.t.append(tt if t.t else 0); tt += dur(a) + 1.0
        T = tt + .4; v.play(lambda s: qp(s, T), T); v.play(endpage(SL), 2.2); v.done("sample-long.mp4")
