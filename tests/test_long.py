"""Tests of the long video (bot/longvideo.py, bot/longscript.py) without internet, AI, voice files or uploads.

    python tests/test_long.py            (needs requirements-voice.txt and ffmpeg)
"""
import copy
import datetime
import io
import json
import os
import re
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "bot"))
sys.path.insert(0, HERE)
import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402
import test_shorts as T  # noqa: E402  (offline() and post())
import main as M  # noqa: E402
import longscript as L  # noqa: E402
import longvideo as X  # noqa: E402
import shorts as S  # noqa: E402
import uploads as U  # noqa: E402
import voice as V  # noqa: E402

DAY = datetime.date(2027, 1, 1)
AT = "2027-01-01T15:00:00+00:00"
NOW = datetime.datetime(2027, 1, 2, 6, 0, tzinfo=datetime.timezone.utc)
ND = X.ND


class Swap:
    """with Swap((module, "name", value), ...): changes them and always puts the old ones back."""
    def __init__(s, *what): s.what = what

    def __enter__(s):
        s.old = [(m, n, getattr(m, n)) for m, n, _ in s.what]
        for m, n, v in s.what:
            setattr(m, n, v)

    def __exit__(s, *a):
        for m, n, v in s.old:
            setattr(m, n, v)


def posted(i, headline, imp=7, loc="Bolivia", label="WORLD", photo=False, summary=None):
    d = T.post(i, headline, imp, loc, photo)
    d.update(posted_at=AT, created_at=AT, news_time=AT, label=label, links=[["BBC", f"https://bbc.example/{i}"], ["UPI", f"https://upi.example/{i}"]],
             summary=summary or f"{headline}. Officials confirmed the details on Friday. A new report is planned.")
    d["img_post"]["label"] = label
    return d


NAMES = ("miners bridge harbour stadium railway airport hospital factory museum library market theatre tunnel castle garden vineyard "
         "lighthouse monastery reservoir windmill").split()


def many(n):
    return [posted(i, f"Workers reopen the {w} in Bolivia", 9 - i % 5, label=("CONFLICT", "US POLITICS", "WORLD")[i % 3], photo=i % 4 == 0)
            for i, w in enumerate(NAMES[:n], 1)]


def test_switched_off():
    """ROUNDUP_LONG_VIDEO False = nothing is saved, made or reported, also after ROUNDUP_NEW_FROM."""
    st = {"drafts": {}}
    with Swap((M, "ROUNDUP_LONG_VIDEO", False)):
        assert not M.long_on("2027-01-05") and M.long_report("2027-01-05") == ""
        M.long_save(st, "save_outside", {"items": []})
        assert st == {"drafts": {}}
        X.run("2027-01-05")                              # returns at once: off


def test_days_before_the_start():
    """Switched on, but a news day before ROUNDUP_NEW_FROM: no long video, no line in the daily report."""
    with Swap((M, "ROUNDUP_LONG_VIDEO", True)):
        X.run("2026-12-31")
        assert not M.long_on("2026-12-31") and M.long_report("2026-12-31") == ""


def test_switch():
    with Swap((M, "ROUNDUP_LONG_VIDEO", True)):
        assert M.long_on("2027-01-01") and not M.long_on("2026-12-31")


def cluster_of(title, outlets, k=0):
    now = M.now_utc()
    return {"items": [{"source": s, "title": title, "summary": title + " and more.", "link": f"https://{s}.example/{title}/{k}", "published": now}
                      for s in outlets], "sources": sorted(outlets), "title_kw": set(), "kw": set()}


def test_extra_stories():
    """Saved once, the version with more outlets wins, max 15, never single-outlet, importance 4+ only, real posts are left out."""
    st = {"drafts": {}}
    words = "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike november oscar papa quebec".split()
    with Swap((M, "keywords", lambda t, s="": {w for w in re.findall(r"[a-z]{4,}", t.lower())})):
        L.save_outside(st, cluster_of("volcano erupts near iceland capital", ["BBC"]))
        assert M.ny_now().date().isoformat() not in st.get("long", {}) or not L.day_box(st, M.ny_now().date())["extra"]
        L.save_outside(st, cluster_of("volcano erupts near iceland capital", ["BBC", "UPI"]))
        L.save_outside(st, cluster_of("volcano erupts near iceland capital reykjavik", ["BBC", "UPI", "NPR"], 1))
        extra = L.day_box(st, M.ny_now().date())["extra"]
        assert len(extra) == 1 and len(extra[0]["sources"]) == 3
        for i, w in enumerate(words):
            L.save_outside(st, cluster_of(f"{w}{w} {w}town {w}ville {w}land", ["BBC", "UPI"]))
        assert len(extra) == 15 and "volcano" in extra[0]["titles"][0]
        c = cluster_of("museum opens large gallery wing", ["BBC", "UPI", "NPR"])
        for imp, n in ((3, 0), (4, 1)):
            L.save_minor(st, {"headline": "Museum opens gallery", "importance": imp}, c)
            assert sum(x["status"] == "written" for x in L.day_box(st, M.ny_now().date())["extra"]) == n
        later = [posted(1, "Volcano erupts near Iceland capital Reykjavik")]
        assert all("volcano" not in x["titles"][0] for x in L.fresh_extras(L.day_box(st, M.ny_now().date()), later))
    json.dumps(st)                                       # must fit in state.json


def test_arrange_without_ai():
    plan = L.arrange(many(20))
    sizes = {k: len(ds) for k, ds in plan["sections"]}
    assert sizes["top"] == 6 and sizes["quick"] >= 3 and sum(sizes.values()) == 20 and plan["main"]["importance"] == 9
    assert [k for k, _ in plan["sections"]] == [k for k in [s[0] for s in L.SECTIONS] if k in sizes]
    small = L.arrange(many(6))
    assert sum(len(ds) for _, ds in small["sections"]) == 6 and "quick" not in dict(small["sections"])


def test_arrange_with_ai():
    posts = many(12)
    order = sorted(posts, key=lambda d: -d["importance"])

    def ai(prompt, **k):
        return {"stories": [{"n": 5, "section": "tech", "same_as": 0}, {"n": 6, "section": "tech"}, {"n": 7, "section": "health"}, {"n": 4, "same_as": 2},
                            {"n": 99, "section": "war"}, "nonsense"], "top": [3, 1, 99], "short": {"3": "x"}}
    with Swap((M, "gemini_json", ai)):
        plan = L.arrange(posts)
    ids = [d["id"] for _, ds in plan["sections"] for d in ds]
    assert plan["main"] is not None and plan["sections"][0][1][0]["id"] == order[2]["id"] and len(ids) == len(set(ids)) == 11
    assert order[3]["id"] not in ids and "health" not in dict(plan["sections"])          # the duplicate is gone, one story = no category


def test_short_headline():
    d = posted(1, "Prime Minister of Greenland says the government planned for a kidnapping of 3 senior officials")
    assert L.safe_short(d, "Greenland planned for kidnapping of 3 officials") == "Greenland planned for kidnapping of 3 officials"
    assert L.safe_short(d, "Greenland planned for kidnapping of 9 officials") is None and L.safe_short(d, None) is None
    assert L.safe_short(posted(1, "Cuba closes its airports"), None) == "Cuba closes its airports"


def test_scripts():
    """A wrong sentence is written again once; still wrong -> it is left out; no check possible -> no script."""
    d, asked = posted(1, "Rescuers free 26 miners"), []
    good = [{"say": f"Rescuers worked through the night number {w}.", "show": "Rescuers worked all night"} for w in ("alpha", "beta", "gamma")]
    bad = {"say": "The BBC reports that 99 people are missing.", "show": ""}

    def ai(prompt, **k):
        asked.append(prompt)
        if "fact checker" in prompt:
            return {"wrong": [{"n": 1, "problem": "not said"}] if len(asked) == 2 else []}
        return {"sentences": good + [bad], "card_title": "THE RESCUE", "numbers": [["26", "miners freed"]]}
    page = lambda url: {"title": "t", "desc": "", "text": "Rescuers freed 26 miners after two days. " * 30, "site": "x"}
    with Swap((M, "gemini_json", ai), (M, "fetch_article", page)):
        s = L.write_top(d)
        assert len(asked) == 4 and "99" in asked[2] and "not said" in asked[2]           # both mistakes are told to the AI
        assert [x["say"] for x in s["sentences"]] == [x["say"] for x in good]            # 99 is never spoken

    def no_check(prompt, **k):
        if "fact checker" in prompt:
            raise RuntimeError("busy")
        return {"sentences": good}
    with Swap((M, "gemini_json", no_check), (M, "fetch_article", page)):
        assert L.write_top(d) is None
    assert L.write_top(d) is None                        # offline: no article
    assert [x["say"] for x in L.plain_top(d)["sentences"]] == ["Rescuers free 26 miners.", "Officials confirmed the details on Friday.",
                                                               "A new report is planned."]
    assert L.split_summary({"summary": "The U.S. Navy sent Gen. Smith. He left."}) == ["The U.S. Navy sent Gen. Smith.", "He left."]
    with Swap((M, "gemini_json", lambda p, **k: {"stories": [{"n": 1, "say": "Officials said that 77 people were still trapped below the ground."}]})):
        assert "77" not in L.write_short([d])["p1"]["say"]


def test_second_photo():
    """Only a real photo that is not already used; no fitting one -> none (the map stays)."""
    d = posted(1, "Rescuers free 26 miners", photo=True)
    looks = []

    def choose(answer):
        return lambda post, exclude=(), prefer_scene=False: looks.append((M.PHOTO_CHECKS_PER_POST, list(exclude))) or answer
    keep = M.PHOTO_CHECKS_PER_POST
    for answer, ok in (({"type": "photo", "photos": [{"url": "new"}], "file_photo": True}, True), ({"type": "photo", "photos": [{"url": "u"}]}, False),
                       ({"type": "map", "photos": []}, False), ({"type": "brand"}, False)):
        with Swap((M, "choose_background", choose(answer))):
            assert bool(L.second_photo(d)) is ok, answer
    assert looks[0] == (L.EXTRA_PHOTO_CHECKS, ["u"]) and M.PHOTO_CHECKS_PER_POST == keep


def test_chapters_and_play_line():
    def page(kind, key, T_): return {"kind": kind, "key": key, "T": T_, "sounds": []}
    pages = [page("home", "top", 4), page("cat", "top", 2), page("news", "top", 60), page("cat", "war", 2), page("news", "war", 5),
             page("cat", "us", 2), page("news", "us", 30), page("cat", "world", 2), page("news", "world", 30), page("cat", "quick", 2), page("quick", "quick", 5),
             page("end", "", 2.2)]
    total = X.measure(pages)
    ch = X.chapters(pages)
    assert ch[0] == (0, "Top stories") and [n for _, n in ch] == ["Top stories", "War & Conflict, US", "World, Quick news"] or len(ch) >= 3
    assert all(b[0] - a[0] >= 10 for a, b in zip(ch, ch[1:])) and total - ch[-1][0] >= 10
    assert abs(sum(s for _, s in ND.CATS) - (total - pages[0]["T"] - pages[-1]["T"] - S.SWAP / S.FR)) < .01        # the real seconds
    assert pages[1]["p0"] == 0 and pages[2]["p1"] == 1 and pages[1]["p1"] == pages[2]["p0"]
    assert X.clock(192) == "03:12" and X.chapters(pages[:5] + pages[-1:]) == []            # 2 categories: YouTube needs 3
    # a name never runs into the next one, and the settings of the design come back
    seen = []
    keep = list(ND.CATS)
    with Swap((X, "_play_line", lambda im, cat, part: seen.append((cat, list(ND.CATS))))):
        X.play_line(None, "QUICK NEWS", 0)
    assert ND.CATS == keep and len({n for n, _ in seen[0][1]}) == len(keep) and seen[0][0] in [n for n, _ in seen[0][1]]
    ND.CATS = seen[0][1]
    spans = list(ND.play_spans().items())
    ND.CATS = keep
    f = ND.F("SemiBold", 27)
    assert all(x + f.getlength(n.strip()) <= x2 for (n, (x, _)), (_, (x2, _)) in zip(spans, spans[1:]))
    assert spans[-1][1][0] + f.getlength(spans[-1][0].strip()) <= 1912


def test_cameras():
    """The main land of every kind of country is inside its free room."""
    for hot in ("Netherlands", "Bolivia", "Cuba", "Israel", "Singapore", ND.USA, "Russia", "Chile", "Japan"):
        for rect in (X.UNDER_BOX, (1090, 520, 1810, 870), (1090, 170, 1810, 850)):
            _, an, (x0, y0, x1, y1) = X.camera(hot, rect)
            assert x0 >= rect[0] - 2 and x1 <= rect[2] + 2 and y0 >= rect[1] - 2 and y1 <= rect[3] + 2, (hot, rect)
            assert max(x1 - x0, y1 - y0) > 90, (hot, "too small")


def test_home_and_thumbnail():
    h = "Prime Minister Jens-Frederik Nielsen says Greenland planned for a possible kidnapping of senior officials"
    home = X.home_page(X.home_map(posted(1, h, loc="Greenland"), S.where(posted(1, h, loc="Greenland"))), DAY, h)
    assert home(3).shape == (1080, 1920, 3) and ND.F("SemiBold", 63).size == 63
    jpg = X.thumbnail(home)
    assert Image.open(io.BytesIO(jpg)).size == (1280, 720) and len(jpg) < 2_000_000
    tall = Image.effect_noise((600, 900), 90).convert("RGB")
    assert S.box_photo(tall, True).size == (1208, 680) and S.box_photo(tall, False).size == (1208, 680)


def test_texts():
    posts = many(20)
    plan = L.arrange(posts)
    pages = [{"kind": "cat", "key": k, "T": 12., "sounds": []} for k, _ in plan["sections"]] + [{"kind": "end", "key": "", "T": 2.2, "sounds": []}]
    X.measure(pages)
    url = "https://upload.wikimedia.org/wikipedia/commons/thumb/a/a4/La_Paz_Skyline.jpg/1920px-La_Paz_Skyline.jpg?x=1"
    t = X.make_texts(DAY, plan, pages, [{"credit": "EEJCC / Wikimedia Commons (CC BY-SA 4.0)", "url": url}])
    desc = t["yt_description"]
    assert t["yt_title"].endswith(" | Daily News Summary, Jan 1, 2027") and len(t["yt_title"]) <= 100 and "#short" not in (t["yt_title"] + desc).lower()
    assert "\n00:00 Top stories\n" in desc and "https://commons.wikimedia.org/wiki/File:La_Paz_Skyline.jpg" in desc and "CC BY-SA 4.0" in desc
    assert "Map: Natural Earth" in desc and "Real News. No Noise." in desc and len(desc.encode()) <= 4900 and not re.search(r"#\w*[A-Z]", desc)
    plan["main"] = posted(50, "A very long main headline " * 5)
    plan["title"] = None
    assert len(X.make_texts(DAY, plan, pages, [])["yt_title"]) <= 100
    credits = [{"credit": f"Photographer number {i} with a long name / Wikimedia Commons (CC BY 4.0)", "url": ""} for i in range(50)]
    long = X.make_texts(DAY, plan, pages, credits)["yt_description"]
    assert len(long.encode()) <= 4900 and all(c["credit"] in long for c in credits)       # headlines go first, credits never


def frames_and_sound(video):
    with tempfile.TemporaryDirectory() as tmp:
        f = os.path.join(tmp, "v.mp4")
        with open(f, "wb") as o:
            o.write(video)
        e = subprocess.run([M.ffmpeg_exe(), "-i", f, "-map", "0:v", "-f", "null", "-"], capture_output=True, text=True).stderr
        n = int(re.findall(r"frame=\s*(\d+)", e)[-1])
        a = subprocess.run([M.ffmpeg_exe(), "-loglevel", "error", "-i", f, "-map", "0:a", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
                           capture_output=True).stdout
        return n, len(a) / 2 / 8000


def test_whole_video():
    """A small real video, made in pieces: every frame is there, sound and picture have the same length."""
    posts = [posted(i, h, 9 - i, loc=c, photo=i == 1, label=la) for i, (h, c, la) in enumerate(
        [("Rescuers free 26 miners", "Bolivia", "WORLD"), ("Cuba closes its airports", "Cuba", "CONFLICT")], 1)]
    say = V.say
    with Swap((X, "ROUNDUP_LONG_MIN_STORIES", 2), (M, "gemini_json", M.gemini_json), (V, "say", lambda t, speed=None: say(t[:14], speed)),
              (L, "second_photo", lambda d: None),
              (S, "MIN_STORY", 2.)):
        state = {"drafts": {d["id"]: d for d in posts}}
        mk = X.make(DAY, copy.deepcopy(state))
        n, sound = frames_and_sound(mk["video"])
        assert n == round(mk["seconds"] * 30) and abs(sound - mk["seconds"]) < .15, (n, mk["seconds"], sound)
        assert mk["stories"] == 2 and len(mk["checks"]) == 2 and "text of the post" in mk["note"]
    assert "Ann 1" in mk["texts"]["yt_description"]


def test_topic_louder_than_story():
    sp = X.Speaker()
    pages = X.timeline(DAY, L.arrange(many(8)), {}, {}, sp)
    peak = lambda a: float(abs(a).max())
    for p in pages:
        if p["kind"] in ("cat", "quick", "home"):
            assert all(peak(a) > .7 for _, a in p["sounds"])
        elif p["kind"] == "news":
            head, *rest = [peak(a) for _, a in p["sounds"]]
            assert head > .7 and all(abs(x - head * X.ROUNDUP_LONG_STORY_VOLUME) < .01 for x in rest)
    assert 1.05 < X.ROUNDUP_LONG_VOICE_SPEED <= 1.2


def test_voice_failure():
    """The voice stops in the middle: the whole video has no voice (never half), the times come from the words."""
    n = [0]

    def broken(text, speed=None):
        n[0] += 1
        if n[0] > 3:
            raise V.VoiceError("no memory")
        return np.ones(V.SR)
    with Swap((V, "say", broken)):
        sp = X.Speaker()
        plan = L.arrange(many(3))
        X.timeline(DAY, plan, {}, {}, sp)
        assert sp.on is False and "without the voice" in sp.note
        pages = X.timeline(DAY, plan, {}, {}, sp)
        assert all(a is None for p in pages for _, a in p["sounds"]) and min(p["T"] for p in pages if p["kind"] == "news") >= 5.6


class Web:
    """Fake Facebook: gives the video back in pieces of 4 bytes."""
    def __init__(s, refuse=""): s.got, s.calls, s.refuse = b"", [], refuse

    def post(s, url, data=None, files=None, **k):
        s.calls.append(data)
        ph = data["upload_phase"]
        if ph == s.refuse:
            r = {"error": {"message": "not allowed"}}
        elif ph == "finish":
            r = {"success": True}
        else:
            if files:
                s.got += files["video_file_chunk"][1]
            a = len(s.got)
            r = {"upload_session_id": "s", "video_id": "77", "start_offset": str(a), "end_offset": str(min(10, a + 4))}
        return type("R", (), {"json": lambda self: r})()


def test_facebook_upload():
    texts = {"fb_title": "t", "fb_caption": "c"}
    early = NOW - datetime.timedelta(hours=1)        # a fixed clock: the real one is past NOW since 2 Jan 2027
    web = Web()
    with Swap((M, "HTTP", web), (M, "fb_reel_cover", lambda v, j: "set"), (M, "now_utc", lambda: early)):
        r = U.facebook_long_upload(b"0123456789", b"jpg", texts, NOW)
    last = web.calls[-1]
    assert web.got == b"0123456789" and r["state"] == "scheduled" and r["id"] == "77" and "/videos/77" in r["url"]
    assert last["published"] == "false" and last["scheduled_publish_time"] == str(int(NOW.timestamp()))
    web = Web("finish")
    with Swap((M, "HTTP", web), (M, "fb_reel_cover", lambda v, j: "set"), (M, "now_utc", lambda: early)):
        try:
            U.facebook_long_upload(b"0123456789", b"jpg", texts, NOW)
            raise AssertionError("must fail")
        except RuntimeError as e:
            assert "not allowed" in str(e)
    assert sum(c["upload_phase"] == "finish" for c in web.calls) == 1                       # never tried twice


def test_run_and_report():
    """Uploads faked: result file, notice, daily report; Facebook refuses -> the video comes to the bot chat; a second run does nothing."""
    mk = {"video": b"mp4", "seconds": 400., "thumb": X.thumbnail(ND.endpage(X.SL)), "note": "", "checks": [], "stories": 20, "minutes": 5.,
          "texts": {"yt_title": "A | Daily News Summary, Jan 1, 2027", "yt_description": "d", "yt_tags": [], "fb_title": "t", "fb_caption": "c"}}
    made = []

    def refuse(*a):
        raise RuntimeError("Facebook says no")
    with tempfile.TemporaryDirectory() as tmp, Swap(
            (M, "LONG_FILE", os.path.join(tmp, "l.json")), (M, "ROUNDUP_FILE", os.path.join(tmp, "r.json")), (M, "ROUNDUP_LONG_VIDEO", True),
            (M, "load_state", lambda: {"log_channel": "notices", "drafts": {}}), (M, "now_utc", lambda: NOW), (M, "TG_CHAT", "bot"),
            (X, "make", lambda day, st: made.append(day) or mk), (U, "youtube_ready", lambda: ""), (U, "facebook_long_ready", lambda: ""),
            (U, "youtube_upload", lambda v, t, at, long=False: {"id": "y", "state": "scheduled", "url": "https://www.youtube.com/watch?v=y"}),
            (U, "youtube_thumbnails", lambda w: w[0][0].update(thumb="set")), (U, "facebook_long_upload", refuse)):
        with open(M.ROUNDUP_FILE, "w") as f:
            json.dump({"2027-01-01": {"parts": [{"post_at": "2027-01-02T16:55:00+00:00"}]}}, f)
        assert X.post_time(DAY).isoformat() == "2027-01-02T13:55:00+00:00"                  # 08:55 New York, also with Shorts at 11:55
        with Swap((M, "now_utc", lambda: NOW.replace(hour=15))):                             # ready too late: as soon as possible
            assert X.post_time(DAY).isoformat() == "2027-01-02T15:15:00+00:00"
        T.SENT.clear()
        X.run("2027-01-01")
        res = M.load_long_file()["2027-01-01"]
        assert res["yt"]["state"] == "scheduled" and res["fb"]["state"] == "error" and res["notice"] is True
        by = [(m, d["chat_id"]) for m, d in T.SENT]
        assert ("sendPhoto", "notices") in by and ("sendVideo", "bot") in by and ("sendMessage", "bot") in by and len(by) == 3
        text = M.daily_report_text({"drafts": {}}, "2027-01-01", {"status": "skipped", "why": "x"}, None)
        assert "Long video" in text and "watch?v=y" in text and "Facebook says no" in text
        X.run("2027-01-01")
        assert len(made) == 1                                                               # not made twice
        T.SENT.clear()
        X.run("2027-01-02", test=True)
        assert "2027-01-02" not in M.load_long_file() and all(d["chat_id"] == "bot" for _, d in T.SENT)      # a test uploads nothing

        def few(day, st):
            raise X.TooFew("only 2 stories")
        with Swap((X, "make", few)):
            X.run("2027-01-03")
        assert "only 2 stories" in M.long_report("2027-01-03") and "not ready" in M.long_report("2027-01-04")


def test_evening_prepare():
    ny = datetime.datetime(2027, 1, 1, 19, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=-5)))
    state = {"drafts": {d["id"]: d for d in many(8)}}
    with Swap((M, "ny_now", lambda: ny.replace(hour=12)), (L, "write_top", lambda d: {"sentences": []}), (L, "second_photo", lambda d: None)):
        L.prepare(state)
        assert "long" not in state                       # daytime: nothing
        M.ny_now = lambda: ny
        L.prepare(state)
        L.prepare(state)
        assert len(state["long"]["2027-01-01"]["scripts"]) == 2                             # one per run


if __name__ == "__main__":
    T.offline()
    T.R.use_design_fonts()
    only = sys.argv[1:]
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn) and (not only or name in only):
            fn()
            print("ok", name, flush=True)
    print("ALL LONG VIDEO TESTS PASSED")
