"""The new Shorts (docs/NEW_YEAR_UPDATE.md, Stage 1 + 2): voice + moving map, and the new thumbnail.

The look (sizes, colours, positions, movement) is ONLY in newyear_design.py. This file picks the best stories, the picture
of each story (photo box, key facts card or only the map), the camera, the voice and the timing.
make_part() -> video + thumbnail of one part. Used by roundup.py when ROUNDUP_STYLE / ROUNDUP_THUMB are on, and by the
sample run ("shorts YYYY-MM-DD" -> bot chat, nothing uploaded).
"""
import io
import os
import re
import subprocess
import tempfile
import time
import wave

import numpy as np
from PIL import Image, ImageFilter

import main as M
from settings import *                                   # noqa: F401,F403
os.environ.setdefault("FONT_DIR", M.FONT_DIR)
os.environ.setdefault("LOGO", M.LOGO_FILE)
os.environ.setdefault("MAP_DATA", M.MAP_FILE)
import newyear_design as ND                              # noqa: E402  (THE design: use as it is)
from newstext import numbers_in, story_text              # noqa: E402
import voice as V                                        # noqa: E402
log = M.log

FR, SR = ND.FR, V.SR
MAX_SECONDS = 60                 # the owner's rule for the new Shorts
MIN_STORY = 5.6                  # seconds per story, so the movement has time
SWAP = 11                        # frames of one swap (red lines + whoosh)
VOICE_AT = .35                   # the voice starts this long after the swap
PAUSES = (1.2, .95)              # voice + this = one story (.35 before the voice, .6 or more after it)
FAST = 1.15                      # fastest voice
BOX = (64, 306)                  # photo box and key facts card (as in the sample)
BOX_W, BOX_H, CARD_W = 660, 372, 700
STILL_AT = 4                     # second of the still the AI looks at

NAMES = {"United States of America": "United States", "Dem. Rep. Congo": "DR Congo", "Dominican Rep.": "Dominican Republic",
         "Central African Rep.": "Central African Republic", "S. Sudan": "South Sudan", "W. Sahara": "Western Sahara",
         "Bosnia and Herz.": "Bosnia and Herzegovina", "Eq. Guinea": "Equatorial Guinea", "N. Cyprus": "Northern Cyprus",
         "Solomon Is.": "Solomon Islands", "Marshall Is.": "Marshall Islands", "Falkland Is.": "Falkland Islands",
         "Antigua and Barb.": "Antigua and Barbuda", "St. Kitts and Nevis": "Saint Kitts and Nevis",
         "St. Vin. and Gren.": "Saint Vincent"}
NOT_A_TOWN = re.compile(r"\b(coast|region|border|area|sea|strait|gulf|ocean|lake|province|county|state|north\w*|south\w*|"
                        r"east\w*|west\w*|central|waters|airspace|desert|valley|peninsula|island|islands)\b", re.I)


# ------------------------------------------------------------------ the map can also be a photo or empty
_gmap = ND.gmap


class PhotoCam:
    """A story without a country: the photo fills the picture (photo_mv of the design) in place of the map."""
    def __init__(s, photo): s.bg = ND.photo_mv(np.asarray(photo), ND.S2, 1190)


def _map_or_photo(size, c, an, hot, sec):
    return c.bg(sec) if isinstance(c, PhotoCam) else _gmap(size, c, an, hot, sec)


ND.gmap = _map_or_photo


# ------------------------------------------------------------------ stories
def best_stories(posts, n=None):
    """The n most important stories, most important first (same importance: the order of the plan)."""
    return sorted(posts, key=lambda d: -(d.get("importance") or 6))[:n or ROUNDUP_SHORT_STORIES]


def where(d):
    """{"hot": country on the map, "label": text, "pin": (lon, lat) or None} or a region, or None = no country (never guess)."""
    post = dict(d.get("img_post") or {}, headline=d["headline"], label=d.get("label", ""))
    try:
        card = M.map_card(post) if post.get("location") else None
    except Exception as e:
        log("Short: no place for", d["headline"], e)
        card = None
    if not card:
        return None
    if not card.get("country"):                          # "Red Sea": the map there, nothing red
        return {"hot": None, "label": card["location"].upper(), "pin": None, "span": card.get("span") or 30,
                "at": (card["lon"], card["lat"])}
    hot = card["country"]
    if hot not in dict(ND.C):
        return None
    country = NAMES.get(hot, hot)
    town = str(card.get("location") or "").split(",")[0].strip()
    asked = str(post.get("location") or "").split(",")[0].strip()
    exact = (card.get("pin", True) and M._norm(town) == M._norm(asked) and not M.map_country_named(town)
             and re.search(rf"(?<![a-z0-9]){re.escape(M._norm(town))}(?![a-z0-9])", M._norm(story_text(d)))   # said in the news
             and M._norm(town) != M._norm(card.get("state") or "") and not NOT_A_TOWN.search(town))
    if exact:
        label = f"{town}, {country}" if len(town) + len(country) <= 26 else town
        return {"hot": hot, "label": label.upper(), "pin": (card["lon"], card["lat"])}
    return {"hot": hot, "label": country.upper(), "pin": None}


def photos_of(d):
    bg = d.get("bg") or {}
    return [p for p in bg.get("photos") or [] if p.get("url") or p.get("tg_file_id")] \
        if bg.get("type") in ("photo", "people") else []


def load(d):
    """(photo, its record) or (None, None)."""
    for p in photos_of(d)[:1]:
        try:
            return M.load_photo(p), p
        except Exception as e:
            log("Short: photo not loaded:", d["headline"], e)
    return None, None


def credit_line(p, d, width=952):
    """"File photo: MartinD / Wikimedia (CC BY-SA 4.0)" - fits on one line."""
    c = str((p or {}).get("credit") or "").replace("Wikimedia Commons", "Wikimedia").strip()
    c = re.sub(r"\s*\([^()]*[^\x00-\u024f–—’…][^()]*\)", "", c)          # letters the font does not have
    c = re.sub(r"[^\x00-\u024f–—’…]+", "", c).strip()
    if not c:
        return ""
    head = "File photo: " if (d.get("bg") or {}).get("file_photo") else "Photo: "
    who, slash, rest = c.partition(" / ")
    room = width - ND.F("Medium", ND.CREDIT).getlength(" · Map: Natural Earth")
    while ND.F("Medium", ND.CREDIT).getlength(head + who + slash + rest) > room and len(who) > 8:
        who = who[:-2].rstrip(" .…") + "…"
    return head + who + slash + rest


CONTENT_PROMPT = """You prepare a short news video of a neutral news page. For each story write tiny on-screen texts.
Use ONLY facts written below for THAT story. Never add, guess, combine or calculate anything. Nothing may contradict the headline.

{stories}

Return ONLY JSON:
{{"cover": "story 1 as a short headline, max {chars} characters, same facts, plain neutral words, if only one side claims it say who; no ending period",
 "stories": [{{"n": 1,
   "topic": "2 or 3 words that name the STORY like a news programme would (e.g. SERBIA ELECTION, CHIP EXPORT BILL); never describe a photo; no numbers",
   "card_title": "1 to 3 words, title of the facts (e.g. THE RESCUE)",
   "numbers": [["26", "miners rescued"]],
   "fact": "ONE short fact, max 10 words, not already in the headline"}}]}}
"numbers": 0 to 3 important numbers of the story: digits exactly as in the text (max 6 characters) + 1 to 4 words saying what it
is. Never a date, a year, an age or an address. Use [] when there is no good number."""

def clean_facts(raw, d, width=CARD_W, source=""):
    """(card title, items for factcard) checked in code: numbers must be in the story (or its reports), everything must
    fit; or None."""
    known = numbers_in(story_text(d) + " " + source)
    title = re.sub(r"\s+", " ", str(raw.get("card_title") or "")).strip(" .:").upper() or "KEY FACTS"
    while ND.F("Bold", 28).getlength(title) > width - 80 and " " in title:
        title = title.rsplit(" ", 1)[0]
    good = []
    for x in raw.get("numbers") or []:
        if not (isinstance(x, (list, tuple)) and len(x) == 2):
            continue
        v, what = str(x[0]).strip(), re.sub(r"\s+", " ", str(x[1])).strip(" .")
        if v and what and len(v) <= 7 and len(what.split()) <= 5 and numbers_in(v) and numbers_in(v) <= known:
            good.append((v, what))
    for n in range(min(3, len(good)), 0, -1):            # as many as fit side by side
        w = (width - 40) / n - 24
        fl = ND.F("Medium", 30 if n > 1 else 36)
        ok = [g for g in good if ND.F("Bold", 104).getlength(g[0]) <= w
              and all(fl.getlength(q) <= w for q in g[1].split()) and len(ND.wrap(g[1], fl, w)) <= 3]
        if len(ok) >= n:
            return title, ok[:n]
    for fact in [raw.get("fact")] + list(d.get("key_points") or []):
        fact = re.sub(r"\s+", " ", str(fact or "")).strip().rstrip(".")
        if fact and len(fact.split()) <= 10 and numbers_in(fact) <= known:
            return title, [("", fact)]
    return None


def cover_lines(text, size=60):
    return ND.balance(text, ND.F("Bold", size), 950)


def content(posts):
    """The small texts of all stories of a part (ONE AI call). AI down -> the post's own key points."""
    lines = []
    for n, d in enumerate(posts, 1):
        lines.append(f"STORY {n}\nHeadline: {d['headline']}\nText: {d.get('summary', '')}\nPoints: "
                     + " | ".join(str(k) for k in d.get("key_points") or []))
    raw = {}
    try:
        raw = M.gemini_json(CONTENT_PROMPT.format(stories="\n\n".join(lines), chars=75), temperature=.2,
                            check=lambda a: isinstance(a.get("stories"), list))
    except Exception as e:
        log("Short texts: AI failed, using the key points:", e)
    by_n = {}
    for i, x in enumerate(raw.get("stories") or [], 1):
        if isinstance(x, dict):
            by_n[int(x["n"]) if str(x.get("n", "")).isdigit() else i] = x
    out = []
    for n, d in enumerate(posts, 1):
        x = by_n.get(n, {})
        out.append({"photo_title": box_title(x.get("topic"), d, d.get("bg") or {}), "facts": clean_facts(x, d)})
    return cover_news(posts[0], raw.get("cover")), out


BRAND = "7 SEAS NEWS"


def box_title(topic, d, bg):
    """The words above the photo: the person's name, else the topic of the story ("SERBIA ELECTION"), else the brand name. Never a
    description of the photo. A file photo next to news of an attack or a crash gets the brand name: with the topic it would look like
    a photo of that event."""
    names = (d.get("img_post") or {}).get("people") or []
    if bg.get("type") == "people" and len(names) == 1:
        t = names[0]
    else:
        t = re.sub(r"\s+", " ", str(topic or "")).strip(" .:")
        said = re.findall(r"[a-z]+", M.plain(story_text(d)).lower())
        words = re.findall(r"[a-z]+", M.plain(t).lower())
        known = [w for w in words if any(w[:4] == x[:4] for x in said)]          # serbia / serbian
        if not 1 <= len(words) <= 4 or re.search(r"\d", t) or len(known) * 2 < len(words) or M.banned_words_in({"headline": t}) \
                or M.sensitive_words_in({"headline": t}) \
                or (bg.get("file_photo") and M.serious_story({"headline": d["headline"], "label": d.get("label")})):
            t = BRAND
    return t.upper() if ND.F("SemiBold", 25).getlength(t.upper()) <= BOX_W - 90 else BRAND


def cover_news(d, short=None):
    """Main news of the cover: the published headline if it fits in 3 lines, else the AI's shorter one if it is safe,
    else the headline itself (made smaller by make_cover)."""
    h = d["headline"].strip().rstrip(".")
    if len(cover_lines(h)) <= 3:
        return h
    s = re.sub(r"\s+", " ", str(short or "")).strip().rstrip(".")
    test = {"headline": s}
    if s and len(cover_lines(s)) <= 3 and len(s.split()) >= 4 and numbers_in(s) <= numbers_in(story_text(d)) \
            and not M.banned_words_in(test) and not M.sensitive_words_in(test):
        return s
    return h


# ------------------------------------------------------------------ pictures
def fit(photo, w, h, face=False):
    return M.cover(photo.convert("RGB"), w, h, .12 if face else .4)


def box_photo(photo, face):
    """The picture for the photo box. A tall portrait would be cut to the eyes in the wide box: head and shoulders stand big in the
    middle and the sides melt softly into the blurred background of the same photo (no hard edge)."""
    if not face or photo.width >= photo.height:
        return fit(photo, 1208, 680, face)
    photo = photo.convert("RGB")
    h = 650                                              # the box shows about 990 x 558 of this 1208 x 680 picture: 86 % of the photo
    w = round(photo.width * h / photo.height)
    big = photo.resize((w, h), Image.LANCZOS)
    y = 62                                               # first row that is seen: the top of the head is never cut
    big = np.asarray(big.crop((0, 0, w, 680 - y)), np.float32)
    strip, back = max(2, round(photo.width * .08)), Image.new("RGB", (1208, 680))      # each side = the photo's own edge, blurred
    for x0, at_ in ((0, 0), (photo.width - strip, 604)):
        back.paste(photo.crop((x0, 0, x0 + strip, round(photo.height * .95))).resize((604, 680), Image.LANCZOS), (at_, 0))
    out = np.asarray(back.filter(ImageFilter.GaussianBlur(26)), np.float32)
    far = np.clip((abs(np.arange(1208) - 604) - w * .3) / 420, 0, 1)
    out = out * (1 - .55 * far)[None, :, None]           # a little darker towards the sides
    t = np.clip(np.minimum(np.arange(w), np.arange(w)[::-1]) / (w * .24), 0, 1)
    m = (t * t * (3 - 2 * t))[None, :, None]             # soft on both sides
    x = (1208 - w) // 2
    out[:y, x:x + w] = out[:y, x:x + w] * (1 - m) + big[:1] * m
    out[y:y + len(big), x:x + w] = out[y:y + len(big), x:x + w] * (1 - m) + big * m
    return Image.fromarray(out.clip(0, 255).astype(np.uint8))


def camera(hot, top, bottom=1050, wide=False):
    """Camera on the whole country, inside the free room between `top` and the title."""
    P = dict(ND.C)[hot]
    big = max(P, key=lambda p: np.ptp(p[:, 0]) * np.ptp(p[:, 1]))
    least = min(9, max(1.6, 4 * max(np.ptp(big[:, 0]), np.ptp(big[:, 1]))))    # small countries: closer
    x0, x1 = (300, 780) if wide else (220, 860)
    if wide:
        top, bottom = top + 30, bottom - 20
    return ND.frame(hot, (x0, top, x1, bottom), ND.S2, least=least)


def label_spot(lw, box, top):
    """Place for the country's name: on the country if there is room, else next to it (never over a small country)."""
    x0, y0, x1, y1 = box
    cx, cy, h = (x0 + x1) / 2, (y0 + y1) / 2, 58
    spots = ([(cx - lw / 2, cy - h / 2)] if x1 - x0 >= lw + 40 and y1 - y0 >= 150
              and x1 - x0 < 2.6 * (y1 - y0) else []) + [
        (x1 + 16, cy - h / 2), (x0 - 16 - lw, cy - h / 2), (cx - lw / 2, y1 + 14), (cx - lw / 2, y0 - 14 - h)]
    for x, y in spots:
        if 56 <= x and x + lw <= 1024 and top - 40 <= y and y + h <= 1112:
            return x, y
    return min(max(56, cx - lw / 2), 1024 - lw), min(max(top - 40, cy - h / 2), 1112 - h)


def story_page(cat, d, text, photo, rec, i, n, typing, use=("photo", "card"), wide=False):
    """(at(sec, T), kind). kind: "photo" (box), "card", "map" or "full" (photo fills the picture)."""
    place = where(d) if "place" not in text else text["place"]
    text["place"] = place
    show = "photo" if photo is not None and "photo" in use else "card" if text["facts"] and "card" in use else "map"
    face = (d.get("bg") or {}).get("type") == "people"
    src = ", ".join(d.get("sources") or [])
    while ND.F("Medium", 27).getlength("Sources: " + src) > 952 and "," in src:
        src = src.rsplit(",", 1)[0]
    draw, height = [], 0
    full = place is None and photo is not None and "photo" in use
    if show == "photo" and not full:
        frame = ND.box_frame(BOX_W, BOX_H, text["photo_title"], "")
        clip = ND.pan(box_photo(photo, face), BOX_W, BOX_H)
        draw.append(lambda f, s: ND.unfold(f, *BOX, frame, clip, s - 1.2))
        height = BOX_H + ND.HD
    elif show == "card" or (full and text["facts"] and "card" in use):
        card, height = ND.factcard(*text["facts"], CARD_W)
        draw.append(lambda f, s: card(f, *BOX, s - 1.6))
    top = BOX[1] + height + 74 if height else 430
    credits = [credit_line(rec, d)] if show == "photo" else []
    if full:
        cam, an, hot, kind = PhotoCam(fit(photo, 1210, 1333, face)), (0, 0), None, "full"
    else:
        credits.append("Map: Natural Earth")
        kind = show
        if place is None:                                # nothing known: the quiet world map, no country, no label
            cam, an, hot = ND.Cam((0, 20, 200), (10, 25, 150), .003), (540, (top + 1050) / 2), None
        elif place["hot"] is None:                       # a sea or a region
            lon, lat = place["at"]
            cam, an, hot = ND.Cam((lon, lat * .8, min(200, place["span"] * 2.6)), (lon, lat, place["span"] * 1.2), .003), \
                (540, (top + 1050) / 2), None
        else:
            hot = place["hot"]
            cam, an, box = camera(hot, top, wide=wide)
        if place:
            lab = ND.place(place["label"])
            lw = ND.tagl(place["label"], 34, (4, 4, 5))[1].shape[1]
            if place["pin"]:
                lon, lat = place["pin"]
                px, _ = ND.xy(cam, ND.S2, an, 6, lon, lat)
                side = 30 if px + 30 + lw <= 1030 else -30 - lw

                def pin(f, s):
                    if s > 1.5:
                        x, y = ND.xy(cam, ND.S2, an, s, lon, lat)
                        ND.rings(f, x, y, s - 1.5)
                        lab(f, min(max(20, x + side), 1060 - lw), y - 29, s - 1.7)
                draw.insert(0, pin)
            else:
                x, y = label_spot(lw, box, top) if hot else (540 - lw / 2, an[1] - 29)
                draw.insert(0, lambda f, s: lab(f, x, y, s - 1.7))

    def extra(f, s):
        for fn in draw:
            fn(f, s)
    at = ND.shortnews(cat, d["headline"], src, " · ".join(c for c in credits if c), i, n, cam, an, hot, extra, typing)
    return at, kind


STILL_PROMPT = """You check one picture of a news video before it is published. It has a headline, a map or a photo, a small box
(photo with a title, or key facts) and small source lines.
The story: {headline}
Place of the story: {place}
What is in the box: {box}
Answer only about real, visible mistakes. A dark style, a map that fades to black and small source lines are normal.
Return ONLY JSON: {{"text_ok": false if a text is cut off, covered or unreadable, else true,
"country_ok": false if the red country is mostly covered or outside the picture, or clearly the wrong country, else true (true if there is no map),
"photo_ok": false if the photo or its title clearly does not fit the story, or shows a wrong person, or shows people who smile, pose or have fun
while the story is about death, injury, crime, war or a disaster (portraits of a politician named in the headline are fine), else true (true if there is no photo),
"problem": "max 12 words, or empty"}}"""
AI = {"stop": False}


def look(prompt, frame):
    """The AI's answer about a picture, or None (AI off or busy: the picture stays as it is)."""
    if AI["stop"] or not M.GEMINI_KEY:
        return None
    im = Image.fromarray(frame)
    im.thumbnail((1280, 1280))                            # a Short: 720x1280, the long video: 1280x720
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    try:
        return M.gemini_json(prompt, temperature=.1, image=buf.getvalue())
    except Exception as e:
        log("Short: picture check failed:", e)
        AI["stop"] = "429" in str(e)
        return None


def checked_page(cat, d, text, photo, rec, i, n, typing):
    """The page of one story after the AI looked at its still: not good -> other camera or no box, then one more look."""
    def ask(at, kind):
        return look(STILL_PROMPT.format(headline=d["headline"], place=(text["place"] or {}).get("label") or "not known",
                                        box={"photo": f"photo, title {text['photo_title']!r}", "full": "photo, no box",
                                             "card": f"key facts {text['facts']}", "map": "nothing"}[kind]), at(STILL_AT, 6))
    bad = lambda a: [k for k in ("text_ok", "country_ok", "photo_ok") if a and a.get(k) is False]
    use, wide = ("photo", "card"), False
    at, kind = story_page(cat, d, text, photo, rec, i, n, typing)
    a = ask(at, kind)
    if a is None:
        return at, kind, "not checked"
    if not bad(a):
        return at, kind, "ok"
    why = str(a.get("problem") or ", ".join(bad(a)))[:90]
    log("Short: still not good:", why, "|", d["headline"])
    if "photo_ok" in bad(a) and kind in ("photo", "full"):
        use = ("card",)
    if set(bad(a)) - {"photo_ok"}:
        wide = True
    at, kind = story_page(cat, d, text, photo, rec, i, n, typing, use, wide)
    a = ask(at, kind)
    if bad(a):                                           # still not good: only the map, nothing on it
        at, kind = story_page(cat, d, text, photo, rec, i, n, typing, (), True)
        return at, kind, f"only the map ({why})"
    return at, kind, f"changed ({why})"


# ------------------------------------------------------------------ cover = thumbnail
COVER_PROMPT = """This photo is the big background of a news video cover (text goes on the dark lower part).
Story of the photo: {headline}
Return ONLY JSON: {{"ok": true if the photo is clear, bright enough, shows something recognisable that fits the story (people, building,
vehicle, place), false for an empty sky, a nearly black or blurred photo, or a photo that does not fit, "problem": "max 10 words"}}"""


def clear_enough(im):
    """Not a dark photo and not an empty surface (sky, sea): checked on the visible upper part."""
    g = np.asarray(im.convert("L").resize((121, 133)), float)[:85]
    return g.mean() > 48 and g.std() > 26


def cover_map(d, place):
    """The map as the cover picture: the country red, with its name."""
    size = (1210, 1333)
    if place and place["hot"]:
        cam, an, box = ND.frame(place["hot"], (190, 470, 1020, 960), size, least=3)
        hot = place["hot"]
    elif place:
        cam, an, hot = ND.Cam((*place["at"], 200), (*place["at"], place["span"]), 0), (605, 700), None
        box = (605, 700, 605, 700)
    else:
        return Image.fromarray(_gmap(size, ND.Cam((0, 20, 200), (10, 25, 150), 0), (605, 700), None, 3))
    fr = _gmap(size, cam, an, hot, 3)
    lab = place["label"].split(",")[-1].strip()
    lw = ND.tagl(lab, 54, (4, 4, 5))[1].shape[1]
    x = min(max(80, (box[0] + box[2]) / 2 - lw / 2), 1130 - lw)
    y = (box[1] + box[3]) / 2 - 46 if box[3] - box[1] > 260 else box[3] + 20
    ND.place(lab, 54)(fr, x, min(y, 960), 3)
    return Image.fromarray(fr)


def cover_picture(posts, texts, loaded, size=(1210, 1333), as_map=None):
    """(picture, photo record or None): the main story's photo, else another big story's photo, else the map."""
    first = posts[0].get("importance") or 6
    looks = 0
    for d, (photo, rec) in zip(posts, loaded):
        if photo is None or (d.get("importance") or 6) < first - 1:
            continue
        if d is not posts[0] and (d.get("bg") or {}).get("type") == "people":
            continue                                     # never a person next to the headline of another story
        im = fit(photo, *size, (d.get("bg") or {}).get("type") == "people")
        if photo.width < 500 or not clear_enough(im) or looks >= 3:
            continue
        looks += 1
        a = look(COVER_PROMPT.format(headline=d["headline"]), np.asarray(im))
        if a and a.get("ok") is False:
            log("Cover photo not used:", a.get("problem"), "|", d["headline"])
            continue
        return im, rec
    if "place" not in texts[0]:
        texts[0]["place"] = where(posts[0])
    return (as_map or cover_map)(posts[0], texts[0]["place"]), None


def make_cover(cat, news, day, picture):
    """The page `cover` of the design. A headline that needs more than 3 lines is set smaller, never cut."""
    size = 60
    while len(cover_lines(news, size)) > 3 and size > 34:
        size -= 2
    keep = ND.F("Bold", 60)
    ND._f["Bold", 60] = ND.F("Bold", size)               # the cover asks for Bold 60: give it the size that fits
    try:
        return ND.cover(cat, news, f"{day:%b}".upper(), str(day.day), picture)
    finally:
        ND._f["Bold", 60] = keep


def thumb_jpg(cover):
    out = io.BytesIO()
    Image.fromarray(cover(3)).save(out, "JPEG", quality=90, optimize=True)
    return out.getvalue()


# ------------------------------------------------------------------ sound + film (timing of docs/new-year-samples/sample_video.py)
def whoosh(d=.5):
    n = int(d * SR)
    x = np.random.default_rng(3).normal(size=n)
    t = np.linspace(0, 1, n)
    y = np.zeros(n)
    s = 0
    al = .06 + .4 * np.sin(np.pi * t) ** 2
    for k in range(n):
        s += al[k] * (x[k] - s)
        y[k] = s
    y *= np.sin(np.pi * t ** .8) ** 2
    y /= abs(y).max()
    b, o = int(.25 * SR), int(.2 * SR)
    q = np.arange(b) / SR
    y[o:o + b] += .6 * np.sin(2 * np.pi * 75 * q) * np.exp(-14 * q)
    return y / abs(y).max() * float(ROUNDUP_GAP_VOLUME)


class Film:
    """Frames -> ffmpeg, sounds -> one track."""
    def __init__(s, size, folder):
        s.w, s.h = size
        s.n, s.sounds, s.dir = 0, [], folder
        s.last = np.zeros((s.h, s.w, 3), np.uint8)
        yy, xx = np.mgrid[0:s.h, 0:s.w]
        s.d = (xx + ND.K * yy).astype(np.float32)
        s.wh = whoosh() if str(ROUNDUP_GAP_SOUND).lower() == "whoosh" else None
        s.err = open(os.path.join(folder, "ffmpeg.txt"), "w+b")
        s.p = subprocess.Popen([M.ffmpeg_exe(), "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s",
                                f"{s.w}x{s.h}", "-r", str(FR), "-i", "-", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                                "-x264-params", "aq-mode=3:aq-strength=1.1:deblock=-1,-1", "-pix_fmt", "yuv420p",
                                os.path.join(folder, "v.mp4")], stdin=subprocess.PIPE, stderr=s.err)

    def put(s, f):
        s.last = f
        s.p.stdin.write(f.tobytes())
        s.n += 1

    def sound(s, a, at=0.):
        if a is not None:
            s.sounds.append((s.n / FR + at, a))

    def swipe(s, new):
        """The swap to the next page: a red line, a dark red line behind it, and the whoosh."""
        old = s.last
        s.sound(s.wh, -.1)
        far = float(s.d.max())
        for k in range(1, SWAP + 1):
            e = (far + 130) * (1 - ND.ease(k / SWAP))
            f = np.where((s.d >= e)[..., None], new, old)
            if k < SWAP:
                f[(s.d >= e - 30) & (s.d < e)] = ND.RED2
                f[(s.d >= e - 92) & (s.d < e - 62)] = (110, 6, 8)
            s.put(f.astype(np.uint8))

    def play(s, at, seconds):
        if s.n:
            s.swipe(at(0))
        for k in range(int(seconds * FR)):
            s.put(at(k / FR))

    def close(s):
        s.p.stdin.close()
        s.p.wait()
        s.err.close()

    def done(s, level):
        s.p.stdin.close()
        if s.p.wait():
            s.err.seek(0)
            raise RuntimeError("ffmpeg failed: " + s.err.read().decode(errors="ignore")[-300:])
        s.err.close()
        return add_sound(s.dir, ["-i", os.path.join(s.dir, "v.mp4")], s.sounds, s.n / FR, level), s.n / FR


def add_sound(folder, video, sounds, seconds, level):
    """One sound track from all sounds [(second, samples)] + the finished pictures -> the MP4 (bytes)."""
    a = np.zeros(int((seconds + .1) * SR))
    for t, x in sounds:
        o = max(0, int(t * SR))
        x = x[:max(0, len(a) - o)]
        a[o:o + len(x)] += x
    a = a / max(1, abs(a).max() / .95)
    wav, out = os.path.join(folder, "a.wav"), os.path.join(folder, "out.mp4")
    with wave.open(wav, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((a * 32767).astype("<i2").tobytes())
    subprocess.run([M.ffmpeg_exe(), "-y", "-loglevel", "error", *video, "-i", wav]
                   + (["-af", "loudnorm=I=-15:TP=-1.5"] if level else [])
                   + ["-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2", "-shortest",
                      "-movflags", "+faststart", out], check=True)
    with open(out, "rb") as f:
        return f.read()


def seconds_of(a):
    return len(a) / SR


def times(first, voices, pause):
    """Seconds of the cover, of each story, and of the whole video."""
    c = max(2.4, .15 + seconds_of(first) + .5) if first is not None else 2.4
    st = [max(MIN_STORY, seconds_of(a) + pause) if a is not None else MIN_STORY for a in voices]
    gap = SWAP / FR
    return c, st, c + sum(st) + 2.2 + gap * (len(st) + 1)


def speak(cat, day, posts):
    """(posts that fit in 60 s, opening voice, voices, seconds of cover + stories, note). Too long -> shorter pauses, faster
    voice, then without the least important story. Voice problem -> no voice at all (note says why)."""
    first, voices, note = None, [None] * len(posts), ""
    pause = PAUSES[0]
    if V.on():
        opening = f"{cat.replace('&', 'and').capitalize().replace('Us ', 'US ')}. {V.say_date(day)}"
        try:
            for speed, pause in ((None, PAUSES[0]), (None, PAUSES[1]), (FAST, PAUSES[1])):
                if speed or first is None:
                    first, voices = V.say(opening, speed), [V.say(d["headline"], speed) for d in posts]
                if times(first, voices, pause)[2] <= MAX_SECONDS:
                    break
        except Exception as e:
            log("Voice failed, the video gets no voice:", e)
            first, voices, note = None, [None] * len(posts), "made without the voice: " + str(e)[:110]
    posts, voices = list(posts), list(voices)
    while times(first, voices, pause)[2] > MAX_SECONDS and len(posts) > 2:
        log("Short too long, left out:", posts.pop()["headline"])
        voices.pop()
    c, st, _ = times(first, voices, pause)
    return posts, first, voices, c, st, note


def make_part(day, part, posts, video=True):
    """One Short: {"video", "seconds", "thumb", "posts", "news", "credits", "note", "checks"}. video=False: only the thumbnail."""
    t0 = time.time()
    AI["stop"] = False
    cat = part["name"]
    posts = best_stories(posts)
    out = {"note": "", "checks": [], "voice": False}
    if video:
        posts, first, voices, c_sec, st_sec, out["note"] = speak(cat, day, posts)
        out["voice"] = first is not None
    news, texts = content(posts)
    loaded = [load(d) for d in posts]
    picture, _ = cover_picture(posts, texts, loaded)
    cover = make_cover(cat, news, day, picture)
    out.update(posts=posts, news=news, thumb=thumb_jpg(cover),
               credits=list(dict.fromkeys(r["credit"] for _, r in loaded if r and r.get("credit"))) + ["Map: Natural Earth"])
    if not video:
        return out
    pages = []
    for i, (d, t, (photo, rec), a) in enumerate(zip(posts, texts, loaded, voices), 1):
        typing = min(1.4, .45 * seconds_of(a)) if a is not None else 1.4
        at, kind, check = checked_page(cat, d, t, photo, rec, i, len(posts), typing)
        pages.append(at)
        out["checks"].append(f"{i}. {kind} · {(t['place'] or {}).get('label') or 'no place'} · {check}")
    with tempfile.TemporaryDirectory() as folder:
        film = Film(ND.S2, folder)
        try:
            film.sound(first, .15)
            film.play(cover, c_sec)
            for at, a, sec in zip(pages, voices, st_sec):
                film.sound(a, SWAP / FR + VOICE_AT)
                film.play(lambda s, at=at, sec=sec: at(s, sec), sec)
            film.play(ND.endpage(ND.S2), 2.2)
        except BaseException:
            film.close()
            raise
        out["video"], out["seconds"] = film.done(level=first is not None)
    log(f"Short {cat}: {len(posts)} stories, {out['seconds']:.1f} s, {len(out['video']) / 1e6:.1f} MB, made in {time.time() - t0:.0f} s")
    return out


def add_credits(texts, credits, tiktok_max=2200):
    """All photo credits with licence + the map in every description (TikTok caption: if it fits)."""
    line = "Photos: " + " · ".join(credits) if len(credits) > 1 else credits[0]
    t = dict(texts)
    t["yt_description"] = t["yt_description"][:4900 - len(line) - 2] + "\n\n" + line
    t["fb_caption"] += "\n\n" + line
    if len(t["tiktok_caption"]) + len(line) + 2 <= tiktok_max:
        t["tiktok_caption"] += "\n\n" + line
    return t
