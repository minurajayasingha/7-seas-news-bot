#!/usr/bin/env python3
"""
7 Seas News bot
---------------
Runs on GitHub Actions every ~15 minutes (and stays online LISTEN_MINUTES to answer Telegram fast):
  1. Reads your Telegram button taps (Post now / Queue / Skip)
  2. Publishes approved posts to the Facebook Page (now, or at the next time slot)
  3. Every 2 hours: collects news from trusted RSS feeds, keeps only stories
     confirmed by 2+ outlets, asks Gemini to write a neutral post, makes the
     image, and sends it to your Telegram for approval.

All settings you might want to change are in the CONFIG section below.
"""

import io
import base64
import zipfile
import shutil
import subprocess
import tempfile
import json
import math
import os
import random
import re
import sys
import time
import hashlib
import html
import traceback
import signal
import unicodedata
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import feedparser
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from urllib.parse import urlparse
from PIL import Image, ImageDraw, ImageFont, ImageFilter

# All settings (colors, sources, times, topics) are in bot/settings.py
from settings import *  # noqa: E402,F401,F403

# =============================================================================
# SECRETS (set in GitHub > Settings > Secrets and variables > Actions)
# =============================================================================

TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "").strip()
FB_PAGE_ID = os.environ.get("FB_PAGE_ID", "").strip()
FB_TOKEN = os.environ.get("FB_PAGE_TOKEN", "").strip()
IG_USER_ID = os.environ.get("IG_USER_ID", "").strip()   # Instagram account linked to the Page (roundup Reels)
PEXELS_KEY = os.environ.get("PEXELS_API_KEY", "").strip()   # optional
PIXABAY_KEY = os.environ.get("PIXABAY_API_KEY", "").strip()  # optional
FLICKR_KEY = os.environ.get("FLICKR_API_KEY", "").strip()    # optional: real event photos with free licences
FORCE_DRAFT = os.environ.get("FORCE_DRAFT", "").strip().lower() in ("1", "true", "yes")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_FILE = os.path.join(ROOT, "state", "state.json")
FONT_DIR = os.path.join(ROOT, "fonts")
LOGO_FILE = os.path.join(ROOT, "assets", "logo.png")
MAP_FILE = os.path.join(ROOT, "assets", "map_data.json")   # Natural Earth 1:50m countries + US/CA/AU states

HTTP = requests.Session()
HTTP.headers["User-Agent"] = "Mozilla/5.0 (compatible; 7SeasNewsBot/1.0)"
# Short network hiccups ("Connection reset by peer", busy servers) are retried by themselves.
# Connection failures (nothing was sent yet) are retried for every request; read errors and busy answers
# (429/5xx) only for GET/DELETE, so a Facebook post is never sent twice.
_RETRY = Retry(total=3, connect=3, read=2, status=2, backoff_factor=1.5,
               status_forcelist=(429, 500, 502, 503, 504), allowed_methods=frozenset({"GET", "HEAD", "DELETE"}),
               raise_on_status=False, respect_retry_after_header=False)
HTTP.mount("https://", HTTPAdapter(max_retries=_RETRY))
HTTP.mount("http://", HTTPAdapter(max_retries=_RETRY))
NET_ERRORS = (requests.exceptions.ConnectionError, requests.exceptions.Timeout)

W, H = 1080, 1350  # Facebook portrait post


def now_utc():
    return datetime.now(timezone.utc)


def log(*a):
    print(f"[{now_utc():%H:%M:%S}]", *a, flush=True)


# =============================================================================
# STATE (saved in state/state.json and committed back to the repo)
# =============================================================================

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            s = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        s = {}
    s.setdefault("tg_offset", 0)
    s.setdefault("drafts", {})
    s.setdefault("seen_links", [])
    s.setdefault("recent_topics", [])   # [[iso_time, [keywords], draft_id]]
    s.setdefault("last_draft_at", None)
    s.setdefault("last_slot", None)
    return s


def save_state(s):
    cutoff = now_utc() - timedelta(days=4)
    s["drafts"] = {
        k: d for k, d in s["drafts"].items()
        if datetime.fromisoformat(d["created_at"]) > cutoff
    }
    s["seen_links"] = s["seen_links"][-2000:]
    topic_cut = now_utc() - timedelta(days=3)
    s["recent_topics"] = [t for t in s["recent_topics"]
                          if datetime.fromisoformat(t[0]) > topic_cut][-300:]
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=1, ensure_ascii=False)


# =============================================================================
# TELEGRAM
# =============================================================================

def tg(method, files=None, **data):
    for k, v in list(data.items()):
        if isinstance(v, (dict, list)):
            data[k] = json.dumps(v)
    for attempt in range(3):                 # Telegram hiccups (reset / timeout / 5xx page): wait and try again
        try:
            r = HTTP.post(f"https://api.telegram.org/bot{TG_TOKEN}/{method}",
                          data=data, files=files, timeout=60)
            j = r.json()
            if r.status_code < 500:
                break
        except NET_ERRORS + (ValueError,) as e:
            if attempt == 2:
                if method == "getFile":
                    raise                    # tg_download handles it
                log(f"Telegram {method} failed (network):", e)
                return {"ok": False, "description": f"network: {e}"}
        time.sleep(3 * (attempt + 1))
    if not j.get("ok"):
        log(f"Telegram {method} error:", j.get("description"))
    return j


def tg_text(text):
    return tg("sendMessage", chat_id=TG_CHAT, text=text[:4000],
              parse_mode="HTML", disable_web_page_preview="true")


def reel_allowed(d):
    """🎬 Reel only for drafts with a real photo (people / place), unless REELS_ONLY_GOOD_PHOTOS is off."""
    if not REELS_ENABLED:
        return False
    if not REELS_ONLY_GOOD_PHOTOS:
        return True
    bg = (d or {}).get("bg") or {}
    return bg.get("type") in ("photo", "people") and bool(bg.get("photos"))


def draft_buttons(pid, d=None):
    first = [{"text": "🚀 Post now", "callback_data": f"now:{pid}"},
             {"text": "🕒 Queue", "callback_data": f"queue:{pid}"}]
    if reel_allowed(d):
        first.insert(1, {"text": "🎬 Reel", "callback_data": f"reel:{pid}"})
    return {"inline_keyboard": [
        first,
        [{"text": "🔄 Other photo", "callback_data": f"photo:{pid}"},
         {"text": "❌ Skip", "callback_data": f"skip:{pid}"}],
    ]}


def tg_status(draft, label, cancel=False):
    """Replace the buttons under a draft with a status label (and optional Cancel)."""
    if draft.get("tg_message_id"):
        rows = [[{"text": label, "callback_data": "noop"}]]
        waiting = draft.get("status") == "queued" and draft.get("post_at") and not skips_gap(draft) \
            and datetime.fromisoformat(draft["post_at"]) > now_utc() + timedelta(minutes=1)
        if cancel and waiting:
            rows.append([{"text": "⚡ Post now anyway", "callback_data": f"rush:{draft['id']}"},
                         {"text": "↩️ Cancel", "callback_data": f"cancel:{draft['id']}"}])
        elif cancel:
            rows.append([{"text": "↩️ Cancel", "callback_data": f"cancel:{draft['id']}"}])
        tg("editMessageReplyMarkup", chat_id=TG_CHAT, message_id=draft["tg_message_id"],
           reply_markup={"inline_keyboard": rows})


def tg_reply(draft, text):
    """Send a small message as a reply to the draft (deleted later with the draft)."""
    j = tg("sendMessage", chat_id=TG_CHAT, text=text, parse_mode="HTML",
           reply_to_message_id=draft.get("tg_message_id", ""),
           allow_sending_without_reply="true", disable_web_page_preview="true")
    if j.get("ok"):
        draft.setdefault("extra_msgs", []).append(j["result"]["message_id"])
    return j


def tg_clear(draft):
    """Remove a finished draft (and its little reply messages) from the bot chat."""
    for mid in [draft.get("tg_message_id")] + draft.get("extra_msgs", []):
        if mid:
            tg("deleteMessage", chat_id=TG_CHAT, message_id=mid)
    draft["extra_msgs"] = []
    draft["cleared"] = True


def log_note(state, text):
    """A short note in the log channel (or the bot chat if no channel is linked)."""
    ch = state.get("log_channel")
    if not (ch and tg("sendMessage", chat_id=ch, text=text[:4000], parse_mode="HTML",
                      disable_web_page_preview="true").get("ok")):
        tg_text(text)


def log_buttons(d, ask=False):
    """🗑 Delete under a published post in the log (asks once more before deleting)."""
    if not d.get("fb_post_id") or d.get("status") == "deleted":
        return {"inline_keyboard": []}
    if ask:
        return {"inline_keyboard": [[{"text": "✅ Yes, delete from Facebook", "callback_data": f"delok:{d['id']}"},
                                     {"text": "↩️ Keep", "callback_data": f"delno:{d['id']}"}]]}
    return {"inline_keyboard": [[{"text": "🗑 Delete", "callback_data": f"del:{d['id']}"}]]}


def facebook_delete(obj_id):
    r = HTTP.delete(f"https://graph.facebook.com/{obj_id}", params={"access_token": FB_TOKEN}, timeout=60)
    j = r.json()
    if isinstance(j, dict) and "error" in j:
        raise RuntimeError(j["error"].get("message", str(j["error"])))


def handle_delete(state, d, action):
    """del → ask; delno → back; delok → delete the post (and its Reel) from Facebook."""
    chat, mid = d.get("log_chat"), d.get("log_msg_id")
    if action == "del":
        tg("editMessageReplyMarkup", chat_id=chat, message_id=mid, reply_markup=log_buttons(d, ask=True))
    elif action == "delno":
        tg("editMessageReplyMarkup", chat_id=chat, message_id=mid, reply_markup=log_buttons(d))
    elif action == "delok" and d.get("status") == "posted":
        try:
            facebook_delete(d["fb_post_id"])
        except Exception as e:
            tg("sendMessage", chat_id=chat, text=f"⚠️ Could not delete it:\n<code>{html.escape(str(e))[:300]}</code>",
               parse_mode="HTML", reply_to_message_id=mid)
            tg("editMessageReplyMarkup", chat_id=chat, message_id=mid, reply_markup=log_buttons(d))
            return
        note = ""
        if d.get("fb_reel_id"):
            try:
                facebook_delete(d["fb_reel_id"])
                note = " (and its Reel)"
            except Exception as e:
                note = f" (the Reel could not be deleted: {html.escape(str(e))[:120]})"
        d["status"] = "deleted"
        d["log_text"] = d.get("log_text", "").replace("✅ <b>Published</b>", "🗑 <b>Deleted from Facebook</b>", 1).replace(
            "⚠️ <b>Published, but it looks like an earlier post</b>", "🗑 <b>Deleted from Facebook</b>", 1).replace(
            "Same news? Tap 🗑 Delete.", "")
        if d.get("log_photo"):
            tg("editMessageCaption", chat_id=chat, message_id=mid, caption=d["log_text"][:1024], parse_mode="HTML",
               reply_markup=log_buttons(d))
        else:
            tg("editMessageText", chat_id=chat, message_id=mid, text=d["log_text"][:4000], parse_mode="HTML",
               disable_web_page_preview="true", reply_markup=log_buttons(d))
        log("Deleted from Facebook", d["id"], note)


def log_to_channel(state, d, fb_link):
    """Copy a published post to your 'published posts' channel (if linked)."""
    ch = state.get("log_channel")
    now = now_utc()
    text = (f"✅ <b>Published</b> · {ny_now():%b %d} · {ny_time(now)} New York · {lk_time(now)} Sri Lanka\n\n"
            f"<b>{html.escape(d['headline'])}</b>\n"
            f"<i>{html.escape(', '.join(d['sources']))}</i>"
            + (f"\n{news_time_text(d)}" if d.get("news_time") else "")
            + (f"\n{html.escape(d['photo_line'])}" if d.get("photo_line") else "")
            + (f"\n\n🔗 <a href=\"{fb_link}\">Open on Facebook</a>" if fb_link else ""))
    try:
        dup = find_duplicate(state, d, loose=True)
    except Exception:
        dup = None
    if dup and dup.get("status") == "posted":    # posted anyway (SKIP_LOOKALIKES = False): 🗑 Delete if not wanted
        text += f"\n\n⚠️ <i>Looks like an earlier post: “{html.escape(dup['headline'][:120])}”. Tap 🗑 Delete if it's the same news.</i>"
    if not TELEGRAM_POST_MESSAGES:               # posts are not listed one by one: only a note when you should look
        if not (dup and dup.get("status") == "posted"):
            return False
        ch = None
        text = (f"⚠️ <b>Published, but it looks like an earlier post</b>\n\n<b>{html.escape(d['headline'])}</b>\n"
                f"Earlier: <i>{html.escape(dup['headline'][:120])}</i>\n"
                + (f"🔗 <a href=\"{fb_link}\">Open on Facebook</a>\n" if fb_link else "")
                + "Same news? Tap 🗑 Delete.")
    d["log_text"] = text   # kept so the stats line can be added under it later
    if ch:
        j = tg("sendPhoto", chat_id=ch, photo=d["tg_file_id"], caption=text, parse_mode="HTML",
               reply_markup=log_buttons(d))
        if j.get("ok"):
            d.update(log_chat=ch, log_msg_id=j["result"]["message_id"], log_photo=True)
            return True
    j = tg("sendMessage", chat_id=TG_CHAT, text=text[:4000], parse_mode="HTML",
           disable_web_page_preview="true", reply_markup=log_buttons(d))   # no channel linked (or it failed)
    if j.get("ok"):
        d.update(log_chat=TG_CHAT, log_msg_id=j["result"]["message_id"], log_photo=False)
    return False


# ---------- Post stats (likes / comments / shares / reach) ----------

def short_num(n):
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M".replace(".0M", "M")
    if n >= 1000:
        return f"{n / 1000:.1f}K".replace(".0K", "K")
    return str(n)


def fb_get(path, **params):
    r = HTTP.get(f"https://graph.facebook.com/{path}", params=dict(params, access_token=FB_TOKEN), timeout=30)
    j = r.json()
    if "error" in j:
        raise RuntimeError(j["error"].get("message", str(j["error"])))
    return j


REACH_METRICS = ["post_total_media_view_unique", "post_impressions_unique"]


def fb_post_stats(state, post_id):
    """Reactions, comments, shares (+ reach if Facebook allows it) for one published post."""
    j = fb_get(post_id, fields="reactions.summary(total_count).limit(0),"
                               "comments.summary(total_count).limit(0),shares")
    s = {"likes": j.get("reactions", {}).get("summary", {}).get("total_count", 0),
         "comments": j.get("comments", {}).get("summary", {}).get("total_count", 0),
         "shares": j.get("shares", {}).get("count", 0)}
    if not state.get("reach_off"):
        metrics = [state["reach_metric"]] if state.get("reach_metric") else REACH_METRICS
        refused = 0
        for metric in metrics:
            try:
                data = fb_get(f"{post_id}/insights", metric=metric).get("data") or []
                if data:
                    s["reach"] = data[0]["values"][0]["value"]
                    state["reach_metric"] = metric
                    break
            except Exception as e:
                refused += 1
                log("Reach not available with", metric, ":", e)
        if refused == len(metrics) and not state.get("reach_metric"):
            state["reach_off"] = True   # Facebook refuses reach for this Page token: stop asking
    return s


def stats_line(s):
    line = (f"📊 👍 {short_num(s['likes'])} · 💬 {short_num(s['comments'])} · "
            f"🔁 {short_num(s['shares'])}")
    if s.get("reach") is not None:
        line += f" · 👀 {short_num(s['reach'])} reached"
    return line


def update_post_stats(state, force=False):
    """Refresh the numbers of recent published posts and show them under each post in the channel."""
    now = now_utc()
    last = state.get("last_stats_at")
    if not force and last and now - datetime.fromisoformat(last) < timedelta(minutes=STATS_EVERY_MINUTES - 5):
        return
    state["last_stats_at"] = now.isoformat()
    for d in state["drafts"].values():
        if d.get("status") != "posted" or not d.get("fb_post_id") or not d.get("posted_at"):
            continue
        if now - datetime.fromisoformat(d["posted_at"]) > timedelta(days=STATS_DAYS):
            continue
        try:
            s = fb_post_stats(state, d["fb_post_id"])
        except Exception as e:
            log("Stats error:", d["id"], e)
            continue
        changed = s != d.get("stats")
        d["stats"] = s
        d["stats_at"] = now.isoformat()
        if changed and d.get("log_msg_id") and d.get("log_text"):
            text = f"{d['log_text']}\n\n{stats_line(s)}\n<i>Updated {lk_time(now)} Sri Lanka</i>"
            if d.get("log_photo"):
                tg("editMessageCaption", chat_id=d["log_chat"], message_id=d["log_msg_id"],
                   caption=text[:1024], parse_mode="HTML", reply_markup=log_buttons(d))
            else:
                tg("editMessageText", chat_id=d["log_chat"], message_id=d["log_msg_id"],
                   text=text[:4000], parse_mode="HTML", disable_web_page_preview="true",
                   reply_markup=log_buttons(d))


def stats_report(state):
    now = now_utc()
    posts = [d for d in state["drafts"].values() if d.get("status") == "posted" and d.get("posted_at")
             and now - datetime.fromisoformat(d["posted_at"]) <= timedelta(hours=24)]
    if not posts:
        return "📊 No posts published in the last 24 hours."
    score = lambda d: sum((d.get("stats") or {}).get(k, 0) for k in ("likes", "comments", "shares"))
    posts.sort(key=score, reverse=True)
    tot = {k: sum((d.get("stats") or {}).get(k, 0) for d in posts) for k in ("likes", "comments", "shares")}
    rows = []
    for n, d in enumerate(posts[:10], 1):
        link = f"https://www.facebook.com/{d['fb_post_id']}" if d.get("fb_post_id") else ""
        title = html.escape(d["headline"][:70])
        rows.append(f"{n}. " + (f'<a href="{link}">{title}</a>' if link else title) + "\n    "
                    + (stats_line(d["stats"]) if d.get("stats") else "📊 no numbers yet"))
    return (f"📊 <b>Last 24 hours</b> · {len(posts)} posts\n"
            f"Total: 👍 {short_num(tot['likes'])} · 💬 {short_num(tot['comments'])} · "
            f"🔁 {short_num(tot['shares'])}\n\n" + "\n\n".join(rows))


def stats_week(state):
    """Last 7 New York days: how many posts, and how well each post did on average.
    Compare the days: if more posts → less per post, you post too much."""
    days = {}
    for d in state["drafts"].values():
        if d.get("status") == "posted" and d.get("posted_at"):
            day = datetime.fromisoformat(d["posted_at"]).astimezone(ZoneInfo("America/New_York")).date()
            days.setdefault(day, []).append(d.get("stats") or {})
    if not days:
        return "📊 No posts yet."
    rows, have_reach = [], False
    for day in sorted(days)[-7:]:
        v = days[day]
        n = len(v)
        eng = sum((x.get("likes") or 0) + (x.get("comments") or 0) + (x.get("shares") or 0) for x in v)
        reach = [x["reach"] for x in v if x.get("reach") is not None]
        have_reach |= bool(reach)
        rows.append(f"<b>{day:%a %b %d}</b> · {n} posts\n"
                    f"    per post: 👍💬🔁 {eng / n:.1f}" + (f" · 👀 {sum(reach) / len(reach):.0f}" if reach else "")
                    + f"\n    whole day: 👍💬🔁 {eng}" + (f" · 👀 {short_num(sum(reach))}" if reach else ""))
    return ("📊 <b>Posts per day vs results</b> (New York days)\n\n" + "\n\n".join(rows) +
            "\n\n<i>How to read it: if days with MORE posts get LESS per post but MORE for the whole day, posting more "
            "helps. If the whole day stays the same, extra posts only split the same audience — post fewer, better ones. "
            "Change AUTO_MAX_PER_DAY in settings.py.</i>"
            + ("" if have_reach else "\n<i>👀 reach isn't available from Facebook yet, so likes+comments+shares are used.</i>"))


def tiktok_caption(d):
    """Short caption for TikTok: headline, summary, hashtags (TikTok captions can't have links)."""
    tags = " ".join("#" + re.sub(r"[^A-Za-z0-9_]", "", t) for t in d.get("hashtags", [])[:3]
                    if re.sub(r"[^A-Za-z0-9_]", "", t))
    head = f"🚨 BREAKING: {d['headline']}" if d.get("breaking") else d["headline"]
    text = "\n\n".join(x for x in with_follow_line([head, d.get("summary", "")])
                         + [f"{tags} {BRAND_HASHTAG} {TIKTOK_HASHTAGS}".strip()] if x)
    return text[:1000]


def send_to_tiktok_channel(state, d, image_bytes):
    """Send the post as a full-quality 1080x1920 file + caption to your content channel (if linked)."""
    ch = state.get("tiktok_channel")
    if not ch:
        return False
    stamp = ny_now().strftime("%Y-%m-%d_%H%M") + "NY"
    j = tg("sendDocument", chat_id=ch, caption=tiktok_caption(d),
           files={"document": (f"7seas_{stamp}_{d['id']}.jpg", story_image(image_bytes), "image/jpeg")})
    return bool(j.get("ok"))


def ny_now():
    """Current time in New York (the page's home time zone)."""
    return now_utc().astimezone(ZoneInfo(SLOT_TIMEZONE))


def ny_day(iso):
    return datetime.fromisoformat(iso).astimezone(ZoneInfo(SLOT_TIMEZONE)).date()


def file_name(day, *bits, ext="jpg"):
    """ONE naming style for every file the bot makes: 7seas_<New York day>_<what>.<ext>,
    e.g. 7seas_2026-11-20_part1_02.jpg · 7seas_2026-11-20_part1.mp4 (zips add the weekday, like the /day pack)."""
    return "_".join([f"7seas_{day:%Y-%m-%d}"] + [str(b) for b in bits if b]) + "." + ext


def new_style(day_s):
    """True = this NEWS day gets the new voice Shorts (ROUNDUP_STYLE "swap", from ROUNDUP_NEW_FROM on)."""
    return str(ROUNDUP_STYLE).lower() == "swap" and str(day_s)[:10] >= ROUNDUP_NEW_FROM


def new_thumb(day_s):
    """True = this NEWS day gets the new thumbnail (ROUNDUP_THUMB "new", from ROUNDUP_NEW_FROM on)."""
    return str(ROUNDUP_THUMB).lower() == "new" and str(day_s)[:10] >= ROUNDUP_NEW_FROM


def long_on(day_s):
    """True = this NEWS day gets the long daily video (ROUNDUP_LONG_VIDEO, from ROUNDUP_NEW_FROM on)."""
    return bool(ROUNDUP_LONG_VIDEO) and str(day_s)[:10] >= ROUNDUP_NEW_FROM


def load_long_file():
    """Results of the long video (written only by bot/longvideo.py)."""
    try:
        with open(LONG_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def long_report(day_s):
    """The long video's lines in the daily report ("" = off)."""
    if not long_on(day_s):
        return ""
    x = load_long_file().get(day_s)
    if not x:
        return "\n🎞 <b>Long video</b>: ⏳ not ready yet"
    if x.get("skipped") or x.get("error"):
        return "\n🎞 <b>Long video</b>: " + (f"⏭ not made ({html.escape(x['skipped'])})" if x.get("skipped")
                                            else "❌ not made — " + html.escape(x["error"])[:200])
    at = datetime.fromisoformat(x["post_at"])
    rows = [f"\n🎞 <b>Long video</b> · {int(x['seconds']) // 60}:{int(x['seconds']) % 60:02d} min · {x['stories']} stories · "
            f"{both_times(at)} · {ny_date_text(at)}"]
    for key, name in (("yt", "YouTube"), ("fb", "Facebook")):
        r = x.get(key) or {}
        rows.append(f"    {name} {platform_text(r)}" + (f" · <a href=\"{r['url']}\">link</a>" if r.get("url") else ""))
    return "\n".join(rows + ([f"    ⚠️ {html.escape(x['note'][:200])}"] if x.get("note") else []))


def long_module():
    """bot/longscript.py working with THIS running bot (not a second copy of main.py)."""
    sys.modules.setdefault("main", sys.modules[__name__])
    import longscript
    return longscript


def long_save(state, what, *args):
    """Save a story for the long video (what = "save_outside" / "save_minor"). Never disturbs the posts."""
    if not long_on(ny_now().date().isoformat()):
        return
    try:
        getattr(long_module(), what)(state, *args)
    except Exception as e:
        log("Long video: story not saved:", e)


def tiktok_mode(day_s=None):
    """ROUNDUP_TIKTOK in settings: "photos" / "video" / "manual" / "off" (old True/False still work).
    A news day in the new style: "photos" becomes "video" (the same video as the Shorts, no slides)."""
    v = _tiktok_setting()
    return "video" if v == "photos" and day_s and new_style(day_s) else v


def _tiktok_setting():
    v = ROUNDUP_TIKTOK
    if v is True:
        return "photos"
    if not v:
        return "off"
    v = str(v).strip().lower()
    return v if v in ("photos", "video", "manual", "off") else "photos"


def send_day_pack(state, day, so_far=False):
    """/day only (no automatic pack any more). All posts published on one New York day, sent as just
    2 messages to the bot chat:
    1) the list of titles (+ "End of <day>")   2) ONE zip file: a folder named after the day
       (e.g. "2026-11-10 Tuesday") with every image of the day in order (DAY_PACK_SIZE)."""
    ch = TG_CHAT
    posts = sorted([d for d in state["drafts"].values()
                    if d.get("status") == "posted" and d.get("posted_at") and ny_day(d["posted_at"]) == day],
                   key=lambda d: d["posted_at"])
    title = f"{day:%A, %b} {day.day}, {day.year}"
    if not posts:
        tg("sendMessage", chat_id=ch, parse_mode="HTML",
           text=f"📅 <b>{title}</b> (New York): no posts" + (" yet." if so_far else "."))
        return
    heads = [f"{n}. {d['headline']}" for n, d in enumerate(posts, 1)]
    end = (f"\n\n⏳ <b>So far</b> — the full pack comes after midnight New York." if so_far
           else f"\n\n✅ <b>End of {day:%b} {day.day}</b> (New York)")
    tg("sendMessage", chat_id=ch, parse_mode="HTML", disable_web_page_preview="true",
       text=(f"📅 <b>{title}</b> (New York) · {len(posts)} post{'s' if len(posts) != 1 else ''}\n\n"
             + html.escape("\n".join(heads))[:3800] + end))

    # ONE zip: a folder named after the day with every image of the day, in posting order
    folder = f"{day:%Y-%m-%d} {day:%A}"
    tall = str(DAY_PACK_SIZE).lower().replace(":", "x") != "4x5"
    parts, cur, size = [], [], 0
    for n, d in enumerate(posts, 1):
        try:
            img = tg_download(d["tg_file_id"])
            data = story_image(img) if tall else img
        except Exception as e:
            log("Day pack image failed:", d["id"], e)
            continue
        if cur and size + len(data) > 45 * 1024 * 1024:   # Telegram bots can send files up to 50 MB
            parts.append(cur)
            cur, size = [], 0
        cur.append((f"{folder}/{file_name(day, f'{n:02d}')}", data))
        size += len(data)
    if cur:
        parts.append(cur)
    for i, files in enumerate(parts, 1):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:   # photos are already compressed
            for name, data in files:
                z.writestr(name, data)
        part = f"_part{i}" if len(parts) > 1 else ""
        tg("sendDocument", chat_id=ch, caption=(f"📦 {day:%b} {day.day} · {len(files)} images"
                                                + (f" · part {i}/{len(parts)}" if len(parts) > 1 else "")
                                                + (" · so far" if so_far else "")),
           files={"document": (f"7seas_{day:%Y-%m-%d}_{day:%A}{'_so-far' if so_far else ''}{part}.zip",
                               buf.getvalue(), "application/zip")})


def lk_time(t):
    return t.astimezone(ZoneInfo("Asia/Colombo")).strftime("%I:%M %p").lstrip("0")


def ny_time(t):
    return t.astimezone(ZoneInfo(SLOT_TIMEZONE)).strftime("%I:%M %p").lstrip("0")


def both_times(t):
    """"6:25 PM SL · 7:55 AM NY". Both zones come from zoneinfo, so US summer/winter time is followed by itself."""
    return f"{lk_time(t)} SL · {ny_time(t)} NY"


def ny_date_text(t):
    """New York date of t, e.g. "Tue, Nov 18, 2026" (the date to pick in TikTok Studio)."""
    n = t.astimezone(ZoneInfo(SLOT_TIMEZONE))
    return f"{n:%a, %b} {n.day}, {n.year}"


def ago_text(t):
    mins = int((now_utc() - t).total_seconds() // 60)
    if mins < 1:
        return "just now"
    if mins < 60:
        return f"{mins} min ago"
    h, m = divmod(mins, 60)
    return f"{h}h {m}m ago" if m else f"{h}h ago"


def news_time_text(d):
    """When the outlets first reported the story, in Sri Lanka time."""
    if not d.get("news_time"):
        return ""
    first = datetime.fromisoformat(d["news_time"])
    last = datetime.fromisoformat(d["news_latest"]) if d.get("news_latest") else first
    hours = (now_utc() - last).total_seconds() / 3600
    dot = "🟢" if hours < 1 else ("🟡" if hours <= 3 else "🔴")
    txt = f"{dot} <b>Latest:</b> {lk_time(last)} Sri Lanka ({ago_text(last)})"
    if lk_time(first) != lk_time(last):
        txt += f" · first reported {lk_time(first)}"
    return txt


def when_text(t):
    now = now_utc()
    day = t.astimezone(ZoneInfo("Asia/Colombo")).date()
    today = now.astimezone(ZoneInfo("Asia/Colombo")).date()
    d = "today" if day == today else ("tomorrow" if day == today + timedelta(days=1) else f"{day:%b %d}")
    return f"{lk_time(t)} Sri Lanka {d}  ({ny_time(t)} New York)"


def set_commands_once(state):
    if state.get("commands_set") == 13:
        return
    tg("setMyCommands", commands=[
        {"command": "news", "description": "Look for fresh news right now"},
        {"command": "day", "description": "Today's posts as one zip (/day yesterday)"},
        {"command": "queue", "description": "What's queued and when it posts"},
        {"command": "status", "description": "Bot summary"},
        {"command": "stats", "description": "Likes, comments, shares (last 24h)"},
        {"command": "reels", "description": "Status of the last Reels on Facebook"},
        {"command": "roundup", "description": "Daily roundup videos (status, test)"},
        {"command": "instagram", "description": "Check the Instagram connection"},
        {"command": "new", "description": "Make your own post"},
        {"command": "pause", "description": "Stop automatic news"},
        {"command": "resume", "description": "Start automatic news again"},
        {"command": "channel", "description": "Link the Notices channel (uploaded videos)"},
        {"command": "help", "description": "How to use the bot"},
    ])
    state["commands_set"] = 13


def tg_download(file_id):
    j = tg("getFile", file_id=file_id)
    if not j.get("ok"):
        raise requests.exceptions.ConnectionError(f"Telegram getFile: {j.get('description')}")
    path = j["result"]["file_path"]
    r = HTTP.get(f"https://api.telegram.org/file/bot{TG_TOKEN}/{path}", timeout=60)
    r.raise_for_status()
    return r.content


# =============================================================================
# 1) READ BUTTON TAPS FROM TELEGRAM
# =============================================================================

def find_draft_by_message(state, message_id, caption=""):
    """The draft you replied to: by its message number, or else by its headline (first line)."""
    for d in state["drafts"].values():
        if d.get("tg_message_id") == message_id and d["status"] in ("pending", "queued"):
            return d
    headline = (caption or "").strip().split("\n")[0].strip()
    if headline:
        same = [d for d in state["drafts"].values()
                if d["status"] in ("pending", "queued") and d.get("headline", "").strip() == headline]
        if same:
            d = max(same, key=lambda x: x["created_at"])
            if message_id and message_id not in d.get("extra_msgs", []):
                d.setdefault("extra_msgs", []).append(message_id)   # delete that copy later too
            return d
    return None


def other_photo(state, d):
    """🔄 Other photo: rebuild the post with a different picture."""
    if not d.get("img_post"):
        tg_reply(d, "I can't find another photo for this one. Reply to the post with your own photo 📷")
        return
    used = set(d.get("used_urls", [])) | set(bg_urls(d.get("bg", {})))
    new_bg = choose_background(dict(d["img_post"], headline=d["headline"]), exclude=used, prefer_scene=True)
    if new_bg.get("type") == d.get("bg", {}).get("type") and not (set(bg_urls(new_bg)) - used):
        tg_reply(d, "No better photo found 🙁 — reply to the post with your own photo 📷")
        return
    new = {k: v for k, v in d.items()
           if k not in ("tg_message_id", "tg_file_id", "status", "queued_at", "post_now", "attempts", "extra_msgs")}
    new["bg"] = new_bg
    new["used_urls"] = sorted(used | set(bg_urls(new_bg)))
    new["id"] = hashlib.sha1(f"{d['id']}{time.time()}".encode()).hexdigest()[:10]
    new["created_at"] = now_utc().isoformat()
    if send_draft(state, new):
        d["status"] = "replaced"
        tg_clear(d)
        log("Other photo for", d["headline"])


def handle_reply(state, msg, d):
    """You replied to a draft with a photo (new image) or text (new headline)."""
    new = {k: v for k, v in d.items()
           if k not in ("tg_message_id", "tg_file_id", "status", "queued_at", "post_now", "attempts", "extra_msgs")}
    photo_id = None
    if msg.get("photo"):
        photo_id = msg["photo"][-1]["file_id"]
    elif str(msg.get("document", {}).get("mime_type", "")).startswith("image/"):
        photo_id = msg["document"]["file_id"]

    if photo_id:
        new["bg"] = {"type": "photo", "photos": [{"tg_file_id": photo_id, "credit": ""}]}
        what = "image"
    elif (msg.get("text") or "").strip() and not msg["text"].startswith("/"):
        new["headline"] = msg["text"].strip().rstrip(".")[:120]
        what = "headline"
    else:
        return
    new["id"] = hashlib.sha1(f"{d['id']}{time.time()}".encode()).hexdigest()[:10]
    new["created_at"] = now_utc().isoformat()
    if send_draft(state, new):
        d["status"] = "replaced"
        d.setdefault("extra_msgs", []).append(msg["message_id"])  # your reply message too
        tg_clear(d)
        log("Draft updated with new", what)


URL_RE = re.compile(r"https?://\S+")


def fetch_article(url):
    """Title, description and text of a news article you sent."""
    r = HTTP.get(url, timeout=25)
    r.raise_for_status()
    page = r.text

    def meta(name):
        for pat in (rf'<meta[^>]+(?:property|name)=["\']{re.escape(name)}["\'][^>]*content=["\']([^"\']*)',
                    rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]*(?:property|name)=["\']{re.escape(name)}["\']'):
            m_ = re.search(pat, page, re.I)
            if m_:
                return html.unescape(m_.group(1)).strip()
        return ""

    t = re.search(r"<title[^>]*>(.*?)</title>", page, re.I | re.S)
    title = meta("og:title") or (clean_html(t.group(1)) if t else "")
    paras = [clean_html(p) for p in re.findall(r"<p[^>]*>(.*?)</p>", page, re.I | re.S)]
    text = " ".join(p for p in paras if len(p) > 60)[:3000]
    site = meta("og:site_name") or urlparse(url).netloc.replace("www.", "")
    return {"title": title, "desc": meta("og:description") or meta("description"), "text": text, "site": site}


def handle_manual(state, msg):
    """You sent a link and/or a photo with a headline → make a post from it."""
    raw = (msg.get("text") or msg.get("caption") or "").strip()
    photo_id = None
    if msg.get("photo"):
        photo_id = msg["photo"][-1]["file_id"]
    elif str(msg.get("document", {}).get("mime_type", "")).startswith("image/"):
        photo_id = msg["document"]["file_id"]
    urls = URL_RE.findall(raw)
    lines = [ln.strip() for ln in URL_RE.sub("", raw).splitlines() if ln.strip()]
    breaking = False
    if lines and re.match(r"^breaking\b", lines[0], re.I):
        breaking = True
        lines[0] = re.sub(r"^breaking\s*[:\-–]?\s*", "", lines[0], flags=re.I)
        lines = [ln for ln in lines if ln]
    my_headline = lines[0].rstrip(".") if lines else ""
    my_text = " ".join(lines[1:])

    d = {"id": hashlib.sha1(f"{raw}{time.time()}".encode()).hexdigest()[:10],
         "created_at": now_utc().isoformat(), "manual": True, "label": "WORLD", "hashtags": [],
         "hook": "", "key_points": [], "breaking": breaking, "sources": [], "link": "", "links": []}
    if urls:
        url = urls[0].rstrip(").,")
        art = fetch_article(url)
        c = {"items": [{"source": art["site"], "title": art["title"],
                        "summary": f"{art['desc']} {art['text']}"[:2800]}]}
        post = gemini_write_neutral(c)
        if not my_headline:
            post = gemini_checked_headline(post, c)
        if post.get("skip_reason") and not my_headline:
            tg_text("⚠️ I couldn't write a neutral headline for this link ("
                    f"{html.escape(post['skip_reason'])}). Reply to the draft with your own headline.")
        d.update({
            "headline": my_headline or str(post["headline"]).strip().rstrip("."),
            "summary": my_text or str(post["summary"]).strip(),
            "label": str(post.get("label") or "WORLD").upper()[:18],
            "hashtags": [str(t) for t in (post.get("hashtags") or [])][:3],
            "hook": clean_hook(dict(post, breaking=breaking or post.get("breaking"))),
            "key_points": [str(k).strip() for k in (post.get("key_points") or []) if str(k).strip()][:3],
            "breaking": breaking or bool(post.get("breaking")),
            "sources": [art["site"]], "link": url, "links": [[art["site"], url]],
        })
        bg_post = dict(post, headline=d["headline"])
    else:
        if not my_headline:
            tg_text("To make a post, send me:\n• a <b>news link</b> (I write the post), or\n"
                    "• a <b>photo</b> with a caption: first line = headline, next lines = text.\n"
                    "Start with <b>BREAKING:</b> for breaking news.")
            return
        d.update({"headline": my_headline, "summary": my_text})
        bg_post = None
    if bg_post:
        d["img_post"] = {k: bg_post.get(k) for k in ("headline", "people", "image_query", "image_queries", "image_style",
                                                     "location", "nearby_city", "event_query", "topic_photo", "label",
                                                     "action_subject")}
    if photo_id:
        d["bg"] = {"type": "photo", "photos": [{"tg_file_id": photo_id, "credit": ""}]}
    elif bg_post:
        d["bg"] = choose_background(bg_post)
    else:
        d["bg"] = {"type": "brand", "photos": []}
    if send_draft(state, d):
        tg("deleteMessage", chat_id=TG_CHAT, message_id=msg["message_id"])
        log("Manual draft made:", d["headline"])


def process_telegram(state, wait=0):
    """Handle new button taps and messages. wait = seconds to wait for new ones (long polling)."""
    j = tg("getUpdates", offset=state["tg_offset"], timeout=wait,
           allowed_updates=["callback_query", "message"])
    for u in j.get("result", []):
        state["tg_offset"] = u["update_id"] + 1

        cq = u.get("callback_query")
        if cq:
            chat_id = str(cq.get("message", {}).get("chat", {}).get("id", ""))
            data = cq.get("data", "")
            log_chat_ok = (chat_id == str(state.get("log_channel") or "") and data.split(":")[0] in ("del", "delok", "delno")
                           and str(cq.get("from", {}).get("id", "")) == TG_CHAT)   # only you, not channel members
            if chat_id != TG_CHAT and not log_chat_ok:
                continue  # ignore anyone else
            tg("answerCallbackQuery", callback_query_id=cq["id"])
            if ":" not in data:
                continue
            action, pid = data.split(":", 1)
            if action in ("rok", "rchg", "rskip", "rdone"):          # daily roundup buttons
                if chat_id == TG_CHAT:
                    if action == "rdone":
                        tg("editMessageReplyMarkup", chat_id=TG_CHAT, message_id=cq["message"]["message_id"],
                           reply_markup={"inline_keyboard": [[{"text": "✅ Done", "callback_data": "x"}]]})
                    handle_roundup_tap(state, action, pid.split(":")[0])
                continue
            d = state["drafts"].get(pid)
            if not d:
                continue
            if action == "retry" and d["status"] == "failed":    # 🔁 Try again after a Facebook error
                d.update(status="queued", attempts=0, post_now=True, rush=True,
                         queued_at=now_utc().isoformat(), post_at=now_utc().isoformat())
                tg_status(d, "🔁 Trying again…")
                log("Retry", pid)
                continue
            if action == "rush" and d["status"] == "queued":     # ⚡ Post now anyway: skip the wait
                d.update(rush=True, post_now=True, post_at=now_utc().isoformat())
                tg_status(d, "⚡ Posting now…")
                log("Rush", pid)
                continue
            if action in ("del", "delok", "delno"):
                if str(d.get("log_chat")) == chat_id:
                    handle_delete(state, d, action)
                continue
            if action == "cancel" and d["status"] == "queued":
                d["status"] = "pending"
                d.pop("queued_at", None)
                d.pop("post_now", None)
                d.pop("make_reel", None)
                d.pop("auto", None)
                d.pop("post_at", None)
                d.pop("rush", None)
                tg("editMessageReplyMarkup", chat_id=TG_CHAT, message_id=d["tg_message_id"],
                   reply_markup=draft_buttons(pid, d))
                tg_reply(d, "↩️ Cancelled. It's back to waiting for your choice.")
                continue
            if d["status"] != "pending":
                continue
            if action == "photo":
                other_photo(state, d)
                continue
            if action == "skip":
                d["status"] = "skipped"
                tg_clear(d)
                log("Skipped", pid)
            elif action in ("now", "queue", "reel") and duplicate_blocked(
                    state, d, {"now": "🚀 Post now", "queue": "🕒 Queue", "reel": "🎬 Reel"}[action]):
                continue
            elif action in ("now", "reel"):
                d["status"] = "queued"
                d["queued_at"] = now_utc().isoformat()
                d["post_now"] = True
                if action == "reel" and reel_allowed(d):
                    d["make_reel"] = True
                    left = REELS_PER_DAY - reels_today(state)
                    plan_post(state, d, "🎬 Posting + making Reel" if left > 0 else "🚀 Posting now (Reel limit reached)")
                else:
                    plan_post(state, d, "🚀 Posting now")
                log("Approved", pid, action)
            elif action == "queue":
                d["status"] = "queued"
                d["queued_at"] = now_utc().isoformat()
                d["post_now"] = False
                plan = dict((x["id"], t) for x, t in queue_schedule(state))
                t = plan.get(pid)
                pos = list(plan).index(pid) + 1 if pid in plan else "?"
                tg_status(d, f"🕒 Queued · {lk_time(t)} SL" if t else "🕒 Queued", cancel=True)
                warn = ""
                if t and t > news_age_limit(d):
                    warn = ("\n\n⚠️ The news will be more than "
                            f"{QUEUE_EXPIRE_HOURS} hours old by then, so it will probably be removed "
                            "before its turn. Tap ↩️ Cancel and use 🚀 Post now if you want it out.")
                tg_reply(d, f"🕒 <b>Queued</b> (#{pos} in line)\nWill post at <b>{when_text(t)}</b>{warn}"
                         if t else "🕒 Queued")
                log("Approved", pid, "queue")
            continue

        msg = u.get("message")
        if not msg or str(msg.get("chat", {}).get("id")) != TG_CHAT:
            continue

        fwd = msg.get("forward_from_chat") or (msg.get("forward_origin") or {}).get("chat")
        if fwd and fwd.get("type") == "channel":
            kind = "log_channel"
            state[kind] = fwd["id"]
            t = tg("sendMessage", chat_id=fwd["id"],
                   text="✅ 7 Seas News bot connected. Video notices will appear here.")
            if t.get("ok"):
                tg_text(f"✅ Channel <b>{html.escape(fwd.get('title', ''))}</b> linked: video notices go there.")
            else:
                state.pop(kind, None)
                tg_text("⚠️ I can't post in that channel yet. Add me to the channel as an "
                        "<b>admin</b> (with 'Post messages'), then forward a message again.")
            continue

        rep = msg.get("reply_to_message")
        if rep and msg.get("text") and find_roundup_by_message(state, rep.get("message_id")):
            roundup_change(state, find_roundup_by_message(state, rep.get("message_id")), msg["text"])
            continue
        if rep:
            d = find_draft_by_message(state, rep.get("message_id"), rep.get("caption") or rep.get("text") or "")
            if d:
                try:
                    handle_reply(state, msg, d)
                except Exception as e:
                    tg_text(f"⚠️ Could not update that post: {html.escape(str(e))[:300]}")
            else:
                tg_text("That post can't be changed anymore (already posted, skipped or replaced).")
            continue

        raw = (msg.get("text") or msg.get("caption") or "").strip()
        has_photo = bool(msg.get("photo")) or str(msg.get("document", {}).get("mime_type", "")).startswith("image/")
        if has_photo or (raw and not raw.startswith("/")):
            try:
                handle_manual(state, msg)
            except Exception as e:
                tg_text(f"⚠️ Could not make that post: <code>{html.escape(str(e))[:300]}</code>")
            continue

        text = raw.lower()
        if text.startswith("/pause"):
            state["paused"] = True
            tg_text("⏸ Paused. I won't look for new news until you send /resume.\n"
                    "(Queued posts still publish, and you can still send your own posts.)")
        elif text.startswith("/resume"):
            state["paused"] = False
            tg_text("▶️ Resumed. I'll send new news again.")
        elif text.startswith("/new") and not text.startswith("/news"):
            tg_text("✍️ <b>Make your own post</b>\n\n"
                    "<b>Option 1 — a link:</b> paste a news article link. I read it and write the post.\n"
                    "Add a line of text above the link to use your own headline.\n\n"
                    "<b>Option 2 — a photo:</b> send a photo with a caption:\n"
                    "first line = headline, next lines = text.\n\n"
                    "Start with <b>BREAKING:</b> for breaking news.\n"
                    "I'll send it back with the buttons to approve.")
        elif text.startswith("/queue"):
            plan = queue_schedule(state)
            if not plan:
                tg_text("📭 Nothing is queued right now.")
            else:
                rows = [f"{n}. <b>{html.escape(d['headline'])}</b>\n    🕒 Posts: {when_text(t)}"
                        + (f"\n    🕐 News: {lk_time(datetime.fromisoformat(d['news_time']))} SL "
                           f"({ago_text(datetime.fromisoformat(d['news_time']))})" if d.get("news_time") else "")
                        for n, (d, t) in enumerate(plan, 1)]
                tg_text("🗓 <b>Queue</b>\n\n" + "\n\n".join(rows) +
                        "\n\nTo cancel one, tap ↩️ Cancel under that post.")
        elif text.startswith("/channel"):
            tg_text("📢 <b>Notices channel</b>: one message per uploaded video (thumbnail, time, links)\n"
                    "1. Create a Telegram channel (e.g. '7 Seas – Notices')\n"
                    "2. Channel info → Administrators → Add admin → add this bot\n"
                    "3. Post any message in the channel and <b>forward it to me</b>\n\n"
                    + ("Currently linked ✅" if state.get("log_channel") else "Not linked yet."))
        elif text.startswith("/content") or text.startswith("/tiktok"):
            state.pop("tiktok_channel", None)
            tg_text("The content channel is not used any more. TikTok drafts go straight to your TikTok inbox.")
        elif text.startswith("/day"):
            if "yesterday" in text.lower():
                send_day_pack(state, ny_now().date() - timedelta(days=1))
            else:
                send_day_pack(state, ny_now().date(), so_far=True)
        elif text.startswith("/news"):
            state["news_now"] = True
            tg_text("🔎 Looking for fresh news now…")
        elif text.startswith("/stats"):
            try:
                update_post_stats(state, force=True)
            except Exception as e:
                log("Stats error:", e)
            tg_text(stats_week(state) if "week" in text.lower() else stats_report(state))
        elif text.startswith("/reels"):
            reels = sorted((d for d in state["drafts"].values() if d.get("fb_reel_id")),
                           key=lambda d: d.get("posted_at", ""))[-5:]
            if not reels:
                tg_text("🎬 No Reels uploaded yet.")
            for d in reels:
                st_, detail = reel_status(d["fb_reel_id"], wait=0)
                d["reel_status"] = st_
                icon = {"live": "✅ live", "processing": "⏳ still processing / not published",
                        "error": "❌ rejected", "unknown": "❓ unknown"}[st_]
                tg_text(f"🎬 <b>{html.escape(d['headline'][:80])}</b>\n{icon}\n<i>{html.escape(detail)}</i>")
        elif text.startswith("/instagram"):
            tg_text(instagram_check())
        elif text.startswith("/roundup"):
            rs = state.get("roundup", {})
            if "test" in text:
                day_s = (ny_now().date() - timedelta(days=1)).isoformat()
                tg_text(f"🧪 Making a TEST roundup of {day_s} (Telegram only, no uploads)…")
                roundup_start(state, day_s, test=True)
            elif not rs:
                tg_text("🎬 No roundups yet. The first plan comes after midnight New York.")
            else:
                res = load_roundup_file()
                rows = []
                for day_s in sorted(rs)[-4:]:
                    i = rs[day_s]
                    line = f"<b>{day_s}</b>: {i.get('status')}" + (" (test)" if i.get("test") else "")
                    for n, p in enumerate((res.get(day_s) or {}).get("parts") or [], 1):
                        tt = p.get("tt") if isinstance(p.get("tt"), dict) else {}
                        line += (f"\n  Part {n}: Facebook {p.get('fb', {}).get('state', '-')} · "
                                 f"YouTube {p.get('yt', {}).get('state', '-')} · TikTok {tt.get('state', '-')}")
                    rows.append(line)
                tg_text("🎬 <b>Roundups</b>\n" + "\n".join(rows) + "\n\n/roundup test = a test of yesterday now")
        elif text.startswith("/status"):
            q = [d for d in state["drafts"].values() if d["status"] == "queued"]
            p = [d for d in state["drafts"].values() if d["status"] == "pending"]
            tg_text(f"📊 <b>{BRAND_NAME} bot</b>\n"
                    f"Waiting for your approval: {len(p)}\n"
                    f"Queued to post: {len(q)}\n"
                    f"Next time slot: {next_slot_text()}\n"
                    f"Automatic news: {'⏸ paused' if state.get('paused') else '▶️ on'}")
        elif text.startswith("/start") or text.startswith("/help"):
            tg_text("👋 I send you news posts to approve.\n\n"
                    "🚀 <b>Post now</b> – publishes within a minute\n"
                    "🕒 <b>Queue</b> – publishes at the next US time slot\n"
                    "🔄 <b>Other photo</b> – tries a different picture\n"
                    "❌ <b>Skip</b> – drops it\n\n"
                    "✏️ <b>Change a post:</b> reply to it with\n"
                    "• a <b>photo</b> → new background image\n"
                    "• <b>text</b> → new headline\n"
                    "I send back the new version to approve.\n\n"
                    "✍️ <b>Your own post:</b> send a news link, or a photo with a headline (/new)\n\n"
                    "/news – look for fresh news right now\n"
                    "/day – today's posts (New York day) as one zip, here · /day yesterday = the whole of yesterday\n"
                    "/queue – what's queued and when it posts\n"
                    "/pause · /resume – stop/start automatic news\n"
                    "/channel – link the Notices channel (one message per uploaded video)\n"
                    "/stats – likes, comments and shares of the last 24 hours\n"
                    "/stats week – posts per day vs likes/reach per post (find the best number of posts)\n"
                    "/reels – what Facebook did with the last Reels (live / processing / rejected and why)\n"
                    "/instagram – check that the bot can post Reels to Instagram (posts nothing)\n"
                    "/roundup – daily roundup videos (status · /roundup test)\n"
                    "/status – bot summary")


# =============================================================================
# 2) PUBLISH TO FACEBOOK
# =============================================================================

def slot_times_around(now):
    tz = ZoneInfo(SLOT_TIMEZONE)
    local = now.astimezone(tz)
    out = []
    for day in (-1, 0, 1):
        base = (local + timedelta(days=day)).date()
        for s in POST_SLOTS:
            hh, mm = map(int, s.split(":"))
            out.append(datetime(base.year, base.month, base.day, hh, mm, tzinfo=tz))
    return sorted(out)


def current_slot(now):
    """Most recent slot that started within the last 3 hours, or None."""
    past = [t for t in slot_times_around(now) if t <= now]
    if past and now - past[-1] <= timedelta(hours=3):
        return past[-1]
    return None


def next_slot_text():
    now = now_utc()
    nxt = [t for t in slot_times_around(now) if t > now][0]
    lk = nxt.astimezone(ZoneInfo("Asia/Colombo"))
    return f"{nxt:%I:%M %p} New York  ({lk:%I:%M %p} Sri Lanka)"


def facebook_comment(post_id, text):
    """Comment on a post as the Page. Returns the comment id."""
    r = HTTP.post(f"https://graph.facebook.com/{post_id}/comments",
                  data={"message": text, "access_token": FB_TOKEN}, timeout=60)
    j = r.json()
    if "error" in j:
        raise RuntimeError(j["error"].get("message", str(j["error"])))
    return j.get("id")


def first_comment_wanted(d):
    """Link goes in the first comment (and is not already in the caption, e.g. drafts made before the change)."""
    link = d.get("link")
    return bool(LINK_IN_FIRST_COMMENT and SHOW_READ_MORE_LINK and link and link not in d.get("caption", ""))


def first_comment_text(d):
    """'📖 Read the full story: <url>' + (COMMENT_KEY_FACTS) 2–3 short facts, unless they're already in the caption."""
    text = f"📖 Read the full story: {d['link']}"
    facts = [k for k in d.get("key_points", [])[:3] if k and k not in d.get("caption", "")]
    if COMMENT_KEY_FACTS and facts and not d.get("breaking"):
        text += "\n\n📌 Key facts:\n" + "\n".join(f"• {k}" for k in facts)
    return text


def post_first_comment(state, d, post_id):
    """'📖 Read the full story: <url>' as the Page's first comment. Never blocks or retries the post."""
    if not (post_id and first_comment_wanted(d)):
        return
    time.sleep(5)                                  # give Facebook a moment after publishing
    try:
        d["fb_comment_id"] = facebook_comment(post_id, first_comment_text(d))
        log("First comment added", d["id"])
    except Exception as e:
        err = str(e)
        log("First comment error:", err)
        perm = re.search(r"permission|\(#200\)|\(#10\)|pages_manage_engagement|not authorized", err, re.I)
        if not perm:                               # an error → bot chat (the published channel only logs posts)
            tg_text(f"⚠️ <b>Link comment failed</b> (the post is live)\n<b>{html.escape(d['headline'])}</b>\n"
                    f"<code>{html.escape(err)[:300]}</code>\n\n📖 {html.escape(d['link'])}")
        if perm and not state.get("comment_perm_told"):
            state["comment_perm_told"] = True
            tg_text("⚠️ <b>The bot can't comment as the Page.</b> Your Page token is missing the "
                    "<b>pages_manage_engagement</b> permission.\n\n"
                    "How to fix it:\n"
                    "1. Open developers.facebook.com/tools/explorer\n"
                    "2. Pick your app (top right) and <b>Get User Access Token</b>.\n"
                    "3. Tick: pages_show_list, pages_read_engagement, pages_manage_posts, "
                    "<b>pages_manage_engagement</b> (keep any others you had, e.g. publish_video).\n"
                    "4. Generate the token, allow all pages, and make it long-lived the same way as "
                    "before (Access Token Debugger → Extend).\n"
                    "5. Get the never-expiring Page token: in the Explorer run <code>me/accounts</code> "
                    "with the long-lived token and copy your Page's access_token.\n"
                    "6. GitHub → repo → Settings → Secrets → Actions → update <b>FB_PAGE_TOKEN</b>.\n\n"
                    "Until then posts still publish; the link just won't be added. "
                    "Or set LINK_IN_FIRST_COMMENT = False in settings.py to put it back in the caption.")


def facebook_post_photo(image_bytes, caption):
    r = HTTP.post(
        f"https://graph.facebook.com/{FB_PAGE_ID}/photos",
        data={"message": caption, "access_token": FB_TOKEN, "published": "true"},
        files={"source": ("post.jpg", image_bytes, "image/jpeg")},
        timeout=120,
    )
    j = r.json()
    if "error" in j:
        raise RuntimeError(j["error"].get("message", str(j["error"])))
    return j.get("post_id") or j.get("id")


# =============================================================================
# SINGLE-STORY REELS (🎬 Reel button) — 1080x1920, 30 fps, H.264 + AAC (typing / breaking sounds)
# =============================================================================

RW, RH, FPS = 1080, 1920, 30
GRAPH_VERSION = "v25.0"                # Graph API version for the Reels upload
REEL_IMG_Y = 285                       # where the 1080x1350 post sits in the 9:16 frame


def ffmpeg_exe():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg                # optional fallback (pip install imageio-ffmpeg)
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        raise RuntimeError("ffmpeg is not installed")


def reel_frames_setup(d):
    """Background (blur top + post without headline + bottom colour), headline layout and end card."""
    lay = {}
    label = "BREAKING NEWS" if d.get("breaking") else d.get("label", "WORLD")
    clean = Image.open(io.BytesIO(render_image(d["headline"], label, d.get("sources", []), d["bg"],
                                               hide_headline=True, layout=lay))).convert("RGB")
    frame = Image.new("RGB", (RW, RH), BLACK)
    # top: blurred, 45 % darker zoom of the post's photo area
    photo_area = clean.crop((0, 120, W, int(H * 0.55)))
    top = cover(photo_area, RW, REEL_IMG_Y + 80, 0.5).filter(ImageFilter.GaussianBlur(28))
    top = Image.blend(top, Image.new("RGB", top.size, BLACK), 0.45)
    frame.paste(top, (0, 0))
    # bottom: the post's own bottom colour
    strip = clean.crop((0, H - 6, W, H)).resize((1, 1), Image.LANCZOS).getpixel((0, 0))
    frame.paste(Image.new("RGB", (RW, RH - REEL_IMG_Y - H), strip), (0, REEL_IMG_Y + H))
    frame.paste(clean, (0, REEL_IMG_Y))
    return frame, lay


def reel_end_card():
    card = Image.new("RGB", (RW, RH), BLACK)
    dr = ImageDraw.Draw(card)
    y = 700
    if os.path.exists(LOGO_FILE):
        logo = Image.open(LOGO_FILE).convert("RGBA")
        lw = 560
        logo = logo.resize((lw, int(logo.height * lw / logo.width)), Image.LANCZOS)
        card.paste(logo, ((RW - lw) // 2, y - logo.height - 70), logo)
    else:
        dr.text((RW // 2, y - 120), "7 SEAS NEWS", font=font("Poppins-Bold.ttf", 90), fill=WHITE, anchor="mm")
    dr.rectangle([RW // 2 - 70, y, RW // 2 + 70, y + 8], fill=RED)
    dr.text((RW // 2, y + 110), "FOLLOW FOR MORE", font=font("Poppins-Bold.ttf", 92), fill=WHITE, anchor="mm")
    sub = "VERIFIED WORLD NEWS · EVERY DAY"
    sf = font("Poppins-Medium.ttf", 36)
    sw = spaced_width(dr, sub, sf, 4)
    spaced(dr, ((RW - sw) / 2, y + 190), sub, sf, (200, 200, 205), 4)
    return card


AUDIO_SR = 48000


def _add(buf, start, samples):
    i0 = int(start * AUDIO_SR)
    for k, v in enumerate(samples):
        i = i0 + k
        if 0 <= i < len(buf):
            buf[i] += v


def _key_click(rng, space=False):
    """One keyboard click: short bright noise tick + a small low 'thock' (made from scratch)."""
    n = int(0.045 * AUDIO_SR)
    tone = rng.uniform(120, 170) if space else rng.uniform(190, 280)
    amp = rng.uniform(0.75, 1.0) * (1.15 if space else 1.0)
    out, lp, prev = [], 0.0, 0.0
    for k in range(n):
        t = k / AUDIO_SR
        noise = rng.uniform(-1, 1)
        hp = noise - prev                                    # simple high-pass → crisp tick
        prev = noise
        lp += 0.35 * (hp - lp)
        tick = lp * math.exp(-t / 0.0045) * 0.55
        thock = math.sin(2 * math.pi * tone * t) * math.exp(-t / 0.012) * (0.5 if space else 0.3)
        out.append((tick + thock) * amp)
    return out


def _breaking_sting():
    """Short original news-alert sound: low hit + three bright rising notes."""
    out = [0.0] * int(1.0 * AUDIO_SR)
    for k in range(int(0.7 * AUDIO_SR)):                     # low hit with falling pitch
        t = k / AUDIO_SR
        f = 48 + 40 * math.exp(-t / 0.08)
        out[k] += math.sin(2 * math.pi * f * t) * math.exp(-t / 0.22) * 0.9
    for start, f, length in ((0.02, 784.0, 0.22), (0.20, 988.0, 0.22), (0.38, 1319.0, 0.55)):
        i0 = int(start * AUDIO_SR)
        for k in range(int(length * AUDIO_SR)):
            t = k / AUDIO_SR
            env = min(1.0, t / 0.004) * math.exp(-t / (length * 0.45))
            v = (math.sin(2 * math.pi * f * t) + 0.35 * math.sin(4 * math.pi * f * t)
                 + 0.12 * math.sin(6 * math.pi * f * t))
            out[i0 + k] += v * env * 0.32
    return out


def _whoosh(length=0.6, seed=7):
    """Soft air whoosh for the end-card change."""
    rng = random.Random(seed)
    n, out, lp = int(length * AUDIO_SR), [], 0.0
    for k in range(n):
        x = k / n
        cut = 0.02 + 0.25 * math.sin(math.pi * x)            # filter opens then closes
        lp += cut * (rng.uniform(-1, 1) - lp)
        out.append(lp * math.sin(math.pi * x) ** 2 * 0.9)
    return out


def reel_audio(seconds, key_times, breaking, whoosh_at):
    """Mono 16-bit WAV: typing clicks, breaking sting, end whoosh. Silent if sounds are off."""
    import wave
    import array
    buf = [0.0] * int(seconds * AUDIO_SR)
    rng = random.Random(len(key_times))
    if REEL_BREAKING_SOUND and breaking:
        _add(buf, 0.05, _breaking_sting())
    if REEL_TYPING_SOUND:
        for t, ch in key_times:
            _add(buf, t + rng.uniform(-0.006, 0.006), _key_click(rng, ch == " "))
        _add(buf, whoosh_at - 0.3, _whoosh())
    peak = max(1e-9, max(abs(v) for v in buf))
    gain = min(1.0, 0.89 / peak) * max(0.0, min(1.0, REEL_SOUND_VOLUME))
    pcm = array.array("h", (int(max(-1.0, min(1.0, v * gain)) * 32767) for v in buf))
    mem = io.BytesIO()
    with wave.open(mem, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(AUDIO_SR)
        w.writeframes(pcm.tobytes())
    return mem.getvalue()


def _boom():
    """Low boom under the roundup's opening cover."""
    n = int(1.2 * AUDIO_SR)
    return [math.sin(2 * math.pi * (42 + 30 * math.exp(-(k / AUDIO_SR) / 0.15)) * (k / AUDIO_SR))
            * math.exp(-(k / AUDIO_SR) / 0.45) * min(1.0, (k / AUDIO_SR) / 0.01) * 0.95 for k in range(n)]


def roundup_audio(events, seconds, path):
    """Roundup video sound = the bot's own Reel sounds (owner's choice): boom at the cover, the Reel key click per
    typed character (softer for spaces), the Reel whoosh at every swipe. events: (seconds, "boom"|"key"|"space"|
    "whoosh"). Writes a mono 16-bit WAV."""
    import wave
    import array
    buf = [0.0] * int(seconds * AUDIO_SR)
    rng = random.Random(len(events))
    click = {False: [_key_click(rng) for _ in range(6)], True: [_key_click(rng, True) for _ in range(3)]}
    wh = _whoosh(0.5)
    for t, kind in events:
        if kind == "boom":
            _add(buf, t, _boom())
        elif kind in ("key", "space") and REEL_TYPING_SOUND:
            _add(buf, t + rng.uniform(-0.006, 0.006), rng.choice(click[kind == "space"]))
        elif kind == "whoosh":
            _add(buf, max(0.0, t - 0.1), wh)
    peak = max(1e-9, max(abs(v) for v in buf))
    gain = min(1.0, 0.89 / peak) * max(0.0, min(1.0, REEL_SOUND_VOLUME))
    pcm = array.array("h", (int(max(-1.0, min(1.0, v * gain)) * 32767) for v in buf))
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(AUDIO_SR)
        w.writeframes(pcm.tobytes())


REEL_COVER = {}      # cover picture (full headline) of the last Reel made, sent to Facebook as its thumbnail
COVER_FRAMES = 3     # the first 0.1 s shows the full headline: Facebook's default cover is the first frame


def make_reel(d, seconds=None):
    """Build the Reel video for one post and return the MP4 bytes."""
    seconds = max(6, int(seconds or REEL_SECONDS))
    base, lay = reel_frames_setup(d)
    end = reel_end_card()
    lines, size = lay["lines"], lay["size"]
    hf = font("Poppins-Bold.ttf", size)
    x0, y0, lh = lay["x"], lay["y"] + REEL_IMG_Y, lay["line_h"]
    total_chars = sum(len(ln) for ln in lines)

    n_frames = seconds * FPS
    breaking = bool(d.get("breaking"))
    t_type0 = int((1.1 if breaking and REEL_BREAKING_SOUND else 0.4) * FPS)   # typing starts (after the sting)
    type_frames = int(min(4.5, max(1.8, total_chars * 0.055)) * FPS)
    end_start = n_frames - int(2.6 * FPS)                    # end card
    fade = int(0.4 * FPS)

    def shown_at(f):
        return 0 if f < t_type0 else min(total_chars, int((f - t_type0) / type_frames * total_chars) + 1)

    text = "".join(lines)
    key_times, last = [], 0
    for f in range(end_start):                               # one click per new letter
        now = shown_at(f)
        if now > last:
            key_times.append((f / FPS, text[now - 1]))
            last = now

    measure = ImageDraw.Draw(Image.new("RGB", (8, 8)))
    cmd = [ffmpeg_exe(), "-y", "-loglevel", "error",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{RW}x{RH}", "-r", str(FPS), "-i", "-",
           "-i", "AUDIO",
           "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p", "-profile:v", "high",
           "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "48000", "-t", str(seconds), "-movflags", "+faststart"]
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "reel.mp4")
        wav = os.path.join(tmp, "sound.wav")
        with open(wav, "wb") as fh:
            fh.write(reel_audio(seconds, key_times, breaking, end_start / FPS))
        cmd = [wav if c == "AUDIO" else c for c in cmd]
        proc = subprocess.Popen(cmd + [out], stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        cache = {}
        try:
            for f in range(n_frames):
                if f >= end_start + fade:
                    img = end
                else:
                    cover = f < COVER_FRAMES                         # opening frame = full headline (the cover)
                    shown = total_chars if cover else shown_at(f)
                    blink_on = not cover and (shown < total_chars or (f // 15) % 2 == 0)   # cursor blinks when done
                    key = (shown, blink_on)
                    if key not in cache:
                        img = base.copy()
                        dr = ImageDraw.Draw(img)
                        left, y, cx, cy = shown, y0, x0, y0
                        for ln in lines:
                            part = ln[:max(0, left)]
                            if part:
                                dr.text((x0 + 2, y + 3), part, font=hf, fill=(0, 0, 0))
                                dr.text((x0, y), part, font=hf, fill=WHITE)
                            if left > 0:
                                cx, cy = x0 + measure.textlength(part, font=hf), y
                            left -= len(ln)
                            y += lh
                            if left <= 0:
                                break
                        if blink_on:
                            dr.rectangle([cx + 6, cy + int(size * 0.18), cx + 6 + max(5, size // 12),
                                          cy + int(size * 1.12)], fill=RED)
                        cache = {key: img}                           # keep memory small
                    img = cache[key]
                    if f == 0:
                        mem = io.BytesIO()
                        img.save(mem, "JPEG", quality=90)
                        REEL_COVER["jpg"] = mem.getvalue()
                    if f >= end_start:                               # cross-fade into the end card
                        img = Image.blend(img, end, (f - end_start + 1) / fade)
                proc.stdin.write(img.tobytes())
            proc.stdin.close()
            err = proc.stderr.read().decode(errors="ignore")
            if proc.wait() != 0:
                raise RuntimeError("ffmpeg failed: " + err[-300:])
        except BrokenPipeError:
            proc.wait()
            raise RuntimeError("ffmpeg stopped: " + proc.stderr.read().decode(errors="ignore")[-300:])
        return open(out, "rb").read()


def reel_caption(d):
    """Headline, one-line summary, FOLLOW_LINE, 3–5 lowercase hashtags."""
    first = re.split(r"(?<=[.!?])\s+", str(d.get("summary", "")).strip())[0] if d.get("summary") else ""
    tags = ["#" + re.sub(r"[^A-Za-z0-9_]", "", t).lower() for t in d.get("hashtags", [])[:3]]
    tags += [BRAND_HASHTAG.lower()] + REEL_HASHTAGS.lower().split()
    tags = [t for t in dict.fromkeys(tags) if len(t) > 1][:5]
    head = f"🚨 BREAKING: {d['headline']}" if d.get("breaking") else d["headline"]
    return "\n\n".join(x for x in with_follow_line([head, first]) + [" ".join(tags)] if x)


def fb_reel_upload(video_bytes):
    """Reels step 1+2: start → upload the video to rupload.facebook.com. Returns the video id."""
    base = f"https://graph.facebook.com/{GRAPH_VERSION}/{FB_PAGE_ID}/video_reels"
    j = HTTP.post(base, data={"upload_phase": "start", "access_token": FB_TOKEN}, timeout=60).json()
    if "error" in j or not j.get("video_id"):
        raise RuntimeError("Reel start: " + str(j.get("error", {}).get("message", j)))
    vid = j["video_id"]
    up = j.get("upload_url") or f"https://rupload.facebook.com/video-upload/{GRAPH_VERSION}/{vid}"
    r = HTTP.post(up, data=video_bytes, timeout=300, headers={
        "Authorization": f"OAuth {FB_TOKEN}", "offset": "0", "file_size": str(len(video_bytes))})
    u = r.json() if r.text.strip().startswith("{") else {"error": {"message": r.text[:200]}}
    if not u.get("success"):
        raise RuntimeError("Reel upload: " + str(u.get("error", {}).get("message", u)))
    return vid


def fb_reel_finish(vid, caption, video_state="PUBLISHED", publish_at=None):
    """Reels step 3: PUBLISHED now, SCHEDULED (publish_at = UTC datetime, 10 min–30 days ahead) or DRAFT."""
    data = {"upload_phase": "finish", "video_id": vid, "video_state": video_state,
            "description": caption, "access_token": FB_TOKEN}
    if video_state == "SCHEDULED":
        data["scheduled_publish_time"] = str(int(publish_at.timestamp()))
    j = HTTP.post(f"https://graph.facebook.com/{GRAPH_VERSION}/{FB_PAGE_ID}/video_reels", timeout=60, data=data).json()
    if "error" in j or not j.get("success", True):
        raise RuntimeError("Reel finish: " + str(j.get("error", {}).get("message", j)))
    return j


def fb_reel_cover(vid, jpg):
    """Custom cover (thumbnail) of a Reel. Returns "set" or the reason it failed (never raises)."""
    try:
        t = HTTP.post(f"https://graph.facebook.com/{GRAPH_VERSION}/{vid}/thumbnails", timeout=60,
                      data={"is_preferred": "true", "access_token": FB_TOKEN},
                      files={"source": ("cover.jpg", jpg, "image/jpeg")}).json()
        res = "set" if not t.get("error") else str(t["error"].get("message") or t["error"])[:200]
    except Exception as e:
        res = str(e)[:200]
    log("Reel cover:", res)
    return res


def facebook_post_reel(video_bytes, caption):
    """Facebook Reels for Pages: start → upload to rupload.facebook.com → finish (PUBLISHED)."""
    base = f"https://graph.facebook.com/{GRAPH_VERSION}/{FB_PAGE_ID}/video_reels"
    j = HTTP.post(base, data={"upload_phase": "start", "access_token": FB_TOKEN}, timeout=60).json()
    if "error" in j or not j.get("video_id"):
        raise RuntimeError("Reel start: " + str(j.get("error", {}).get("message", j)))
    vid = j["video_id"]
    up = j.get("upload_url") or f"https://rupload.facebook.com/video-upload/{GRAPH_VERSION}/{vid}"
    r = HTTP.post(up, data=video_bytes, timeout=300, headers={
        "Authorization": f"OAuth {FB_TOKEN}", "offset": "0", "file_size": str(len(video_bytes))})
    u = r.json() if r.text.strip().startswith("{") else {"error": {"message": r.text[:200]}}
    if not u.get("success"):
        raise RuntimeError("Reel upload: " + str(u.get("error", {}).get("message", u)))
    j = HTTP.post(base, timeout=60, data={"upload_phase": "finish", "video_id": vid, "video_state": "PUBLISHED",
                                          "description": caption, "access_token": FB_TOKEN}).json()
    if "error" in j or not j.get("success", True):
        raise RuntimeError("Reel finish: " + str(j.get("error", {}).get("message", j)))
    if REEL_COVER.get("jpg"):                    # cover = the full headline (not the empty first typing frame)
        try:
            t = HTTP.post(f"https://graph.facebook.com/{GRAPH_VERSION}/{vid}/thumbnails", timeout=60,
                          data={"is_preferred": "true", "access_token": FB_TOKEN},
                          files={"source": ("cover.jpg", REEL_COVER["jpg"], "image/jpeg")}).json()
            log("Reel cover:", "set" if not t.get("error") else t["error"].get("message"))
        except Exception as e:
            log("Reel cover failed:", e)          # the Reel is still fine (its first frame is the cover too)
    return vid


def reel_status(vid, wait=150):
    """Ask Facebook what happened to the Reel after upload: waits while it is processing.
    Returns (state, detail): state = "live", "processing", "error" or "unknown"."""
    end, last = time.time() + wait, {}
    while True:
        try:
            j = fb_get(f"{GRAPH_VERSION}/{vid}", fields="status,permalink_url,published")
            last = j
        except Exception as e:
            return "unknown", str(e)[:200]
        st = j.get("status") or {}
        vs = str(st.get("video_status") or "").lower()
        proc = st.get("processing_phase") or {}
        pub = st.get("publishing_phase") or {}
        errs = (proc.get("errors") or []) + (pub.get("errors") or []) + ((st.get("uploading_phase") or {}).get("errors") or [])
        if vs == "error" or errs or str(proc.get("status")).lower() == "error":
            msg = "; ".join(str(e.get("message") or e) for e in errs) or "video processing failed"
            return "error", msg[:300]
        if vs == "ready" and str(pub.get("status") or "complete").lower() in ("complete", "published") \
                and j.get("published", True):
            return "live", j.get("permalink_url") or ""
        if time.time() > end:
            return "processing", f"video: {vs or '?'} · processing: {proc.get('status', '?')} · " \
                                 f"publishing: {pub.get('status', '?')} {pub.get('publish_status', '')}".strip()
        time.sleep(10)


def reels_today(state):
    return state.get("reels_count", {}).get(ny_now().date().isoformat(), 0)


def publish_reel(state, d):
    """After the post is live: make + publish its Reel (if under REELS_PER_DAY) and log the link."""
    day = ny_now().date().isoformat()
    if reels_today(state) >= REELS_PER_DAY:
        tg_text(f"🎬 Reel limit reached ({REELS_PER_DAY} today, New York day). The post is live, "
                f"but no Reel was made for: <b>{html.escape(d['headline'])}</b>")
        return
    try:
        video = make_reel(d)
        vid = facebook_post_reel(video, reel_caption(d))
    except Exception as e:
        log("Reel error:", e)
        tg_text(f"⚠️ The post is live, but the Reel failed:\n<code>{html.escape(str(e))[:500]}</code>\n\n"
                "If it mentions a permission, your Page token may need the pages_manage_posts and "
                "publish_video permissions (make a new token in the Graph API Explorer).")
        return
    counts = state.setdefault("reels_count", {})
    counts[day] = counts.get(day, 0) + 1
    for k in sorted(counts)[:-7]:            # keep one week
        counts.pop(k)
    d["fb_reel_id"] = vid
    link = f"https://www.facebook.com/reel/{vid}"
    status, detail = reel_status(vid)                # did Facebook really put it live?
    d["reel_status"] = status
    log("Reel uploaded", d["id"], vid, status, detail)
    now = now_utc()
    head = {"live": "🎬 <b>Reel published</b>", "processing": "🎬 <b>Reel uploaded, Facebook is still processing it</b>",
            "error": "⚠️ <b>Reel uploaded but Facebook rejected it</b>",
            "unknown": "🎬 <b>Reel uploaded</b> (couldn't check its status)"}[status]
    if status == "live" and detail.startswith("http"):
        link = detail
    text = (f"{head} · {ny_now():%b %d} · {ny_time(now)} New York · {lk_time(now)} Sri Lanka\n\n"
            f"<b>{html.escape(d['headline'])}</b>\n"
            f"Reels today: {counts[day]}/{REELS_PER_DAY}\n"
            + (f"<i>{html.escape(detail)}</i>\n" if status != "live" and detail else "")
            + f"\n🔗 <a href=\"{link}\">Open the Reel</a>")
    ch = state.get("log_channel")
    if not (ch and tg("sendMessage", chat_id=ch, text=text, parse_mode="HTML").get("ok")):
        tg_text(text)


def story_wanted(d):
    """Should this post also go to the Facebook Story? (SHARE_TO_STORY in settings.py)"""
    mode = str(SHARE_TO_STORY).strip().lower()
    if mode in ("all", "true", "yes"):
        return True
    if mode == "breaking":
        return bool(d.get("breaking"))
    return False


def story_image(image_bytes):
    """Put the 1080x1350 post image in the middle of a 1080x1920 black Story canvas."""
    post = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    post = post.resize((1080, round(post.height * 1080 / post.width)))
    canvas = Image.new("RGB", (1080, 1920), BLACK)
    canvas.paste(post, (0, (1920 - post.height) // 2))
    out = io.BytesIO()
    canvas.save(out, "JPEG", quality=92)
    return out.getvalue()


def facebook_post_story(image_bytes):
    """Share an image to the Page's Facebook Story (upload unpublished photo, then publish it as a Story)."""
    r = HTTP.post(
        f"https://graph.facebook.com/{FB_PAGE_ID}/photos",
        data={"access_token": FB_TOKEN, "published": "false"},
        files={"source": ("story.jpg", story_image(image_bytes), "image/jpeg")},
        timeout=120,
    )
    j = r.json()
    if "error" in j:
        raise RuntimeError(j["error"].get("message", str(j["error"])))
    r = HTTP.post(
        f"https://graph.facebook.com/{FB_PAGE_ID}/photo_stories",
        data={"photo_id": j["id"], "access_token": FB_TOKEN},
        timeout=120,
    )
    j = r.json()
    if "error" in j:
        raise RuntimeError(j["error"].get("message", str(j["error"])))
    return j.get("post_id") or j.get("id")


def news_age_limit(d):
    """The moment this post's news becomes too old to publish (QUEUE_EXPIRE_HOURS after the latest report).
    Your own posts have no report time, so the time you made them counts."""
    t = d.get("news_latest") or d.get("news_time") or d.get("created_at")
    return datetime.fromisoformat(t) + timedelta(hours=QUEUE_EXPIRE_HOURS)


def find_duplicate(state, d, loose=False):
    """A queued or published post (last 3 days) about the same story as d, or None.
    loose=True also matches looser look-alikes (used only for a warning on new drafts)."""
    mine = keywords(d.get("headline", ""))
    links = {u for _, u in d.get("links", [])} | ({d["link"]} if d.get("link") else set())
    cutoff = now_utc() - timedelta(days=3)
    for o in state["drafts"].values():
        if o is d or o.get("status") not in ("queued", "posted"):
            continue
        if datetime.fromisoformat(o.get("posted_at") or o.get("queued_at") or o["created_at"]) < cutoff:
            continue
        other_links = {u for _, u in o.get("links", [])} | ({o["link"]} if o.get("link") else set())
        theirs = keywords(o.get("headline", ""))
        shared = mine & theirs
        same_words = len(shared) >= 3 and (loose or len(shared) >= 0.5 * min(len(mine), len(theirs)))
        if (links & other_links) or same_words:
            return o
    return None


def duplicate_blocked(state, d, button):
    """Stop the first tap if the same story is already queued/posted; a second tap goes ahead."""
    if not SKIP_LOOKALIKES:
        return False                    # post it; the log channel's 🗑 Delete removes it if needed
    o = find_duplicate(state, d)
    if not o or d.get("dup_ok"):
        return False
    d["dup_ok"] = True   # next tap = "yes, I'm sure"
    if o["status"] == "posted":
        when = f"was already <b>published</b> at {when_text(datetime.fromisoformat(o['posted_at']))}"
    else:
        plan = dict((x["id"], t) for x, t in queue_schedule(state))
        t = plan.get(o["id"])
        when = "is already <b>queued</b>" + (f" for {when_text(t)}" if t else "")
    tg_reply(d, f"✋ <b>Looks like the same story</b>\n\n“{html.escape(o['headline'])}”\n{when}.\n\n"
                f"Tap ❌ Skip to drop this one, or tap {button} again if it's different news.")
    return True


def queue_schedule(state, now=None):
    """Planned posting time for each queued post (Post-now items first, then slots in order)."""
    now = now or now_utc()
    queued = sorted([d for d in state["drafts"].values() if d["status"] == "queued"],
                    key=lambda d: d["queued_at"])
    plan = [(d, now) for d in queued if d.get("post_now")]
    waiting = [d for d in queued if not d.get("post_now")]
    slots = []
    cur = current_slot(now)
    if cur and state.get("last_slot") != cur.isoformat():
        slots.append(now)
    tz = ZoneInfo(SLOT_TIMEZONE)
    day = 0
    while len(slots) < len(waiting):
        base = (now.astimezone(tz) + timedelta(days=day)).date()
        for s_ in POST_SLOTS:
            hh, mm = map(int, s_.split(":"))
            t = datetime(base.year, base.month, base.day, hh, mm, tzinfo=tz)
            if t > now and len(slots) < len(waiting):
                slots.append(t)
        day += 1
    plan += list(zip(waiting, slots))
    return plan


def publish_due(state):
    now = now_utc()
    queued = sorted([d for d in state["drafts"].values() if d["status"] == "queued"],
                    key=lambda d: d["queued_at"])

    # drop queued posts whose news has become too old (waiting in line alone never removes a post)
    for d in queued:
        if now > news_age_limit(d):
            d["status"] = "expired"
            tg_clear(d)
            log(f"Removed from the queue (news older than {QUEUE_EXPIRE_HOURS} h):", d["headline"])
    queued = [d for d in queued if d["status"] == "queued"]

    # 🚀 Post now / auto posts whose time has come (BREAKING first), then the 🕒 Queue slot post.
    # Every post waits MIN_MINUTES_BETWEEN_POSTS after the last one (BREAKING_SKIPS_GAP: breaking doesn't).
    due = [d for d in queued if d.get("post_now") and (skips_gap(d) or not d.get("post_at")
                                                         or datetime.fromisoformat(d["post_at"]) <= now)]
    to_post = sorted(due, key=lambda d: (not skips_gap(d), d.get("post_at") or d["queued_at"]))
    slot = current_slot(now)
    if slot and state.get("last_slot") != slot.isoformat():
        waiting = [d for d in queued if not d.get("post_now")]
        if waiting:
            waiting[0]["_slot"] = slot.isoformat()
            to_post.append(waiting[0])

    for d in to_post:
        if not gap_ok(state, d, now_utc()):        # too soon after the last post: next round
            if d.get("_slot") and not d.get("gap_told"):
                d["gap_told"] = True
                t = last_post_time(state) + gap_for(d)
                d["post_at"] = t.isoformat()             # shows ⚡ Post now anyway
                tg_status(d, f"🕒 Slot post at {lk_time(t)} SL · {ny_time(t)} NY ({MIN_MINUTES_BETWEEN_POSTS}-min gap)",
                          cancel=True)
            continue
        try:
            img = tg_download(d["tg_file_id"])
        except Exception as e:      # Telegram didn't hand the image back: just try again next round (silently)
            d["dl_fails"] = d.get("dl_fails", 0) + 1
            log("Image download from Telegram failed:", e)
            if d["dl_fails"] == 40:        # only tell you when it keeps failing for a long time
                tg_text(f"⚠️ Telegram is slow: couldn't fetch the image for <b>{html.escape(d['headline'])}</b> yet. "
                        "The bot keeps trying; nothing to do on your side.")
            continue
        try:
            post_id = facebook_post_photo(img, d["caption"])
            d["status"] = "posted"
            d["fb_post_id"] = post_id
            state["last_post_at"] = now_utc().isoformat()
            if d.get("_slot"):
                state["last_slot"] = d.pop("_slot")
            if skips_gap(d):
                replan_waiting(state)
            d["posted_at"] = now.isoformat()
            link = f"https://www.facebook.com/{post_id}" if post_id else ""
            log_to_channel(state, d, link)
            tg_clear(d)
            log("Posted", d["id"], post_id)
            if d.get("auto"):
                day = f"{ny_now():%Y-%m-%d}"
                counts = state.setdefault("auto_count", {})
                counts[day] = counts.get(day, 0) + 1
                for k in sorted(counts)[:-7]:
                    counts.pop(k)
                state["last_auto_at"] = now.isoformat()
            post_first_comment(state, d, post_id)   # link comment; errors are reported, never retried
            if story_wanted(d):
                try:
                    d["fb_story_id"] = facebook_post_story(img)
                    log("Shared to Story", d["id"])
                except Exception as e:  # the post itself is already live, so just report it
                    log("Story error:", e)
                    if not state.get("story_error_told"):
                        state["story_error_told"] = True
                        tg_text("⚠️ The post is live, but sharing it to the Facebook Story failed:\n"
                                f"<code>{html.escape(str(e))[:400]}</code>\n\n"
                                "Set SHARE_TO_STORY = \"off\" in settings.py to turn Stories off.")
            try:
                if SEND_EACH_POST_TO_CONTENT_CHANNEL and send_to_tiktok_channel(state, d, img):
                    log("Sent to content channel", d["id"])
            except Exception as e:  # never block publishing because of this
                log("Content channel error:", e)
            if d.pop("make_reel", None) and REELS_ENABLED:
                publish_reel(state, d)          # tells you itself if the daily limit is reached
        except Exception as e:
            log("Facebook error:", e)
            if d.get("status") == "posted":   # the post IS live; something after it failed (e.g. Telegram log)
                continue
            if isinstance(e, requests.exceptions.ConnectionError) and not isinstance(e, requests.exceptions.ReadTimeout):
                d["net_fails"] = d.get("net_fails", 0) + 1   # network hiccup, not a Facebook "no": retry quietly
                if d["net_fails"] < 6:
                    continue
            d["attempts"] = d.get("attempts", 0) + 1
            if d["attempts"] >= 3:
                d["status"] = "failed"
                if d.get("tg_message_id"):
                    tg("editMessageReplyMarkup", chat_id=TG_CHAT, message_id=d["tg_message_id"], reply_markup={
                        "inline_keyboard": [[{"text": "⚠️ Failed to post", "callback_data": "noop"}],
                                            [{"text": "🔁 Try again", "callback_data": f"retry:{d['id']}"}]]})
                tg_text(f"⚠️ Could not post to Facebook:\n<code>{html.escape(str(e))[:500]}</code>\n\n"
                        "If it says the token is invalid, create a new Page token and update the "
                        "FB_PAGE_TOKEN secret on GitHub.")


# =============================================================================
# 3) COLLECT AND CONFIRM NEWS
# =============================================================================

STOP = set("""a an the of to in on for and or but with at by from as is are was were be been
being has have had will would could should may might says say said after over into about than
this that these those it its his her their they them he she we you who what when where why how
not no new more amid up out off just also new news latest report reports amid during before
while under against between first two three one year years day week top us""".split())


_WORD_RE_CACHE = {}


def has_any(text, words):
    key = tuple(words)
    if key not in _WORD_RE_CACHE:
        alts = "|".join(re.escape(w.strip().lower()) for w in words if w.strip())
        # allows simple endings: strike→strikes, russia→russian, iran→iranian, bomb→bombing
        _WORD_RE_CACHE[key] = re.compile(
            rf"(?<![a-z0-9])(?:{alts})(?:s|es|ed|ing|n|ns|ian|ians|i|is)?(?![a-z0-9])")
    return bool(_WORD_RE_CACHE[key].search(text.lower()))


def clean_html(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


COMPOUNDS = [(r"\bair[\s-]+strikes?\b", "airstrike"), (r"\bcease[\s-]+fire\b", "ceasefire"),
             (r"\bgun[\s-]+man\b", "gunman"), (r"\bu\.?s\.?\b", "us")]


def stem(w):
    """Very simple word root, so 'killed'/'kills'/'kill' and 'strikes'/'strike' match."""
    if w.endswith("ies") and len(w) > 4:
        w = w[:-3] + "y"
    elif w.endswith("s") and not w.endswith("ss") and len(w) > 3:
        w = w[:-1]
    for suf in ("ing", "ed"):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            w = w[:-len(suf)]
            break
    return w[:-1] if w.endswith("e") and len(w) > 3 else w


STOP_STEMS = {stem(w) for w in STOP}


def plain(text):
    """Kraków → Krakow, so accents don't make the same word look different."""
    return unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()


def keywords(title, summary=""):
    words = set()
    title, summary = plain(title), plain(summary)
    t = title.lower()
    for pat, rep in COMPOUNDS:
        t = re.sub(pat, rep, t)
    for w in re.findall(r"[a-z][a-z'\-]+", t):
        w = w.strip("'-")
        w = w[:-2] if w.endswith("'s") else w
        if len(w) > 2 and w not in STOP and stem(w) not in STOP_STEMS:
            words.add(stem(w))
    # numbers ("33 killed") help match the same story; years don't
    for n in re.findall(r"\b\d[\d,]*\b", title + " " + summary):
        n = n.replace(",", "")
        if len(n) >= 2 and not re.fullmatch(r"(19|20)\d\d", n):
            words.add(n)
    # proper nouns from the summary help match the same story
    for w in re.findall(r"\b[A-Z][a-z]{2,}\b", summary):
        lw = w.lower()
        if lw not in STOP and stem(lw) not in STOP_STEMS:
            words.add(stem(lw))
    return words


def read_feed(url):
    """Download one RSS feed; gives up after ~15 s so one slow site can't hold up the run."""
    r = HTTP.get(url, timeout=(5, 10), stream=True)
    body, start = b"", time.time()
    for chunk in r.iter_content(65536):
        body += chunk
        if time.time() - start > 15 or len(body) > 5_000_000:
            raise RuntimeError("too slow")
    return feedparser.parse(body)


def fetch_articles():
    now = now_utc()
    items = []
    jobs = [(source, url) for source, urls in FEEDS.items() for url in urls]
    results = {}

    def worker(n, url):
        try:
            results[n] = read_feed(url)
        except Exception as e:
            results[n] = e

    # Read all feeds at the same time. A site that hasn't answered within 45 s is skipped
    # this run (some sites sometimes hang for minutes and would block everything).
    threads = [threading.Thread(target=worker, args=(n, url), daemon=True) for n, (_, url) in enumerate(jobs)]
    for t in threads:
        t.start()
    deadline = time.time() + 45
    for t in threads:
        t.join(max(0, deadline - time.time()))
    feeds = []
    for n, (source, url) in enumerate(jobs):
        res = results.get(n)
        if res is None:
            log("Feed too slow, skipped this time:", source, url)
        elif isinstance(res, Exception):
            log("Feed failed:", source, url, res)
        else:
            feeds.append((source, url, res))
    for source, url, feed in feeds:
        for e in feed.entries[:40]:
            title = clean_html(e.get("title", ""))
            link = e.get("link", "")
            if not title or not link:
                continue
            t = e.get("published_parsed") or e.get("updated_parsed")
            published = datetime(*t[:6], tzinfo=timezone.utc) if t else now
            if now - published > timedelta(hours=MAX_AGE_HOURS):
                continue
            summary = clean_html(e.get("summary", ""))[:700]
            text = f"{title} {summary}".lower()
            if has_any(text, EXCLUDE_WORDS):
                continue
            if any(w in title.lower() for w in SKIP_TITLE_WORDS):
                continue
            items.append({
                "source": source, "title": title, "summary": summary, "link": link,
                "published": published, "kw": keywords(title, summary),
                "title_kw": keywords(title),
            })
    # de-duplicate same link from two feeds of one outlet
    seen, uniq = set(), []
    for it in items:
        if it["link"] not in seen:
            seen.add(it["link"])
            uniq.append(it)
    log(f"Fetched {len(uniq)} recent articles")
    return uniq


def similar(a, b):
    shared = len(a & b)
    if shared < 3:
        return False
    return shared / max(1, min(len(a), len(b))) >= 0.3


def cluster(items):
    clusters = []
    for it in sorted(items, key=lambda x: x["published"], reverse=True):
        best = None
        for c in clusters:
            # same story = similar words overall AND at least 2 shared headline words
            if similar(it["kw"], c["kw"]) and len(it["title_kw"] & c["title_kw"]) >= 2:
                best = c
                break
        if best:
            best["items"].append(it)
            best["kw"] |= it["kw"]
            best["title_kw"] |= it["title_kw"]
        else:
            clusters.append({"items": [it], "kw": set(it["kw"]), "title_kw": set(it["title_kw"])})
    return clusters


def topic_status(state, t):
    """Status of the draft a saved topic came from. Older topics have no draft id:
    find the draft sent at that moment whose headline shares words with the topic."""
    if len(t) >= 3:
        return state["drafts"].get(t[2], {}).get("status")
    when, roots = datetime.fromisoformat(t[0]), {stem(w) for w in t[1]}
    for d in state["drafts"].values():
        if abs((datetime.fromisoformat(d["created_at"]) - when).total_seconds()) < 300 and \
                len({stem(w) for w in keywords(d.get("headline", ""))} & roots) >= 2:
            return d.get("status")
    return None


def pick_stories(state, items):
    now = now_utc()
    seen = set(state["seen_links"])
    # Topics already handled. A draft that expired without your choice doesn't block its topic.
    skip_cut = now_utc() - timedelta(hours=SKIPPED_TOPIC_HOURS)
    # Topics skipped as minor/repeated block only for SKIPPED_TOPIC_HOURS (Gemini isn't asked again every run).
    recent = []
    for t in state["recent_topics"]:
        if len(t) >= 3 and t[2] == "skipped":
            if datetime.fromisoformat(t[0]) <= skip_cut:
                continue
        elif topic_status(state, t) == "expired":
            continue
        recent.append({stem(w) for w in t[1]})
    other_min = OTHER_NEWS_MIN_SOURCES
    if quiet_day(state):
        other_min = min(other_min, QUIET_DAY_MIN_SOURCES)
        log(f"Quiet day ({posts_today(state)} posts so far): other world news needs {other_min} outlets")
    good = []
    for c in cluster(items):
        new_items = [i for i in c["items"] if i["link"] not in seen]   # articles not used before
        sources = {i["source"] for i in new_items}
        if len(sources) < MIN_SOURCES:
            continue  # needs 2+ outlets among the NEW articles
        title_roots = {stem(w) for i in new_items for w in i["title_kw"]}   # judge only the new articles
        if any(len(title_roots & r) >= 4 for r in recent):
            continue  # same topic handled recently
        c["items"] = new_items   # Gemini only sees the new reports
        newest = max(i["published"] for i in new_items)
        first = min(i["published"] for i in c["items"])
        hours_since_newest = (now - newest).total_seconds() / 3600
        if hours_since_newest > FRESH_HOURS:
            continue  # nobody has reported on it recently: old news
        text = " ".join(f"{i['title']} {i['summary']}" for i in c["items"])
        is_us, is_war = has_any(text, US_WORDS), has_any(text, WAR_WORDS)
        if FOCUS_ONLY and not (is_us or is_war) and len(sources) < other_min:
            c["sources"] = sorted(sources)
            long_save(state, "save_outside", c)
            continue  # not our focus and not huge news
        # Fresh news wins: a new 2-source story beats an old 5-source one.
        c["score"] = (min(len(sources), 5) * 6 + (8 if is_us else 0) + (6 if is_war else 0)
                      - 8 * hours_since_newest + (15 if hours_since_newest < 1 else 0))
        c["first"], c["newest"] = first, newest
        c["sources"] = sorted(sources)
        good.append(c)
    good.sort(key=lambda c: c["score"], reverse=True)
    log(f"{len(good)} confirmed stories (2+ sources)")
    return good


# =============================================================================
# 4) GEMINI WRITES THE POST
# =============================================================================

PROMPT = """You are the editor of "7 Seas News", a neutral, factual world-politics news page on Facebook.
Below are reports of ONE news story from different trusted news outlets.

{reports}

Write a Facebook news post about this story. Strict rules:
- Use ONLY facts that appear in the reports above. Never add facts, numbers, names or quotes that are not there. Never guess.
- If the reports disagree about a fact, leave that fact out.
- Be strictly neutral: no opinions, no loaded or emotional words, no taking sides. Attribute claims ("officials said", "according to ...").
- Write in your own words. Do not copy sentences from the reports.
- Simple, clear English for a global audience.
- Sensitive topics: never mention suicide, self-harm, overdoses or eating disorders, and never say how someone died by their own hand (Facebook hides such posts). Leave the cause out instead: "the suspect is dead, police say". Never invent a different cause.
- Make people want to read it: lead with the most important or surprising FACT, use strong active verbs
  and concrete names, numbers and places from the reports. Catchy, but never exaggerated, misleading or invented.

Return ONLY JSON with these keys:
"headline": 6 to 12 words. A PLAIN FACT: who did what, where (and how many, if known). Use a neutral, simple verb (says, wins, loses, signs, votes, meets, arrives, kills, injures, announces). The headline must be something every side would agree is true.
  NEVER judge, interpret or predict: no metaphors, no loaded or emotional words (e.g. cracks, slams, blasts, destroys, crushing, stunning, humiliates, vulnerability, "win for", "blow to", "disaster for", "red wall"), no claims about what an event "exposes", "signals" or "means".
  Good: "Republicans lose several Florida House seats in midterms", "Pope Leo arrives in Uruguay on first stop of South America tour".
  Bad: "Florida red wall cracks: midterms expose Republican vulnerability", "Trump slams Democrats in fiery speech".
  No question headlines, no ALL-CAPS words (except abbreviations like US, UN), no emojis, no ending period.
"summary": 2 or 3 short sentences (max 60 words) saying what happened and the facts around it, in the same neutral words (no judging, no loaded words; "why it matters" only if a report states it, attributed).
"hook": ONE short, specific question about THIS story that people would genuinely want to answer, without taking any side. Mention the actual decision, person or place, not generic.
  Good: "Should Congress be able to block tariffs like these?", "Can these talks in Abu Dhabi end the fighting?"
  Bad (never use): "What are your thoughts?", "Let us know in the comments", "Comment below", "Share this", "Tag a friend", "Like if you agree".
  Return "" if the story involves deaths, victims, injuries, an attack, a disaster or a tragedy, or if there is no real question people would debate.
"breaking": true ONLY if this is a sudden, major event that has just happened or just been announced (attack, disaster, death or resignation of a leader, coup, declaration of war, final election result, major surprise announcement). Otherwise false.
"key_points": a list of 2 or 3 very short facts from the reports (max 12 words each) that add context and are NOT already in the summary. Always give them.
"image_style": "incident" if the story is about violence or a disaster (shooting, bombing, explosion, attack, airstrike, crash, fire, earthquake, flood); otherwise "person" if it is mainly about what a person said or did; otherwise "scene" (a visit, tour, summit, protest, vote, policy).
"location": where it happened, "City, Country" (or just "Country"/"US State"), e.g. "Krakow, Poland". Empty string if unclear.
"nearby_city": the nearest large, well-known city in the same US state / country as the location (or the capital), "City, State/Country", e.g. "San Antonio, Texas" for Kerrville. Empty string if the location itself is a big city or unclear.
"label": exactly one of "US POLITICS", "WORLD", "CONFLICT", "DIPLOMACY", "ELECTIONS", "ECONOMY".
"hashtags": a list of 3 relevant hashtags, e.g. ["#USPolitics", "#WorldNews", "#Congress"].
"image_query": 2 to 4 words for a photo of the most relevant PLACE or landmark (never a person), as specific as possible, e.g. "Montevideo skyline", "US Capitol building", "Kyiv city", "United Nations Security Council". Pick the place that fits THIS story: Congress/party stories → "US Capitol dome", "Senate chamber", "House of Representatives chamber" or the state capitol/city involved; courts → "Supreme Court building"; military → "Pentagon building". Use "White House" only when the story really happens at the White House.
"event_query": 2 to 4 words naming THIS exact event as a photographer would title a photo of it, place first, e.g. "Minneapolis church shooting", "Kyiv drone attack", "Texas Hill Country flood", "Senate vote government funding". Empty string if there is no specific event.
"image_queries": a list of 4 OTHER, different photo ideas for this story (2 to 4 words each, places or things, never a person), e.g. for a story about Democrats in Congress: ["Senate chamber", "Capitol Hill", "Democratic National Convention", "voting booth"].
"action_subject": 2 to 6 words naming the ACTION or main physical thing of this story that a photo should show, as a
photo title would (from the story's country when it matters, never a person's name, never a dated event), e.g.
"Japan Air Self-Defense Force F-15J", "collapsed building rescue", "firefighters fighting fire", "Ukrainian soldiers",
"warship", "tank", "missile launch", "police tape crime scene" (for a shooting or a stabbing), "protest crowd with flags", "courtroom". Empty string
if the story is only about what a person said.
"topic_photo": 1 to 3 words for a simple, generic stock photo of the main THING, WEATHER or ACTIVITY in this story that could be shown anywhere in the world: no place names, no people's names, and never something that looks like the actual event (no damage, victims, weapons firing, crash scenes), e.g. "heavy rain", "snowstorm", "airport terminal", "ballot box", "oil refinery", "hospital corridor", "judge gavel", "cargo ship". Empty string if nothing fits.
"people": a list of 0 to 3 real people who are the MAIN subject of the story AND are named in your headline, full names exactly as written in the reports, e.g. ["Donald Trump", "Vladimir Putin"]. People who are only mentioned in the background must NOT be listed. Use [] if the headline names no person (for example a story about a country, party, vote or attack).
"importance": a whole number 1 to 10: how important this story is for a US-first world-news audience. 10 = war, major attack, election result, a leader resigns/dies/is replaced; 8-9 = big decision, vote or law, major disaster, big military move; 6-7 = solid political or world news people will talk about; 3-5 = minor or local news, routine statements, small business news; 1-2 = a poll, survey, opinion, "X discusses/explores", media writing about media, celebrity gossip.
"skip": true if this is about South Asia, is not hard news (opinion, sport, entertainment, live blog), or the reports describe different events. Otherwise false.
{fix}"""


def gemini_models():
    models = [GEMINI_MODEL] if GEMINI_MODEL else []
    models += ["gemini-flash-lite-latest", "gemini-flash-latest", "gemini-2.5-flash-lite", "gemini-2.5-flash"]
    return list(dict.fromkeys(models))


def banned_words_in(post):
    """Loaded/opinion words from BANNED_HEADLINE_WORDS found in the headline or summary."""
    text = plain(f"{post.get('headline', '')} {post.get('summary', '')}").lower()
    return [w for w in BANNED_HEADLINE_WORDS
            if re.search(r"(?<![a-z])" + re.escape(w.lower()) + r"(?![a-z])", text)]


def sensitive_words_in(post):
    """SENSITIVE_WORDS found in anything shown to readers: headline, summary, key points, question, image text."""
    if not SENSITIVE_FILTER:
        return []
    text = plain(" ".join([str(post.get(k) or "") for k in ("headline", "summary", "hook", "location")]
                          + [str(k) for k in (post.get("key_points") or [])])).lower().replace("-", " ")
    return [w for w in SENSITIVE_WORDS
            if re.search(r"(?<![a-z])" + re.escape(w.lower().replace("-", " ")) + r"(s|es|d|ed)?(?![a-z])", text)]


SENSITIVE_FIX = ("Do NOT mention suicide, self-harm, overdoses or eating disorders, and do not say HOW a person died "
                 "by their own hand. Use neutral factual wording that leaves the cause out, e.g. \"Suspect in DC gym "
                 "shooting is dead, police say\" or \"The suspect was found dead, police said\". Stay accurate: never "
                 "invent or suggest a different cause of death.")


def gemini_write_neutral(c):
    """Write the post; loaded words (BANNED_HEADLINE_WORDS) or sensitive words (SENSITIVE_WORDS) → one rewrite;
    still there → skip."""
    post = gemini_write(c)
    bad, sens = banned_words_in(post), sensitive_words_in(post)
    if post.get("skip") or not (bad or sens):
        return post
    log("Rewrite needed:", bad + sens, "|", post.get("headline"))
    fix = f"\nIMPORTANT: your last headline was \"{post.get('headline')}\"."
    if bad:
        fix += (f" It used judging or loaded words ({', '.join(bad)}). Rewrite the headline and summary as plain "
                f"facts and do NOT use any of these words: {', '.join(BANNED_HEADLINE_WORDS)}.")
    if sens:
        fix += (f" Your post mentioned a sensitive topic ({', '.join(sens)}). Rewrite the headline, summary and "
                f"key_points. {SENSITIVE_FIX} Never use these words: {', '.join(SENSITIVE_WORDS)}.")
    post = gemini_write(c, fix + "\n")
    bad, sens = banned_words_in(post), sensitive_words_in(post)
    if sens:
        log("Still sensitive words, skipping story:", sens, "|", post.get("headline"))
        post["skip"] = True
        post["skip_reason"] = "sensitive words: " + ", ".join(sens)
    elif bad:
        log("Still loaded words, skipping story:", bad, "|", post.get("headline"))
        post["skip"] = True
        post["skip_reason"] = "loaded words: " + ", ".join(bad)
    return post


HEADLINE_CHECK_PROMPT = """You are the fact checker of a news page. Compare the HEADLINE and SUMMARY with the REPORTS.

REPORTS:
{reports}

HEADLINE: {headline}
SUMMARY: {summary}

Check only these points:
- who does what to whom. Example of a mistake: "Singapore faces criminal charges against Megaspeed" when Singapore
  BRINGS the charges and Megaspeed faces them.
- numbers (dead, injured, votes, money, dates) and places
- a claim by one side must not be written as a proven fact
Different wording, a shorter version or a missing detail is NOT a mistake.
Return ONLY JSON: {{"ok": true or false, "problem": "max 25 words: what is wrong and what the reports say, or empty"}}"""


def headline_problem(post, c):
    """HEADLINE_CHECK: what is wrong with the headline compared with the reports, "" = fine (or the AI could not
    check it: a busy AI never blocks the news)."""
    try:
        a = gemini_json(HEADLINE_CHECK_PROMPT.format(reports=reports_text(c), headline=post.get("headline", ""),
                                                     summary=post.get("summary", "")),
                        temperature=0.1, check=lambda d: isinstance(d.get("ok"), bool))
    except Exception as e:
        log("Headline check failed (story allowed):", e)
        if "429" in str(e):
            raise
        return ""
    return "" if a["ok"] else str(a.get("problem") or "it does not match the reports")[:250]


def gemini_checked_headline(post, c):
    """The post if its headline matches the reports. Wrong → one rewrite; still wrong → skip."""
    if not HEADLINE_CHECK or post.get("skip"):
        return post
    bad = headline_problem(post, c)
    if not bad:
        return post
    log("Headline check: rewrite needed:", bad, "|", post.get("headline"))
    new = gemini_write(c, f"\nIMPORTANT: your last headline was \"{post.get('headline')}\". A fact check found this "
                          f"mistake: {bad} Write it again and make sure who does what to whom, all numbers and all "
                          "places are exactly as in the reports.\n")
    if new.get("skip"):
        return new
    words = banned_words_in(new) + sensitive_words_in(new)
    bad = f"words: {', '.join(words)}" if words else headline_problem(new, c)
    if bad:
        log("Headline still wrong, skipping story:", bad, "|", new.get("headline"))
        new.update(skip=True, skip_reason="headline check: " + bad)
    return new


def reports_text(c):
    return "\n\n".join(
        f"Outlet: {i['source']}\nTitle: {i['title']}\nSummary: {i['summary']}"
        for i in c["items"][:6]
    )


def gemini_write(c, fix=""):
    reports = reports_text(c)
    data = gemini_json(PROMPT.format(reports=reports, fix=fix), temperature=0.3,
                       check=lambda d: d.get("headline") and d.get("summary"))
    return data


GEMINI_LAST = [0.0]


def gemini_json(prompt, temperature=0.2, check=None, image=None):
    """Ask Gemini for a JSON answer (tries the models in order). check(data) False = try the next model.
    image = JPEG bytes the AI should look at (photo check)."""
    parts = [{"text": prompt}]
    if image:
        parts.insert(0, {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(image).decode()}})
    body = {
        "contents": [{"parts": parts}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": temperature},
    }
    last_err = None
    for model in gemini_models():
        try:
            time.sleep(max(0.0, GEMINI_LAST[0] + GEMINI_GAP_SECONDS - time.time()))
            GEMINI_LAST[0] = time.time()
            r = HTTP.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                params={"key": GEMINI_KEY}, json=body, timeout=90)
            if r.status_code == 404:
                continue
            if r.status_code == 429:
                last_err = "Gemini free limit reached (429)"
                time.sleep(5)
                continue
            r.raise_for_status()
            text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            text = re.sub(r"^```(json)?|```$", "", text.strip()).strip()
            data = json.loads(text)
            if isinstance(data, list):
                data = data[0]
            if check and not check(data):
                raise ValueError("answer is missing keys")
            return data
        except Exception as e:
            last_err = f"{model}: {e}"
            log("Gemini error:", last_err)
    raise RuntimeError(last_err or "No Gemini model available")


# ---------- Stage 1: is this story worth posting? ----------

FOLLOWUP_PROMPT = """You check a news page so it does not post the same story twice.

NEW STORY (headlines from different outlets):
{titles}

ALREADY POSTED by the page in the last {hours} hours:
{posted}

1. Is the NEW STORY the same news story as one already posted (same event or same topic about the same people),
   even if it is worded differently?
2. If yes: does it bring a big NEW DEVELOPMENT? Yes only for a new event, decision, result, vote outcome, arrest,
   charge, resignation, death, a much higher death toll, or a new country taking part. More details, reactions,
   analysis, interviews or the same facts again are NOT a new development.

Return ONLY JSON: {{"same_story": true or false, "same_as": number of the posted headline (0 if none),
"new_development": true or false, "why": "max 12 words"}}"""


def recent_post_headlines(state, hours):
    """Headlines posted / waiting to post in the last `hours` hours."""
    cut = now_utc() - timedelta(hours=hours)
    return [d for d in state["drafts"].values()
            if d.get("status") in ("posted", "queued", "pending") and d.get("headline")
            and datetime.fromisoformat(d["created_at"]) > cut]


def same_story_check(state, c):
    """Gemini compares the new story with recent posts. Returns a skip reason, or "" to go ahead.
    Only asked when a recent headline shares 2+ word roots with the story (saves Gemini calls)."""
    if not FOLLOWUP_CHECK:
        return ""
    roots = set(c["title_kw"])
    near = []
    for d in recent_post_headlines(state, FOLLOWUP_HOURS):
        n = len(keywords(d["headline"]) & roots)
        if n >= 2:
            near.append((n, d["headline"]))
    if not near:
        return ""
    near = [h for _, h in sorted(near, key=lambda x: -x[0])[:12]]
    titles = "\n".join(f"- {i['source']}: {i['title']}" for i in c["items"][:6])
    posted = "\n".join(f"{n}. {h}" for n, h in enumerate(near, 1))
    try:
        a = gemini_json(FOLLOWUP_PROMPT.format(titles=titles, hours=FOLLOWUP_HOURS, posted=posted),
                        temperature=0.1, check=lambda d: "same_story" in d)
    except Exception as e:
        log("Same-story check failed (story allowed):", e)
        if "429" in str(e):
            raise
        return ""
    if a.get("same_story") is True and a.get("new_development") is not True:
        try:
            same = near[int(a.get("same_as") or 0) - 1] if int(a.get("same_as") or 0) > 0 else near[0]
        except (ValueError, IndexError):
            same = near[0]
        return f"same story as \"{same}\" ({a.get('why', '')})"
    if a.get("same_story") is True:
        log("Follow-up allowed (new development):", a.get("why", ""), "|", c["items"][0]["title"])
    return ""


def filler_words_in(post, c):
    """FILLER_TITLE_WORDS found in the AI headline, or in more than half of the outlets' titles."""
    def found(text):
        t = plain(text).lower()
        return [w for w in FILLER_TITLE_WORDS
                if re.search(r"(?<![a-z])" + re.escape(w.lower()) + r"(?![a-z])", t)]
    hits = found(post.get("headline", ""))
    titles = [found(i["title"]) for i in c["items"]]
    if sum(1 for t in titles if t) * 2 > len(titles):
        hits += [w for t in titles for w in t]
    return sorted(set(hits))


def importance_of(post):
    try:
        return max(1, min(10, int(round(float(post.get("importance"))))))
    except (TypeError, ValueError):
        return None             # Gemini gave no number: don't block the story


def not_important_reason(post, c):
    """Skip reason for a minor or filler story, "" = keep. BREAKING news always passes."""
    if post.get("breaking"):
        return ""
    imp = importance_of(post)
    if imp is not None and imp < MIN_IMPORTANCE:
        return f"importance {imp}/10 (below {MIN_IMPORTANCE})"
    filler = filler_words_in(post, c)
    if filler and (imp is None or imp < FILLER_MIN_IMPORTANCE):
        return f"filler words ({', '.join(filler)}), importance {imp}/10"
    return ""


def posts_today(state):
    today = ny_now().date()
    return sum(1 for d in state["drafts"].values()
               if d.get("status") == "posted" and d.get("posted_at") and ny_day(d["posted_at"]) == today)


def fb_posts_today(state):
    """Facebook posts of this New York day: published + already lined up to post."""
    return posts_today(state) + sum(1 for d in state["drafts"].values() if d.get("status") == "queued")


def soft_cap_reason(state, post, c):
    """FB_SOFT_CAP: after that many posts in a New York day only BREAKING news and importance
    FB_SOFT_CAP_MIN_IMPORTANCE+ stories are still made (smaller ones are skipped quietly). "" = keep."""
    if not (AUTO_PUBLISH and FB_SOFT_CAP) or fb_posts_today(state) < FB_SOFT_CAP:
        return ""
    breaking = bool(post.get("breaking")) and \
        (now_utc() - min(i["published"] for i in c["items"])) <= timedelta(hours=BREAKING_MAX_HOURS)
    imp = importance_of(post)
    if breaking or (imp is not None and imp >= FB_SOFT_CAP_MIN_IMPORTANCE):
        return ""
    return f"soft limit ({FB_SOFT_CAP} posts today), importance {imp}/10 (needs {FB_SOFT_CAP_MIN_IMPORTANCE}+)"


def quiet_day(state):
    """Few posts by the evening (New York) → other big world news needs fewer outlets for the rest of the day."""
    return ny_now().hour >= QUIET_DAY_HOUR_NY and posts_today(state) < MIN_STORIES_PER_DAY


# =============================================================================
# 5) MAKE THE IMAGE
# =============================================================================

FONT_URLS = {
    "Poppins-Bold.ttf": "https://raw.githubusercontent.com/google/fonts/main/ofl/poppins/Poppins-Bold.ttf",
    "Poppins-SemiBold.ttf": "https://raw.githubusercontent.com/google/fonts/main/ofl/poppins/Poppins-SemiBold.ttf",
    "Poppins-Medium.ttf": "https://raw.githubusercontent.com/google/fonts/main/ofl/poppins/Poppins-Medium.ttf",
}

WIKI_HEADERS = {"User-Agent": "7SeasNewsBot/1.1 (https://github.com/minurajayasingha/7-seas-news-bot) python-requests"}


def commons_api(params, timeout=30):
    """Ask Wikimedia Commons. If it says 'slow down' (not JSON / 429), wait and try again."""
    for wait in (0, 4, 10):
        time.sleep(wait)
        try:
            r = HTTP.get("https://commons.wikimedia.org/w/api.php", headers=WIKI_HEADERS,
                         timeout=timeout, params=dict(params, format="json", maxlag=5))
            if r.status_code == 200 and r.text.lstrip().startswith("{"):
                return r.json()
            log("Wikimedia busy:", r.status_code)
        except Exception as e:
            log("Wikimedia error:", e)
    return {}


def has_words(text, phrase):
    """True if all words of phrase are in text as whole words ('pentagon' is not 'pentagonal')."""
    words = [w for w in phrase.split() if len(w) > 1]
    return bool(words) and all(re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", text) for w in words)
FREE_LICENSES = ("public domain", "pd", "cc0", "cc by", "cc-by")
OFFICIAL_LICENSES = FREE_LICENSES + ("attribution", "public data license", "government of japan", "ogl")

# never AI-made pictures (stock sites have them): words in a photo's title / tags / description
AI_IMAGE_WORDS = ("ai generated", "ai-generated", "generated by ai", "ai art", "ai image", "midjourney",
                  "stable diffusion", "dall-e", "dalle", "generative ai", "3d render", "3d rendering", "rendering",
                  "digital art", "illustration", "cgi", "artificial intelligence image")


def looks_ai(text):
    return has_any_word(plain(str(text)).lower(), AI_IMAGE_WORDS)


MONTH_WORDS = "january|february|march|april|may|june|july|august|september|october|november|december|" \
              "jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec"
HARM_WORDS = ("shooting", "attack", "crash", "collision", "memorial", "victim", "victims", "vigil", "riot",
              "explosion", "accident", "funeral", "killed", "dead", "bomb", "bombing", "fire", "flood", "floods",
              "wreck", "earthquake", "quake", "collapse", "collapsed", "airstrike", "wildfire", "hurricane",
              "typhoon", "tornado", "aftermath", "destroyed", "damaged", "damage", "casualties", "invasion", "massacre")


def names_dated_event(text):
    """A file photo titled as a specific, dated other event ("2023 Turkey earthquake rescue", "Dixie Fire, July 2021"):
    never shown as if it were this news."""
    t = re.sub(r"[^a-z0-9]+", " ", plain(str(text)).lower())
    dated = re.search(r"(?<!\d)(19|20)\d\d(?!\d)", t) or \
        re.search(rf"(?<![a-z])({MONTH_WORDS}) \d{{1,2}}(?!\d)|(?<!\d)\d{{1,2}} ({MONTH_WORDS})(?![a-z])", t)
    return bool(dated) and has_any_word(t, HARM_WORDS)


def font(name, size):
    path = os.path.join(FONT_DIR, name)
    if not os.path.exists(path):
        try:
            os.makedirs(FONT_DIR, exist_ok=True)
            r = HTTP.get(FONT_URLS[name], timeout=30)
            r.raise_for_status()
            with open(path, "wb") as f:
                f.write(r.content)
        except Exception as e:
            log("Font download failed:", e)
    for p in (path, "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(p, size)
        except OSError:
            pass
    return ImageFont.load_default()


# ---------- where background photos come from ----------

def wiki_main_photo(name):
    """Main photo of a person's Wikipedia article, only if it is free to use."""
    try:
        r = HTTP.get("https://en.wikipedia.org/w/api.php", headers=WIKI_HEADERS, timeout=20, params={
            "action": "query", "prop": "pageimages", "piprop": "name",
            "titles": name, "redirects": 1, "format": "json"})
        page = next(iter(r.json()["query"]["pages"].values()))
        fname = page.get("pageimage")
        if not fname:
            return None
        data = commons_api({
            "action": "query", "titles": "File:" + fname, "prop": "imageinfo",
            "iiprop": "url|extmetadata", "iiurlwidth": 1200}, timeout=20)
        page = next(iter(data["query"]["pages"].values()))
        if "imageinfo" not in page:
            return None  # not on Commons = not a free image
        info = page["imageinfo"][0]
        meta = info.get("extmetadata", {})
        lic = clean_html(meta.get("LicenseShortName", {}).get("value", ""))
        if not lic.lower().startswith(FREE_LICENSES):
            return None
        if str(meta.get("NonFree", {}).get("value", "")).lower() == "true":
            return None
        artist = clean_html(meta.get("Artist", {}).get("value", ""))[:60] or "Unknown author"
        return {"url": info.get("thumburl") or info["url"],
                "credit": f"{artist} / Wikimedia Commons ({lic})", "short": "WIKIMEDIA COMMONS"}
    except Exception as e:
        log("Wikimedia photo failed:", name, e)
        return None


# Memory of photos (pools per person + recently used photos). Points into state["photo_memory"].
PHOTO_MEM = {}

BAD_PERSON_TITLE = (" and ", " with ", " meets ", " met ", " meeting", "&", " signing", "signature", "logo", "caricature",
                    "cartoon", "mural", "statue", "wax", "painting", "drawing", "poster", "flag", "coin", "stamp",
                    "mask", "graffiti", "sign ", "crowd", "protest", "supporters", "tweet", "screenshot",
                    "swears in", "sworn in", "swearing", "greets", "welcomes", "receives", "hosts", "bilateral",
                    "delegation", " talks", " visit", "childhood", "birthplace", "residence", "home of", " house of",
                    " tomb", " grave", "funeral", "wedding", "family", " car ", "motorcade", " vs ", " v. ", "debate")
PERSON_PORTRAIT_WORDS = ("official portrait", "portrait", "cropped", "headshot", "official photo")


def recent_photos():
    return set(PHOTO_MEM.get("recent", []))


def remember_photos(urls):
    rec = [u for u in PHOTO_MEM.get("recent", []) if u not in urls] + list(urls)
    PHOTO_MEM["recent"] = rec[-NO_REPEAT_PHOTOS:]


def commons_person_photos(name, limit):
    """More free photos of a person from Wikimedia Commons (file name must contain the name)."""
    data = commons_api({
        "action": "query", "generator": "search", "gsrnamespace": 6,
        "gsrsearch": f'intitle:"{name}" filetype:bitmap', "gsrlimit": 40,
        "prop": "imageinfo", "iiprop": "url|size|extmetadata|mime", "iiurlwidth": 1200})
    pages = sorted(data.get("query", {}).get("pages", {}).values(), key=lambda p: p.get("index", 99))
    cands = []
    last = name.lower().split()[-1]
    for page in pages:
        info = (page.get("imageinfo") or [{}])[0]
        url = info.get("thumburl") or info.get("url")
        title = " " + page.get("title", "").lower().replace("_", " ") + " "
        if not url or last not in title or any(w in title for w in BAD_PERSON_TITLE):
            continue
        before = title.split(name.lower().split()[0])[0].strip().split()
        if before and before[-1] in ("to", "for", "by", "from", "greets", "welcomes", "toasts", "thanks"):
            continue                                    # someone else is the main subject
        if info.get("mime") not in ("image/jpeg", "image/png"):
            continue
        w, h = info.get("width", 0), info.get("height", 0)
        if w < 800 or h < 800 or w > h * 1.6:          # big enough, not a wide group/panorama shot
            continue
        meta = info.get("extmetadata", {})
        lic = clean_html(meta.get("LicenseShortName", {}).get("value", ""))
        if not lic.lower().startswith(FREE_LICENSES):
            continue
        if str(meta.get("NonFree", {}).get("value", "")).lower() == "true":
            continue
        yr = re.search(r"(19\d\d|20\d\d)", clean_html(meta.get("DateTimeOriginal", {}).get("value", "")) + title)
        if yr and int(yr.group(1)) < 2012:             # recent looks only
            continue
        artist = clean_html(meta.get("Artist", {}).get("value", ""))[:60] or "Unknown author"
        # "only this person": title is the name + date/place words, or an (official) portrait / cropped file
        rest = re.sub(r"\b(19|20)\d\d\b|\.(jpe?g|png)\b|file:|\(.*?\)|[^a-z ]", " ", title)
        for t in name.lower().split():
            rest = rest.replace(f" {t} ", " ")
        only = any(w in title for w in PERSON_PORTRAIT_WORDS) or len(rest.split()) <= 3
        cands.append({"url": url, "credit": f"{artist} / Wikimedia Commons ({lic})", "short": "WIKIMEDIA COMMONS",
                      "portrait": h >= w, "only": only})
    cands.sort(key=lambda c: (not c["only"], not c["portrait"]))      # portraits of only this person first
    good = []
    for c in cands[:limit * 2]:                         # check colours/quality, keep the good ones
        if photo_quality(c["url"]) >= 0:
            good.append(c)
        if len(good) >= limit:
            break
    return good


def person_photo_pool(name):
    """A collection of ~PHOTOS_PER_PERSON free photos of a person, kept for PHOTO_POOL_DAYS."""
    pools = PHOTO_MEM.setdefault("pools", {})
    key = name.lower().strip()
    p = pools.get(key)
    if p and p.get("photos") and p.get("v") == 2 and \
            now_utc() - datetime.fromisoformat(p["t"]) < timedelta(days=PHOTO_POOL_DAYS):
        return p["photos"]
    photos = []
    main_photo = wiki_main_photo(name)
    if main_photo:
        photos.append(main_photo)
    for c in commons_person_photos(name, PHOTOS_PER_PERSON):
        if c["url"] not in {x["url"] for x in photos}:
            photos.append(c)
        if len(photos) >= PHOTOS_PER_PERSON:
            break
    if photos:
        pools[key] = {"t": now_utc().isoformat(), "photos": photos, "v": 2}
        if len(pools) > 60:                             # forget the oldest people
            for k in sorted(pools, key=lambda k: pools[k]["t"])[:len(pools) - 60]:
                pools.pop(k)
    log(f"Photo pool for {name}: {len(photos)} photos")
    return photos


def wiki_person_photo(name, exclude=()):
    """A free photo of a person, different from the ones used lately."""
    photos = person_photo_pool(name)
    if not photos:
        return None
    fresh = [p for p in photos if p["url"] not in exclude and p["url"] not in recent_photos()]
    if not fresh:                                       # all used lately: take the one used longest ago
        rec = PHOTO_MEM.get("recent", [])
        fresh = sorted([p for p in photos if p["url"] not in exclude],
                       key=lambda p: rec.index(p["url"]) if p["url"] in rec else -1)[:1]
    if not fresh:
        return None
    pick = random.choice(fresh)
    return {k: v for k, v in pick.items() if k not in ("portrait", "only")}


def pexels_photo(query, exclude=(), countries=()):
    if not PEXELS_KEY or not query:
        return None
    try:
        r = HTTP.get("https://api.pexels.com/v1/search", timeout=30,
                     params={"query": query, "orientation": "portrait", "per_page": 15},
                     headers={"Authorization": PEXELS_KEY})
        allp = [p for p in r.json().get("photos", []) if p["src"]["large2x"] not in exclude
                and place_ok(f"{query} {p.get('alt', '')} {p.get('url', '')}", countries)
                and not looks_ai(f"{p.get('alt', '')} {p.get('url', '')}")]
        photos = [p for p in allp if p["src"]["large2x"] not in recent_photos()] or allp
        if not photos:
            return None
        p = random.choice(photos[:5])
        return {"url": p["src"]["large2x"], "about": f"{p.get('alt', '')} {p.get('url', '')}"[:300],
                "credit": f"{p.get('photographer', 'Pexels')} / Pexels", "short": "PEXELS"}
    except Exception as e:
        log("Pexels failed:", e)
        return None


def pixabay_photo(query, exclude=(), countries=()):
    if not PIXABAY_KEY or not query:
        return None
    try:
        r = HTTP.get("https://pixabay.com/api/", timeout=30, params={
            "key": PIXABAY_KEY, "q": query[:100], "image_type": "photo", "order": "popular",
            "safesearch": "true", "per_page": 20, "min_width": 1600})
        allh = [h for h in r.json().get("hits", []) if h["largeImageURL"] not in exclude
                and place_ok(f"{h.get('tags', '')} {h.get('pageURL', '')}", countries)
                and not looks_ai(f"{h.get('tags', '')} {h.get('pageURL', '')}") and not h.get("isAiGenerated")]
        hits = [h for h in allh if h["largeImageURL"] not in recent_photos()] or allh
        if not hits:
            return None
        top = sorted(hits, key=lambda h: -(h.get("likes", 0) + h.get("downloads", 0) / 100))[:8]
        p = random.choice(top)
        return {"url": p["largeImageURL"], "about": f"{p.get('tags', '')} {p.get('pageURL', '')}"[:300],
                "credit": f"{p.get('user', 'Pixabay')} / Pixabay", "short": "PIXABAY"}
    except Exception as e:
        log("Pixabay failed:", e)
        return None


# Flickr licences we may use (no NonCommercial / NoDerivs). Ids from flickr.photos.licenses.getInfo.
FLICKR_LICENSES = {"4": "CC BY 2.0", "5": "CC BY-SA 2.0", "7": "No known copyright restrictions",
                   "8": "United States Government Work", "9": "CC0", "10": "Public Domain Mark",
                   "11": "CC BY 4.0", "12": "CC BY-SA 4.0"}


def flickr_photo(query, exclude=(), countries=(), since=None, official=False):
    """Real photos from Flickr with a free licence (credit kept). since = only photos taken/uploaded after this
    time (used to find photos of the actual event). official=True: only accounts in OFFICIAL_PHOTO_SOURCES."""
    if not FLICKR_KEY or not query:
        return None
    params = {"method": "flickr.photos.search", "api_key": FLICKR_KEY, "format": "json", "nojsoncallback": 1,
              "text": query[:100], "license": ",".join(FLICKR_LICENSES), "content_types": 0, "media": "photos",
              "safe_search": 1, "sort": "relevance", "per_page": 40,
              "extras": "url_k,url_h,url_l,owner_name,license,description,tags,date_upload"}
    if since:
        params["min_upload_date"] = int(since.timestamp())
    try:
        j = HTTP.get("https://api.flickr.com/services/rest/", params=params, timeout=30).json()
        rec, cands = recent_photos(), []
        words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 2]
        for rank, ph in enumerate((j.get("photos") or {}).get("photo", [])):
            url = ph.get("url_k") or ph.get("url_h") or ph.get("url_l")
            lic = FLICKR_LICENSES.get(str(ph.get("license")))
            if not url or not lic or url in exclude or not url.lower().split("?")[0].endswith((".jpg", ".jpeg")):
                continue
            if int(ph.get("width_k") or ph.get("width_h") or ph.get("width_l") or 0) < 1000:
                continue
            about = " ".join([ph.get("title", ""), clean_html((ph.get("description") or {}).get("_content", ""))[:600],
                              ph.get("tags", "")])
            t = " " + re.sub(r"[^a-z0-9]+", " ", plain(about).lower()) + " "
            hits = sum(1 for w in words if f" {w}" in t)
            if hits < max(1, (len(words) + 1) // 2) or not place_ok(about, countries) or looks_ai(about) \
                    or any(w in f" {plain(ph.get('title', '')).lower()} " for w in NOT_A_PHOTO_TITLE):
                continue
            if official and not official_source(ph.get("ownername") or ""):
                continue
            score = hits * 10 + max(0, 20 - rank) - (60 if url in rec else 0)
            owner = ph.get("ownername") or "Flickr user"
            cands.append((score, {"url": url, "credit": f"{owner} / Flickr ({lic})", "short": "FLICKR",
                                  "about": about[:300]}))
        if not cands:
            return None
        cands.sort(key=lambda x: -x[0])
        close = [c for sc, c in cands[:5] if sc >= cands[0][0] - 15]
        return random.choice(close)
    except Exception as e:
        log("Flickr failed:", e)
        return None


OV_LICENSES = {"by": "CC BY", "by-sa": "CC BY-SA", "cc0": "CC0", "pdm": "Public Domain"}
OV = {"calls": 0, "fails": 0}           # per story: max 2 searches; per run: stop after 3 failures (service busy)
NOT_A_PLACE_PHOTO = ("old ", "historic", "postcard", "vintage", "engraving", "painting", "drawing", "map", "lithograph",
                     "sepia", "diagram", "logo", "flag of", " sign", "chart", "graph", "screenshot", "poster", "cartoon",
                     "president", "minister", "senator", "governor", "met with", "meets", "meeting", "portrait",
                     "speech", "press conference", "selfie", "obama", "biden", "bush", "clinton", "reagan", "trump",
                     "flood", "fire", "crash", "explosion", "shooting", "attack", "damage", "destroyed", "protest",
                     "train", "express", "locomotive", "tram", "bus ", "aircraft", "airplane", "airliner", "helicopter",
                     "ship", "vessel", "stamp", "coin", "banknote", "badge", "vehicle", "menu", "food", "museum exhibit")
# incidents: a calm city view, not a holiday photo
NATURE_WORDS = ("dam", "lake", "beach", "sunset", "sunrise", "waterfall", "flower", "mountain", "river", "forest",
                "garden", "park", "valley", "canyon", "sea", "coast", "island", "zoo", "festival", "concert", "wedding")


# Titles of files that are not a usable news photo (old scans, graphics, signs, other people) — all sources.
NOT_A_PHOTO_TITLE = ("old ", "historic", "postcard", "vintage", "engraving", "painting", "drawing", "map",
                     "lithograph", "sepia", "diagram", "logo", "flag of", " sign", "sign.", "closure", "chart",
                     "graph", "screenshot", "poster", "obama", "biden", "bush", "clinton", "reagan", "speech by",
                     "meeting with", "lccn", "bain news", "library of congress", "harris & ewing", "glass negative",
                     "black and white", "monochrome", "b&w", "archive", "archival", "scan", "negative", "loc.gov",
                     "national archives", "nara ", "photochrom")


def wrong_capitol(title, query):
    """A state capitol photo for a US Congress story (e.g. 'Senate chamber' → Minnesota State Capitol)."""
    return "state capitol" in title.lower() and "state" not in query.lower()


def openverse_photo(query, exclude=(), countries=(), avoid=()):
    """Free-licence photo from Openverse (Flickr, Wikimedia, …). No key. Slow (~15 s), so used at most twice per story.
    The words before the comma must be in the photo's title/tags; country check like the other sources.
    Photos of events, damage or people are skipped: Openverse can't filter by date, so an 'event' photo could be
    an older, different event."""
    if not USE_OPENVERSE or not query or OV["calls"] >= 2 or OV["fails"] >= 3:
        return None
    OV["calls"] += 1
    must = re.sub(r"[^a-z0-9]+", " ", plain(query.split(",")[0]).lower()).strip()
    core = re.sub(r"\s+", " ", re.sub(r"^(the|us|u s) |\b(building|washington|dc)\b", " ", must)).strip()
    core = "capitol" if core == "capitol hill" else core
    if core in PHOTO_SEARCH_FIX:                 # e.g. "Capitol Hill" must not be the Seattle neighbourhood
        query, must = PHOTO_SEARCH_FIX[core][0], core
        avoid = tuple(avoid) + tuple(PHOTO_SEARCH_FIX[core][1])
    try:
        for attempt in (1, 2):                  # the service often answers "busy" (504) once, then works
            r = HTTP.get("https://api.openverse.org/v1/images/", headers=WIKI_HEADERS, timeout=35, params={
                "q": query.replace(",", " ")[:190], "license": ",".join(OV_LICENSES), "page_size": 20, "mature": "false"})
            if r.status_code not in (502, 503, 504):
                break
            time.sleep(2)
        if r.status_code != 200:
            OV["fails"] += 1
            log("Openverse busy:", r.status_code)
            return None
        rec, cands = recent_photos(), []
        for rank, x in enumerate(r.json().get("results", [])):
            url = x.get("url") or ""
            if not url or url in exclude or not url.lower().split("?")[0].endswith((".jpg", ".jpeg")):
                continue
            if (x.get("width") or 0) < 1000 or (x.get("height") or 0) < 600 or x.get("mature"):
                continue
            title = plain(x.get("title") or "").lower()
            about = " ".join([title] + [t.get("name", "") for t in x.get("tags") or []])
            t = " " + re.sub(r"[^a-z0-9]+", " ", about.lower()) + " "
            if not has_words(t, must) or not place_ok(about, countries) or looks_ai(about):
                continue
            if re.search(r"(?<!\d)(1[0-8]\d\d|19[0-8]\d)(?!\d)", title) or any(w in f" {title}" for w in NOT_A_PLACE_PHOTO) \
                    or any(w in f" {title} " for w in NOT_A_PHOTO_TITLE) \
                    or has_any_word(t, avoid) or wrong_capitol(title, query):
                continue
            score = (20 if f" {must} " in f" {re.sub(r'[^a-z0-9]+', ' ', title)} " else 5) + max(0, 20 - rank) \
                - (60 if url in rec else 0)
            lic = OV_LICENSES.get(x.get("license"), "")
            if lic.startswith("CC BY") and x.get("license_version"):
                lic += f" {x['license_version']}"
            src = {"flickr": "Flickr", "wikimedia": "Wikimedia Commons"}.get(x.get("source"), str(x.get("source") or "Openverse").title())
            cands.append((score, {"url": url, "credit": f"{x.get('creator') or 'Unknown'} / {src} ({lic})",
                                  "short": src.upper()}))
        good = []
        for score, c in sorted(cands, key=lambda z: -z[0])[:4]:      # look at the best few
            q = photo_quality(c["url"])
            if q >= 0:
                good.append((score + q * 0.5, c))
        if not good:
            return None
        good.sort(key=lambda z: -z[0])
        return random.choice([c for sc, c in good[:3] if sc >= good[0][0] - 15])
    except Exception as e:
        OV["fails"] += 1
        log("Openverse failed:", e)
        return None


def has_any_word(text, words):
    return any(re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", text.lower()) for w in words)


EVENT_WORDS = ("shooting", "shot", "attack", "scene", "crash", "collision", "memorial", "victim", "victims", "vigil",
               "protest", "riot", "explosion", "accident", "funeral", "killed", "dead", "bomb", "fire", "burning",
               "flood", "wreck", "investigation", "evidence", "arrest", "suspect")


def incident_photo(post, exclude=(), vetted=True):
    """Shootings, crashes, fires…: a file photo of that city's police car / ambulance / fire engine.
    vetted=False: the first candidate, unchecked (action_photo() checks it as a file photo)."""
    loc = str(post.get("location") or "").strip()
    if not loc:
        return None
    text = " " + plain(str(post.get("headline") or "")).lower() + " "
    ideas = []
    for words, extra in INCIDENT_PHOTO_IDEAS.items():
        if has_any_word(text, words):
            ideas += [x for x in extra if x not in ideas]
    if not ideas:
        return None
    city = loc.split(",")[0].strip()
    need = [city.lower()]
    if city.lower() in ("washington", "washington dc", "washington d c") and re.search(r"d\.?\s?c\b|district", loc.lower()):
        need = ["district of columbia", "d c", "dc", "metropolitan police", "washington"]
    countries = story_countries(post)
    for idea in ideas[:3]:
        avoid = tuple(w for w in EVENT_WORDS if w not in idea)
        p = wiki_search_photo(f"{idea}, {loc}", exclude, countries, avoid=avoid, need=need)
        if p and not vetted:
            return p
        p = vet(post, p, f"place: {idea} in {loc}")
        if p:
            return p
    return None


def place_photo(post, exclude=()):
    """A photo of the place where it happened (for incidents): a city view (skyline, downtown, streets) in the
    right country. Never an event photo, never nature/holiday pictures."""
    loc = str(post.get("location") or "").strip()
    if not loc:
        return None
    countries = story_countries(post)
    tries = []
    for i, place in enumerate([loc, str(post.get("nearby_city") or "").strip()]):   # the town, then a big city near it
        if not place:
            continue
        city, rest = place.split(",")[0].strip(), ", ".join(x.strip() for x in place.split(",")[1:])
        tail = f", {rest}" if rest else ""
        tries += [f"{city} skyline{tail}", f"{city} downtown{tail}"]
        if i == 0:
            tries += [f"{city} city center{tail}", f"{city} street{tail}", f"{city} square{tail}"]
    state = next((x.strip() for x in loc.split(",")[1:] + [loc] if re.fullmatch(US_STATES, x.strip().lower())), "")
    if state and state.lower() not in ("washington", "new york"):
        tries.append(f"{state} State Capitol")          # last: the state's capitol building
    for q in dict.fromkeys(tries):
        for src in (openverse_photo, wiki_search_photo):
            p = vet(post, src(q, exclude, countries, avoid=NATURE_WORDS), f"place: {q} (the story is in {loc})",
                    min_score=PLACE_MIN_SCORE)
            if p:
                return p
        if checks_out():
            break
    return None


# ---------- topic photo: a simple photo of the THING the story is about (rain, airport, ballot box…) ----------
WEATHER_WORDS = ("rain", "rains", "rainfall", "rainstorm", "downpour", "monsoon", "snowfall", "flood", "floods", "flooding", "flooded", "storm",
                 "storms", "hurricane", "typhoon", "cyclone", "tornado", "tornadoes", "snow", "snowstorm", "blizzard",
                 "heatwave", "heat wave", "drought", "wildfire", "wildfires")
TOPIC_AVOID = ("victim", "victims", "memorial", "vigil", "funeral", "dead", "body", "bodies", "wreck", "wreckage",
               "aftermath", "riot", "protest", "trump", "biden", "obama", "president", "minister", "senator",
               # close-ups of small things are not news pictures ("mushrooms after the heavy rain")
               "mushroom", "mushrooms", "fungi", "fungus", "flower", "flowers", "insect", "bird", "butterfly", "snail",
               "spider", "frog", "leaf", "leaves", "plant", "dog", "cat", "toy", "model", "miniature", "lego",
               "museum", "exhibit", "exhibition", "painting", "art", "macro")


def topic_ideas(post):
    """Photo ideas for the story's topic: the AI's "topic_photo" first, then GENERIC_PHOTO_IDEAS from the headline."""
    text = " " + re.sub(r"[^a-z0-9]+", " ", plain(" ".join(
        str(post.get(k) or "") for k in ("headline", "event_query", "topic_photo"))).lower()) + " "
    ideas = []
    tp = str(post.get("topic_photo") or "").strip()
    if tp and len(tp.split()) <= 4 and not countries_in(tp):
        ideas.append(tp)
    for words, extra in GENERIC_PHOTO_IDEAS.items():
        if has_any_word(text, words):
            ideas += extra
    ideas = list(dict.fromkeys(ideas))
    recent = PHOTO_MEM.get("recent_ideas", [])
    return sorted(ideas, key=lambda q: q.lower() in recent)      # ideas used lately go last


def topic_photo(post, exclude=()):
    """A free stock-style photo of the topic. It may show any country except another named one (a US rain story
    never gets "rain in Paris"), and never a photo titled as another event."""
    countries = AnyOrOwn(story_countries(post))
    for q in topic_ideas(post)[:3]:
        avoid = tuple(w for w in TOPIC_AVOID + EVENT_WORDS if w not in q.lower())
        p = None
        for get in (lambda: pexels_photo(q, exclude, countries), lambda: pixabay_photo(q, exclude, countries),
                    lambda: flickr_photo(q, exclude, countries),
                    lambda: wiki_search_photo(q, exclude, countries, avoid=avoid, quality_only=True)):
            p = vet(post, get(), f"topic: a generic photo of {q} (any place, no other event)")
            if p or checks_out():
                break
        if p:
            PHOTO_MEM["recent_ideas"] = (PHOTO_MEM.get("recent_ideas", []) + [q.lower()])[-12:]
            log("Topic photo:", q)
            return p
    return None


# ---------- news map card (when there is no photo at all) ----------
_MAP = {}


def map_data():
    if "d" not in _MAP:
        try:
            _MAP["d"] = json.load(open(MAP_FILE))
        except Exception as e:
            log("Map data missing:", e)
            _MAP["d"] = {"countries": [], "states": []}
    return _MAP["d"]


def geocode(place):
    """(lat, lon) of a place from Wikipedia (free, no key), or None."""
    if not place:
        return None
    try:
        j = HTTP.get("https://en.wikipedia.org/w/api.php", headers=WIKI_HEADERS, timeout=20, params={
            "action": "query", "format": "json", "generator": "search", "gsrsearch": place, "gsrlimit": 3,
            "prop": "coordinates", "coprimary": "primary"}).json()
        pages = sorted(j.get("query", {}).get("pages", {}).values(), key=lambda p: p.get("index", 99))
        for pg in pages:
            if pg.get("coordinates"):
                c = pg["coordinates"][0]
                return float(c["lat"]), float(c["lon"])
    except Exception as e:
        log("Geocode failed:", e)
    return None


def _inside(lon, lat, ring):
    hit, j = False, len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-9) + xi:
            hit = not hit
        j = i
    return hit


def area_at(lat, lon, items):
    """(area, polygon) of the country/state that contains the point."""
    for it in items:
        for ring in it["p"]:
            if _inside(lon, lat, ring):
                return it, ring
    return None, None


# Regions and seas: map centred there (lat, lon, width in degrees), no pin, no country highlighted
MAP_REGIONS = {
    "middle east": (29, 45, 38), "persian gulf": (26.5, 52, 14), "arabian gulf": (26.5, 52, 14),
    "gulf region": (26.5, 52, 18), "strait of hormuz": (26.6, 56.3, 8), "red sea": (20, 39, 22),
    "black sea": (43.5, 34, 16), "mediterranean": (37, 17, 34), "mediterranean sea": (37, 17, 34),
    "baltic": (57, 20, 18), "baltic sea": (57, 20, 18), "balkans": (43, 21, 14), "caribbean": (17, -72, 30),
    "central america": (13.5, -86, 20), "latin america": (-10, -65, 70), "south america": (-20, -60, 60),
    "north america": (45, -100, 70), "europe": (52, 12, 40), "eastern europe": (50, 28, 25),
    "western europe": (48, 4, 22), "asia": (35, 95, 70), "east asia": (35, 120, 35), "southeast asia": (8, 110, 35),
    "central asia": (43, 65, 30), "asia pacific": (10, 125, 60), "indo pacific": (5, 120, 70),
    "africa": (5, 20, 75), "west africa": (11, -3, 30), "east africa": (2, 38, 25), "horn of africa": (8, 45, 18),
    "sahel": (15, 5, 35), "north africa": (28, 12, 40), "south china sea": (13, 114, 26),
    "taiwan strait": (24.5, 119.5, 8), "korean peninsula": (37.5, 127.5, 10), "pacific": (10, 160, 80),
    "gulf of aden": (12.5, 48, 12), "bab el mandeb": (12.6, 43.4, 8), "english channel": (50.2, -1, 8),
    "gulf of mexico": (25, -90, 22), "gulf of america": (25, -90, 22), "arctic": (72, 20, 60),
}
COUNTRY_ALIASES = {"us": "United States of America", "u s": "United States of America", "usa": "United States of America",
                   "u s a": "United States of America", "america": "United States of America",
                   "united states": "United States of America", "uk": "United Kingdom", "britain": "United Kingdom",
                   "great britain": "United Kingdom", "czech republic": "Czechia", "cape verde": "Cabo Verde",
                   "ivory coast": "Côte d'Ivoire", "dr congo": "Dem. Rep. Congo", "drc": "Dem. Rep. Congo",
                   "democratic republic of the congo": "Dem. Rep. Congo", "south sudan": "S. Sudan",
                   "dominican republic": "Dominican Rep.", "bosnia": "Bosnia and Herz.", "uae": "United Arab Emirates"}


def _norm(text):
    return re.sub(r"[^a-z0-9]+", " ", plain(str(text)).lower()).strip()


def map_country_named(place):
    """The map's country when `place` is just a country name ("Iran", "US", "Cape Verde"), else None."""
    p = re.sub(r"^the ", "", _norm(place))
    name = COUNTRY_ALIASES.get(p) or p
    return next((c for c in map_data()["countries"] if _norm(c["n"]) == _norm(name)), None)


def nearest_country(lat, lon, max_deg=0.6):
    """Coastal cities can fall just outside the simple map outline: the closest country within max_deg."""
    best, dist = None, max_deg
    for c in map_data()["countries"]:
        for ring in c["p"]:
            for x, y in ring:
                dd = math.hypot((x - lon) * math.cos(math.radians(lat)), y - lat)
                if dd < dist:
                    best, dist = c, dd
    return best


def _ring_center(ring):
    xs, ys = [q[0] for q in ring], [q[1] for q in ring]
    return (min(ys) + max(ys)) / 2, (min(xs) + max(xs)) / 2


def map_card(post):
    """bg for a news map: a city/state (pin), a whole country (highlighted), or a region/sea. None if no place fits
    the story's country. Tries the location, the nearby city, the location's country, then the story's country."""
    if not MAP_CARDS:
        return None
    loc = str(post.get("location") or "").strip()
    key = re.sub(r"^the ", "", _norm(loc))
    if key in MAP_REGIONS:
        lat, lon, span = MAP_REGIONS[key]
        return {"type": "map", "photos": [], "location": loc[:40], "lat": lat, "lon": lon, "country": "",
                "state": "", "span": span, "pin": False}
    want = story_countries(post)
    parts = [x.strip() for x in loc.split(",") if x.strip()]
    tries = [loc]
    town = _norm(parts[0]) if len(parts) > 1 else ""
    if not (town and re.search(rf"(?<![a-z0-9]){re.escape(town)}(?![a-z0-9])", _norm(post.get("headline", "")))):
        tries.append(str(post.get("nearby_city") or "").strip())           # never when the headline names the town:
                                                                           # the pin would be on another city
    tries += [", ".join(parts[i:]) for i in range(1, len(parts))]          # "Hammoud, Jordan" → "Jordan"
    if len(want) == 1:
        if len(parts) == 1 and not map_country_named(loc):
            tries.insert(1, f"{loc}, {next(iter(want))}")                   # "Georgia" (US story) → "Georgia, United States"
        tries.append(next(iter(want)))                                     # no usable place: the story's country
    for place in dict.fromkeys(t for t in tries if t):
        whole = map_country_named(place)
        if whole and whole["n"] == "Georgia" and "United States" in want and "Georgia (country)" not in want:
            whole = None                                   # the US state, not the country
        # just a US state / Canadian province / Australian state ("Texas", "Ohio, US"): that whole state.
        # Not "New York" / "Washington" (usually the city / D.C.).
        pp = [_norm(x) for x in place.split(",") if x.strip()]
        st = None
        if not whole and len(pp) <= 2 and pp and pp[0] not in ("new york", "washington"):
            st = next((x for x in map_data()["states"] if _norm(x["n"]) == pp[0]), None)
        if st:
            sc = next((c for c in map_data()["countries"] if c["a3"] == st["a3"]), None)
            if sc and (not want or place_ok(sc["n"], want)):
                lat, lon = _ring_center(max(st["p"], key=len))
                return {"type": "map", "photos": [], "location": place.split(",")[0].strip()[:40], "lat": lat,
                        "lon": lon, "country": sc["n"], "state": st["n"]}
        if whole:
            pos = geocode(place) or _ring_center(max(whole["p"], key=len))
        else:
            pos = geocode(place)
        if not pos:
            continue
        lat, lon = pos
        country, ring = area_at(lat, lon, map_data()["countries"])
        if not country:
            country = nearest_country(lat, lon)
        if whole and country is not whole:                 # e.g. geocoded to a town named "Jordan" elsewhere
            country = whole
            lat, lon = _ring_center(max(whole["p"], key=len))
        if not country:
            continue
        if country["n"] == "Georgia" and "United States" in want and "Georgia (country)" not in want:
            continue                                           # the country Georgia for a US-state story
        if want and not (place_ok(country["n"], want) or _norm(country["n"]) in _norm(loc)):
            log("Map: geocoded", place, "to", country["n"], "but the story is about", want)
            continue
        if whole:
            label = loc if map_country_named(loc) else place
            big = max(len(r) for r in country["p"]) > 0 and max(
                max(q[0] for q in r) - min(q[0] for q in r) for r in country["p"]) > 3
            return {"type": "map", "photos": [], "location": label[:40], "lat": lat, "lon": lon,
                    "country": country["n"], "state": "", "pin": not big, "fit": True}
        state, sring = area_at(lat, lon, [x for x in map_data()["states"] if x["a3"] == country["a3"]])
        return {"type": "map", "photos": [], "location": place[:40], "lat": lat, "lon": lon,
                "country": country["n"], "state": state["n"] if state else ""}
    return None


def map_background(bg):
    """Dark news map: neighbours, the country (and US state) highlighted in red, a pin on the place."""
    S = 2                                                     # draw big, shrink = smooth lines
    img = Image.new("RGB", (W * S, H * S), BLACK)
    d = ImageDraw.Draw(img, "RGBA")
    data = map_data()
    lat0, lon0 = bg["lat"], bg["lon"]
    country = next((c for c in data["countries"] if c["n"] == bg.get("country")), None)
    state = next((x for x in data["states"] if x["n"] == bg.get("state")), None)
    # zoom: the state (or the part of the country with the place), 6°–30° wide
    focus = state or country
    ring = None
    if focus:
        ring = next((r for r in focus["p"] if _inside(lon0, lat0, r)), None) or max(focus["p"], key=len)
    if ring:
        xs, ys = [p[0] for p in ring], [p[1] for p in ring]
        lo1, lo2, la1, la2 = min(xs), max(xs), min(ys), max(ys)
    else:
        lo1, lo2, la1, la2 = lon0 - 4, lon0 + 4, lat0 - 3, lat0 + 3
    clat, clon = (la1 + la2) / 2, (lo1 + lo2) / 2
    span_la, span_lo = (la2 - la1) * 1.5, (lo2 - lo1) * 1.5
    biggest = 80 if bg.get("fit") else 30                     # whole country: show all of it (up to 80°)
    if bg.get("span"):                                        # a region / sea: fixed view around its centre
        clat, clon = lat0, lon0
        span_lo, span_la = bg["span"], bg["span"] * 0.75
    elif max(span_la, span_lo) > biggest or max(span_la, span_lo) < 5:   # huge country / tiny place → around the pin
        clat, clon = lat0, lon0
        span_la = span_lo = biggest if max(span_la, span_lo) > biggest else 6
    cosl = math.cos(math.radians(clat))
    box_w, box_h, box_cy = W * S, 1000 * S, 500 * S             # map area above the headline
    k = min(box_w * 0.9 / max(0.1, span_lo * cosl), box_h * 0.9 / max(0.1, span_la))

    def xy(lon, lat):
        return (W * S / 2 + (lon - clon) * cosl * k, box_cy + (clat - lat) * k)

    def visible(r):
        pts = [xy(*p) for p in r]
        xs2, ys2 = [p[0] for p in pts], [p[1] for p in pts]
        return pts if max(xs2) > 0 and min(xs2) < W * S and max(ys2) > 0 and min(ys2) < H * S else None

    for gl in range(-180, 181, 5):                            # faint grid
        x = xy(gl, 0)[0]
        if 0 < x < W * S:
            d.line([(x, 0), (x, H * S)], fill=(255, 255, 255, 12), width=S)
    for gl in range(-90, 91, 5):
        y = xy(0, gl)[1]
        if 0 < y < H * S:
            d.line([(0, y), (W * S, y)], fill=(255, 255, 255, 12), width=S)
    for c in data["countries"]:
        mine = country is not None and c is country
        for r in c["p"]:
            pts = visible(r)
            if pts:
                d.polygon(pts, fill=(52, 20, 22) if mine and not state else (34, 34, 38),
                          outline=(95, 95, 104), width=2 * S)
    if state:
        for x in data["states"]:
            if x["a3"] != state["a3"]:
                continue
            for r in x["p"]:
                pts = visible(r)
                if pts:
                    d.polygon(pts, fill=(58, 18, 20) if x is state else None, outline=(80, 80, 88), width=S)
    hl = state or country
    if hl:                                                    # red outline of the highlighted area
        for r in hl["p"]:
            pts = visible(r)
            if pts:
                d.line(pts + [pts[0]], fill=RED + (230,), width=4 * S, joint="curve")
    px, py = xy(lon0, lat0)
    pin = bg.get("pin", True)
    if pin:
        for rr, a in ((150, 40), (105, 70), (62, 110)):
            d.ellipse([px - rr * S, py - rr * S, px + rr * S, py + rr * S], outline=RED + (a,), width=5 * S)
        d.ellipse([px - 24 * S, py - 24 * S, px + 24 * S, py + 24 * S], fill=RED)
        d.ellipse([px - 9 * S, py - 9 * S, px + 9 * S, py + 9 * S], fill=WHITE)
    city = str(bg.get("location") or "").split(",")[0].strip().upper()
    if city:
        f = font("Poppins-SemiBold.ttf", (34 if pin else 44) * S)
        tw = d.textlength(city, font=f)
        if not pin:                                           # country / region: name in the middle
            tx = max(40 * S, min(W * S - 40 * S - tw, px - tw / 2))
        else:
            tx = px + 44 * S if px + 44 * S + tw < W * S - 40 * S else px - 44 * S - tw
        bh = (30 if pin else 38) * S
        d.rounded_rectangle([tx - 16 * S, py - bh, tx + tw + 16 * S, py + bh], 10 * S, fill=(0, 0, 0, 170))
        d.text((tx, py), city, font=f, fill=WHITE, anchor="lm")
    img = img.resize((W, H), Image.LANCZOS)
    black = Image.new("RGB", (W, H), BLACK)
    top = Image.new("L", (1, H), 0)
    for y in range(300):
        top.putpixel((0, y), int(200 * (1 - y / 300) ** 1.3))
    img.paste(black, (0, 0), top.resize((W, H)))              # logo stays readable
    return img


def official_source(text):
    """Name of the OFFICIAL_PHOTO_SOURCES entry whose words are in text (author / credit / source / account), or ""."""
    t = str(text).lower()
    for name, words in OFFICIAL_PHOTO_SOURCES.items():
        if any(w.lower() in t for w in words):
            return name
    return ""


def news_since(post, days=1):
    try:
        return datetime.fromisoformat(post["news_time"]) - timedelta(days=days)
    except Exception:
        return now_utc() - timedelta(days=2)


def official_commons_photos(post, exclude=()):
    """Commons files about THIS event, uploaded since a day before the news, from an official source
    (DVIDS, Japan MoD, Ukraine's emergency service, IDF, NATO, UN, government press offices…). Newest first."""
    q = str(post.get("event_query") or "").strip()
    if not q:
        return []
    since = news_since(post)
    words = [w for w in re.findall(r"[a-z0-9]+", plain(q).lower()) if len(w) > 2]
    data = commons_api({
        "action": "query", "generator": "search", "gsrnamespace": 6, "gsrsort": "create_timestamp_desc",
        "gsrsearch": f"{q} filetype:bitmap", "gsrlimit": 30,
        "prop": "imageinfo", "iiprop": "url|size|extmetadata|mime|timestamp", "iiurlwidth": 1600})
    cands = []
    for page in sorted(data.get("query", {}).get("pages", {}).values(), key=lambda p: p.get("index", 99)):
        info = (page.get("imageinfo") or [{}])[0]
        url = info.get("thumburl") or info.get("url")
        if not url or url in exclude or info.get("mime") != "image/jpeg" or info.get("width", 0) < 1000:
            continue
        try:
            if datetime.fromisoformat(info.get("timestamp", "").replace("Z", "+00:00")) < since:
                continue                                 # uploaded before the news: an older event
        except ValueError:
            continue
        meta = info.get("extmetadata", {})
        taken = re.search(r"(20\d\d)-(\d\d)-(\d\d)", meta.get("DateTimeOriginal", {}).get("value", ""))
        if taken and datetime(*map(int, taken.groups()), tzinfo=timezone.utc) < since - timedelta(days=1):
            continue                                     # taken before the news (an old photo uploaded now)
        lic = clean_html(meta.get("LicenseShortName", {}).get("value", ""))
        if not lic.lower().startswith(OFFICIAL_LICENSES):
            continue
        cats = [c for c in meta.get("Categories", {}).get("value", "").split("|")
                if re.match(r"(?i)(files|images|photographs|photos) (from|by)", c)]
        who = " ".join([meta.get("Artist", {}).get("value", ""), meta.get("Credit", {}).get("value", "")] + cats)
        src = official_source(who)
        title = page.get("title", "")
        about = " ".join([title, clean_html(meta.get("ImageDescription", {}).get("value", ""))[:600],
                          meta.get("Categories", {}).get("value", "").replace("|", " ")])
        at = " " + re.sub(r"[^a-z0-9]+", " ", plain(about).lower()) + " "
        hits = sum(1 for w in words if has_words(at, w))
        # a war photo names both sides ("Kyiv after Russian strike"): only the South Asia rule here; the date, the
        # official source and the AI check make sure it is this event
        if not src or hits < max(1, (len(words) + 1) // 2) or looks_ai(about) or not place_ok(about, ()) \
                or any(w in f" {title.lower()} " for w in NOT_A_PHOTO_TITLE):
            continue
        artist = clean_html(meta.get("Artist", {}).get("value", ""))[:60] or src
        cands.append((hits, {"url": url, "credit": f"{artist} / Wikimedia Commons ({lic})", "short": "WIKIMEDIA COMMONS",
                             "about": about[:300], "official": src}))
    return [c for _, c in sorted(cands, key=lambda x: -x[0])]


def official_event_photo(post, exclude=()):
    """Step 1: a REAL photo of this event from an official free source; the AI must confirm it shows this event."""
    q = str(post.get("event_query") or "").strip()
    if not q:
        return None
    try:
        cands = official_commons_photos(post, exclude)[:2]
    except Exception as e:
        log("Official photo search failed:", e)
        cands = []
    fl = flickr_photo(q, exclude, (), since=news_since(post), official=True) if FLICKR_KEY else None
    if fl:
        fl["official"] = official_source(fl.get("credit", ""))
        cands.append(fl)
    for c in cands:
        p = vet(post, c, f"event: a photo of THIS event ({q}), from {c.get('official') or 'an official source'}")
        if p:
            return p
        if checks_out():
            break
    return None


def location_country(post):
    """The one country where the story happens (from "location"), or ""."""
    cs = countries_in(str(post.get("location") or ""))
    return next(iter(cs)) if len(cs) == 1 else ""


def action_ideas(post):
    """Step 2 ideas: the AI's "action_subject" first, then ACTION_PHOTO_IDEAS for words in the headline/subject."""
    subj = re.sub(r"\s+", " ", str(post.get("action_subject") or "")).strip()[:60]
    text = " " + plain(" ".join(str(post.get(k) or "") for k in ("headline", "action_subject", "event_query"))).lower() + " "
    ideas = [subj] if subj else []
    for words, extra in ACTION_PHOTO_IDEAS.items():
        if has_any_word(text, words):
            ideas += extra
    ideas = list(dict.fromkeys(i for i in ideas if i))
    recent = PHOTO_MEM.get("recent_ideas", [])
    return ideas[:1] + sorted(ideas[1:], key=lambda q: q.lower() in recent)     # subject first, then fresh ideas


ACTION_LOOKS = 3        # photos the AI looks at in step 2 before taking the best one (a 9-10 is taken at once)


def action_photo(post, exclude=()):
    """Step 2: an ACTION FILE PHOTO of the story's main thing, from the story's country when possible.
    Never a photo titled as another dated event, never an AI image. The best AI score wins."""
    ideas = action_ideas(post)
    country = location_country(post)
    countries = AnyOrOwn(story_countries(post))
    best, looks = None, 0

    def consider(p, idea):
        nonlocal best, looks
        if not p or names_dated_event(p.get("about", "")) or looks_ai(p.get("about", "")):
            return False
        looks += 1
        p = vet(post, p, f"file: {idea} (a FILE PHOTO of the story's main action, not this exact event)")
        if p and (not best or p["score"] > best["score"]):
            best = p
            PHOTO_MEM["recent_ideas"] = (PHOTO_MEM.get("recent_ideas", []) + [idea.lower()])[-12:]
        return bool(best and best["score"] >= 9) or looks >= ACTION_LOOKS or checks_out()

    if post.get("image_style") == "incident":            # that city's police / ambulance / fire crews first
        if consider(incident_photo(post, exclude, vetted=False), "emergency services of that city"):
            return best
    for idea in ideas[:4]:
        avoid = tuple(w for w in EVENT_WORDS + TOPIC_AVOID if not has_any_word(idea, [w]))
        queries = ([f"{idea}, {country}"] if country and not countries_in(idea) else []) + [idea]
        for q in queries:
            for get in (lambda: wiki_search_photo(q, exclude, countries, avoid=avoid, loose=True),
                        lambda: pexels_photo(q, exclude, countries), lambda: pixabay_photo(q, exclude, countries),
                        lambda: flickr_photo(q, exclude, countries)):
                try:
                    p = get()
                except Exception as e:
                    log("Action photo search failed:", e)
                    p = None
                if p:
                    if consider(p, idea):
                        return best
                    break                            # one candidate per search; next query / idea
        if best and best["score"] >= 8:
            break
    if not best and not checks_out():                   # a simple topic photo (rain, airport…) is also a file photo
        best = topic_photo(post, exclude)
    return best


# ---------- which country is a story / a photo about? (STRICT_PHOTO_MATCH) ----------
US_STATES = ("alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|georgia|hawaii|idaho|"
             "illinois|indiana|iowa|kansas|kentucky|louisiana|maine|maryland|massachusetts|michigan|minnesota|"
             "mississippi|missouri|montana|nebraska|nevada|new hampshire|new jersey|new mexico|new york|"
             "north carolina|north dakota|ohio|oklahoma|oregon|pennsylvania|rhode island|south carolina|"
             "south dakota|tennessee|texas|utah|vermont|virginia|washington|west virginia|wisconsin|wyoming")
# country: words that point to it (name, people, capital, big cities). One line each.
COUNTRY_WORDS = {
    "United States": "united states|usa|u s a|u s|us|america|american|americans|washington d c|district of columbia|"
                     "capitol hill|white house|pentagon|chicago|los angeles|san francisco|miami|boston|houston|"
                     "philadelphia|seattle|atlanta|dallas|las vegas|detroit|denver|phoenix|" + US_STATES,
    "United Kingdom": "united kingdom|uk|britain|british|england|english|scotland|scottish|wales|welsh|"
                      "northern ireland|london|manchester|birmingham|liverpool|edinburgh|glasgow|royal mail|westminster",
    "Canada": "canada|canadian|ottawa|toronto|montreal|vancouver|quebec|ontario|alberta",
    "Mexico": "mexico|mexican|mexico city|tijuana|guadalajara|monterrey",
    "Ireland": "ireland|irish|dublin",
    "France": "france|french|paris|marseille|lyon",
    "Germany": "germany|german|berlin|munich|hamburg|frankfurt",
    "Italy": "italy|italian|rome|milan|naples|venice",
    "Spain": "spain|spanish|madrid|barcelona",
    "Portugal": "portugal|portuguese|lisbon",
    "Netherlands": "netherlands|dutch|amsterdam|the hague|rotterdam",
    "Belgium": "belgium|belgian|brussels",
    "Switzerland": "switzerland|swiss|geneva|zurich|bern",
    "Austria": "austria|austrian|vienna",
    "Poland": "poland|polish|warsaw|krakow",
    "Ukraine": "ukraine|ukrainian|kyiv|kiev|kharkiv|odesa|odessa|lviv|dnipro|zaporizhzhia|donetsk|crimea",
    "Russia": "russia|russian|moscow|kremlin|st petersburg|saint petersburg",
    "Belarus": "belarus|belarusian|minsk",
    "Lithuania": "lithuania|lithuanian|vilnius|kaunas|trakai",
    "Latvia": "latvia|latvian|riga",
    "Estonia": "estonia|estonian|tallinn",
    "Moldova": "moldova|moldovan|chisinau",
    "Georgia (country)": "tbilisi|georgian",
    "Armenia": "armenia|armenian|yerevan",
    "Azerbaijan": "azerbaijan|azerbaijani|baku",
    "Serbia": "serbia|serbian|belgrade",
    "Croatia": "croatia|croatian|zagreb",
    "Czech Republic": "czech|czechia|prague",
    "Slovakia": "slovakia|slovak|bratislava",
    "Bulgaria": "bulgaria|bulgarian|sofia",
    "Hungary": "hungary|hungarian|budapest",
    "Romania": "romania|romanian|bucharest",
    "Greece": "greece|greek|athens",
    "Turkey": "turkey|turkish|turkiye|ankara|istanbul",
    "Sweden": "sweden|swedish|stockholm",
    "Norway": "norway|norwegian|oslo",
    "Denmark": "denmark|danish|copenhagen|greenland",
    "Finland": "finland|finnish|helsinki",
    "Israel": "israel|israeli|jerusalem|tel aviv|haifa|knesset",
    "Palestine": "palestine|palestinian|gaza|west bank|ramallah|rafah|khan younis",
    "Lebanon": "lebanon|lebanese|beirut",
    "Syria": "syria|syrian|damascus|aleppo",
    "Iraq": "iraq|iraqi|baghdad|mosul|erbil",
    "Iran": "iran|iranian|tehran|isfahan",
    "Saudi Arabia": "saudi arabia|saudi|riyadh|jeddah|mecca",
    "Yemen": "yemen|yemeni|sanaa|aden|houthi",
    "Qatar": "qatar|qatari|doha",
    "United Arab Emirates": "united arab emirates|uae|emirati|dubai|abu dhabi",
    "Egypt": "egypt|egyptian|cairo",
    "Jordan": "jordan|jordanian|amman",
    "China": "china|chinese|beijing|shanghai|hong kong",
    "Taiwan": "taiwan|taiwanese|taipei",
    "Japan": "japan|japanese|tokyo|osaka",
    "South Korea": "south korea|south korean|seoul",
    "North Korea": "north korea|north korean|pyongyang",
    "Australia": "australia|australian|sydney|melbourne|canberra",
    "New Zealand": "new zealand|wellington|auckland",
    "Brazil": "brazil|brazilian|brasilia|rio de janeiro|sao paulo",
    "Argentina": "argentina|argentine|argentinian|buenos aires",
    "Venezuela": "venezuela|venezuelan|caracas",
    "Colombia": "colombia|colombian|bogota",
    "Cuba": "cuba|cuban|havana",
    "Uruguay": "uruguay|uruguayan|montevideo",
    "Chile": "chile|chilean|santiago",
    "Peru": "peru|peruvian|lima",
    "Nigeria": "nigeria|nigerian|abuja|lagos",
    "South Africa": "south africa|south african|johannesburg|cape town|pretoria",
    "Kenya": "kenya|kenyan|nairobi",
    "Ethiopia": "ethiopia|ethiopian|addis ababa",
    "Sudan": "sudan|sudanese|khartoum",
    "Afghanistan": "afghanistan|afghan|kabul",
    "Libya": "libya|libyan|tripoli|benghazi",
    "Morocco": "morocco|moroccan|rabat|casablanca",
    "Algeria": "algeria|algerian|algiers",
    "Tunisia": "tunisia|tunisian|tunis",
    "Somalia": "somalia|somali|mogadishu",
    "Congo": "congo|congolese|kinshasa|goma",
    "Haiti": "haiti|haitian|port au prince",
    "Ecuador": "ecuador|ecuadorian|quito",
    "Bolivia": "bolivia|bolivian|la paz",
    "Panama": "panama|panamanian",
    "Malaysia": "malaysia|malaysian|kuala lumpur",
    "Singapore": "singapore|singaporean",
    "Philippines": "philippines|filipino|manila",
    "Indonesia": "indonesia|indonesian|jakarta",
    "Vietnam": "vietnam|vietnamese|hanoi",
    "Thailand": "thailand|thai|bangkok",
    "Bahrain": "bahrain|bahraini|manama",
    "Kuwait": "kuwait|kuwaiti",
    "Oman": "oman|omani|muscat",
    "Cyprus": "cyprus|cypriot|nicosia",
    "Malta": "malta|maltese|valletta",
    "Iceland": "iceland|icelandic|reykjavik",
    "Luxembourg": "luxembourg",
    "Slovenia": "slovenia|slovenian|ljubljana",
    "Bosnia": "bosnia|bosnian|sarajevo",
    "Albania": "albania|albanian|tirana",
    "North Macedonia": "north macedonia|macedonian|skopje",
    "Montenegro": "montenegro|podgorica",
    "Kosovo": "kosovo|pristina",
    "Kazakhstan": "kazakhstan|kazakh|astana|almaty",
    "Uzbekistan": "uzbekistan|uzbek|tashkent",
    "Mongolia": "mongolia|mongolian|ulaanbaatar",
    "Myanmar": "myanmar|burma|burmese|yangon|naypyidaw",
    "Cambodia": "cambodia|cambodian|phnom penh",
    "Laos": "laos|laotian|vientiane",
    "Cape Verde": "cape verde|cabo verde|praia",
    "Rwanda": "rwanda|rwandan|kigali",
    "Uganda": "uganda|ugandan|kampala",
    "Tanzania": "tanzania|tanzanian|dodoma|dar es salaam",
    "Ghana": "ghana|ghanaian|accra",
    "Senegal": "senegal|senegalese|dakar",
    "Mali": "mali|malian|bamako",
    "Niger": "niger|nigerien|niamey",
    "Burkina Faso": "burkina faso|burkinabe|ouagadougou",
    "Chad": "n djamena|chadian",
    "Cameroon": "cameroon|cameroonian|yaounde",
    "Ivory Coast": "ivory coast|cote d ivoire|ivorian|abidjan",
    "Zimbabwe": "zimbabwe|zimbabwean|harare",
    "Zambia": "zambia|zambian|lusaka",
    "Mozambique": "mozambique|mozambican|maputo",
    "Angola": "angola|angolan|luanda",
    "Madagascar": "madagascar|malagasy|antananarivo",
    "South Sudan": "south sudan|juba",
    "Eritrea": "eritrea|eritrean|asmara",
    "Djibouti": "djibouti",
    "Guatemala": "guatemala|guatemalan",
    "Honduras": "honduras|honduran|tegucigalpa",
    "El Salvador": "el salvador|salvadoran|san salvador",
    "Nicaragua": "nicaragua|nicaraguan|managua",
    "Costa Rica": "costa rica|costa rican|san jose costa rica",
    "Dominican Republic": "dominican republic|dominican rep|santo domingo",
    "Jamaica": "jamaica|jamaican|kingston jamaica",
    "Paraguay": "paraguay|paraguayan|asuncion",
    "Puerto Rico": "puerto rico|puerto rican|san juan",
}
_COUNTRY_RE = {c: re.compile(r"(?<![a-z])(" + w + r")(?![a-z])") for c, w in COUNTRY_WORDS.items()}


def countries_in(text):
    t = re.sub(r"[^a-z0-9]+", " ", plain(str(text)).lower())
    return {c for c, rx in _COUNTRY_RE.items() if rx.search(t)}


def story_countries(post):
    """Countries a story is about (from location + headline). US politics labels count as the US."""
    found = countries_in(post.get("location", "")) or countries_in(post.get("headline", ""))
    if not found and str(post.get("label", "")).upper() in ("US POLITICS", "ELECTIONS"):
        found = {"United States"}
    return found


class AnyOrOwn(frozenset):
    """Story countries for a TOPIC photo (rain, ballot box…): fine if the photo names no country, or only these."""


SOUTH_ASIA_PHOTO_WORDS = tuple(EXCLUDE_WORDS) + (
    "bangla", "bengal", "chittagong", "sylhet", "khulna", "kolkata", "calcutta", "chennai", "madras", "bangalore",
    "bengaluru", "hyderabad", "kerala", "kochi", "punjab", "rawalpindi", "peshawar", "quetta", "multan", "faisalabad",
    "sindh", "kandy", "galle", "jaffna", "pokhara", "mangalore", "mangaluru", "karnataka", "goa", "gujarat",
    "ahmedabad", "maharashtra", "pune", "tamil nadu", "rajasthan", "jaipur", "uttar pradesh", "lucknow", "agra",
    "varanasi", "bihar", "patna", "assam", "odisha", "kashmir", "srinagar", "amritsar", "chandigarh", "noida",
    "gurgaon", "gurugram", "thiruvananthapuram", "visakhapatnam", "nagpur", "indore", "bhopal", "surat")


def place_ok(text, countries):
    """STRICT_PHOTO_MATCH: the photo's text must name the story's country and no other country.
    countries = AnyOrOwn(...) (topic photos like "rain"): the photo may name no country at all, or only these."""
    if has_any(plain(str(text)).replace("-", " ").replace("_", " "), SOUTH_ASIA_PHOTO_WORDS):
        return False                                    # never a South Asia photo (e.g. "US-Bangla Airlines, Dhaka")
    if isinstance(countries, AnyOrOwn):
        return not (countries_in(text) - countries)
    if not STRICT_PHOTO_MATCH or not countries:
        return True
    named = countries_in(text)
    if not named & countries:
        return False
    if named - countries and re.search(r"(?<![a-z])borders?(?![a-z])", plain(text).lower()):
        return True                                     # e.g. US story + "Mexico–United States border"
    return not (named - countries)


def _small(url, w=500):
    """Small version of a Wikimedia thumbnail URL (for a quick quality check).
    Wikimedia only serves set widths now (250, 330, 500, 960, …); 400 gives an error."""
    return re.sub(r"/\d+px-", f"/{w}px-", url) if "/thumb/" in url else url


def photo_quality(url):
    """Score how good a photo looks: colourful, not too dark/bright, not black & white or sepia."""
    try:
        r = HTTP.get(_small(url), headers=WIKI_HEADERS, timeout=20)
        if r.status_code != 200 and _small(url) != url:
            r = HTTP.get(url, headers=WIKI_HEADERS, timeout=30)     # small size refused → check the full photo
        im = Image.open(io.BytesIO(r.content)).convert("RGB")
        im.thumbnail((240, 240))
        h, sat, val = im.convert("HSV").split()
        from PIL import ImageStat
        s_mean = ImageStat.Stat(sat).mean[0]
        v_mean = ImageStat.Stat(val).mean[0]
        h_std = ImageStat.Stat(h).stddev[0]
        if s_mean < 28 or h_std < 14:           # black & white / sepia / washed out
            return -1
        light = 1 - abs(v_mean - 135) / 135     # best around medium brightness
        return s_mean * 0.6 + h_std * 0.5 + light * 40
    except Exception:
        return -1                               # couldn't check it = don't use it (an old photo slipped through)


def wiki_search_photo(query, exclude=(), countries=(), avoid=(), need=(), quality_only=False, loose=False):
    """Best free-licensed photo from Wikimedia Commons. No key needed.
    Looks at 'Quality images' first, skips old/black-and-white pictures, checks colour and sharpness.
    loose=True (action photos): half of the words before the comma may be in the title, description or
    categories (e.g. "Japan Air Self-Defense Force F-15J" finds "JASDF F-15J" files in that category)."""
    if not query:
        return None
    cands, seen = [], set()
    # "Wall Street, New York": the photo name must have "Wall Street"; "New York" only helps the search
    must = re.sub(r"[^a-z0-9]+", " ", plain(query.split(",")[0]).lower()).strip()
    search, banned = query.replace(",", " "), []
    core = re.sub(r"^(the|us|u s) |\b(building|washington|dc)\b", " ", must)
    core = re.sub(r"\s+", " ", re.sub(r"^(the|us|u s) ", "", core.strip())).strip()
    core = "capitol" if core == "capitol hill" else core
    if core in PHOTO_SEARCH_FIX:                        # only for exactly "White House" / "US Capitol (building)"
        search, banned = PHOTO_SEARCH_FIX[core]
        must = core
    rec = recent_photos()
    passes = ((25, f"{search} incategory:Quality_images"),) + (() if quality_only else ((0, search),))
    for bonus, q in passes:
        data = commons_api({
            "action": "query", "generator": "search", "gsrnamespace": 6,
            "gsrsearch": f"{q} filetype:bitmap filew:>1500", "gsrlimit": 15,
            "prop": "imageinfo", "iiprop": "url|size|extmetadata|mime", "iiurlwidth": 1600})
        pages = sorted(data.get("query", {}).get("pages", {}).values(), key=lambda p: p.get("index", 99))
        for rank, page in enumerate(pages):
            info = (page.get("imageinfo") or [{}])[0]
            url = info.get("thumburl") or info.get("url")
            if not url or url in exclude or url in seen:
                continue
            if info.get("mime") != "image/jpeg" or info.get("width", 0) < 1200:   # real photos only (PNG = maps/graphics)
                continue
            meta = info.get("extmetadata", {})
            lic = clean_html(meta.get("LicenseShortName", {}).get("value", ""))
            if not lic.lower().startswith(FREE_LICENSES):
                continue
            title = page.get("title", "").lower()
            if re.search(r"(?<!\d)(1[0-8]\d\d|19[0-8]\d)(?!\d)", title) or any(w in title for w in NOT_A_PHOTO_TITLE) \
                    or wrong_capitol(title, query) or has_any_word(re.sub(r"[^a-z]+", " ", title), avoid):
                continue
            yr = re.search(r"(1[89]\d\d|20\d\d)", clean_html(meta.get("DateTimeOriginal", {}).get("value", "")))
            year = int(yr.group(1)) if yr else 0
            if year and year < 2000:
                continue
            seen.add(url)
            artist = clean_html(meta.get("Artist", {}).get("value", ""))[:60] or "Unknown author"
            t = " " + re.sub(r"[^a-z0-9]+", " ", plain(title).lower()) + " "
            about = " ".join([title, clean_html(meta.get("ImageDescription", {}).get("value", ""))[:600],
                              meta.get("Categories", {}).get("value", "").replace("|", " ")])
            hit = 30 if f" {must} " in t else (10 if has_words(t, must) else 0)
            if loose and not hit:
                at = " " + re.sub(r"[^a-z0-9]+", " ", plain(about).lower()) + " "
                ws = [w for w in must.split() if len(w) > 2 or any(c.isdigit() for c in w)]
                n = sum(1 for w in ws if has_words(at, w))
                hit = 8 * n if ws and n >= max(1, (len(ws) + 1) // 2) else 0
            if not hit or any(b in t for b in banned) or looks_ai(about):
                continue                                # the place must be in the file name
            if not place_ok(about, countries):
                continue                                # photo from another country (or not clearly ours)
            if need and not has_any_word(re.sub(r"[^a-z]+", " ", plain(about).lower()), need):
                continue                                # must name the city (e.g. a DC police car, not NYPD)
            score = bonus + hit + (10 if year >= 2015 else 0) + max(0, 12 - rank) - (60 if url in rec else 0) \
                + min(10, info.get("width", 0) / 600)
            cands.append((score, {"url": url, "credit": f"{artist} / Wikimedia Commons ({lic})",
                                  "short": "WIKIMEDIA COMMONS", "about": about[:300]}))
    good = []
    for score, c in sorted(cands, key=lambda x: -x[0])[:8]:   # check the top 8 by eye (used lately = last)
        q = photo_quality(c["url"])
        if q >= 0:
            good.append((score + q, c))
    if not good:
        return None
    good.sort(key=lambda x: -x[0])
    close = [c for sc, c in good[:4] if sc >= good[0][0] - 20]      # one of the best few = variety
    return random.choice(close)


# ---------- Stage 2: the AI LOOKS at every photo before it is used ----------
PHOTO_CHECK = {"left": 0, "stop": False, "ex": set(), "seen": []}

VISION_PROMPT = """You check whether a photo fits a post on a neutral news page. Look at the PHOTO itself.
Headline: {headline}
Story location: {location}
Label: {label}
Main action / thing of the story: {action}
The photo should show: {kind}

Score 0 to 10 how well the photo shows the ACTION or main thing of THIS story:
- 0 = wrong person; or another person is the main subject; or {person_rule}
- 0 = wrong country or wrong city; or a different place that only has the same name
- 0 = a car, food, a beach or holiday snap, an old / black-and-white / archive scan, a text sign, a logo, a map,
      a screenshot, a drawing, painting, illustration, 3D render or AI-generated image, or a close-up of a small object
- 0 = {event_rule}
- 0 = the MOOD is wrong: people who smile, laugh, pose, celebrate or have fun (portrait, fair, party, visit) when the story is
      about death, injury, crime, war, an accident or a disaster
- max 5 = a calm city skyline, street, building or landscape when the story is about an action (strike, attack,
      jets, troops, fire, earthquake, rescue, flood, shooting, protest, election…)
- 6-7 = generic but fitting (e.g. the US Capitol for a Congress story, an airport terminal for a flights story)
- 8-10 = clearly shows the story's action or main thing (fighter jets for a jets scramble, rescuers at a collapsed
         building for a quake, firefighters at a fire, soldiers / damage response for a strike);
         10 = the actual event, person or place of the story
Return ONLY JSON: {{"score": 0-10, "shows": "max 5 words: what the photo shows", "people_visible": number,
"main_person_ok": true/false, "smiling_or_posing": true/false, "problem": "short, or empty"}}"""


def checks_out():
    """No more photo checks for this post (limit reached or the AI is busy): stop searching, use the map."""
    return PHOTO_VISION_CHECK and (PHOTO_CHECK["left"] <= 0 or PHOTO_CHECK["stop"])


def photo_preview(url):
    """A small JPEG (≤640 px) of the photo for the AI to look at."""
    r = HTTP.get(_small(url), headers=WIKI_HEADERS, timeout=25)
    if r.status_code != 200 and _small(url) != url:
        r = HTTP.get(url, headers=WIKI_HEADERS, timeout=40)
    r.raise_for_status()
    im = Image.open(io.BytesIO(r.content)).convert("RGB")
    im.thumbnail((640, 640))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=82)
    return out.getvalue()


SERIOUS_WORDS = HARM_WORDS + ("shot", "gunman", "gunmen", "gunfire", "stabbing", "stabbed", "kill", "kills", "killing", "murder", "death",
                              "deaths", "deadly", "dies", "died", "hospitalized", "injured", "injures", "wounded", "attacks", "strike",
                              "strikes", "war", "outbreak", "hostage", "crush", "missing", "rape", "abuse", "crashes", "fires")


def serious_story(post):
    """News about death, injury, crime, war or a disaster."""
    return str(post.get("label") or "").upper() == "CONFLICT" or has_any_word(plain(str(post.get("headline") or "")).lower(), SERIOUS_WORDS)


def photo_fits(post, url, kind):
    """The AI's verdict on one photo FOR THIS STORY: {"s": score, "w": what it shows, "p": problem}, cached by
    URL + headline (a photo that fits one story can be wrong for another).
    None = could not check (no checks left this post, AI busy, photo didn't download)."""
    cache = PHOTO_MEM.setdefault("checked", {})
    key = f"{url}|{kind}" if kind.startswith("person") else \
        f"{url}|{hashlib.sha1(str(post.get('headline', '')).encode()).hexdigest()[:8]}|2"
    if key in cache:
        return cache[key]
    if PHOTO_CHECK["stop"] or PHOTO_CHECK["left"] <= 0:
        return None
    PHOTO_CHECK["left"] -= 1
    try:
        img = photo_preview(url)
    except Exception as e:
        log("Photo check: preview failed:", e)
        return None
    name = kind.split(":", 1)[1].strip() if kind.startswith("person") else ""
    person_rule = (f"{name} is not clearly the main person (people_visible > 1 and {name} is not the main one)"
                   if name else "the photo is about a person when it should show a place or thing")
    try:
        if kind.startswith("event"):
            event_rule = ("it is NOT clearly this exact event (a different or older event, a generic picture or "
                          "an unrelated scene: give 0-4)")
        elif kind.startswith(("file", "topic")):
            event_rule = ("it is clearly a specific DIFFERENT event that readers would take for this news (a visible "
                          "date or caption, a famous other disaster, victims or bodies). Generic action pictures "
                          "(crews at work, jets flying, soldiers, a fire being fought) are fine: they are labelled "
                          "FILE PHOTO")
        else:
            event_rule = "it shows a different event (damage, crash, fire, protest, victims) that readers could mistake for this news"
        a = gemini_json(VISION_PROMPT.format(headline=post.get("headline", ""), location=post.get("location") or "?",
                                             label=post.get("label") or "", kind=kind, person_rule=person_rule,
                                             action=post.get("action_subject") or post.get("event_query") or "?",
                                             event_rule=event_rule),
                        temperature=0.1, image=img, check=lambda d: "score" in d)
    except Exception as e:
        log("Photo check failed:", e)
        if "429" in str(e) or "No Gemini" in str(e):
            PHOTO_CHECK["stop"] = True               # AI busy: don't keep asking for this post
        return None
    try:
        score = max(0, min(10, int(round(float(a.get("score"))))))
    except (TypeError, ValueError):
        return None
    if name and a.get("main_person_ok") is False:
        score = 0
    if not name and a.get("smiling_or_posing") is True and serious_story(post):
        score = 0                                    # smiling people next to news of a shooting: never
    res = {"s": score, "w": str(a.get("shows") or "")[:40], "p": str(a.get("problem") or "")[:80]}
    cache[key] = res
    while len(cache) > 500:                          # keep the last 500
        cache.pop(next(iter(cache)))
    return res


def vet(post, p, kind, min_score=None):
    """p if the AI says the photo fits the story (score ≥ min_score, default PHOTO_MIN_SCORE), else None (and never offered again
    for this post). A photo that could not be checked: people photos are kept (Wikipedia portraits are nearly
    always right), other photos are not used — the news map is better than a wrong photo."""
    if p and looks_ai(p.get("about", "")):           # never an AI-made picture, whichever step found it
        return None
    if not p or not PHOTO_VISION_CHECK:
        return p
    r = photo_fits(post, p["url"], kind)
    PHOTO_CHECK["ex"].add(p["url"])                  # don't offer the same photo twice for this post
    if r is None:
        if kind.startswith("person"):
            p["score"] = None
            return p
        PHOTO_CHECK["seen"].append(f"? unchecked ({kind})")
        return None
    if r["s"] >= (PHOTO_MIN_SCORE if min_score is None else min_score):
        p["score"], p["shows"] = r["s"], r["w"]
        return p
    log(f"Photo rejected {r['s']}/10 ({kind}): shows {r['w']!r}", f"· {r['p']}" if r["p"] else "", "|", p["url"][-80:])
    PHOTO_CHECK["seen"].append(f"✗ {r['s']}/10 {r['w']}")
    return None


def photo_score_line(bg):
    """'📷 9/10 Kyiv city' for the draft message."""
    if not bg:
        return ""
    t = bg.get("type")
    if t == "map":
        return "📷 news map (no fitting photo)"
    if t in ("brand", "incident"):
        return "📷 no fitting photo (brand design)"
    ps = [x for x in bg.get("photos", []) + ([bg["inset"]] if bg.get("inset") else []) if x]
    scored = [x for x in ps if x.get("score") is not None]
    if not scored:
        return "📷 photo not checked" if PHOTO_VISION_CHECK else ""
    low = min(scored, key=lambda x: x["score"])
    kind = " · official event photo" if bg.get("event_photo") else " · FILE PHOTO" if bg.get("file_photo") else ""
    return f"📷 {low['score']}/10 {low.get('shows', '')}".strip() + kind


def person_names_in_headline(post):
    headline = re.sub(r"[^a-z0-9 ]", " ", str(post.get("headline", "")).lower())
    words = set(headline.split())
    skip = {"the", "of", "and", "de", "von", "van", "bin", "al", "ii", "iii", "iv", "xiv", "jr", "sr",
            "pope", "king", "queen", "prince", "president", "minister", "prime", "general"}
    people = []
    for p in post.get("people") or []:
        if not isinstance(p, str) or not p.strip():
            continue
        tokens = [t for t in re.sub(r"[^a-z0-9 ]", " ", p.lower()).split() if len(t) > 2 and t not in skip]
        if any(t in words for t in tokens):            # only people named in the headline
            people.append(p.strip())
    return people[:3]


def choose_background(post, exclude=(), prefer_scene=False):
    """Pick a background and remember its photos so the next posts use different ones."""
    bg = _choose_background(post, exclude, prefer_scene)
    for p in bg.get("photos", []) + ([bg["inset"]] if bg.get("inset") else []):
        p.pop("about", None)
    remember_photos(bg_urls(bg))
    return bg


def photo_ideas(post):
    """Different photo ideas for this story, in a fresh random order (ideas used lately go last)."""
    text = " " + plain(" ".join(str(post.get(k) or "") for k in ("headline", "image_query", "label"))).lower() + " "
    ideas = [str(q).strip() for q in (post.get("image_queries") or []) if str(q).strip()]
    for words, extra in TOPIC_PHOTO_IDEAS.items():
        if any(re.search(r"(?<![a-z])" + re.escape(w), text) for w in words):
            ideas += extra
    first = str(post.get("image_query") or "").strip()
    ideas = list(dict.fromkeys([first] + ideas if first else ideas))   # no doubles
    random.shuffle(ideas)
    recent = PHOTO_MEM.get("recent_ideas", [])
    return sorted(ideas, key=lambda q: q.lower() in recent)   # fresh ideas first


def person_photo_checked(post, name, exclude):
    """A photo of this person that the AI agrees shows them (up to 3 tries from their pool)."""
    for _ in range(3):
        p = wiki_person_photo(name, exclude)
        if not p:
            return None
        p = vet(post, p, f"person: {name}")
        if p:
            return p
    return None


def _choose_background(post, exclude=(), prefer_scene=False):
    """The image must show the ACTION / main thing of the story. Order:
    1) a real photo of this event from an official source  2) an action FILE PHOTO (tagged "FILE PHOTO")
    3) the people in the headline → a place/scene photo → the news map → the brand design.
    Every photo is looked at by the AI first (vet). prefer_scene=True (🔄 Other photo): a scene before people."""
    OV["calls"] = 0
    exclude = set(exclude)
    PHOTO_CHECK.update(left=PHOTO_CHECKS_PER_POST, stop=False, ex=exclude, seen=[])
    names = person_names_in_headline(post)

    def with_inset(bg):
        if len(names) == 1 and not checks_out():          # the one person of the story in a small circle
            face = person_photo_checked(post, names[0], exclude)
            if face:
                bg["inset"] = face
        return bg

    real = official_event_photo(post, exclude)                                    # 1) this event, official source
    if real:
        PHOTO_MEM["recent_ideas"] = (PHOTO_MEM.get("recent_ideas", []) + [str(post.get("event_query")).lower()])[-12:]
        return with_inset({"type": "photo", "photos": [real], "event_photo": True})

    act = None if checks_out() else action_photo(post, exclude)                   # 2) action file photo
    if act:
        return with_inset({"type": "photo", "photos": [act], "file_photo": True})

    found = [x for x in (person_photo_checked(post, p, exclude) for p in names) if x]   # 3) people …
    incident = post.get("image_style") == "incident"
    scene = None
    if not incident and (prefer_scene or post.get("image_style") == "scene" or not found) and not checks_out():
        tries = photo_ideas(post)[:4]
        tries += [str(post.get(k) or "").strip() for k in ("image_query", "location")]
        countries = story_countries(post)
        for q in dict.fromkeys(tries):
            if q:
                for src in (flickr_photo, openverse_photo, pexels_photo, pixabay_photo, wiki_search_photo):
                    scene = vet(post, src(q, exclude, countries), f"scene: {q}", min_score=PLACE_MIN_SCORE)
                    if scene or checks_out():
                        break
            if scene:
                PHOTO_MEM["recent_ideas"] = (PHOTO_MEM.get("recent_ideas", []) + [q.lower()])[-12:]
                break
            if checks_out():
                break

    if found and scene and len(found) == 1:
        return {"type": "photo", "photos": [scene], "inset": found[0]}
    if found and not (prefer_scene and scene):
        return {"type": "people", "photos": found}
    if scene:
        return {"type": "photo", "photos": [scene]}
    place = place_photo(post, exclude) if (not incident or INCIDENT_PLACE_PHOTO) else None   # … place → map
    if place:
        return {"type": "photo", "photos": [place]}
    m = map_card(post)
    if m:
        return m
    if incident:
        return {"type": "incident", "photos": [], "location": str(post.get("location") or "")[:40]}
    return {"type": "brand", "photos": []}


def bg_urls(bg):
    return [p["url"] for p in bg.get("photos", []) + ([bg["inset"]] if bg.get("inset") else []) if p.get("url")]


def load_photo(p):
    if p.get("tg_file_id"):
        data = tg_download(p["tg_file_id"])
    elif p.get("path"):
        data = open(p["path"], "rb").read()
    else:
        data, err = None, None
        # the full size first; Wikimedia sometimes refuses big sizes when busy → its smaller standard sizes
        for url in dict.fromkeys([p["url"], _small(p["url"], 1280), _small(p["url"], 960)]):
            try:
                r = HTTP.get(url, headers=WIKI_HEADERS, timeout=60)
                r.raise_for_status()
                data = r.content
                break
            except Exception as e:
                err = e
        if data is None:
            raise err
    return Image.open(io.BytesIO(data)).convert("RGB")


# ---------- drawing ----------

def cover(img, w, h, anchor_y=0.4):
    """Resize + crop to fill w×h. anchor_y=0.1 keeps the top (faces), 0.5 = centre."""
    s = max(w / img.width, h / img.height)
    img = img.resize((int(img.width * s) + 1, int(img.height * s) + 1), Image.LANCZOS)
    left = (img.width - w) // 2
    top = int((img.height - h) * anchor_y)
    return img.crop((left, top, left + w, top + h))


def branded_background():
    """Black/charcoal background with a faint globe — used when there is no photo."""
    bg = Image.new("RGB", (W, H), BLACK)
    d = ImageDraw.Draw(bg)
    for y in range(H):
        k = y / H
        d.line([(0, y), (W, y)], fill=tuple(int(CHARCOAL[i] * (1 - k) + BLACK[i] * k) for i in range(3)))
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    g = ImageDraw.Draw(layer)
    cx, cy, r = W // 2 + 160, 520, 480
    line = (255, 255, 255, 26)
    g.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(255, 255, 255, 50), width=3)
    for lon in range(15, 90, 15):
        hw = r * math.cos(math.radians(lon))
        g.ellipse([cx - hw, cy - r, cx + hw, cy + r], outline=line, width=2)
    g.line([(cx, cy - r), (cx, cy + r)], fill=line, width=2)
    for lat in range(-75, 90, 15):
        y = cy + r * math.sin(math.radians(lat))
        hw = r * math.cos(math.radians(lat))
        g.line([(cx - hw, y), (cx + hw, y)], fill=line, width=2)
    rnd = random.Random(7)
    for _ in range(40):
        a, rr = rnd.uniform(0, 6.28), r * math.sqrt(rnd.uniform(0, 1))
        x, y = cx + rr * math.cos(a), cy + rr * math.sin(a)
        g.ellipse([x - 3, y - 3, x + 3, y + 3], fill=(255, 255, 255, 60))
    g.ellipse([cx - 128, cy - 68, cx - 112, cy - 52], fill=RED + (240,))
    bg.paste(layer, (0, 0), layer.filter(ImageFilter.GaussianBlur(0.6)))
    return bg


def wrap(draw, text, f, max_w):
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if draw.textlength(t, font=f) <= max_w:
            cur = t
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def spaced(draw, xy, text, f, fill, spacing):
    x, y = xy
    for ch in text:
        draw.text((x, y), ch, font=f, fill=fill)
        x += draw.textlength(ch, font=f) + spacing
    return x


def spaced_width(draw, text, f, spacing):
    return sum(draw.textlength(ch, font=f) + spacing for ch in text) - spacing


def vertical_fade(alpha_top, alpha_bottom, y0, y1):
    """Grayscale mask: transparent above y0, ramps to alpha_bottom at y1."""
    col = Image.new("L", (1, H), 0)
    for y in range(H):
        if y < y0:
            a = alpha_top
        elif y >= y1:
            a = alpha_bottom
        else:
            k = (y - y0) / (y1 - y0)
            a = int(alpha_top + (alpha_bottom - alpha_top) * (k ** 0.85))
        col.putpixel((0, y), a)
    return col.resize((W, H))


def people_strips(imgs):
    """2 or 3 portraits side by side, blended softly into each other (no lines)."""
    n = len(imgs)
    ph = int(H * 0.8)
    feather = 70
    step = W / n
    base = Image.new("RGB", (W, H), BLACK)
    for i, im in enumerate(imgs):
        x0 = int(round(i * step)) - (feather // 2 if i > 0 else 0)
        x1 = int(round((i + 1) * step)) + (feather // 2 if i < n - 1 else 0)
        sw = x1 - x0
        strip = cover(im, sw, ph, 0.06)
        mask = Image.new("L", (sw, 1), 255)
        for x in range(sw):
            a = 255
            if i > 0 and x < feather:
                a = int(255 * x / feather)
            if i < n - 1 and x > sw - feather:
                a = min(a, int(255 * (sw - x) / feather))
            mask.putpixel((x, 0), a)
        base.paste(strip, (x0, 0), mask.resize((sw, ph)))
    return base


def render_image(headline, label, sources, bg, hide_headline=False, layout=None, date=None):
    """The 1080x1350 post image. hide_headline=True leaves the headline out (for the Reel typing effect);
    layout (a dict) is filled with where the headline goes: lines, font size, x, y, line height."""
    imgs = []
    bg.pop("_failed", None)
    for p in bg.get("photos", []):
        try:
            imgs.append(load_photo(p))
        except Exception as e:
            log("Photo load failed:", e)
            bg.setdefault("_failed", []).append(p.get("url") or "")
    bg["_loaded"] = len(imgs)        # send_draft checks this: a found photo that won't download → pick another

    black = Image.new("RGB", (W, H), BLACK)
    if bg.get("type") == "people" and len(imgs) >= 2:
        base = people_strips(imgs[:3])
    elif imgs:
        anchor = 0.08 if bg.get("type") == "people" else 0.45
        base = cover(imgs[0], W, int(H * 0.8) if bg.get("type") == "people" else H, anchor)
        if base.height < H:
            full = Image.new("RGB", (W, H), BLACK)
            full.paste(base, (0, 0))
            base = full
    elif bg.get("type") == "map":
        base = map_background(bg)
    else:
        base = branded_background()

    if imgs:
        base = Image.blend(base, black, 0.10)
        # darken the top so the logo is always readable
        top = Image.new("L", (1, H), 0)
        for y in range(300):
            top.putpixel((0, y), int(200 * (1 - y / 300) ** 1.3))
        base.paste(black, (0, 0), top.resize((W, H)))

    # dark fade at the bottom for the text
    base.paste(black, (0, 0), vertical_fade(0, 250, int(H * 0.40), int(H * 0.78)))

    d = ImageDraw.Draw(base)

    M = 64
    max_w = W - 2 * M

    # --- logo ---
    if os.path.exists(LOGO_FILE):
        logo = Image.open(LOGO_FILE).convert("RGBA")
        lw = 330
        logo = logo.resize((lw, int(logo.height * lw / logo.width)), Image.LANCZOS)
        base.paste(logo, (M, 64), logo)
    else:
        d.text((M, 60), "7 Seas", font=font("Poppins-SemiBold.ttf", 56), fill=WHITE)
        d.text((M + 200, 60), "News", font=font("Poppins-SemiBold.ttf", 56), fill=RED)

    # --- "FILE PHOTO" tag (top right, level with the logo): the photo is not from this exact event ---
    if bg.get("file_photo") and imgs:
        tf = font("Poppins-SemiBold.ttf", 22)
        tw = spaced_width(d, "FILE PHOTO", tf, 3)
        x1, y0 = W - M, 82
        x0, y1 = x1 - tw - 44, y0 + 44
        box = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        ImageDraw.Draw(box).rounded_rectangle([x0, y0, x1, y1], radius=6, fill=(0, 0, 0, 150))
        base.paste(box, (0, 0), box)
        d = ImageDraw.Draw(base)
        d.rectangle([x0, y0, x0 + 6, y1], fill=RED)
        spaced(d, (x0 + 24, y0 + 9), "FILE PHOTO", tf, WHITE, 3)

    # --- headline (auto size) ---
    size = 80
    while size > 46:
        hf = font("Poppins-Bold.ttf", size)
        lines = wrap(d, headline, hf, max_w)
        if len(lines) <= 4:
            break
        size -= 4
    line_h = int(size * 1.2)
    footer_top = H - 112
    y = footer_top - 40 - line_h * len(lines)

    # --- incident: pin on the globe + location tag ---
    if bg.get("type") in ("incident", "map"):
        if bg.get("type") == "incident":
            px, py = W // 2 + 160 - 120, 520 - 60
            for rr, a in ((150, 40), (105, 70), (62, 110)):
                ring = Image.new("RGBA", (W, H), (0, 0, 0, 0))
                ImageDraw.Draw(ring).ellipse([px - rr, py - rr, px + rr, py + rr], outline=RED + (a,), width=5)
                base.paste(ring, (0, 0), ring)
            d.ellipse([px - 24, py - 24, px + 24, py + 24], fill=RED)
            d.ellipse([px - 9, py - 9, px + 9, py + 9], fill=WHITE)
        loc = (bg.get("location") or "").upper()
        if loc:
            tf = font("Poppins-SemiBold.ttf", 30)
            ty = y - 70 - 62
            d.ellipse([M, ty + 6, M + 26, ty + 32], fill=RED)
            d.polygon([(M + 3, ty + 24), (M + 23, ty + 24), (M + 13, ty + 44)], fill=RED)
            d.ellipse([M + 8, ty + 14, M + 18, ty + 24], fill=WHITE)
            spaced(d, (M + 40, ty), loc, tf, WHITE, 2)

    # --- main person in a circle (scene photos) ---
    if bg.get("inset"):
        try:
            face = cover(load_photo(bg["inset"]), 300, 300, 0.12)
            r = 300
            mask = Image.new("L", (r * 4, r * 4), 0)
            ImageDraw.Draw(mask).ellipse([0, 0, r * 4 - 1, r * 4 - 1], fill=255)
            mask = mask.resize((r, r), Image.LANCZOS)
            cx, cy = W - M - r, y - 70 - 30 - r
            d.ellipse([cx - 14, cy - 14, cx + r + 14, cy + r + 14], fill=RED)
            d.ellipse([cx - 6, cy - 6, cx + r + 6, cy + r + 6], fill=WHITE)
            base.paste(face, (cx, cy), mask)
        except Exception as e:
            log("Inset photo failed:", e)

    # --- label ---
    lf = font("Poppins-SemiBold.ttf", 24)
    lwid = spaced_width(d, label, lf, 3)
    d.rectangle([M, y - 70, M + lwid + 36, y - 22], fill=RED)
    spaced(d, (M + 18, y - 66), label, lf, WHITE, 3)

    if layout is not None:
        layout.update(lines=lines, size=size, x=M, y=y, line_h=line_h)
    for ln in lines:
        if not hide_headline:
            d.text((M + 2, y + 3), ln, font=hf, fill=(0, 0, 0))
            d.text((M, y), ln, font=hf, fill=WHITE)
        y += line_h

    # --- footer ---
    d.rectangle([M, footer_top, W - M, footer_top + 3], fill=RED)
    sf = font("Poppins-Medium.ttf", 22)
    src = ("SOURCES: " + " · ".join(s.upper() for s in sources[:3])) if sources else ""
    while d.textlength(src, font=sf) > max_w - 230 and " · " in src:
        src = src.rsplit(" · ", 1)[0]
    has_credit = imgs and any(needs_credit(p) for p in bg.get("photos", []) +
                              ([bg["inset"]] if bg.get("inset") else []))
    ty = footer_top + (20 if has_credit else 30)
    d.text((M, ty), src, font=sf, fill=SOFT)
    d.text((W - M, ty), (date or ny_now()).strftime("%b %d, %Y").upper(), font=sf, fill=SOFT, anchor="ra")  # US date
    if has_credit:
        cf = font("Poppins-Medium.ttf", 17)
        credit = "PHOTO: " + " · ".join(re.sub(r"\s*/\s*Wikimedia Commons", " / WIKIMEDIA", p["credit"]).upper()
                                       for p in bg.get("photos", []) + ([bg["inset"]] if bg.get("inset") else [])
                                       if needs_credit(p))
        while d.textlength(credit, font=cf) > max_w and len(credit) > 20:
            credit = credit[:-4] + "…"
        d.text((M, ty + 36), credit, font=cf, fill=(150, 150, 156))

    out = io.BytesIO()
    base.save(out, "JPEG", quality=92, optimize=True)
    return out.getvalue()


# =============================================================================
# 6) DRAFT → TELEGRAM
# =============================================================================

def needs_credit(p):
    """Creative Commons 'BY' licences require naming the photographer; public domain/CC0 don't."""
    c = (p.get("credit") or "").lower()
    return "cc by" in c or "cc-by" in c


GENERIC_HOOK_WORDS = ["thoughts", "let us know", "comment below", "in the comments", "share this",
                      "tag a friend", "like if", "share if", "what do you think"]


def clean_hook(post):
    """The comment question, or "" when we should not ask one (see ASK_QUESTION in settings)."""
    hook = str(post.get("hook") or "").replace("👇", "").replace("💬", "").strip()
    if ASK_QUESTION == "never" or not hook:
        return ""
    if ASK_QUESTION == "sometimes" and (
            post.get("image_style") == "incident" or post.get("breaking")
            or any(w in hook.lower() for w in GENERIC_HOOK_WORDS)):
        return ""
    return hook


def build_caption(d):
    tags = " ".join("#" + re.sub(r"[^A-Za-z0-9_]", "", t) for t in d.get("hashtags", [])[:3]
                    if re.sub(r"[^A-Za-z0-9_]", "", t))
    head = f"🚨 BREAKING: {d['headline']}" if d.get("breaking") else d["headline"]
    lines = [head] + (["", d["summary"]] if d.get("summary") else [])
    if d.get("breaking") and d.get("key_points"):
        lines += ["", "What we know so far:"] + [f"• {k}" for k in d["key_points"][:3]]
    if d.get("hook") and ASK_QUESTION != "never":
        lines += ["", "💬 " + d["hook"]]
    # sources + photo credit are printed small on the image itself
    if SHOW_READ_MORE_LINK and d.get("link"):
        lines += ["", "🔗 Source in the comments 👇" if LINK_IN_FIRST_COMMENT else f"📖 Read more: {d['link']}"]
    lines = with_follow_line(lines)
    lines += ["", f"{tags} {BRAND_HASHTAG}".strip()]
    return "\n".join(lines)


def with_follow_line(lines):
    """Add FOLLOW_LINE (settings) before the hashtags, unless the text already has a follow line."""
    text = "\n".join(lines).lower()
    if FOLLOW_LINE and FOLLOW_LINE.lower() not in text and "follow 7 seas" not in text:
        lines = lines + ["", FOLLOW_LINE]
    return lines


def send_draft(state, d):
    """Make the image, send it to Telegram with buttons, remember it."""
    label = "BREAKING NEWS" if d.get("breaking") else d["label"]
    img = render_image(d["headline"], label, d["sources"], d["bg"])
    failed = d["bg"].get("_failed")
    if d["bg"].get("photos") and not d["bg"].get("_loaded") and d.get("img_post") and not d.get("manual"):
        # the photo was found but would not download → don't fall back to the plain globe: pick another
        # photo, else the news map
        log("Photo would not download, choosing another:", failed)
        bg = choose_background(d["img_post"], exclude=tuple(failed or ()))
        img2 = render_image(d["headline"], label, d["sources"], bg)
        if bg.get("photos") and not bg.get("_loaded"):
            bg = map_card(d["img_post"]) or {"type": "brand", "photos": []}
            img2 = render_image(d["headline"], label, d["sources"], bg)
        d["bg"], img = bg, img2
    for k in ("_loaded", "_failed"):
        d["bg"].pop(k, None)
    d["caption"] = build_caption(d)
    links = "\n".join(f'• <a href="{html.escape(u)}">{html.escape(s)}</a>' for s, u in d["links"][:4])
    nt = news_time_text(d)
    if d.get("breaking"):
        nt = "🚨 <b>BREAKING</b>" + (f"\n{nt}" if nt else "")
    dup = find_duplicate(state, d, loose=True)
    if dup:
        nt = (f"⚠️ <b>Similar to a post you already {'published' if dup['status'] == 'posted' else 'queued'}:</b> "
              f"“{html.escape(dup['headline'])}”" + (f"\n{nt}" if nt else ""))
    d["photo_line"] = photo_score_line(d["bg"])
    preview = (f"<b>{html.escape(d['headline'])}</b>\n"
               + (f"{nt}\n" if nt else "")
               + (f"<i>{html.escape(d['photo_line'])}</i>\n" if d["photo_line"] else "") + "\n"
               f"{html.escape(d['summary'])}\n"
               + ("".join(f"• {html.escape(k)}\n" for k in d.get("key_points", [])) if d.get("breaking") else "")
               + (f"💬 {html.escape(d['hook'])}\n" if d.get("hook") else "")
               + "\n"
               + ("✍️ <i>Your post" + (f" · from {html.escape(', '.join(d['sources']))} (single source, please double-check)"
                                       if d.get("sources") else "") + "</i>\n\n"
                  if d.get("manual") else
                  f"<i>Confirmed by: {html.escape(', '.join(d['sources']))}</i>\n{links}\n\n")
               +
               "✏️ <i>Reply with a photo to change the image, or with text to change the headline.</i>")
    quiet = will_auto_post(state, d)   # posts by itself → no phone ping (it leaves the chat once it is live)
    j = tg("sendPhoto", chat_id=TG_CHAT, caption=preview, parse_mode="HTML",
           files={"photo": ("post.jpg", img, "image/jpeg")},
           reply_markup=draft_buttons(d["id"], d), **({"disable_notification": "true"} if quiet else {}))
    if not j.get("ok"):
        return False
    res = j["result"]
    d["status"] = "pending"
    d["tg_message_id"] = res["message_id"]
    d["tg_file_id"] = res["photo"][-1]["file_id"]
    d.setdefault("created_at", now_utc().isoformat())
    state["drafts"][d["id"]] = d
    return True


# =============================================================================
# DAILY ROUNDUP (Stage 3/4): plan → your OK in Telegram → videos (roundup.yml) → reminders
# This part runs inside the normal bot (it owns Telegram and state.json). The videos are made by
# bot/roundup.py in its own job (.github/workflows/roundup.yml), which writes only state/roundup.json.
# =============================================================================

ROUNDUP_FILE = os.path.join(ROOT, "state", "roundup.json")
LONG_FILE = os.path.join(os.path.dirname(ROUNDUP_FILE), "longvideo.json")      # written only by bot/longvideo.py
ROUNDUP_DISPATCH_FILE = os.environ.get("ROUNDUP_DISPATCH_FILE", "/tmp/7seas_roundup_dispatch.json")


def load_roundup_file():
    try:
        with open(ROUNDUP_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def roundup_day_posts(state, day):
    """Posts published on New York day `day` (a date), in posting order."""
    return sorted([d for d in state["drafts"].values()
                   if d.get("status") == "posted" and d.get("posted_at") and ny_day(d["posted_at"]) == day],
                  key=lambda d: d["posted_at"])


def roundup_times(day, shift=timedelta(0)):
    """Posting times (UTC datetimes) on the morning after `day`, New York time."""
    tz = ZoneInfo(SLOT_TIMEZONE)
    nxt = day + timedelta(days=1)
    out = []
    for t in ROUNDUP_TIMES_NY:
        h, m = (int(x) for x in t.split(":"))
        out.append(datetime(nxt.year, nxt.month, nxt.day, h, m, tzinfo=tz).astimezone(timezone.utc) + shift)
    return out


ROUNDUP_PROMPT = """You plan the daily video roundup of "7 Seas News", a neutral news page (US first, then the world).
These are the {count} posts published on {weekday}, {date} (number. [label] headline):

{posts}

Stories already used in yesterday's roundup (drop them unless there is clearly new news in the headline):
{yesterday}

Make a plan of exactly 3 parts with these FIXED names, always in this order (never rename them, never add others):
  part 1 = "{p1}": wars, attacks, military action, security threats, tensions between countries. On a day with
           no war stories, put the biggest conflict/security stories here (it may have fewer stories then).
  part 2 = "{p2}": US politics, elections, Congress, courts and other US news (not war/conflict).
  part 3 = "{p3}": all other world news.
You only choose which stories go in each part, their order, and the texts below.
Rules:
- Drop duplicates (the same story posted twice: keep the most complete headline), minor or filler items
  (polls, "X discusses", media about media, gossip) and stories from yesterday's roundup.
- 6 to {max_part} stories in parts 2 and 3 (part 1 may have fewer), {min_total} to {max_total} in total
  (if there are fewer good posts, use all good ones).
- Inside a part: the most important story first.
- "hook": 2 very short sentences, EACH max 30 characters (each sentence must fit ONE line on the cover), with
  ONLY facts from the headlines of that part. No opinions. Example: "Iran targets US base in Bahrain. Houthis advance."
- "title": max 60 characters, plain facts of the biggest 1-2 stories of the part. Never "today" or "today's".
- "question": one short neutral question about the part's top story, for comments. "" if it is about deaths or a tragedy.
- "hashtags": 2 lowercase topic hashtags for the part, e.g. ["#ukraine", "#congress"].
- "tags": 6 lowercase YouTube search tags (words, no #), e.g. ["ukraine war", "us news"].
Return ONLY JSON: {{"parts": [{{"part": 1, "stories": [numbers], "hook": "...", "title": "...",
"question": "...", "hashtags": [...], "tags": [...]}}, ... parts 1, 2, 3], "dropped": [{{"n": number, "why": "max 6 words"}}]}}
{change}"""


def roundup_fallback_plan(posts):
    """No AI answer: group by label (conflict → US → world), hooks from the first headlines."""
    groups = [[], [], []]
    for n, d in enumerate(posts, 1):
        lab = d.get("label", "")
        groups[0 if lab == "CONFLICT" else 1 if lab in ("US POLITICS", "ELECTIONS") else 2].append(n)
    parts = []
    for i, g in enumerate(groups):
        g = g[:ROUNDUP_MAX_PER_PART]
        heads = [posts[n - 1]["headline"] for n in g[:2]]
        parts.append({"part": i + 1, "stories": g, "hook": ". ".join(heads)[:95],
                      "title": heads[0][:60] if heads else ROUNDUP_PART_NAMES[i].title(), "question": "",
                      "hashtags": [], "tags": []})
    return {"parts": parts, "dropped": []}


def roundup_clean_plan(raw, posts):
    """Check the AI's plan: FIXED names (ROUNDUP_PART_NAMES, by "part" number or position), valid story numbers,
    each story once, limits, lowercase tags. Fewer than ROUNDUP_MIN_CONFLICT_STORIES in part 1 → 2 parts
    (US NEWS + WORLD NEWS; the conflict stories join the US part if they are about the US, else the world part)."""
    slots = [None, None, None]
    for i, p in enumerate((raw.get("parts") or [])[:3]):
        if not isinstance(p, dict):
            continue
        try:
            k = int(p.get("part")) - 1
        except (TypeError, ValueError):
            k = i
        if not 0 <= k <= 2 or slots[k] is not None:
            k = next((j for j in range(3) if slots[j] is None), None)
        if k is not None:
            slots[k] = p
    used, parts = set(), []
    for i, p in enumerate(slots):
        p = p or {}
        nums = []
        for n in p.get("stories") or []:
            try:
                n = int(n)
            except (TypeError, ValueError):
                continue
            if 1 <= n <= len(posts) and n not in used:
                used.add(n)
                nums.append(n)
        tags = lambda xs, hash_: [("#" if hash_ else "") + re.sub(r"[^a-z0-9 ]" if not hash_ else r"[^a-z0-9]", "",
                                                                   str(x).lower().lstrip("#")).strip() for x in xs or []]
        parts.append({
            "name": ROUNDUP_PART_NAMES[i],              # fixed: the AI never renames a part
            "tag": ROUNDUP_PART_HASHTAGS[i],
            "stories": nums,
            "hook": str(p.get("hook") or "").strip()[:140],
            "title": re.sub(r"(?i)\btoday'?s?\b", "", str(p.get("title") or "")).strip(" :-")[:70],
            "question": str(p.get("question") or "").strip()[:150],
            "hashtags": [t for t in tags(p.get("hashtags"), True) if len(t) > 1][:4],
            "tags": [t for t in tags(p.get("tags"), False) if t][:8],
        })
    if len(parts[0]["stories"]) < ROUNDUP_MIN_CONFLICT_STORIES:      # too little war/conflict news → 2 parts
        for n in parts[0]["stories"]:
            us = "United States" in countries_in(posts[n - 1]["headline"])
            parts[1 if us else 2]["stories"].append(n)
        parts = parts[1:]
    for p in parts:
        p["stories"] = p["stories"][:ROUNDUP_MAX_PER_PART]
        p["of"] = len(parts)
    if any(len(p["stories"]) < 2 for p in parts):
        raise ValueError("plan needs parts with stories")
    dropped = [x for x in raw.get("dropped") or [] if isinstance(x, dict)]
    return {"parts": parts, "dropped": dropped[:40]}


def roundup_hook_ok(hook):
    """The cover rule (roundup_design.split_hook): 2 short sentences, each fits one line, never wrapped/shrunk."""
    import roundup_design as RD
    font("Poppins-SemiBold.ttf", 10)                  # makes sure the font file is there
    RD.set_font_dir(FONT_DIR)
    try:
        RD.split_hook(hook)
        return bool(hook.strip())
    except ValueError:
        return False


def roundup_safe_hook(hook):
    """Last resort without the AI: the hook if it fits, else only its first sentence (words dropped from the
    end only if even that is too long)."""
    hook = re.sub(r"\s+", " ", str(hook or "")).strip()
    if roundup_hook_ok(hook):
        return hook
    sents = [x.strip() for x in re.split(r"(?<=[.!?])\s+", hook) if x.strip()]
    for x in sents[:2]:                              # the first sentence, else the second one, if it fits
        x = x if x[-1] in ".!?" else x + "."
        if roundup_hook_ok(x):
            return x
    first = sents[0] if sents else ""
    words = first.rstrip(".!?").split()
    small = {"and", "or", "but", "the", "a", "an", "of", "in", "on", "at", "to", "for", "with", "by", "from", "its"}
    while words and (not roundup_hook_ok(" ".join(words) + ".") or words[-1].lower().strip(",") in small):
        words.pop()
    cut = [k for k, w in enumerate(words) if w.lower().strip(",") in small and k >= len(words) - 3 and k >= 2]
    if cut and len(words) < len(first.rstrip(".!?").split()):     # shortened: end before "and oil" etc.
        words = words[:cut[0]]
    return " ".join(words).rstrip(",") + "." if words else ""


def roundup_fit_hooks(plan, heads=None):
    """Every part's hook must pass the cover rule. Too long → ask Gemini ONCE for shorter hooks;
    still too long → only the first sentence."""
    bad = [i for i, p in enumerate(plan.get("parts") or []) if not roundup_hook_ok(p.get("hook") or "")]
    if not bad:
        return plan
    asks = []
    for i in bad:
        p = plan["parts"][i]
        hl = "; ".join((heads or [])[n - 1][:90] for n in p.get("stories", [])[:4] if heads and n - 1 < len(heads))
        asks.append(f'{i + 1}. old hook: "{p.get("hook", "")}"' + (f" — top headlines: {hl}" if hl else ""))
    prompt = ("Rewrite these video cover hooks of a neutral news page. Each hook = 2 very short sentences, EACH "
              "sentence max 30 characters, only facts, no opinions. Example: \"FAA ground stop. SpaceX catches "
              "Starship.\"\n" + "\n".join(asks) + '\nReturn ONLY JSON: {"hooks": {"<number>": "<hook>", ...}}')
    new = {}
    try:
        new = gemini_json(prompt, temperature=0.3, check=lambda d: isinstance(d.get("hooks"), dict)).get("hooks") or {}
    except Exception as e:
        log("Roundup hooks: AI failed:", e)
    for i in bad:
        p = plan["parts"][i]
        h = str(new.get(str(i + 1)) or "").strip()
        p["hook"] = h if roundup_hook_ok(h) else roundup_safe_hook(h or p.get("hook") or "")
    return plan


def roundup_make_plan(state, day, change="", old=None):
    posts = roundup_day_posts(state, day)
    prev = state.get("roundup", {}).get((day - timedelta(days=1)).isoformat(), {})
    prev_heads = prev.get("headlines") or []
    lines = "\n".join(f"{n}. [{d.get('label', '')}] {d['headline']}" for n, d in enumerate(posts, 1))
    ch = ""
    if change:
        ch = (f"\nThe owner already saw this plan:\n{json.dumps(old, ensure_ascii=False)}\n"
              f"The owner asks for this change: \"{change}\"\nMake the change, keep the rest the same, same JSON format.")
    prompt = ROUNDUP_PROMPT.format(count=len(posts), weekday=f"{day:%A}", date=f"{day:%B} {day.day}, {day.year}",
                                   posts=lines, yesterday="\n".join(f"- {h}" for h in prev_heads[:40]) or "(none)",
                                   p1=ROUNDUP_PART_NAMES[0], p2=ROUNDUP_PART_NAMES[1], p3=ROUNDUP_PART_NAMES[2],
                                   max_part=ROUNDUP_MAX_PER_PART, min_total=min(25, len(posts)),
                                   max_total=35, change=ch)
    try:
        plan = roundup_clean_plan(gemini_json(prompt, temperature=0.3, check=lambda d: d.get("parts")), posts)
    except Exception as e:
        log("Roundup plan: AI failed, using the simple plan:", e)
        if change:
            raise
        plan = roundup_clean_plan(roundup_fallback_plan(posts), posts)
    plan["ids"] = [d["id"] for d in posts]          # story number n = ids[n-1]
    return roundup_fit_hooks(plan, [d["headline"] for d in posts])


def roundup_plan_text(day, info):
    plan = info["plan"]
    posts = {d_id: n for n, d_id in enumerate(plan["ids"], 1)}
    times = roundup_times(day)
    head = "🧪 <b>TEST roundup</b> (no uploads)" if info.get("test") else "🎬 <b>Daily roundup</b>"
    total = sum(len(p["stories"]) for p in plan["parts"])
    out = [f"{head} · {day:%A}, {day:%b} {day.day} (New York) · {total} stories",
           f"Posts on {ny_date_text(times[0])} (New York date)", ""]
    for i, p in enumerate(plan["parts"], 1):
        at = f" · {both_times(times[i - 1])}" if i <= len(times) else ""
        out.append(f"<b>PART {i}/{len(plan['parts'])} · {html.escape(p['name'])}</b> ({len(p['stories'])}){at}")
        out.append(f"<i>{html.escape(p['hook'])}</i>")
        for k, n in enumerate(p["stories"], 1):
            out.append(f"{k}. {html.escape(info['heads'][n - 1][:90])}")
        out.append("")
    if plan.get("dropped"):
        out.append(f"🗑 Left out: {len(plan['dropped'])} (" + html.escape(", ".join(
            str(x.get("why", ""))[:30] for x in plan["dropped"][:4])) + ")")
    if not info.get("test"):
        if ROUNDUP_APPROVAL == "ask":
            auto = datetime.fromisoformat(info["asked_at"]) + timedelta(hours=ROUNDUP_AUTO_APPROVE_HOURS)
            out.append(f"\nNo answer by {both_times(auto)} → approved by itself.")
        out.append("✏️ To change it: tap ✏️ Change, or reply to this message with what to change.")
    text = "\n".join(out)
    while len(text) > 4000:                          # Telegram limit: shorten the headlines
        out = [ln[:70] + "…" if re.match(r"\d+\. ", ln) and len(ln) > 72 else ln for ln in out]
        text = "\n".join(out)
        if all(len(ln) <= 72 for ln in out if re.match(r"\d+\. ", ln)):
            text = text[:4000]
    return text


def roundup_buttons(day):
    return {"inline_keyboard": [[{"text": "✅ Approve", "callback_data": f"rok:{day}"},
                                 {"text": "✏️ Change", "callback_data": f"rchg:{day}"},
                                 {"text": "⏭ Skip today", "callback_data": f"rskip:{day}"}]]}


def roundup_send_plan(state, day_s):
    info = state["roundup"][day_s]
    day = datetime.fromisoformat(day_s).date()
    j = tg("sendMessage", chat_id=TG_CHAT, text=roundup_plan_text(day, info), parse_mode="HTML",
           disable_web_page_preview="true",
           **({} if info.get("test") or info["status"] != "asked" else {"reply_markup": roundup_buttons(day_s)}))
    if j.get("ok"):
        info["msg_id"] = j["result"]["message_id"]


def roundup_start(state, day_s, test=False):
    """Make the plan for New York day day_s and send it to Telegram (test = no uploads, approved at once)."""
    day = datetime.fromisoformat(day_s).date()
    posts = roundup_day_posts(state, day)
    rs = state.setdefault("roundup", {})
    if len(posts) < ROUNDUP_MIN_POSTS:
        rs[day_s] = {"status": "skipped", "why": f"only {len(posts)} posts", "test": bool(test)}
        if test:
            tg_text(f"🧪 No test roundup for {day:%A, %b} {day.day}: only {len(posts)} posts.")
        elif long_on(day_s):                           # too few posts for Shorts, but the long video has more stories
            roundup_request_build("onlylong " + day_s, False)
        return                                         # the daily report says it


    plan = roundup_make_plan(state, day)
    rs[day_s] = {"status": "asked", "plan": plan, "heads": [d["headline"] for d in posts],
                 "asked_at": now_utc().isoformat(), "test": bool(test)}
    if test or ROUNDUP_APPROVAL != "ask":
        rs[day_s]["status"] = "approved"
        if test:                                       # "auto": no plan message, the daily report tells the result
            roundup_send_plan(state, day_s)
        roundup_approve(state, day_s, "test" if test else "auto")
    else:
        roundup_send_plan(state, day_s)
    log("Roundup plan sent:", day_s, "test" if test else "")


def roundup_request_build(day_s, test):
    """Ask the workflow (bot.yml, after the memory is saved) to start the video job roundup.yml."""
    try:
        reqs = json.load(open(ROUNDUP_DISPATCH_FILE)) if os.path.exists(ROUNDUP_DISPATCH_FILE) else []
    except Exception:
        reqs = []
    reqs.append({"day": day_s, "test": "true" if test else "false"})
    with open(ROUNDUP_DISPATCH_FILE, "w") as f:
        json.dump(reqs, f)


def roundup_approve(state, day_s, by):
    info = state["roundup"][day_s]
    sel = [n for p in info["plan"]["parts"] for n in p["stories"]]
    info.update(status="building", approved_by=by, approved_at=now_utc().isoformat(),
                dispatch_at=now_utc().isoformat(), dispatch_tries=1,
                headlines=[info["heads"][n - 1] for n in sel])
    roundup_request_build(day_s, info.get("test"))
    if info.get("test"):
        tg_text("🧪 Test — making the roundup videos now (about 10–20 min).")
        return
    who = {"owner": "✅ Approved", "auto": f"✅ Approved by itself ({ROUNDUP_AUTO_APPROVE_HOURS} h)"}.get(by, "✅ Approved")
    roundup_plan_label(info, f"{who} · making the videos")   # no new message: the daily report follows


def roundup_plan_label(info, label):
    """Swap the plan's buttons for a status label (keeps the bot chat to one roundup message)."""
    if info.get("msg_id"):
        tg("editMessageReplyMarkup", chat_id=TG_CHAT, message_id=info["msg_id"],
           reply_markup={"inline_keyboard": [[{"text": label, "callback_data": "noop"}]]})


def handle_roundup_tap(state, action, day_s):
    info = state.get("roundup", {}).get(day_s)
    if not info:
        return
    if action == "rdone":                           # ✅ Posted (TikTok reminder): day:n
        return
    if info.get("status") != "asked":
        tg_text("That roundup was already " + ("approved" if info.get("status") in ("building", "built") else
                                               info.get("status", "handled")) + ".")
        return
    if action == "rok":
        roundup_approve(state, day_s, "owner")
    elif action == "rskip":
        info.update(status="skipped", why="skipped by you")
        roundup_plan_label(info, "⏭ Skipped · no roundup videos for that day")
    elif action == "rchg":
        tg_text("✏️ <b>Reply to the plan message</b> with what to change, e.g.\n"
                "• <i>move the Gaza story to Part 1</i>\n• <i>drop number 5 in Part 3</i>\n"
                "• <i>put the Senate vote first in Part 2</i>\n(Part names are fixed.)")


def roundup_change(state, day_s, text):
    info = state["roundup"][day_s]
    day = datetime.fromisoformat(day_s).date()
    old = {k: v for k, v in info["plan"].items() if k != "ids"}
    old["parts"] = [dict({k: v for k, v in p.items() if k not in ("tag", "of")},
                         part=ROUNDUP_PART_NAMES.index(p["name"]) + 1 if p.get("name") in ROUNDUP_PART_NAMES else i + 1)
                    for i, p in enumerate(old.get("parts") or [])]
    try:
        info["plan"] = roundup_make_plan(state, day, change=text[:500], old=old)
    except Exception as e:
        tg_text(f"⚠️ I couldn't change the plan ({html.escape(str(e))[:150]}). Try other words, or ✅ Approve.")
        return
    if info.get("msg_id"):
        tg("editMessageReplyMarkup", chat_id=TG_CHAT, message_id=info["msg_id"], reply_markup={"inline_keyboard": []})
    info["asked_at"] = now_utc().isoformat()          # the 3 hours start again
    roundup_send_plan(state, day_s)


def find_roundup_by_message(state, message_id):
    for day_s, info in state.get("roundup", {}).items():
        if info.get("msg_id") == message_id and info.get("status") == "asked":
            return day_s
    return None


def roundup_due(state):
    """Every run: start the plan after New York midnight, approve by itself after ROUNDUP_AUTO_APPROVE_HOURS,
    restart a video job that never answered, TikTok reminders and the Facebook fallback at posting time."""
    if not ROUNDUP_ENABLED:
        return
    rs = state.setdefault("roundup", {})
    now = now_utc()
    yesterday = ny_now().date() - timedelta(days=1)
    ys = yesterday.isoformat()
    if ys >= ROUNDUP_START_DAY and ys not in rs and ny_now().hour < 11:
        roundup_start(state, ys)
    results = load_roundup_file()
    for day_s, info in list(rs.items()):
        st = info.get("status")
        if st == "asked" and ROUNDUP_APPROVAL == "ask" and \
                now - datetime.fromisoformat(info["asked_at"]) >= timedelta(hours=ROUNDUP_AUTO_APPROVE_HOURS):
            roundup_approve(state, day_s, "auto")
        elif st == "building":
            res = results.get(day_s)
            if res and res.get("built_at") and res["built_at"] >= info.get("dispatch_at", ""):
                info["status"] = "built" if not res.get("error") else "failed"
            elif now - datetime.fromisoformat(info["dispatch_at"]) > timedelta(minutes=80):
                if info.get("dispatch_tries", 1) < 2:
                    info.update(dispatch_at=now.isoformat(), dispatch_tries=2)
                    roundup_request_build(day_s, info.get("test"))
                    log("Roundup job didn't answer, asking again:", day_s)
                else:
                    info["status"] = "failed"
                    tg_text(f"⚠️ The roundup videos for {day_s} were not made (the video job didn't run twice). "
                            "Check GitHub → Actions → 7 Seas Roundup Videos.")
        if info.get("status") == "built" and not info.get("test"):
            res = results.get(day_s) or {}
            for n, part in enumerate(res.get("parts") or [], 1):
                try:
                    roundup_part_due(state, day_s, info, n, part)
                except Exception as e:
                    log("Roundup reminder/publish error:", day_s, n, e)
    for day_s in sorted(rs)[:-8]:                    # keep about a week
        rs.pop(day_s, None)


def roundup_part_due(state, day_s, info, n, part):
    """At a part's posting time: TikTok reminder (✅ Posted button) and, if Facebook didn't accept the schedule,
    publish the Reel draft now."""
    if not part.get("post_at"):
        return
    at = datetime.fromisoformat(part["post_at"])
    now = now_utc()
    if now < at or now > at + timedelta(hours=6):
        return
    done = info.setdefault("done", {})
    tt = part.get("tt") if isinstance(part.get("tt"), dict) else {}
    if tiktok_mode() != "off" and tt.get("state") != "off" and not done.get(f"tt{n}"):
        done[f"tt{n}"] = True
        tg("sendMessage", chat_id=TG_CHAT, parse_mode="HTML",
           text=(f"⏰ <b>Time to post TikTok Part {n}/{part.get('of', 3)}</b> · {html.escape(part.get('name', ''))}\n"
                 f"{both_times(at)} · {ny_date_text(at)}\n\n" + tiktok_how(tt)
                 + ("\n☑️ The voice is made by a computer: turn ON the \"AI-generated content\" label to be safe."
                    if tt.get("voice") else "\n☑️ \"AI-generated content\" label: not needed (no AI images).")),
           reply_markup={"inline_keyboard": [[{"text": "✅ Posted", "callback_data": f"rdone:{day_s}:{n}"}]]})
    fb = part.get("fb") or {}
    if fb.get("state") == "draft" and fb.get("id") and not done.get(f"fb{n}"):
        done[f"fb{n}"] = True
        try:
            fb_reel_finish(fb["id"], fb.get("caption", ""), "PUBLISHED")
            fb["state"] = "published"
        except Exception as e:
            fb["state"] = "error"
            tg_text(f"⚠️ Facebook roundup Part {n}/{part.get('of', 3)} could not be published: <code>{html.escape(str(e))[:200]}</code>\n"
                    "It is saved as a draft in Meta Business Suite → Content → Drafts (publish it by hand).")
    ig = part.get("ig") or {}
    if ig.get("state") == "draft" and ig.get("id") and not done.get(f"ig{n}"):
        done[f"ig{n}"] = True
        try:
            ig.update(instagram_publish(ig["id"]), state="published")
        except Exception as e:
            ig.update(state="error", error=str(e)[:300])
            tg_text(f"⚠️ Instagram roundup Part {n}/{part.get('of', 3)} could not be published: "
                    f"<code>{html.escape(str(e))[:200]}</code>\nPost the Short by hand in the Instagram app (same video as YouTube/Facebook).")
        info.setdefault("ig", {})[str(n)] = ig              # kept in state.json (roundup.json belongs to the video job)
    if not done.get(f"log{n}") and not part.get("notice"):    # only if the notice after the upload was not sent
        done[f"log{n}"] = True
        log_note(state, roundup_part_line(n, part, at))


def instagram_check():
    """/instagram: can the bot post roundup Reels to Instagram? Reads only, posts nothing."""
    lines = ["📸 <b>Instagram check</b>"]
    if not ROUNDUP_INSTAGRAM:
        lines.append("⏸ Off in settings (ROUNDUP_INSTAGRAM = False).")
    if not IG_USER_ID:
        return "\n".join(lines + ["❌ The IG_USER_ID secret is missing (GitHub → Settings → Secrets → Actions)."])
    base = f"https://graph.facebook.com/{GRAPH_VERSION}/{IG_USER_ID}"
    try:
        j = HTTP.get(base, timeout=30, params={"fields": "username,followers_count,media_count",
                                               "access_token": FB_TOKEN}).json()
    except Exception as e:
        return "\n".join(lines + [f"❌ Instagram didn't answer: <code>{html.escape(str(e))[:200]}</code>"])
    if "error" in j:
        return "\n".join(lines + [f"❌ Can't read the account: <code>{html.escape(str(j['error'].get('message', j['error'])))[:250]}</code>",
                                   "→ Update the FB_PAGE_TOKEN secret with a Page token that has instagram_basic + instagram_content_publish."])
    lines.append(f"✅ Account: @{html.escape(j.get('username', '?'))} · {j.get('followers_count', 0)} followers · "
                 f"{j.get('media_count', 0)} posts")
    try:
        q = HTTP.get(f"{base}/content_publishing_limit", timeout=30,
                     params={"fields": "quota_usage,config", "access_token": FB_TOKEN}).json()
    except Exception as e:
        q = {"error": {"message": str(e)}}
    if "error" in q:
        lines.append(f"❌ Posting not allowed: <code>{html.escape(str(q['error'].get('message', q['error'])))[:250]}</code>\n"
                     "→ The Page token needs instagram_content_publish.")
    else:
        d = (q.get("data") or [{}])[0]
        total = (d.get("config") or {}).get("quota_total", "?")
        lines.append(f"✅ Posting allowed · {d.get('quota_usage', 0)}/{total} posts used in the last 24 h")
        lines.append("🎬 The next roundup Shorts will also go to Instagram as Reels, at the same times.")
    return "\n".join(lines)


def instagram_publish(container_id):
    """Publish an uploaded Instagram Reel container (bot/uploads.instagram_upload). Waits up to ~2 min if Instagram is
    still processing it. Returns {"media_id", "url"}. The publish call is never sent twice for a finished container."""
    base = f"https://graph.facebook.com/{GRAPH_VERSION}"
    for _ in range(12):
        st = HTTP.get(f"{base}/{container_id}", timeout=30,
                      params={"fields": "status_code,status", "access_token": FB_TOKEN}).json()
        code = st.get("status_code", "")
        if code == "FINISHED":
            break
        if code in ("ERROR", "EXPIRED") or "error" in st:
            raise RuntimeError(f"Instagram {code or 'check'}: " + str(st.get("status") or st.get("error", ""))[:200])
        time.sleep(10)
    j = HTTP.post(f"{base}/{IG_USER_ID}/media_publish", timeout=60,
                  data={"creation_id": container_id, "access_token": FB_TOKEN}).json()
    if "error" in j or not j.get("id"):
        raise RuntimeError("Instagram publish: " + str(j.get("error", {}).get("message", j))[:250])
    out = {"media_id": j["id"]}
    try:
        link = HTTP.get(f"{base}/{j['id']}", timeout=30,
                        params={"fields": "permalink", "access_token": FB_TOKEN}).json().get("permalink")
        if link:
            out["url"] = link
    except Exception as e:
        log("Instagram link not read:", e)
    return out


def tiktok_how(tt):
    """What to do in TikTok for one part, from its result ("tt" in state/roundup.json)."""
    st, kind = tt.get("state"), tt.get("kind", "video")
    if tt.get("caption"):                             # new style: the same video as the Shorts, caption ready to copy
        copy_ = (f"\n\n<b>Title</b> (tap to copy):\n<code>{html.escape(tt.get('title', ''))}</code>\n\n"
                 f"<b>Caption</b> (tap to copy):\n<code>{html.escape(tt['caption'])}</code>\n")
        if st == "inbox" and tt.get("text_sent"):     # roundup.send_tiktok_texts() sent it right after the upload
            return ("📥 TikTok app → 🔔 Inbox → <b>System notifications</b> → tap the 7 Seas News video → "
                    "paste the description → <b>Post</b>.\n📝 The description is in this chat: \"TikTok descriptions\".")
        if st == "inbox":
            return ("📥 TikTok app → 🔔 Inbox → <b>System notifications</b> → tap the 7 Seas News video → "
                    "paste the caption → <b>Post</b>." + copy_)
        return ("📲 Post it by hand: the video is in this chat"
                + (f" (the draft failed: {html.escape(str(tt.get('error', '')))[:120]})" if st == "error" else "")
                + "." + copy_)
    if st == "inbox" and kind == "photos":
        return ("📥 TikTok app → 🔔 Inbox → <b>System notifications</b> → tap the 7 Seas News draft\n"
                "Title + caption are already in → add a trending sound → <b>Post</b>.")
    if st == "inbox":
        return ("📥 TikTok app → 🔔 Inbox → <b>System notifications</b> → tap the 7 Seas News video\n"
                "Paste the title + caption (YouTube Studio → this Short has the same words) → add a sound → <b>Post</b>.")
    return ("📲 Post it by hand: the slides + title + caption are in this chat"
            + (f" (the draft failed: {html.escape(str(tt.get('error', '')))[:120]})" if st == "error" else "") + ".")


def roundup_part_line(n, part, at):
    """"🎬 Roundup Part 1/3 · WAR & CONFLICT · 6:25 PM SL · 7:55 AM NY · Facebook · YouTube · TikTok" with links."""
    fb, yt = part.get("fb") or {}, part.get("yt") or {}
    tt = part.get("tt") if isinstance(part.get("tt"), dict) else {}
    links = []
    if fb.get("id") and fb.get("state") in ("scheduled", "draft", "published"):
        links.append(f'<a href="https://www.facebook.com/reel/{fb["id"]}">Facebook</a>')
    elif fb.get("state") == "error":
        links.append("Facebook ❌")
    if yt.get("url"):
        links.append(f'<a href="{yt["url"]}">YouTube</a>')
    elif yt.get("state") == "error":
        links.append("YouTube ❌")
    ig = part.get("ig") or {}
    if ig.get("url"):
        links.append(f'<a href="{ig["url"]}">Instagram</a>')
    elif ig.get("state") == "error":
        links.append("Instagram ❌")
    if tt.get("state") == "inbox":
        links.append("TikTok 📥 draft")
    elif tt.get("state") == "error":
        links.append("TikTok ❌")
    return (f"🎬 <b>Roundup Part {n}/{part.get('of', 3)} · {html.escape(part.get('name', ''))}</b> · {both_times(at)}"
            + (" · " + " · ".join(links) if links else ""))


PLATFORM_TEXT = {"scheduled": "✅ scheduled", "draft": "🕒 saved, the bot publishes it at the time",
                 "published": "✅ live", "inbox": "📥 draft in your TikTok inbox", "off": "off",
                 "manual": "📲 by hand (in the bot chat)", "no secrets": "not set up yet",
                 "test": "— (test)", "sent": "📲 in the bot chat"}


def platform_text(x):
    st = (x or {}).get("state", "-") if isinstance(x, dict) else str(x or "-")
    if st in PLATFORM_TEXT:
        return PLATFORM_TEXT[st]
    err = (x or {}).get("error", st) if isinstance(x, dict) else st
    return "❌ " + html.escape(str(err))[:150]


def daily_report_text(state, day_s, info, res):
    """ONE message a day: yesterday's posts, the top 3, and the roundup status per platform."""
    day = datetime.fromisoformat(day_s).date()
    posts = roundup_day_posts(state, day)
    score = lambda d: sum((d.get("stats") or {}).get(k, 0) for k in ("likes", "comments", "shares"))
    out = [f"📋 <b>Daily report</b> · {day:%A, %b} {day.day} (New York)",
           f"📰 {len(posts)} posts on Facebook · {sum(1 for d in posts if d.get('breaking'))} breaking · "
           f"{state.get('reels_count', {}).get(day_s, 0)} Reels"]
    top = sorted(posts, key=score, reverse=True)[:3]
    if top:
        out.append("\n🏆 <b>Top 3</b>")
        for k, d in enumerate(top, 1):
            title = html.escape(d["headline"][:80])
            link = f"https://www.facebook.com/{d['fb_post_id']}" if d.get("fb_post_id") else ""
            out.append(f"{k}. " + (f'<a href="{link}">{title}</a>' if link else title) + "\n    "
                       + (stats_line(d["stats"]) if d.get("stats") else "📊 no numbers yet"))
    st = (info or {}).get("status")
    if not ROUNDUP_ENABLED:
        out.append("\n🎬 Roundup: off (ROUNDUP_ENABLED)")
    elif not info or info.get("test"):
        out.append("\n🎬 Roundup: not made")
    elif st == "skipped":
        out.append(f"\n🎬 Roundup: ⏭ skipped ({html.escape(info.get('why', ''))})")
    elif st == "failed" or (res or {}).get("error"):
        out.append("\n🎬 Roundup: ❌ not made — " + html.escape(str((res or {}).get("error") or info.get("why")
                                                                     or "the video job didn't run"))[:200])
    elif st != "built":
        out.append("\n🎬 Roundup: ⏳ still being made")
    else:
        out.append("\n🎬 <b>Roundup</b>")
        for n, p in enumerate((res or {}).get("parts") or [], 1):
            at = datetime.fromisoformat(p["post_at"])
            out.append(f"<b>Part {n}/{p.get('of', 3)} · {html.escape(p.get('name', ''))}</b> · {p.get('stories', '?')} stories · "
                       f"{both_times(at)} · {ny_date_text(at)}\n"
                       f"    YouTube {platform_text(p.get('yt'))}\n    Facebook {platform_text(p.get('fb'))}\n"
                       + (f"    Instagram {platform_text(p.get('ig'))}\n" if p.get("ig") else "") +
                       f"    TikTok {platform_text(p.get('tt', 'sent'))}"
                       + (f"\n    ⚠️ {html.escape(str(p['note'])[:150])}" if p.get("note") else ""))
    out.append(long_report(day_s))
    return "\n".join(x for x in out if x)[:4000]


def daily_report_due(state):
    """After the roundup of yesterday is scheduled (or skipped/failed; at the latest NY noon): the daily report."""
    ys = (ny_now().date() - timedelta(days=1)).isoformat()
    if ys < ROUNDUP_START_DAY or state.get("report_done", "") >= ys:
        return
    info = state.get("roundup", {}).get(ys)
    waiting = ROUNDUP_ENABLED and (not info or info.get("status") in ("asked", "building"))
    waiting = waiting or (long_on(ys) and ys not in load_long_file())
    if waiting and ny_now().hour < 12:
        return
    tg_text(daily_report_text(state, ys, info, load_roundup_file().get(ys)))
    state["report_done"] = ys


def photo_test(state, n=10):
    """Live dry run of the photo check: choose new backgrounds for the last n posts and send the images
    to the bot chat with the AI's score. Nothing is published or changed."""
    posts = sorted([d for d in state["drafts"].values() if d.get("status") == "posted" and d.get("img_post")],
                   key=lambda d: d.get("posted_at", ""))[-n:]
    tg_text(f"🧪 <b>Photo check test</b>: new photos for the last {len(posts)} posts. "
            "Nothing is published. Each image shows the AI's score.")
    for k, d in enumerate(posts, 1):
        try:
            post = dict(d["img_post"], headline=d["headline"])
            bg = _choose_background(post)
            img = render_image(d["headline"], d.get("label", "WORLD"), d.get("sources", []), bg)
            old = ", ".join(p.get("credit", "")[:50] for p in d.get("bg", {}).get("photos", [])) or d["bg"].get("type")
            tried = "\n".join(PHOTO_CHECK["seen"][:5])
            tg("sendPhoto", chat_id=TG_CHAT, parse_mode="HTML",
               caption=(f"🧪 {k}/{len(posts)} <b>{html.escape(d['headline'])}</b>\n"
                        f"{html.escape(photo_score_line(bg))}\n<i>Before: {html.escape(old)}</i>"
                        + (f"\n<i>Rejected:\n{html.escape(tried)}</i>" if tried else ""))[:1000],
               files={"photo": ("test.jpg", img, "image/jpeg")})
        except Exception as e:
            log("Photo test failed:", d["headline"], e)
            tg_text(f"🧪 {k}: failed ({html.escape(str(e))[:200]})")


def run_once_jobs(state):
    """One-time jobs from RUN_ONCE in settings.py (each id runs once; change the id to run it again)."""
    done = state.setdefault("run_once_done", [])
    for job in RUN_ONCE:
        if job in done:
            continue
        if job.startswith("roundup_test:") and job.split(":", 1)[1][:10] >= ny_now().date().isoformat():
            continue                                 # that New York day isn't over yet: wait
        done.append(job)
        log("Run-once job:", job)
        try:
            if job.startswith("phototest"):
                photo_test(state)
            elif job.startswith("ttverify"):
                roundup_request_build("ttverify", False)    # bot/roundup.py tt_verify() in the video job
                tg_text("🔐 Putting the TikTok verify file online (a few minutes).")
            elif job.startswith("tttest"):
                roundup_request_build("tttest", False)      # bot/roundup.py tt_test() in the video job
                tg_text("🧪 Starting the TikTok connection test: TEST slides go to your TikTok inbox (delete them).")
            elif job.startswith("yttest"):
                roundup_request_build("yttest", False)      # bot/roundup.py yt_test() in the video job
                tg_text("🧪 Starting the YouTube connection test (a private 3-second video, deleted right after).")
            elif job.startswith("roundup_test:"):
                roundup_start(state, job.split(":", 1)[1][:10], test=True)
            elif job.startswith("roundup_preview:"):        # design dry run → bot chat, nothing uploaded
                roundup_request_build("preview " + job.split(":", 1)[1][:10], False)
                tg_text("🎨 Making a roundup design preview (covers, frames, Part 1 video) — about 10–15 min.")
            elif job.startswith("long_preview:"):           # the full long video → bot chat, no uploads
                roundup_request_build("long " + job.split(":", 1)[1][:10], False)
                tg_text("🎬 Making a full sample of the long video (about 30–50 min). Nothing is uploaded.")
            elif job.startswith("shorts_preview:"):         # new voice Shorts + thumbnails → bot chat, no uploads
                roundup_request_build("shorts " + job.split(":", 1)[1][:10], False)
                tg_text("🎙 Making samples of the new voice Shorts and thumbnails (about 15–25 min). Nothing is uploaded.")
            elif job.startswith("roundup_real:"):           # one-off real roundup at ROUNDUP_MANUAL_TIMES
                day_s = job.split(":", 1)[1][:10]
                info = state.get("roundup", {}).get(day_s)
                if not info or not info.get("plan"):
                    raise RuntimeError(f"no roundup plan for {day_s}")
                info.update(test=False, status="building", dispatch_at=now_utc().isoformat(), dispatch_tries=1,
                            done={})
                roundup_request_build(day_s, False)
                tg_text(f"🎬 Making the {day_s} roundup for real now (Facebook + YouTube at your times, ~15–20 min).")
        except Exception as e:
            log("Run-once job failed:", job, e)
            tg_text(f"⚠️ Test job {html.escape(job)} failed: <code>{html.escape(str(e))[:300]}</code>")


def draft_new_posts(state):
    items = fetch_articles()
    stories = pick_stories(state, items)
    made = 0
    for c in stories:
        if made >= DRAFTS_PER_RUN:
            break
        try:
            if draft_one(state, c):
                made += 1
        except Exception as e:      # one story's problem (network, photo…) never stops the others
            log("Story failed:", type(e).__name__, e)
            if "429" in str(e):
                break
    if made == 0:
        log("No new drafts this run")
    if AUTO_PUBLISH:
        publish_due(state)          # auto posts go out now, not on the next run


def draft_one(state, c):
    """Write, illustrate and send one story. True = a draft was sent."""
    state["seen_links"].extend(i["link"] for i in c["items"])  # never reconsider these
    same = same_story_check(state, c)
    if same:
        log("Skipped,", same, "|", c["items"][0]["title"])
        state["recent_topics"].append([now_utc().isoformat(), sorted(c["title_kw"]), "skipped"])
        return False
    try:
        post = gemini_write_neutral(c)
    except Exception as e:
        log("Skipping story, Gemini failed:", e)
        if "429" in str(e):
            raise
        return False
    if post.get("skip"):
        log("Gemini marked skip:", c["items"][0]["title"], post.get("skip_reason", ""))
        if str(post.get("skip_reason", "")).startswith("sensitive"):
            note(state, f"skipped (sensitive): {c['items'][0]['title'][:80]} | {post['skip_reason'][17:60]}")
        return False
    minor = not_important_reason(post, c) or soft_cap_reason(state, post, c)
    if minor:
        log("Skipped, not important enough:", minor, "|", post.get("headline"))
        long_save(state, "save_minor", post, c)
        state["recent_topics"].append([now_utc().isoformat(), sorted(c["title_kw"]), "skipped"])
        return False
    try:
        post = gemini_checked_headline(post, c)
    except Exception as e:
        log("Skipping story, headline check/rewrite failed:", e)
        if "429" in str(e):
            raise
        return False
    if post.get("skip"):
        log("Skipped after the headline check:", post.get("skip_reason", ""), "|", post.get("headline"))
        state["recent_topics"].append([now_utc().isoformat(), sorted(c["title_kw"]), "skipped"])
        return False
    news_time = min(i["published"] for i in c["items"]).isoformat()
    img_post = {k: post.get(k) for k in ("headline", "people", "image_query", "image_queries", "image_style",
                                         "location", "nearby_city", "event_query", "topic_photo", "label",
                                         "action_subject")}
    img_post["news_time"] = news_time
    d = {
        "id": hashlib.sha1(c["items"][0]["link"].encode()).hexdigest()[:10],
        "headline": str(post["headline"]).strip().rstrip("."),
        "summary": str(post["summary"]).strip(),
        "label": str(post.get("label") or "WORLD").upper()[:18],
        "hook": clean_hook(post),
        "key_points": [str(k).strip() for k in (post.get("key_points") or []) if str(k).strip()][:3],
        "breaking": bool(post.get("breaking")) and
                    (now_utc() - min(i["published"] for i in c["items"])) <= timedelta(hours=BREAKING_MAX_HOURS),
        "hashtags": [str(t) for t in (post.get("hashtags") or [])][:3],
        "sources": c["sources"],
        "link": c["items"][0]["link"],
        "links": [[i["source"], i["link"]] for i in c["items"][:4]],
        "bg": choose_background(dict(post, news_time=news_time)),
        "img_post": img_post,
        "created_at": now_utc().isoformat(),
        "news_time": news_time,
        "news_latest": max(i["published"] for i in c["items"]).isoformat(),
        "importance": importance_of(post),
    }
    if not send_draft(state, d):
        return False
    state["recent_topics"].append([now_utc().isoformat(), sorted(c["title_kw"]), d["id"]])
    log("Draft sent:", d["headline"], "| image:", d["bg"]["type"])
    auto_queue(state, d)
    return True


def has_real_photo(d):
    bg = d.get("bg") or {}
    return (bg.get("type") in ("photo", "people") and bool(bg.get("photos"))) or bg.get("type") == "map"


def auto_today(state):
    return state.get("auto_count", {}).get(f"{ny_now():%Y-%m-%d}", 0)


def auto_block_reason(state, d):
    """Why d would NOT be auto-posted ("" = it will be)."""
    why = ""
    if AUTO_NEEDS_PHOTO and not has_real_photo(d) and not (BREAKING_WITHOUT_PHOTO and d.get("breaking")):
        why = "no real photo found"
    elif SKIP_LOOKALIKES and find_duplicate(state, d, loose=True):
        why = "it looks similar to a recent post"
    elif auto_today(state) + sum(1 for x in state["drafts"].values()
                                 if x.get("auto") and x["status"] == "queued") >= AUTO_MAX_PER_DAY:
        why = f"today's auto limit ({AUTO_MAX_PER_DAY}) is reached"
    elif not skips_gap(d) and sum(1 for x in state["drafts"].values() if x.get("auto") and x["status"] == "queued"
                                  and not skips_gap(x)) >= AUTO_MAX_WAITING:
        why = f"{AUTO_MAX_WAITING} auto posts are already waiting for their turn ({MIN_MINUTES_BETWEEN_POSTS}-min gap)"
    return why


def will_auto_post(state, d):
    return bool(AUTO_PUBLISH and not d.get("manual") and not state.get("paused") and not auto_block_reason(state, d))


def auto_queue(state, d):
    """AUTO_PUBLISH: line the new draft up to post by itself (you can still ↩️ Cancel it in Telegram)."""
    if not AUTO_PUBLISH or d.get("manual") or state.get("paused"):
        return
    why = auto_block_reason(state, d)
    if why:
        tg_reply(d, f"✋ Not auto-posted: {why}. Choose with the buttons.")
        return
    d.update(status="queued", queued_at=now_utc().isoformat(), post_now=True, auto=True)
    if auto_reel_wanted(state, d):
        d["make_reel"] = True
    plan_post(state, d, "🤖 Auto-posting" + (" + Reel" if d.get("make_reel") else ""))
    log("Auto-queued", d["id"], d.get("post_at"))


def auto_reel_wanted(state, d):
    """AUTO_REELS: "breaking" = only BREAKING news (branded cover is fine), max REELS_PER_DAY a day;
    "more" = every BREAKING post + other posts with a real photo while Reels are left (last 2 kept for breaking)."""
    if not REELS_ENABLED or AUTO_REELS not in ("breaking", "more"):
        return False
    planned = reels_today(state) + sum(1 for x in state["drafts"].values()
                                       if x is not d and x.get("status") == "queued" and x.get("make_reel"))
    if d.get("breaking"):
        return planned < REELS_PER_DAY
    return AUTO_REELS == "more" and reel_allowed(d) and planned < REELS_PER_DAY - 2


def skips_gap(d):
    """Posts that don't wait: ⚡ Post now anyway, or BREAKING news (BREAKING_SKIPS_GAP)."""
    return bool(d.get("rush") or (BREAKING_SKIPS_GAP and d.get("breaking")))


def gap_for(d):
    return timedelta(minutes=max(MIN_MINUTES_BETWEEN_POSTS, AUTO_MIN_GAP_MINUTES if d.get("auto") else 0))


def last_post_time(state):
    if state.get("last_post_at"):
        return datetime.fromisoformat(state["last_post_at"])
    times = [d["posted_at"] for d in state["drafts"].values() if d.get("status") == "posted" and d.get("posted_at")]
    return datetime.fromisoformat(max(times)) if times else None


def next_free_time(state, d):
    """Earliest time d may post: MIN_MINUTES_BETWEEN_POSTS after the last post and after the posts already waiting."""
    now = now_utc()
    if skips_gap(d):
        return now
    t, gap = last_post_time(state), gap_for(d)
    t = t + gap if t else now
    for o in sorted((o for o in state["drafts"].values() if o is not d and o.get("status") == "queued"
                     and o.get("post_now") and o.get("post_at") and not skips_gap(o)), key=lambda o: o["post_at"]):
        pa = datetime.fromisoformat(o["post_at"])
        if pa + gap > t and pa < t + gap:            # too close to a waiting post → after it
            t = pa + gap
    return max(now, t)


def plan_post(state, d, label):
    """Line up a 🚀 Post now / auto post and show when it will go out (label = text if it goes now)."""
    t = next_free_time(state, d)
    d["post_at"] = t.isoformat()
    d["post_label"] = label
    if t - now_utc() < timedelta(minutes=1):
        tg_status(d, f"{label}…", cancel=bool(d.get("auto")))
    else:
        what = "🤖 Auto-post" if d.get("auto") else "🕒 Posts"
        tg_status(d, f"{what} at {lk_time(t)} SL · {ny_time(t)} NY" + (" + 🎬 Reel" if d.get("make_reel") else "")
                     + f" ({MIN_MINUTES_BETWEEN_POSTS}-min gap)", cancel=True)


def replan_waiting(state):
    """After a BREAKING post jumped the line, push the waiting posts back and show their new times."""
    waiting = sorted((o for o in state["drafts"].values() if o.get("status") == "queued" and o.get("post_now")
                      and o.get("post_at") and not skips_gap(o)), key=lambda o: o["post_at"])
    for o in waiting:
        o.pop("post_at")
    for o in waiting:
        old = o.get("post_label") or "🚀 Posting now"
        plan_post(state, o, old)


def gap_ok(state, d, now):
    if skips_gap(d):
        return True
    last = last_post_time(state)
    return not last or now - last >= gap_for(d) - timedelta(seconds=30)


def expire_pending(state):
    now = now_utc()
    for d in state["drafts"].values():
        if d["status"] != "pending":
            continue
        news_t = d.get("news_latest") or d.get("news_time")
        too_old = now - datetime.fromisoformat(d["created_at"]) > timedelta(hours=PENDING_EXPIRE_HOURS)
        news_old = bool(news_t) and now - datetime.fromisoformat(news_t) > timedelta(hours=PENDING_EXPIRE_HOURS)
        if too_old or news_old:
            d["status"] = "expired"
            tg_clear(d)


# =============================================================================
# MAIN
# =============================================================================

def note(state, text):
    """Short run diary kept in state.json (last 40 lines), to see what each run did."""
    state.setdefault("run_log", []).append(f"{now_utc():%m-%d %H:%M:%S} {text}")
    state["run_log"] = state["run_log"][-40:]


def listen(state, until):
    """Stay online until `until`, so taps and replies are handled within seconds."""
    if until - time.time() < 40:
        return
    log(f"Listening to Telegram for {int((until - time.time()) / 60)} min")
    note(state, f"listening {int((until - time.time()) / 60)} min")
    while until - time.time() > 35:
        try:
            process_telegram(state, wait=25)   # returns as soon as you tap or send something
            publish_due(state)                 # 🚀 Post now / queue times
            expire_pending(state)
            if state.pop("news_now", None):    # /news command
                state["last_draft_at"] = now_utc().isoformat()
                draft_new_posts(state)
            save_state(state)
        except Exception as e:
            log("Listen error:", e)
            note(state, f"listen error: {str(e)[:150]}")
            time.sleep(10)
    note(state, "listening done")


def main():
    missing = [n for n, v in [("TELEGRAM_BOT_TOKEN", TG_TOKEN), ("TELEGRAM_CHAT_ID", TG_CHAT),
                              ("GEMINI_API_KEY", GEMINI_KEY), ("FB_PAGE_ID", FB_PAGE_ID),
                              ("FB_PAGE_TOKEN", FB_TOKEN)] if not v]
    if missing:
        print("Missing secrets:", ", ".join(missing))
        sys.exit(1)
    if not FB_PAGE_ID.isdigit():   # a common mix-up: the token pasted into FB_PAGE_ID
        print("FB_PAGE_ID is not a number")
        tg_text("⚠️ <b>The FB_PAGE_ID secret is wrong.</b> It must be your Page's ID (only numbers, e.g. "
                "1413030521900096), but it looks like something else"
                + (" — probably the token (it starts with EAA)" if FB_PAGE_ID.startswith("EAA") else "") + ".\n\n"
                "Fix: GitHub → repo → Settings → Secrets and variables → Actions → FB_PAGE_ID → Update. "
                "Nothing is posted until it's fixed.")
        sys.exit(1)

    # If GitHub stops the run, turn that into a normal exit so the memory is still saved.
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(143))
    started = time.time()
    state = load_state()
    global PHOTO_MEM
    PHOTO_MEM = state.setdefault("photo_memory", {})
    note(state, "run start" + (" (forced news search)" if FORCE_DRAFT else ""))
    try:
        set_commands_once(state)
        process_telegram(state)
        publish_due(state)
        expire_pending(state)
        try:
            roundup_due(state)
        except Exception as e:
            log("Roundup error:", e)
            traceback.print_exc()
        try:
            daily_report_due(state)
        except Exception as e:
            log("Daily report error:", e)
        try:
            run_once_jobs(state)
        except Exception as e:
            log("Run-once error:", e)
        try:
            update_post_stats(state)
        except Exception as e:  # numbers are a bonus: never stop the bot because of them
            log("Stats error:", e)

        last = state.get("last_draft_at")
        due = FORCE_DRAFT or (not state.get("paused") and (
            not last or now_utc() - datetime.fromisoformat(last) >= timedelta(minutes=DRAFT_EVERY_MINUTES - 5)))
        if due or state.pop("news_now", None):
            state["last_draft_at"] = now_utc().isoformat()
            draft_new_posts(state)
        save_state(state)
        if long_on(ny_now().date().isoformat()) and time.time() - started < 300:
            try:
                long_module().prepare(state)          # evening: a little work for the long video in every run
            except Exception as e:
                log("Long video: not prepared this time:", e)
        listen(state, started + LISTEN_MINUTES * 60)
        state.pop("net_errors", None)          # a good run: start counting internet problems from 0 again
    except BaseException as e:   # also catches stops like KeyboardInterrupt/SystemExit, so memory is saved
        traceback.print_exc()
        note(state, f"run error: {type(e).__name__}: {str(e)[:150]}")
        try:
            if isinstance(e, NET_ERRORS):
                # a short internet hiccup: the next run (in ≤15 min) carries on by itself. Only tell you
                # if it keeps happening.
                state["net_errors"] = state.get("net_errors", 0) + 1
                if state["net_errors"] >= 3:
                    state["net_errors"] = 0
                    tg_text("⚠️ The bot had internet problems 3 runs in a row (Telegram/Facebook not answering). "
                            "It keeps retrying by itself.\n<code>" + html.escape(str(e))[:300] + "</code>")
            elif not isinstance(e, SystemExit):
                tg_text(f"⚠️ Bot error:\n<code>{html.escape(str(e))[:800]}</code>")
        except Exception:
            pass
    finally:
        note(state, f"run end after {int(time.time() - started)} s")
        save_state(state)


if __name__ == "__main__":
    main()