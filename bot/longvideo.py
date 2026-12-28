"""The long daily video (docs/NEW_YEAR_UPDATE.md, Stage 3): 1920x1080, voice, moving maps, one piece per category.

    python bot/longvideo.py --day 2027-01-01            make + upload (only if ROUNDUP_LONG_VIDEO is on for that news day)
    python bot/longvideo.py --day 2027-01-01 --test     to the bot chat only
    python bot/longvideo.py --day "long 2026-12-26"     sample of any day that is still in the memory: bot chat only, nothing uploaded

The look is ONLY in newyear_design.py, the words come from longscript.py. This file: pictures, camera, timing, film, chapters, texts,
uploads. It runs in its own job after the Shorts and writes ONLY state/longvideo.json, so it can never disturb them.
"""
import argparse
import html
import io
import json
import multiprocessing
import os
import re
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.parse
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import cv2
import numpy as np
from PIL import Image

import main as M
import longscript as L
import shorts as S
import voice as V
from settings import *                                   # noqa: F401,F403
from shorts import FR, ND, SWAP, VOICE_AT, seconds_of
log = M.log

SL = ND.SL
G = SWAP / FR                    # seconds of one swap
AFTER, END = .28, .5             # pause after a sentence, and after the last one of a story (as in the sample)
WORDS_PER_SECOND = 2.6           # only used when the voice fails
BOX, CARD, CARD_ONLY = (1190, 86), (1190, 130), (1190, 100)      # photo box, card after the box, card alone (as in the sample)
UNDER_BOX = (1080, 548, 1850, 862)                                # free room for the country under the photo box
MIN_CHAPTER, MIN_CHAPTERS = 10, 3                                 # YouTube's rules for chapters
AI_MAX = 170                     # AI calls of one long video (free limit); after that: published texts, no more photo checks
TELEGRAM_MB = 46                 # a bot can send files up to 50 MB
JOB_START = time.time()
cv2.setNumThreads(1)             # the film is made in several processes


# ------------------------------------------------------------------ play line: a name is only written if its piece has room for it
_play_line = ND.play_line
SHORTER = {"TOP STORIES": ["TOP STORIES", "TOP"], "QUICK NEWS": ["QUICK NEWS", "QUICK"]}


def play_line(im, cat, part):
    """The design's play line. A name that is wider than its own piece would run into the next one: shorter name, or no name."""
    f, keep, names = ND.F("SemiBold", 27), ND.CATS, {}
    spans = ND.play_spans()
    for i, (n, (x, w)) in enumerate(spans.items()):
        room = (w if i < len(spans) - 1 else 1910 - x)
        names[n] = next((t for t in SHORTER.get(n, [n]) if f.getlength(t) <= room), " " * (i + 1))
    ND.CATS = [(names[n], sec) for n, sec in keep]
    try:
        return _play_line(im, names[cat], part)
    finally:
        ND.CATS = keep


ND.play_line = play_line


class PhotoCam(S.PhotoCam):
    """No country: the photo fills the wide picture instead of the map."""
    def __init__(s, photo): s.bg = ND.photo_mv(np.asarray(photo), SL, 1080)


# ------------------------------------------------------------------ one news page
def camera(hot, rect):
    """Camera on the whole country inside rect; small countries closer, but with their neighbours."""
    P = dict(ND.C)[hot]
    big = max(P, key=lambda p: np.ptp(p[:, 0]) * np.ptp(p[:, 1]))
    size = max(np.ptp(big[:, 0]), np.ptp(big[:, 1]))
    return ND.frame(hot, rect, SL, 4 if size < 6 else 2.6, min(26, max(3, 7 * size)))


def label_spot(lw, box, rect):
    """Place for the country's name: on the country if there is room, else next to it, inside the free part of the picture."""
    x0, y0, x1, y1 = box
    cx, cy, h = (x0 + x1) / 2, (y0 + y1) / 2, 58
    spots = ([(cx - lw / 2, cy - h / 2)] if x1 - x0 >= lw + 40 and y1 - y0 >= 150 and x1 - x0 < 2.6 * (y1 - y0) else []) + [
        (x1 + 16, cy - h / 2), (x0 - 16 - lw, cy - h / 2), (cx - lw / 2, y1 + 10), (cx - lw / 2, y0 - 10 - h)]
    for x, y in spots:
        if 1000 <= x and x + lw <= 1880 and rect[1] - 30 <= y and y + h <= 880:
            return x, y
    return min(max(1000, cx - lw / 2), 1880 - lw), min(max(rect[1] - 30, cy - h / 2), 880 - h)


def points_that_fit(h, points):
    """How many points fit under the headline, above the sources (same measures as longnews)."""
    z = 66
    while len(ND.wrap(h, ND.F("Bold", z), 804)) > 3 and z > 50:
        z -= 2
    y = 246 + len(ND.balance(h, ND.F("Bold", z), 804)) * 80 + 30
    for n, t in enumerate(points):
        y += len(ND.balance(t, ND.F("Medium", 38), 640)) * 50 + 20
        if y > 890:
            return n
    return len(points)


def news_page(p, use=("photo", "card"), wide=False):
    """at(sec) of one story. p = {"d", "cat", "bar", "points", "fs", "T", "p0", "p1", "photos": [(image, record, its bg)], "facts",
    "place"}. Photo box -> key facts card -> second photo box; no country -> the photo fills the picture. Never guess a place."""
    d, T, place = p["d"], p["T"], p["place"]
    photos = p["photos"] if "photo" in use else []
    facts = p["facts"] if "card" in use else None
    face = lambda bg: bg.get("type") == "people"
    full = place is None and bool(photos) and photos[0][0].width >= photos[0][0].height
    shows = [] if full else [("photo", x) for x in photos]
    if facts:
        shows.insert(1, ("card", facts))                 # after the first photo (or alone)
    if T < 11:
        shows = shows[:1]
    elif T < 19:
        shows = shows[:2]
    first = min(7, T * .5)                               # the first box stays about 6 s, the rest share the time
    cuts = [0] + [first + i * (T - first) / max(1, len(shows) - 1) for i in range(len(shows))]
    draw, used, box = [], [photos[0]] if full else [], shows[0][0] == "photo" if shows else False
    for i, (kind, x) in enumerate(shows):
        a, b = cuts[i], cuts[i + 1] if i < len(shows) - 1 else 1e9
        if kind == "photo":
            im, rec, bg = x
            fr = ND.box_frame(S.BOX_W, S.BOX_H, box_title(p, rec, bg, x is p["photos"][0]), "")
            clip = ND.pan(S.box_photo(im, face(bg)), S.BOX_W, S.BOX_H)
            draw.append((a, b, lambda f, s, fr=fr, clip=clip, a=a: ND.unfold(f, *BOX, fr, clip, s - (a or 1.1))))
            used.append(x)
        else:
            card, height = ND.factcard(*x)
            at_ = CARD if box or len(shows) > 1 else CARD_ONLY
            draw.append((a, b, lambda f, s, card=card, at_=at_, a=a: card(f, *at_, s - (a or 2.2))))
    if box or len(shows) > 1:
        rect = UNDER_BOX
    elif shows:
        rect = (1090, min(520, 100 + height + 70), 1810, 870)
    else:
        rect = (1090, 170, 1810, 850)
    if wide:
        rect = (rect[0] + 60, rect[1] + 34, rect[2] - 40, rect[3] - 24)
    mid = ((rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2)
    room = 860 - ND.F("Medium", ND.CREDIT).getlength(" · Map: Natural Earth")
    map_w = 860 - room
    credits = list(dict.fromkeys(S.credit_line(rec, {"bg": bg}, room / max(1, len(used)) + map_w) for _, rec, bg in used))
    lab = None
    if full:
        cam, an, hot = PhotoCam(S.fit(photos[0][0], 2112, 1188, face(photos[0][2]))), (0, 0), None
    else:
        credits.append("Map: Natural Earth")
        if place is None:                                # nothing known: the quiet world map, no label
            cam, an, hot = ND.Cam((0, 20, 200), (10, 25, 150), .003), mid, None
        elif place["hot"] is None:                       # a sea or a region
            lon, lat = place["at"]
            cam, an, hot = ND.Cam((lon, lat * .8, 200), (lon, lat, min(190, place["span"] * 2.2)), .003), mid, None
        else:
            hot = place["hot"]
            cam, an, spot = camera(hot, rect)
        if place:
            lab = ND.place(place["label"])
            lw = ND.tagl(place["label"], 34, (4, 4, 5))[1].shape[1]
            pin = place["pin"]
            if not pin:
                lx, ly = label_spot(lw, spot, rect) if hot else (mid[0] - lw / 2, mid[1] - 29)

    def extra(f, s):
        if lab and pin:
            if s > 1.5:
                x, y = ND.xy(cam, SL, an, s, *pin)
                ND.rings(f, x, y, s - 1.5)
                lab(f, x + 30 if x + 30 + lw <= 1890 else x - 30 - lw, min(y - 29, 860), s - 1.7)
        elif lab:
            lab(f, lx, ly, s - 1.6)
        for a, b, fn in draw:
            if a <= s < b:
                fn(f, s)
    src = ", ".join(d.get("sources") or [])
    while ND.F("Medium", 27).getlength("Sources: " + src) > 780 and "," in src:
        src = src.rsplit(",", 1)[0]
    page = ND.longnews(p["cat"], p["bar"], d["headline"], p["points"], src, " · ".join(c for c in credits if c), cam, an, hot, extra,
                       p["p0"], p["p1"])
    p["used"] = [rec for _, rec, _ in used]
    p["shows"] = "full photo" if full else " + ".join(k for k, _ in shows) or "map"
    return lambda s: page(s, T, p["fs"])


def box_title(p, rec, bg, main):
    names = (p["d"].get("img_post") or {}).get("people") or []
    t = names[0] if bg.get("type") == "people" and len(names) == 1 else \
        (p["raw"].get("photo_title") if main else "") or rec.get("shows") or ""
    t = L.clean(t).strip(" .:").upper()
    while ND.F("SemiBold", 25).getlength(t) > S.BOX_W - 90 and " " in t:
        t = t.rsplit(" ", 1)[0]
    return t


def checked_page(p):
    """The page after the AI looked at its still (4 s). Not good -> other camera or no photo, one more look, else only the map."""
    def ask(at):
        return S.look(S.STILL_PROMPT.format(headline=p["d"]["headline"], place=(p["place"] or {}).get("label") or "not known",
                                            box=p["shows"]), at(min(S.STILL_AT, p["T"] - .5)))
    bad = lambda a: [k for k in ("text_ok", "country_ok", "photo_ok") if a and a.get(k) is False]
    at = news_page(p)
    a = ask(at)
    if a is None:
        return at, "not checked"
    if not bad(a):
        return at, "ok"
    why = str(a.get("problem") or ", ".join(bad(a)))[:90]
    log("Long: still not good:", why, "|", p["d"]["headline"])
    if "photo_ok" in bad(a):
        p["photos"] = p["photos"][1:]
    wide = bool(set(bad(a)) - {"photo_ok"})
    at = news_page(p, wide=wide)
    if bad(ask(at)):
        return news_page(p, (), True), f"only the map ({why})"
    return at, f"changed ({why})"


# ------------------------------------------------------------------ home page = thumbnail
def home_map(d, place):
    """The map as the picture of the home page, the country in the free right part."""
    size = (1568, 1180)
    if place and place["hot"]:
        cam, an, box = ND.frame(place["hot"], (800, 440, 1480, 840), size, least=5)
        hot = place["hot"]
    elif place:
        cam, an, hot = ND.Cam((*place["at"], 200), (*place["at"], place["span"] * 1.6), 0), (1140, 640), None
        box = (1140, 640, 1140, 640)
    else:
        return Image.fromarray(S._gmap(size, ND.Cam((0, 20, 200), (10, 25, 170), 0), (1000, 640), None, 3))
    fr = S._gmap(size, cam, an, hot, 3)
    lab = place["label"].split(",")[-1].strip()
    lw = ND.tagl(lab, 44, (4, 4, 5))[1].shape[1]
    x = min(max(760, (box[0] + box[2]) / 2 - lw / 2), 1520 - lw)
    y = (box[1] + box[3]) / 2 - 38 if box[3] - box[1] > 240 else box[3] + 16
    ND.place(lab, 44)(fr, x, min(y, 860), 3)
    return Image.fromarray(fr)


def home_page(picture, day, news):
    """longhome of the design. A headline that needs more than 3 lines is set smaller, never cut."""
    size = 63
    while len(ND.balance(news, ND.F("SemiBold", size), 660)) > 3 and size > 36:
        size -= 2
    keep = ND.F("SemiBold", 63)
    ND._f["SemiBold", 63] = ND.F("SemiBold", size)
    try:
        return ND.longhome(picture, f"{day:%b}".upper(), str(day.day), news)
    finally:
        ND._f["SemiBold", 63] = keep


def thumbnail(home):
    """1280x720, always under 2 MB (YouTube's limit)."""
    im = Image.fromarray(home(3)).resize((1280, 720), Image.LANCZOS)
    for q in (92, 85, 75, 60):
        out = io.BytesIO()
        im.save(out, "JPEG", quality=q, optimize=True)
        if out.tell() < 1_900_000:
            break
    return out.getvalue()


# ------------------------------------------------------------------ voice + timing
class Speaker:
    """The voice. The first problem switches it off for the whole video: same video, times from the number of words."""
    def __init__(s): s.on, s.note = V.on(), ""

    def say(s, text, volume=1.0):
        """(samples or None, seconds). Topics (category names, headlines) at full volume, the story text softer."""
        if s.on:
            try:
                a = V.say(text, ROUNDUP_LONG_VOICE_SPEED)
                return a * volume, seconds_of(a)
            except Exception as e:
                log("Voice failed, the long video gets no voice:", e)
                s.on, s.note = False, "made without the voice: " + str(e)[:110]
        return None, max(1.0, len(text.split()) / WORDS_PER_SECOND)


def quick_pages(posts):
    """At most 3 headlines on one page, fewer if they are long."""
    pages, y = [[]], 262
    for d in posts:
        h = len(ND.balance(d["headline"], ND.F("SemiBold", 42), 780)) * 54 + 76
        if pages[-1] and (len(pages[-1]) == 3 or y + h > 930):
            pages.append([])
            y = 262
        pages[-1].append(d)
        y += h
    return pages


def timeline(day, plan, scripts, shorts_, speaker):
    """All pages in order with their length and sounds: [{"kind", "key", "T", "sounds": [(second on the page, samples)], ...}]."""
    say, out = speaker.say, []
    a, sec = say(f"Daily news summary. {V.say_date(day)}")
    out.append({"kind": "home", "key": "top", "T": max(3.2, .2 + sec + .6), "sounds": [(.2, a)]})
    for key, posts in plan["sections"]:
        _, title, bar, _, words = next(s for s in L.SECTIONS if s[0] == key)
        a, sec = say(words)
        out.append({"kind": "cat", "key": key, "title": title, "bar": bar, "T": .3 + sec + .7, "sounds": [(.3, a)]})
        if key == "quick":
            for some in quick_pages(posts):
                tt, starts, sounds = .5, [], []
                for d in some:
                    a, sec = say(d["headline"])
                    sounds.append((tt + (.5 if starts else 0), a))
                    starts.append(tt if starts else 0)
                    tt += sec + 1.0
                out.append({"kind": "quick", "key": key, "posts": some, "starts": starts, "T": tt + .4, "sounds": sounds})
            continue
        for d in posts:
            sc = scripts.get(d["id"]) if key == "top" else None
            if key == "top":
                sents, raw, source = (sc or L.plain_top(d))["sentences"], (sc or {}).get("raw") or {}, (sc or {}).get("source") or ""
            else:
                x = shorts_.get(d["id"]) or {"say": "", "raw": {}}
                sents, raw, source = [{"say": x["say"], "show": x["say"]}] if x["say"] else [], x["raw"], ""
            shown = [s["show"].rstrip(".") + "." for s in sents if s["show"]][:3]
            shown = shown[:points_that_fit(d["headline"], shown)]
            t, sounds, fs = VOICE_AT, [], []
            for n, s in enumerate([{"say": d["headline"], "show": ""}] + sents):
                a, sec = say(s["say"], ROUNDUP_LONG_STORY_VOLUME if n else 1.0)      # n = 0: the headline
                sounds.append((t, a))
                if s["show"] and len(fs) < len(shown):
                    fs.append(t)
                t += sec + AFTER
            out.append({"kind": "news", "key": key, "cat": title, "bar": bar, "d": d, "points": shown, "fs": fs, "raw": raw,
                        "source": source, "T": max(S.MIN_STORY, t + END), "sounds": sounds})
    out.append({"kind": "end", "key": "", "T": 2.2, "sounds": []})
    return out


def measure(pages):
    """Exact frames and start second of every page (start = where the swap to it begins), the play line and each page's share of it."""
    n = 0
    for i, p in enumerate(pages):
        p["frames"], p["start"] = int(p["T"] * FR), n / FR
        p["swap"] = SWAP if i else 0
        n += p["frames"] + p["swap"]
        p["T"] = p["frames"] / FR
    keys = list(dict.fromkeys(p["key"] for p in pages if p["kind"] == "cat"))
    cats = []
    for key in keys:
        mine = [p for p in pages if p["key"] == key and p["kind"] != "home"]
        total, x = sum(p["swap"] + p["frames"] for p in mine), 0
        for p in mine:
            p["p0"] = x / total
            x += p["swap"] + p["frames"]
            p["p1"] = x / total
        cats.append((next(s[2] for s in L.SECTIONS if s[0] == key), total / FR))
    ND.CATS = cats                                       # the play line = the real seconds
    return n / FR


def chapters(pages):
    """[(second, name)]: first 0 with the home page, each at least 10 s (a shorter one is joined with the next), or [] if fewer than 3."""
    total = int(pages[-1]["start"] + pages[-1]["T"])
    out = [[int(p["start"]) if i else 0, next(s[3] for s in L.SECTIONS if s[0] == p["key"])]
           for i, p in enumerate(q for q in pages if q["kind"] == "cat")]
    i = 0
    while i < len(out) and len(out) > 1:
        end = out[i + 1][0] if i + 1 < len(out) else total
        if end - out[i][0] >= MIN_CHAPTER:
            i += 1
        elif i + 1 < len(out):
            out[i:i + 2] = [[out[i][0], out[i][1] + ", " + out[i + 1][1]]]
        else:
            out[i - 1:i + 1] = [[out[i - 1][0], out[i - 1][1] + ", " + out[i][1]]]
            i -= 1
    return [(t, name) for t, name in out] if len(out) >= MIN_CHAPTERS else []


def clock(t):
    return f"{t // 60:02d}:{t % 60:02d}"


# ------------------------------------------------------------------ build all pages
def quick_page(p):
    stops = []
    for d in p["posts"]:
        w = S.where(d)
        if w and w["hot"]:
            cam, _, _ = ND.frame(w["hot"], (1140, 330, 1760, 700), SL, least=26)
            stops.append((w["hot"], cam.cams[1], w["label"].split(",")[-1].strip()))
        elif w:
            stops.append((None, (*w["at"], min(190, w["span"] * 2.2)), w["label"]))
        else:
            stops.append((None, (10, 25, 170), "WORLD"))
    tour = ND.Tour(stops)
    tour.t = p["starts"]
    page = ND.quick([(d["headline"], ", ".join((d.get("sources") or [])[:3])) for d in p["posts"]], tour)
    p0, p1, T = p["p0"], p["p1"], p["T"]                 # quick() fills its piece from 0: its T is set so that it starts at p0
    return lambda s: page(s, max(s, 1e-6) / max(1e-9, p0 + (p1 - p0) * s / T))


def load_all(d, second):
    out = []
    for bg in (d.get("bg") or {}, second or {}):
        im, rec = S.load({"headline": d["headline"], "bg": bg})
        if im is not None and im.width >= 500:
            out.append((im, rec, bg))
    return out


def card_facts(p):
    """The key facts card. A fact that already stands in the headline or in the points is not shown twice."""
    known = [L._roots([t]) for t in [p["d"]["headline"]] + p["points"]]

    def new(t):
        r = L._roots([t])
        return bool(r) and all(len(r & k) < .6 * len(r) for k in known)
    raw = dict(p["raw"], fact=p["raw"].get("fact") if new(p["raw"].get("fact") or "") else None)
    return S.clean_facts(raw, dict(p["d"], key_points=[k for k in p["d"].get("key_points") or [] if new(k)]), S.BOX_W,
                         p["source"] + " " + L.story_text(p["d"]))


def build_pages(pages, day, plan, second):
    """Adds p["at"] to every page. Returns (home page, checks for the report, credits used)."""
    checks, used, tops = [], [], []
    for p in pages:
        if p["kind"] == "news":
            d = p["d"]
            p["photos"], p["place"] = load_all(d, second.get(d["id"]) if p["key"] == "top" else None), S.where(d)
            p["facts"] = card_facts(p)
            if p["key"] == "top":
                tops.append(p)
    main = [p for p in tops if p["d"] is plan["main"]] + [p for p in tops if p["d"] is not plan["main"]]
    texts = [{"place": p["place"]} for p in main]
    wide = lambda p: p["photos"] and p["photos"][0][0].width >= p["photos"][0][0].height      # a tall portrait would be half a face here
    picture, rec = S.cover_picture([p["d"] for p in main], texts, [p["photos"][0][:2] if wide(p) else (None, None) for p in main],
                                   (1568, 1180), home_map)
    if rec:
        used.append(rec)
    home = home_page(picture, day, plan["title"] or plan["main"]["headline"])
    for p in pages:
        if p["kind"] == "home":
            p["at"] = home
        elif p["kind"] == "cat":
            p["at"] = ND.catpage(p["title"], p["bar"])
        elif p["kind"] == "quick":
            p["at"] = quick_page(p)
        elif p["kind"] == "end":
            p["at"] = ND.endpage(SL)
        else:
            p["at"], check = checked_page(p)
            used += p["used"]
            checks.append(f"{p['bar']}: {p['shows']} · {(p['place'] or {}).get('label') or 'no place'} · {check}")
    return home, checks, [r for i, r in enumerate(used) if r.get("credit") and r not in used[:i]]


# ------------------------------------------------------------------ film: made in pieces at the same time, then joined
_PAGES, _FOLDER = [], ""


def _piece(job):
    k, a, b = job
    folder = os.path.join(_FOLDER, f"p{k}")
    os.makedirs(folder)
    film = S.Film(SL, folder)
    try:
        if a:                                            # the swap needs the last picture of the page before
            prev = _PAGES[a - 1]
            film.last = prev["at"]((prev["frames"] - 1) / FR)
        for p in _PAGES[a:b]:
            if p["swap"]:
                film.swipe(p["at"](0))
            for i in range(p["frames"]):
                film.put(p["at"](i / FR))
    except BaseException:
        film.close()
        raise
    film.close()
    if film.p.returncode:
        raise RuntimeError("ffmpeg failed in piece " + str(k))
    return film.n


def pieces(pages, workers):
    """[(number, first page, end page)] of about the same length, a few per worker."""
    goal = sum(p["frames"] for p in pages) / (workers * 3)
    out, a, n = [], 0, 0
    for i, p in enumerate(pages):
        n += p["frames"]
        if n >= goal or i == len(pages) - 1:
            out.append((len(out), a, i + 1))
            a, n = i + 1, 0
    return out


def render(pages, folder, level):
    global _PAGES, _FOLDER
    _PAGES, _FOLDER = pages, folder
    workers = int(os.environ.get("LONG_WORKERS") or min(4, os.cpu_count() or 2))
    jobs = pieces(pages, workers)
    with multiprocessing.get_context("fork").Pool(workers) as pool:
        made = sum(pool.map(_piece, jobs, chunksize=1))
    total = sum(p["frames"] + p["swap"] for p in pages)
    if made != total:
        raise RuntimeError(f"the film has {made} pictures, not {total}")
    names = os.path.join(folder, "pieces.txt")
    with open(names, "w") as f:
        f.writelines(f"file 'p{k}/v.mp4'\n" for k, _, _ in jobs)
    whoosh = S.whoosh() if str(ROUNDUP_GAP_SOUND).lower() == "whoosh" else None
    sounds = [(p["start"] - .1, whoosh) for p in pages if p["swap"] and whoosh is not None]
    sounds += [(p["start"] + p["swap"] / FR + t, a) for p in pages for t, a in p["sounds"] if a is not None]
    return S.add_sound(folder, ["-f", "concat", "-safe", "0", "-i", names], sounds, total / FR, level)


# ------------------------------------------------------------------ title + description
def source_page(rec):
    """The Wikimedia page of a photo (licence and author), else ""."""
    m = re.search(r"/wikipedia/commons/(?:thumb/)?[0-9a-f]/[0-9a-f]{2}/([^/?]+)", rec.get("url") or "")
    return "https://commons.wikimedia.org/wiki/File:" + urllib.parse.quote(urllib.parse.unquote(m.group(1))) if m else ""


def make_texts(day, plan, pages, used):
    tail = f" | Daily News Summary, {day:%b} {day.day}, {day.year}"
    title = next((t for t in (plan["main"]["headline"], plan["title"]) if t and len(t + tail) <= 100), "")
    if not title:                                        # never cut a headline: the next top story that fits
        title = next((d["headline"] for d in dict(plan["sections"]).get("top", []) if len(d["headline"] + tail) <= 100), "Top stories of the day")
    ch = chapters(pages)
    chap = "\n".join(f"{clock(t)} {name}" for t, name in ch)
    stories = [d for _, ds in plan["sections"] for d in ds]
    credits = list(dict.fromkeys(f"{r['credit']} {source_page(r)}".strip() for r in used))
    tags = ["#news", "#worldnews", "#usnews", "#dailynews", "#7seasnews"]
    foot = "\n\n".join(x for x in ("Photos:\n" + "\n".join(credits) if credits else "", "Map: Natural Earth",
                                   "Real News. No Noise.", " ".join(tags)) if x)
    head = f"The news of {day:%A, %B} {day.day}, {day.year}, in one video."
    clean = lambda t: t.replace("<", "").replace(">", "")        # YouTube refuses < and >

    def text(limit, first):
        news = [f"• {d['headline']} ({', '.join((d.get('sources') or [])[:4])})" for d in stories]
        while True:
            out = clean("\n\n".join(x for x in (head, first, "Stories and sources:\n" + "\n".join(news) if news else "", foot) if x))
            if len(out.encode()) <= limit or not news:
                return out
            news.pop()                                   # never the credits
    return {"yt_title": clean(title + tail), "yt_description": text(4900, chap), "chapters": ch,
            "yt_tags": ["news", "daily news", "world news", "us news", "news summary", "7 seas news"], "fb_title": clean(title + tail),
            "fb_caption": text(9000, "")}


# ------------------------------------------------------------------ all together
def ai_budget():
    """Counts the AI calls of this video; after AI_MAX the bot answers "limit reached" itself."""
    ask, n = M.gemini_json, [0]

    def counted(*a, **k):
        if n[0] >= AI_MAX:
            raise RuntimeError("own limit of the long video (429)")
        n[0] += 1
        return ask(*a, **k)
    M.gemini_json = counted
    return n


def make(day, state):
    """The finished video: {"video", "seconds", "thumb", "texts", "note", "checks", "stories", "news"}."""
    t0, step = time.time(), lambda what: log(f"Long: {what} ({(time.time() - t0) / 60:.1f} min)")
    S.AI["stop"] = False
    calls = ai_budget()
    posts, scripts, second = L.day_stories(state, day)
    if len(posts) < ROUNDUP_LONG_MIN_STORIES:
        raise TooFew(f"only {len(posts)} stories")
    plan = L.arrange(posts)
    top = dict(plan["sections"]).get("top", [])
    step(f"{len(posts)} stories, sections " + ", ".join(f"{k} {len(d)}" for k, d in plan["sections"]))
    for d in top:
        if not scripts.get(d["id"]):
            scripts[d["id"]] = L.write_top(d)
        if d["id"] not in second:
            second[d["id"]] = L.second_photo(d)
    own = sum(1 for d in top if scripts.get(d["id"]))
    step(f"{own} of {len(top)} scripts written, {sum(1 for d in top if second.get(d['id']))} second photos")
    short = L.write_short([d for k, ds in plan["sections"] if k not in ("top", "quick") for d in ds])
    speaker = Speaker()
    pages = timeline(day, plan, scripts, short, speaker)
    if speaker.note:                                     # the voice stopped in the middle: no half voice
        speaker.on = False
        pages = timeline(day, plan, scripts, short, speaker)
    seconds = measure(pages)
    step(f"voice ready, the video will be {seconds:.0f} s")
    home, checks, used = build_pages(pages, day, plan, second)
    step("pages ready")
    with tempfile.TemporaryDirectory() as folder:
        video = render(pages, folder, level=speaker.on)
    step(f"film ready, {len(video) / 1e6:.0f} MB, {calls[0]} AI calls")
    notes = [speaker.note] if speaker.note else []
    if own < len(top):
        notes.append(f"{len(top) - own} of {len(top)} top stories use the text of the post (article not readable or not confirmed by the check)")
    return {"video": video, "seconds": seconds, "thumb": thumbnail(home), "texts": make_texts(day, plan, pages, used), "note": " · ".join(notes),
            "checks": checks, "stories": sum(len(ds) for _, ds in plan["sections"]), "sections": [(k, len(ds)) for k, ds in plan["sections"]],
            "minutes": (time.time() - t0) / 60, "calls": calls[0]}


class TooFew(RuntimeError):
    pass


# ------------------------------------------------------------------ time, results, Telegram
READY_MARGIN = timedelta(minutes=15)                              # upload + Facebook needs at least 10 min for a scheduled video


def planned_time(day):
    """ROUNDUP_LONG_TIME_NY on the morning after the news day (UTC)."""
    h, m = (int(x) for x in ROUNDUP_LONG_TIME_NY.split(":"))
    nxt = day + timedelta(days=1)
    return datetime(nxt.year, nxt.month, nxt.day, h, m, tzinfo=ZoneInfo(SLOT_TIMEZONE)).astimezone(timezone.utc)


def post_time(day):
    """The planned time. Not ready by then -> as soon as it is ready (15 minutes from now). The Shorts do not move it."""
    return max(planned_time(day), M.now_utc() + READY_MARGIN)


def save_result(day_s, res):
    data = M.load_long_file()
    data[day_s] = res
    for k in sorted(data)[:-10]:
        data.pop(k)
    with open(M.LONG_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)


def small_copy(video, seconds):
    """The whole video small enough for Telegram (1280x720)."""
    if len(video) <= TELEGRAM_MB * 1e6:
        return video
    rate = int(TELEGRAM_MB * 8e6 / seconds * .93 - 96e3)
    with tempfile.TemporaryDirectory() as folder:
        a, b = os.path.join(folder, "a.mp4"), os.path.join(folder, "b.mp4")
        with open(a, "wb") as f:
            f.write(video)
        subprocess.run([M.ffmpeg_exe(), "-y", "-loglevel", "error", "-i", a, "-vf", "scale=1280:720", "-c:v", "libx264", "-preset", "fast",
                        "-b:v", str(rate), "-maxrate", str(int(rate * 1.3)), "-bufsize", str(rate * 2), "-c:a", "aac", "-b:a", "96k",
                        "-movflags", "+faststart", b], check=True)
        with open(b, "rb") as f:
            return f.read()


def send_video(day, mk, caption):
    small = small_copy(mk["video"], mk["seconds"])
    j = M.tg("sendVideo", chat_id=M.TG_CHAT, supports_streaming="true", width=1280, height=720, duration=int(mk["seconds"]),
             caption=caption[:1000], files={"video": (M.file_name(day, "long", ext="mp4"), small, "video/mp4"),
                                            "thumbnail": ("t.jpg", tiny(mk["thumb"]), "image/jpeg")})
    if not j.get("ok"):
        raise RuntimeError("Telegram did not take the video: " + str(j.get("description")))
    msg = j.get("result") or {}
    got = msg.get("video") or msg.get("document") or {}
    M.tg("sendMessage", chat_id=M.TG_CHAT, reply_to_message_id=msg.get("message_id"),
         text=f"👆 Tap here to jump to the long video of {day:%b} {day.day} ({clock(int(mk['seconds']))} min, {len(small) / 1e6:.0f} MB).")
    # a receipt that can be read on GitHub (no chat id, nothing private)
    print(f"::notice title=Long video delivered::{day} · message {msg.get('message_id')} · {'video' if msg.get('video') else 'file'} · "
          f"{got.get('duration')} s · {got.get('file_size')} bytes · {mk['stories']} stories · note: {mk['note'] or 'none'}", flush=True)
    return len(small) < len(mk["video"])


def tiny(jpg):
    im, out = Image.open(io.BytesIO(jpg)), io.BytesIO()
    im.thumbnail((320, 180))
    im.save(out, "JPEG", quality=85)
    return out.getvalue()


def send_sample(day, mk, what):
    """Thumbnail, the full video, and the title + description. Bot chat only."""
    M.tg("sendDocument", chat_id=M.TG_CHAT, caption=f"🖼 Thumbnail of the long video · {day:%b} {day.day}",
         files={"document": (M.file_name(day, "long", "thumbnail"), mk["thumb"], "image/jpeg")})
    size = len(mk["video"]) / 1e6
    small = send_video(day, mk, f"🎬 {what} · news of {day:%A, %b} {day.day} · {clock(int(mk['seconds']))} min · {mk['stories']} stories · "
                       f"made in {mk['minutes']:.0f} min\n🕒 On a real day it goes live at {M.both_times(planned_time(day))}" + (f"\n⚠️ {mk['note']}" if mk["note"] else "")
                       + ("" if size <= TELEGRAM_MB else f"\nℹ️ Telegram takes at most 50 MB, so this copy is 720p. The real file is 1080p ({size:.0f} MB)."))
    esc = html.escape
    M.tg_text(f"📝 <b>Title</b>\n{esc(mk['texts']['yt_title'])}\n\n<b>Description</b>\n{esc(mk['texts']['yt_description'])[:3700]}")
    M.tg_text("🔎 <b>Picture check</b>\n" + esc("\n".join(mk["checks"]))[:3800])
    return small


def send_notice(state, res, thumb):
    """Thumbnail, title, time and links to the Notices channel (no channel: bot chat). True = sent."""
    yt, fb = res["yt"], res["fb"]
    links = [f'<a href="{x["url"]}">{name}</a>' for name, x in (("YouTube", yt), ("Facebook", fb)) if x.get("url")]
    if not links:
        return False
    links += [name + " ❌" for name, x in (("YouTube", yt), ("Facebook", fb)) if x.get("state") == "error"]
    at = datetime.fromisoformat(res["post_at"])
    text = (f"🎬 <b>Long video uploaded</b> · {clock(int(res['seconds']))} min · {res['stories']} stories\n{html.escape(res['title'])}\n\n"
            f"🕒 Goes live {M.both_times(at)} · {M.ny_date_text(at)}\n🔗 {' · '.join(links)} (links open when it is live)")
    for chat in dict.fromkeys(c for c in (state.get("log_channel"), M.TG_CHAT) if c):
        if M.tg("sendPhoto", chat_id=chat, caption=text[:1024], parse_mode="HTML",
                files={"photo": ("long.jpg", thumb, "image/jpeg")}).get("ok"):
            return True
    return False


def upload(state, day, mk):
    """YouTube + Facebook, scheduled. One platform failing never stops the other. Returns the result for state/longvideo.json."""
    import uploads as U
    U.JOB_START, U.JOB_SAFE_MINUTES = JOB_START, 80      # this job has 90 minutes
    at, texts = post_time(day), mk["texts"]
    res = {"built_at": M.now_utc().isoformat(), "post_at": at.isoformat(), "title": texts["yt_title"], "seconds": round(mk["seconds"], 1),
           "stories": mk["stories"], "note": mk["note"]}
    for key, ready, go in (("yt", U.youtube_ready, lambda: U.youtube_upload(mk["video"], texts, at, long=True)),
                           ("fb", U.facebook_long_ready, lambda: U.facebook_long_upload(mk["video"], mk["thumb"], texts, at))):
        why = ready()
        try:
            res[key] = {"state": why} if why else go()
        except Exception as e:
            log("Long video upload failed:", key, e)
            res[key] = {"state": "error", "error": str(e)[:300]}
        save_result(day.isoformat(), res | {"yt": res["yt"], "fb": res.get("fb") or {"state": "error", "error": "not tried"}})
    failed = [n for n, k in (("YouTube", "yt"), ("Facebook", "fb")) if res[k]["state"] == "error"]
    if failed or not (res["yt"].get("id") or res["fb"].get("id")):
        try:
            send_video(day, mk, f"⚠️ Long video · {' and '.join(failed) or 'no platform'} did not take it: "
                       + " · ".join(res[k].get("error", "")[:200] for k in ("yt", "fb") if res[k].get("error")) + "\nPost it by hand if you like.\n\n"
                       + texts["yt_title"])
        except Exception as e:
            log("Long video to Telegram failed:", e)
    if res["yt"].get("id"):
        U.youtube_thumbnails([(res["yt"], mk["thumb"])])
        if res["yt"].get("thumb") != "set":
            M.tg("sendDocument", chat_id=M.TG_CHAT, parse_mode="HTML",
                 caption=f'🖼 <b>Set the thumbnail of the long video by hand</b>\n<a href="https://studio.youtube.com/video/{res["yt"]["id"]}/edit">'
                         f"YouTube Studio</a> → Thumbnail\n<i>Why: {html.escape(str(res['yt'].get('thumb')))[:300]}</i>",
                 files={"document": (M.file_name(day, "long", "thumbnail"), mk["thumb"], "image/jpeg")})
    res["notice"] = send_notice(state, res, mk["thumb"])
    return res


def run(day_s, test=False, sample=False):
    day = datetime.fromisoformat(day_s).date()
    if not sample:
        if not M.long_on(day_s) or day_s in ROUNDUP_HOLD_DAYS:
            return log("Long video: off for", day_s)
        done = M.load_long_file().get(day_s) or {}
        if not test and (done.get("yt") or {}).get("id"):
            return log("Long video: already made for", day_s)
    state = M.load_state()
    M.PHOTO_MEM = state.setdefault("photo_memory", {})
    if sample:
        M.tg_text(f"🎬 <b>Sample of the long video</b> · news of {day:%A, %b} {day.day}\n🧪 Test only: nothing is uploaded.")
    try:
        mk = make(day, state)
    except TooFew as e:
        log("Long video: not made,", e)
        if test or sample:
            M.tg_text(f"🎬 No long video for {day_s}: {e}.")
        else:
            save_result(day_s, {"built_at": M.now_utc().isoformat(), "skipped": str(e)})
        return
    if test or sample:
        send_sample(day, mk, "SAMPLE" if sample else "TEST")
        return log("Long video: sent to the bot chat, nothing uploaded")
    save_result(day_s, upload(state, day, mk))


def cli():
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", required=True)
    ap.add_argument("--test", action="store_true")
    a = ap.parse_args()
    word, _, rest = a.day.rpartition(" ")                # "2027-01-01", "long 2026-12-26" (sample) or "onlylong 2027-01-01" (no Shorts that day)
    if word not in ("", "long", "onlylong") or not re.fullmatch(r"\d{4}-\d\d-\d\d", rest):
        return log("Long video: nothing to do for", a.day)
    sample = word == "long"
    try:
        import roundup
        roundup.use_design_fonts()
        run(rest, a.test, sample)
    except Exception as e:
        traceback.print_exc()
        M.tg_text(f"⚠️ The long video for {rest} failed (the Shorts are not touched): <code>{html.escape(str(e))[:500]}</code>")
        if not (a.test or sample):
            save_result(rest, {"built_at": M.now_utc().isoformat(), "error": str(e)[:300]})
        sys.exit(1)


if __name__ == "__main__":
    cli()
