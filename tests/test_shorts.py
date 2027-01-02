"""Tests of the new Shorts (bot/shorts.py) without internet, AI, voice files or uploads.

    python tests/test_shorts.py            (needs requirements-voice.txt and ffmpeg)
"""
import copy
import datetime
import io
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "bot"))
import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402
import main as M  # noqa: E402
import roundup as R  # noqa: E402
import shorts as S  # noqa: E402
import uploads as U  # noqa: E402
import voice as V  # noqa: E402

DAY = datetime.date(2027, 1, 1)
SENT = []
REAL = {"map_card": M.map_card, "geocode": M.geocode}


def offline():
    """No network, no AI, a test tone as the voice, a grey-white picture as every photo."""
    def no(*a, **k):
        raise RuntimeError("offline test")
    M.GEMINI_KEY = ""
    M.gemini_json, M.HTTP = no, None
    M.tg = lambda method, files=None, **d: SENT.append((method, d)) or {"ok": True, "result": {"message_id": 1}}
    M.geocode = lambda place: {"Taiz, Yemen": (13.58, 44.02), "Sana'a, Yemen": (15.35, 44.2)}.get(place)
    M.load_photo = lambda p: Image.effect_noise((1200, 800), 90).convert("RGB")
    V.say = lambda text, speed=None: np.sin(np.arange(int(V.SR * .055 * len(text) / (speed or 1.05))) / 9) * .75


def post(i, headline, imp=7, loc="Bolivia", photo=False, points=("26 miners were rescued",)):
    return {"id": f"p{i}", "headline": headline, "summary": headline + ".", "key_points": list(points), "importance": imp,
            "label": "WORLD", "sources": ["BBC", "UPI"], "status": "posted", "tg_file_id": "x",
            "img_post": {"location": loc, "people": [], "label": "WORLD"},
            "bg": {"type": "photo", "file_photo": True, "photos": [{"url": "u", "credit": f"Ann {i} / Wikimedia Commons (CC BY 4.0)",
                   "shows": "rescue team"}]} if photo else {"type": "map", "photos": []}}


def part(name="WORLD NEWS", of=3):
    return {"name": name, "tag": "#worldnews", "of": of, "stories": [1, 2], "hook": "A. B.", "title": "t", "hashtags": [], "tags": []}


def test_way_back():
    """ROUNDUP_STYLE "typing" + ROUNDUP_THUMB "old" bring the old videos back, also after ROUNDUP_NEW_FROM."""
    old = M.ROUNDUP_STYLE, M.ROUNDUP_THUMB
    M.ROUNDUP_STYLE, M.ROUNDUP_THUMB = "typing", "old"
    try:
        assert not M.new_style("2027-01-05") and not M.new_thumb("2027-01-05") and M.tiktok_mode("2027-01-05") == "photos"
    finally:
        M.ROUNDUP_STYLE, M.ROUNDUP_THUMB = old


def test_new_from_day():
    old, M.ROUNDUP_STYLE = M.ROUNDUP_STYLE, "swap"
    try:
        assert M.new_style("2027-01-01") and not M.new_style("2026-12-31")
        assert M.tiktok_mode("2027-01-01") == "video" and M.tiktok_mode("2026-12-31") == "photos"
    finally:
        M.ROUNDUP_STYLE = old


def test_best_and_length():
    posts = [post(i, f"Story number {i} has a plain headline of normal length", imp=i) for i in range(1, 10)]
    best = S.best_stories(posts)
    assert [d["importance"] for d in best] == [9, 8, 7, 6, 5]
    keep, first, voices, c, st, note = S.speak("US NEWS", DAY, best)
    assert len(keep) == 5 and note == "" and min(st) >= 5.6 and S.times(first, voices, 1.2)[2] <= 60
    long = [post(i, "word " * 45, imp=9 - i) for i in range(5)]           # far too long: the least important goes
    keep, first, voices, c, st, note = S.speak("US NEWS", DAY, long)
    assert 2 <= len(keep) < 5 and keep[0]["importance"] == 9 and c + sum(st) + 2.2 + S.SWAP / S.FR * (len(st) + 1) <= 60


def test_two_stories_map_only_video():
    """A part with 2 stories and no photos: a real (short) video with voice, cover = the map."""
    mk = S.make_part(DAY, part(), [post(1, "Rescuers free 26 miners in Bolivia"), post(2, "Cuba closes its airports", loc="Cuba")])
    assert len(mk["posts"]) == 2 and mk["voice"] and mk["video"][4:8] == b"ftyp" and 12 < mk["seconds"] < 25, mk["seconds"]
    assert Image.open(io.BytesIO(mk["thumb"])).size == (1080, 1920) and mk["credits"] == ["Map: Natural Earth"]


def test_voice_failure():
    say = V.say

    def broken(*a, **k):
        raise V.VoiceError("no voice files")
    V.say = broken
    try:
        keep, first, voices, c, st, note = S.speak("US NEWS", DAY, [post(i, "Short headline here now") for i in range(5)])
    finally:
        V.say = say
    assert first is None and st == [5.6] * 5 and "without the voice" in note and len(keep) == 5


def test_long_headline():
    h = ("Prime Minister Jens-Frederik Nielsen says the government of Greenland planned for a possible United States "
         "kidnapping of senior officials during the crisis")
    d = post(1, h, loc="Greenland", photo=True)
    f, L, lh = S.ND.news_fit(h)
    assert " ".join(L) == h and max(f.getlength(x) for x in L) <= 952          # nothing cut
    assert S.cover_news(d, None) == h and S.cover_news(d, "Greenland planned for 99 kidnappings") == h
    assert S.cover_news(d, "Greenland planned for a possible US kidnapping") != h
    fr = S.make_cover("WAR & CONFLICT", h, DAY, S.cover_map(d, S.where(d)))(3)
    assert fr.shape == (1920, 1080, 3) and S.ND.F("Bold", 60).size == 60       # the design's own size is back


def test_pin_on_the_right_city():
    d = post(1, "Houthi drone strike kills seven civilians in Taiz", loc="Taiz, Yemen")
    d["img_post"]["nearby_city"] = "Sana'a, Yemen"
    w = S.where(d)
    assert w["label"] == "TAIZ, YEMEN" and abs(w["pin"][1] - 13.58) < .01
    M.geocode, keep = (lambda place: (15.35, 44.2) if "Sana" in place else None), M.geocode
    try:                                                                        # Taiz not found: whole country, no pin
        c = M.map_card(dict(d["img_post"], headline=d["headline"]))
        assert c["country"] == "Yemen" and c["pin"] is False and S.where(d)["pin"] is None
    finally:
        M.geocode = keep
    assert S.where(post(2, "A drone crashed in Yemen", loc="Taiz, Yemen"))["pin"] is None      # town not in the news text


def test_cameras():
    """The whole main land of every kind of country is inside the free room under the box."""
    for hot in ("Netherlands", "Bolivia", "Cuba", "Israel", "Singapore", S.ND.USA, "Russia", "Chile", "Japan"):
        for top in (690, 802):
            _, an, (x0, y0, x1, y1) = S.camera(hot, top)
            assert x0 >= 40 and x1 <= 1040 and y0 >= top - 2 and y1 <= 1062, (hot, top, x0, y0, x1, y1)
            assert max(x1 - x0, y1 - y0) > 90, (hot, "too small")


def test_facts():
    d = post(1, "Rescuers free twenty-six miners", points=("One miner died.",))
    ok = S.clean_facts({"card_title": "The rescue", "numbers": [["26", "miners rescued"], ["1", "miner died"], ["99", "invented"]]}, d)
    assert ok == ("THE RESCUE", [("26", "miners rescued"), ("1", "miner died")])
    assert S.clean_facts({"numbers": [["99", "invented"]], "fact": "44 people were hurt"}, d)[1] == [("", "One miner died")]
    assert S.clean_facts({}, dict(d, key_points=[])) is None
    assert S.numbers_in("7,000 and thirty-four and 1.15") == {"7000", "34", "1.15", "4"} or "34" in S.numbers_in("thirty-four")


def test_no_country_uses_photo():
    d = post(1, "Leaders meet for talks", loc="", photo=True)
    at, kind = S.story_page("WORLD NEWS", d, {"photo_title": "TALKS", "facts": None}, *S.load(d), 1, 2, 1.4)
    assert kind == "full" and at(4, 6).shape == (1920, 1080, 3)


def test_box_title():
    """Person's name, else the topic, else the brand; never a description of the photo."""
    d = dict(post(1, "Radomir Saicic wins presidential election in Serbia", points=()), label="ELECTIONS")
    file, own = {"type": "photo", "file_photo": True}, {"type": "photo"}
    assert S.box_title("Serbia election", d, own) == "SERBIA ELECTION" == S.box_title("Serbia election", d, file)
    assert S.box_title("", d, own) == S.box_title("City skyline view", d, own) == S.box_title("14 votes", d, own) == S.BRAND
    bad = post(2, "Six people hospitalized after shooting at California temple")
    assert S.box_title("Temple shooting", bad, file) == S.BRAND and S.box_title("Temple shooting", bad, own) == "TEMPLE SHOOTING"
    d["img_post"]["people"] = ["Donald Trump"]
    assert S.box_title("Serbia election", d, {"type": "people"}) == "DONALD TRUMP"


def test_no_smiles_for_sad_news():
    """Smiling people get 0 points for a serious story, whatever else the AI says; for other news they are fine."""
    olds = M.gemini_json, M.photo_preview, M.PHOTO_MEM
    M.gemini_json = lambda *a, **k: {"score": 8, "shows": "two officers", "smiling_or_posing": True}
    M.photo_preview, M.PHOTO_MEM = lambda url: b"x", {}
    try:
        M.PHOTO_CHECK.update(left=9, stop=False)
        score = lambda h, kind="file: police": M.photo_fits({"headline": h, "label": "WORLD"}, "u" + h, kind)["s"]
        assert score("Six people hospitalized after shooting at temple") == 0 and score("Workers open a new bridge") == 8
        assert score("Drone strike kills seven", "person: Donald Trump") == 8
    finally:
        M.gemini_json, M.photo_preview, M.PHOTO_MEM = olds


def test_cover_never_a_wrong_person():
    """The cover may borrow a photo of another big story, but never a person: a face next to someone else's headline misleads."""
    bright = Image.linear_gradient("L").resize((1200, 800)).convert("RGB")
    main, other = post(1, "Drone strike kills seven"), post(2, "Senator speaks", photo=True)
    pair = lambda: S.cover_picture([main, other], [{"place": None}, {}], [(None, None), (bright, {"credit": "x"})])[1]
    S.AI["stop"] = True
    assert pair() == {"credit": "x"}
    other["bg"]["type"] = "people"
    assert pair() is None


def test_say_date():
    say = lambda m, x: V.say_date(datetime.date(2027, m, x))
    assert [say(1, 1), say(12, 24), say(1, 20), say(1, 30), say(1, 31)] == \
        ["January first", "December twenty-fourth", "January twentieth", "January thirtieth", "January thirty-first"]


def test_whole_job():
    """roundup.run on a 2-part day in the new style (uploads faked), then a day with no roundup."""
    posts = [post(i, f"Plain headline number {i} in Bolivia", imp=9 - i, photo=i == 1) for i in range(1, 5)]
    plan = {"parts": [dict(part("US NEWS", 2), stories=[1, 2]), dict(part("WORLD NEWS", 2), stories=[3, 4])],
            "ids": [d["id"] for d in posts], "dropped": []}
    state = {"log_channel": "notices", "drafts": {d["id"]: d for d in posts}, "roundup": {"2027-01-01": {"plan": plan, "status": "building"}}}
    saved, up = {}, []
    olds = (M.load_state, R.save_result, U.PLATFORMS, U.tiktok_prepare, S.make_part, R.post_times, R.ROUNDUP_HOLD_DAYS, U.youtube_thumbnails)
    M.load_state = lambda: copy.deepcopy(state)
    R.save_result = lambda day, res: saved.update({day: res})
    U.PLATFORMS = [(k, n, lambda: "", lambda p, k=k: up.append((k, p)) or {"state": "inbox" if k == "tt" else "scheduled", "id": k + "1"})
                   for k, n in (("fb", "Facebook"), ("yt", "YouTube"), ("tt", "TikTok"))]
    U.tiktok_prepare = U.youtube_thumbnails = lambda *a: None
    S.make_part = lambda day, p, ps, video=True: {"video": b"mp4", "seconds": 30., "thumb": b"jpg", "posts": ps, "news": ps[0]["headline"],
                                                 "credits": ["Ann 1 / Wikimedia Commons (CC BY 4.0)", "Map: Natural Earth"],
                                                 "note": "made without the voice: test", "voice": False, "checks": []}
    M.ROUNDUP_STYLE, M.ROUNDUP_THUMB = "swap", "new"
    SENT.clear()
    try:
        R.run("2027-01-01")
        res = saved["2027-01-01"]["parts"]
        assert len(res) == 2 and len(up) == 6 and all(p["cover_tall"] == b"jpg" for _, p in up)
        assert "CC BY 4.0" in up[0][1]["texts"]["yt_description"] and "CC BY 4.0" in up[0][1]["texts"]["fb_caption"]
        notes = [d for m, d in SENT if m == "sendPhoto"]
        assert len(notes) == 2 and res[0]["notice"] is True and "Video uploaded" in notes[0]["caption"]
        assert all(d["chat_id"] == "notices" for d in notes) and "reel/fb1" in notes[0]["caption"]
        assert not [m for m, _ in SENT if m == "sendDocument"]                 # no zip
        tt = res[0]["tt"]
        assert "Natural Earth" in tt["caption"] and "without the voice" in res[0]["note"]
        texts = [d for m, d in SENT if m == "sendMessage"]                      # one message with both descriptions
        assert len(texts) == 1 and texts[0]["text"].count("<code>") == 2 and "Part 2/2" in texts[0]["text"]
        assert texts[0]["chat_id"] == M.TG_CHAT and M.html.escape(tt["caption"]) in texts[0]["text"]
        assert tt["text_sent"] and "TikTok descriptions" in M.tiktok_how(tt) and "<code>" not in M.tiktok_how(tt)
        SENT.clear()                                                           # very long ones: a message each, never cut
        two = [{"tt": {"state": "inbox", "caption": "é" * 2200}} for _ in range(2)]
        R.send_tiktok_texts(DAY, [p for k, p in up if k == "tt"], two)
        assert len(SENT) == 2 and all(len(d["text"]) < 4000 and d["text"].endswith("</code>") for _, d in SENT)
        tt.pop("text_sent")                                                    # Telegram failed: the reminder has the text
        how = M.tiktok_how(tt)
        assert "tap to copy" in how and "sound" not in how.lower() and "trending" not in how
        info = {"status": "built"}
        text = M.daily_report_text({"drafts": {}}, "2027-01-01", info, saved["2027-01-01"])
        assert "without the voice" in text
        try:
            R.run("2027-01-02")
            raise AssertionError("a day without a plan must stop")
        except RuntimeError as e:
            assert "no approved plan" in str(e)
    finally:
        M.ROUNDUP_STYLE, M.ROUNDUP_THUMB = "typing", "old"
        M.load_state, R.save_result, U.PLATFORMS, U.tiktok_prepare, S.make_part, R.post_times, R.ROUNDUP_HOLD_DAYS, U.youtube_thumbnails = olds
        U.NEWS_DAY = None


def test_quiet_telegram():
    """A published post sends no message; a look-alike sends one note with Delete to the bot chat, never to the channel."""
    find, chat = M.find_duplicate, M.TG_CHAT
    M.TG_CHAT = "bot"
    try:
        SENT.clear()
        d = dict(post(1, "A plain headline"), fb_post_id="1_2")
        M.find_duplicate = lambda *a, **k: None
        M.log_to_channel({"log_channel": "notices", "drafts": {}}, d, "https://fb")
        assert SENT == [] and "log_text" not in d
        M.find_duplicate = lambda *a, **k: dict(post(2, "A plain old headline"))
        M.log_to_channel({"log_channel": "notices", "drafts": {}}, d, "https://fb")
        assert len(SENT) == 1 and SENT[0][1]["chat_id"] == "bot" and "del:p1" in str(SENT[0][1]["reply_markup"])
        assert d["log_chat"] == "bot" and "earlier post" in d["log_text"]
        # the plan: made and approved without a message
        SENT.clear()
        olds = M.roundup_day_posts, M.roundup_make_plan, M.roundup_request_build
        asked = []
        M.roundup_day_posts = lambda s, day: [post(i, f"H {i}") for i in range(12)]
        M.roundup_make_plan = lambda s, day: {"parts": [{"stories": [1, 2]}], "ids": []}
        M.roundup_request_build = lambda *a: asked.append(a)
        st = {"drafts": {}}
        M.roundup_start(st, "2026-12-27")
        M.roundup_day_posts, M.roundup_make_plan, M.roundup_request_build = olds
        assert SENT == [] and st["roundup"]["2026-12-27"]["status"] == "building" and asked == [("2026-12-27", False)]
    finally:
        M.find_duplicate, M.TG_CHAT = find, chat


def test_headline_check():
    c = {"items": [{"source": "BBC", "title": "Singapore charges Megaspeed", "summary": "Singapore charged Megaspeed."}]}
    wrong = {"headline": "Singapore faces criminal charges against Megaspeed", "summary": "x"}
    right = {"headline": "Singapore charges Megaspeed in chip case", "summary": "x"}
    olds = M.gemini_json, M.gemini_write, M.HEADLINE_CHECK
    asked = []

    def judge(prompt, **k):
        asked.append(prompt)
        return {"ok": "HEADLINE: Singapore faces" not in prompt, "problem": "Singapore brings the charges"}
    try:
        M.gemini_json, M.gemini_write = judge, lambda c, fix="": dict(right)
        M.HEADLINE_CHECK = False
        assert M.gemini_checked_headline(wrong, c) == wrong and not asked            # off: nothing happens
        M.HEADLINE_CHECK = True
        assert M.gemini_checked_headline(right, c) == right and len(asked) == 1
        assert M.gemini_checked_headline(wrong, c)["headline"] == right["headline"]  # rewritten once
        M.gemini_write = lambda c, fix="": dict(wrong)
        assert M.gemini_checked_headline(wrong, c)["skip"] is True                   # still wrong: skipped

        def busy(*a, **k):
            raise RuntimeError("model overloaded")
        M.gemini_json = busy
        assert M.gemini_checked_headline(right, c) == right                          # AI down: news is not blocked
    finally:
        M.gemini_json, M.gemini_write, M.HEADLINE_CHECK = olds


if __name__ == "__main__":
    offline()
    R.use_design_fonts()
    only = sys.argv[1:]
    for name, fn in list(globals().items()):
        if name.startswith("test_") and (not only or name in only):
            fn()
            print("ok", name, flush=True)
    print("ALL SHORTS TESTS PASSED")
