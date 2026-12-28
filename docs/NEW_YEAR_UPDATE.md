# New Year update: voice Shorts, new thumbnail, one long YouTube video a day

Plan for Claude Code, written 27 December 2026 for `minurajayasingha/7-seas-news-bot`.
Read `CLAUDE.md` first. The owner likes simple, step-by-step English.

**Status: the owner said "go live" on 28 December 2026. Stages 1–3 are on, from the news of 1 January 2027. Stage 4 is not started.**

## Rules for this work
1. Pull first: the bot commits its memory every 15 minutes.
2. The live bot must keep working exactly as now until the owner says **"go live"**. Everything new is off by default.
3. Build stage by stage. After each stage, send samples to the Telegram bot chat only (no uploads) and **stop for the owner's OK**.
4. Facts only: the voice reads the published text and adds nothing. No AI images. No copied voices of real people.
5. Never print or commit secrets.

## The look and the sound (final, approved by the owner on 27 December 2026)
- `docs/new-year-samples/newyear_design.py` holds **every size, colour, position and movement**. Move it to `bot/newyear_design.py` and use it
  as it is. Do not redraw, "improve" or restyle it. The old `bot/roundup_design.py` stays for old days.
- `7seas-pages.png` shows all pages. `sample-short.mp4` and `sample-long.mp4` show the timing, the sound and the movement.
- `sample_video.py` makes them from fixed test stories: copy its timing, not its structure. To run it: set `VOICE` (folder with the voice files),
  `SLIDES`, and `FONT_DIR`, `LOGO`, `MAP_DATA` if you are not in the repo root. New packages: `kokoro-onnx`, `soundfile`, `opencv-python-headless`.
- A page function returns `at(sec, ...)`, the finished picture at that second. Pages: `cover` (Shorts/TikTok first page and thumbnail), `shortnews`,
  `longhome` (first page and long thumbnail), `catpage`, `longnews`, `quick` with `Tour`, `endpage`.
- Thumbnails are the same pages at 3 s, when everything is on screen: `cover(...)(3)`, and `longhome(...)(3)` made 1280x720.
- Style: photo or moving map that **fades softly into black**. No line at the edge of the fade (`soft()` on the long home
  page, `blend()` with grain). On the long news and quick news pages the black is a **half circle from the left** (`halfc()`), worked out for every story from its own text, with a **very long, slow fade** (the owner wants no sudden end), with fine grain (`GRAIN`)
  and the x264 settings of `sample_video.py`, or dark rings show in the fade;
  so it covers all the text and hides as little of the map as possible. Slanted red labels.
- Decided by the owner, do not add back: the red line across the picture, "1 / 3" numbers, date on news pages, several headlines or photos on a
  cover, the big logo shapes anywhere but on category pages, a strip or shadow behind the small logo, a "FILE PHOTO" tag, "TODAY'S", typing sound.
- `CATS` in the design file holds sample lengths. In the real video each piece of the play line = the real seconds of that category; drop empty ones.

## What is on the picture of a news page
1. **The moving map** (`gmap`, `Cam`): flies to the country of the story, the country is red, with a place label. A pin with rings (`rings`) only when the
   exact town is known (use the bot's own geocoding, see the bug below). Rules for the camera: the whole red country must be visible, not under the box, the
   logo or the title. Use `frame(country, rect, size)`: it fits the country's main land
   into the free room (`R1`, `R2` in the sample). Test it with: Netherlands, Bolivia, Cuba, Israel,
   Singapore, United States, Russia, Chile, Japan. The samples show good values. Two countries in one story → the one where it happens is red.
2. **Real photo available** → the photo box (`unfold` + `pan`), with a short plain title that is true for the photo ("COURTROOM"). No source name in the box, the credit is
   under the sources.
3. **No photo** → the key facts card (`factcard`): a short title and 1 to 3 facts of THIS story. Numbers count up ("26 miners rescued"); no good number → one short
   fact in at most 10 words with the red marker. The AI picks them, only from the reports, and they must not contradict the headline. In the long video the card
   follows the photo box after about 6 s, as in the sample. No fact worth showing → only the map. **Never a news site's name, logo or headline in a box**
   (the owner does not want it). Outlet names stay only in the "Sources:" line.
4. **No country** (or not sure) → the photo fills the picture (`photo_mv`) with the same fade, no map. Never guess a place.
- **Every story is checked one by one:** before the video is finished, make one still per story at 4 s, and let the AI vision check look at it: all text readable, the
  country visible and not covered, the photo fits the story. Not good → move the camera or drop the box, then check once more.
- Never copy pictures, video or page screenshots from news sites, with or without credit.
- **Photo credit** (`CREDIT`, small on purpose) under the sources. Not printed on the covers, so a cover photo must belong to a story in the same video, and
  every description (YouTube, Facebook, TikTok caption if it fits) lists all photo credits with licence, plus "Map: Natural Earth".

## New settings (`bot/settings.py`, with simple comments)
```python
ROUNDUP_STYLE = "typing"            # "typing" = old look, "swap" = voice + silent typing, then swap to the next
ROUNDUP_NEW_FROM = "2027-01-01"     # first New York NEWS day for the new style, thumbnail and long video
ROUNDUP_VOICE = "am_michael"        # voice name, or "off"
ROUNDUP_VOICE_SPEED = 1.05
VOICE_SAY_AS = {}                   # words the voice says wrong: {"written": "how to say it"}
ROUNDUP_THUMB = "old"               # "old" = old cover, "new" = date + category + main news
ROUNDUP_LONG_VIDEO = False          # one long 16:9 video a day
ROUNDUP_LONG_FACEBOOK = False       # also post the long video on the Facebook Page
ROUNDUP_GAP_SOUND = "whoosh"        # sound between stories: "whoosh" or "off"
ROUNDUP_GAP_VOLUME = 0.72           # about as loud as the voice (voice = 0.75)
ROUNDUP_SHORT_STORIES = 5           # best stories in each Short; all other news goes only in the long video
ROUNDUP_LONG_TIME_NY = "08:55"      # posting time, New York, the next morning (changed by the owner on 28 December 2026, was 13:55)
```
Going live = `"swap"`, `"new"`, `True`, `True`. The first new videos use the news of **1 January 2027** and are published on
2 January. Every earlier news day keeps the current format, even if the new settings are already on.

## Stage 1: voice + image swap (Shorts and Facebook use the same video)
- Voice: **Kokoro-82M** (Apache-2.0, free, runs inside GitHub Actions, no key), package `kokoro-onnx`.
  Files `kokoro-v1.0.int8.onnx` and `voices-v1.0.bin`, from the kokoro-onnx GitHub release `model-files-v1.0`.
  Cache them with `actions/cache`, check their SHA-256, never commit them. Put it in one new file, `bot/voice.py`.
- **3 Shorts as now, each with only the best 5 stories** (`ROUNDUP_SHORT_STORIES`, most important first). The minimum of 4 conflict stories stays.
- Opening: `cover()`, while the voice says the category and the news date ("World news. January first").
- Each story: the map moves from the first frame. After 0.35 s the voice reads the headline exactly as published, and the
  headline types in at the same time **without typing sounds**. Typing ends at 45% of the voice time, at most 1.4 s, so
  the full headline stays readable.
- One by one: when the voice ends, 0.6 s with no voice, then a loud whoosh with a 10-frame swap, 0.3 s, then the next story.
  Voices never overlap. Listeners must clearly hear that a new story starts.
- Keep the "FOLLOW FOR MORE" ending.
- Page: `shortnews()`, at least 5.6 s per story, so the movement has time. Swap: `Video.swipe` in the sample (two red lines + whoosh).
- Long headline: `news_fit()` makes the font smaller until it fits. Never cut words.
- Speed: on a 2-core machine 1 second of video takes about 3 seconds to make. Check this on the GitHub runner and set the time limits to fit.
- **New Shorts are at most 60 s** (the owner's rule; 5 stories are normally about 35 to 45 s). The old style keeps its 88 s (`MAX_SECONDS`). Too long → shorten pauses, then voice speed up to 1.15, then leave out the least
  important story. Never cut a sentence.
- Voice fails → make the same video without voice, 5.6 s per story, and say so in the daily report. A voice problem must
  never stop the upload.
- Normalise voice to about -15 LUFS, peak -1.5 dB. `ROUNDUP_MUSIC` stays off.
- **TikTok (decided):** from the first new news day TikTok gets the same video as the Shorts, no image slides. Use the video mode
  that already exists (`ROUNDUP_TIKTOK = "video"`), but only for news days from `ROUNDUP_NEW_FROM`. Older days keep "photos".
  It goes to the TikTok inbox and the owner presses Post, so the reminder must include the caption, ready to copy. Its text must not
  say "add a trending sound", because the video has a voice.

## Stage 2: new Shorts thumbnail (1080x1920)
- One fixed template for every day. Only the picture, category, date and main news change.
- Page: `cover()`. Category on the left and date on the right on one line, "TOP NEWS" (white label, red text), main news in at most 3 lines (longer → ask
  the AI for a shorter one). Long category names become a little smaller by themselves.
- Cover picture: a clear one. An empty sky or a dark photo is not good enough: use the photo of another big story of that part, or the map.
- Main news = the headline of the most important story, shortened by the AI if needed. Same facts; if someone only claims it,
  say who. Apply `BANNED_HEADLINE_WORDS` and `SENSITIVE_WORDS`. AI fails → the headline itself, smaller.
- Do not move the text lower: YouTube and TikTok cover the bottom of the video with their own text and buttons.
- No real photo in the part (only maps) → use the map. Credits: see "Photo credit" above.
- Use it for YouTube and Facebook, and as the opening frame. TikTok uses the same video, so it opens with this page too.

## Stage 3: one long video a day (YouTube and Facebook)
- **1920x1080**, same male voice, same gap sound, whoosh and pauses between stories as in the Shorts.
- **New category:** whoosh, a full-screen category card, and the voice says its name ("World news"), then the stories.
- **Logo at the bottom right** on every page, above the play line. Nothing at the top left. No date on the news pages or category
  cards. (Do not also use YouTube's own watermark: there would be two logos.)
- **Play line:** a bar at the bottom of the video, cut into one piece per category, as long as that category really is. It fills in
  red while the video plays.
- **YouTube chapters (the owner wants both):** the same cuts go in the YouTube description, so YouTube's own time line is cut too. One line per
  category, `00:00 Top stories`, `03:12 War & Conflict`... First line `00:00`, at least 3 lines, each 10 s or longer. A shorter category is joined
  with the next one in the list. Use the measured seconds of the finished video, not a guess. The first chapter includes the home page.
  YouTube Help says some channels must first get "Advanced features"; if chapters do not show, tell the owner to check this in
  YouTube Studio > Settings > Channel > Feature eligibility.
- **More news, not only the posted stories.** Sections: Top stories, War & Conflict, US, World, Business, Tech & Science,
  Health & Climate, Quick news. Leave out empty sections.
- **Top stories (about 6 to 8):** 60 to 80 spoken words each, with what happened, where, who said it and what is next.
  Read the full articles of the outlets (`fetch_article`), and write new sentences. Only facts found in the reports. Say who
  claims it ("Finland's president says..."). A fact found in only one report must name that outlet.
- **Other stories (about 12 to 20):** headline + one sentence.
- **Extra stories:** real news skipped for Facebook because its importance was 4 or 5, or because it was outside the US/war
  focus. The bot must save these during the day (title, links, sources, time), at most 15 a day. Still 2 or more outlets,
  still no South Asia, no polls, gossip or filler. They are not posted to Facebook as single posts.
- **Single-outlet stories: not used.** The rule stays 2 or more outlets, unless the owner says otherwise.
- **Pictures:** 2 or 3 for each top story, 1 for each other story. Same photo rules and AI photo check as the posts: official
  photo of the event, then a "FILE PHOTO", then person or place, then the map. Never news-site photos, with or without credit.
  Credit on screen as in `longnews()` and the full credit list with links in the description.
- Aim for 6 to 9 minutes. Quiet day → shorter video. Never add filler to reach a length.
- Stay inside the free Gemini limit. Make scripts and pick photos during the evening runs, not all at once.
- Pages: `longhome`, `catpage`, `longnews`, `quick`. Each point on a news page appears when the voice starts that sentence. Quick news: at most 3 headlines on one
  page, then a new page; the map flies to the country of the headline being read.
- **All the day's news** goes in this video, also the stories that are in the Shorts.
- Frames are made in Python and sent to ffmpeg. 8 minutes of video needs about 25 minutes plus the voice: render the categories in parallel if needed.
- Facebook: the same file on the Page, scheduled at the same time. Test on this Page whether it accepts a long 16:9 video by
  API. If refused, send the file to the bot chat and report it.
- Title: "<biggest story> | Daily News Summary, Jan 1, 2027" (max 100 characters, no #shorts). Description: chapters,
  headlines, sources, photo credits, "Real News. No Noise.", lowercase hashtags.
- Own 1280x720 thumbnail (under 2 MB): `longhome(...)(3)`.
- YouTube: upload with the code already in `bot/uploads.py`, scheduled at `ROUNDUP_LONG_TIME_NY` (08:55). Not ready by then → publish it as soon as it
  is ready. It does not wait for the Shorts (changed by the owner on 28 December 2026).
- Run it as a **separate job after the Shorts**, with its own time limit (90 min), so a failure never touches the Shorts.
- Add its status and link to `state/roundup.json`, the daily report and the published channel. Save results safely:
  two jobs must not overwrite each other's file.
- Check YouTube Help on "altered or synthetic content" for an AI narrator before setting `containsSyntheticMedia`.

## Stage 4: real video clips in the box (only AFTER "go live", as its own update)
- Free, official video only: US military (DVIDS), NASA, Wikimedia Commons and other public-domain or CC BY / CC BY-SA sources, with credit. Check the licence of each
  file. Never TV or news-agency video, also when it is reposted by someone else.
- The clip must show what the story is about (AI check on 3 frames). Not from this event → the box title says "EARLIER FOOTAGE". 4 to 8 s, no sound.
- No fitting clip → the photo box, as before. Send samples to Telegram first and wait for the owner's OK.

## Headline check (new, for all posts)
On 24 December the bot posted "Singapore faces criminal charges against Megaspeed in chip scandal". Singapore is bringing the charges, Megaspeed faces them. Before
publishing, let the AI compare the headline with the reports once more: who does what to whom, numbers, places. Wrong → rewrite once, still wrong → skip.

## Small bug to fix on the way
The map pin can show another city than the headline: "Houthi drone strike kills seven civilians in Taiz" (26 Dec) has its pin and
label on Sana'a. If the headline names a city, the pin must be on that city, or show the whole country without a pin.

## Tests before "go live"
- `python tests/test_roundup_design.py` still passes for the old style. Add new golden images for the new pages
  (the look is approved), then update `docs/ROUNDUP_DESIGN.md`.
- Test: a part with only 2 stories, a 2-part day, a day with no roundup, a voice failure, a map-only part, a very long headline.
- Check voice time on the GitHub runner. On a slow 2-core machine it took longer to make than to play.
- One full run with `/roundup test`: Shorts, thumbnails and long video to Telegram, nothing uploaded.

## At the end
Update `CLAUDE.md`, `README.md` and `OWNER-NOTES.md` (if it is in the repo). Tell the owner in simple English what
changed, and how to go back: `ROUNDUP_STYLE = "typing"`, `ROUNDUP_THUMB = "old"`, `ROUNDUP_LONG_VIDEO = False`.
