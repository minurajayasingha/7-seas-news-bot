"""Small text tools shared by the new Shorts and the long video (no extra packages needed)."""
import re

NUMBER_WORDS = {w: str(i) for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen "
    "eighteen nineteen twenty".split())}
TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}


def numbers_in(text):
    """All numbers of a text as digits: "7,000" -> 7000, "twenty-six" -> 26."""
    t = str(text).lower()
    out = {x.replace(",", "").rstrip(".") for x in re.findall(r"\d[\d,]*(?:\.\d+)?", t)}
    out |= {NUMBER_WORDS[w] for w in re.findall(r"[a-z]+", t) if w in NUMBER_WORDS}
    for a, b in re.findall(r"\b(" + "|".join(TENS) + r")(?:[- ](one|two|three|four|five|six|seven|eight|nine))?\b", t):
        out.add(str(TENS[a] + int(NUMBER_WORDS.get(b, 0))))
    return out


def story_text(d):
    return " ".join([d["headline"], d.get("summary") or ""] + [str(k) for k in d.get("key_points") or []])
