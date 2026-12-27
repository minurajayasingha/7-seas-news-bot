"""The computer voice of the Shorts: Kokoro-82M (Apache-2.0, free, runs inside GitHub Actions, no key).

say("Dutch court bans ...") -> samples (numpy, 24000 per second, peak 0.75). Any problem raises VoiceError: the caller then
makes the same video without a voice. The two files (120 MB) are downloaded once from the kokoro-onnx release, checked
(size + SHA-256) and never committed (.gitignore: voice/).
"""
import hashlib
import os
import re
import urllib.request

import numpy as np
from settings import ROUNDUP_VOICE, ROUNDUP_VOICE_SPEED, VOICE_SAY_AS

SR = 24000
PEAK = .75
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FOLDER = os.environ.get("VOICE") or os.path.join(ROOT, "voice")
RELEASE = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/"
FILES = {"kokoro-v1.0.int8.onnx": (92361271, "6e742170d309016e5891a994e1ce1559c702a2ccd0075e67ef7157974f6406cb"),
         "voices-v1.0.bin": (28214398, "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d")}
_K = {}


class VoiceError(RuntimeError):
    pass


def on():
    return bool(ROUNDUP_VOICE) and str(ROUNDUP_VOICE).lower() != "off"


def _good(path, size, sha):
    if not os.path.exists(path) or os.path.getsize(path) != size:
        return False
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest() == sha


def get_files():
    """The two files are there and are exactly the published ones (else: downloaded, 2 tries)."""
    os.makedirs(FOLDER, exist_ok=True)
    for name, (size, sha) in FILES.items():
        path = os.path.join(FOLDER, name)
        for _ in range(2):
            if _good(path, size, sha):
                break
            with urllib.request.urlopen(RELEASE + name, timeout=60) as r, open(path + ".part", "wb") as f:
                for block in iter(lambda: r.read(1 << 20), b""):
                    f.write(block)
            os.replace(path + ".part", path)
        if not _good(path, size, sha):
            os.remove(path)
            raise VoiceError(f"voice file {name} is not the expected file")


def _kokoro():
    if "k" not in _K:
        get_files()
        from kokoro_onnx import Kokoro
        _K["k"] = Kokoro(os.path.join(FOLDER, "kokoro-v1.0.int8.onnx"), os.path.join(FOLDER, "voices-v1.0.bin"))
    return _K["k"]


def spoken(text):
    """The words as the voice should say them (VOICE_SAY_AS in settings.py)."""
    for word, how in VOICE_SAY_AS.items():
        text = re.sub(rf"(?<!\w){re.escape(word)}(?!\w)", lambda _: how, text)
    return text.strip().rstrip(".") + "."


def say(text, speed=None):
    try:
        a, sr = _kokoro().create(spoken(text), voice=ROUNDUP_VOICE, speed=speed or ROUNDUP_VOICE_SPEED, lang="en-us")
        a = np.asarray(a, np.float64).reshape(-1)
        loud = np.where(abs(a) > .01)[0]
        if sr != SR or len(loud) < SR // 5:
            raise VoiceError("the voice made no sound")
        a = a[max(0, loud[0] - 500):loud[-1] + 1500]          # no silence at the start and the end
        return a / abs(a).max() * PEAK
    except VoiceError:
        raise
    except Exception as e:
        raise VoiceError(f"{type(e).__name__}: {e}"[:200])


ONES = ("first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth thirteenth fourteenth "
        "fifteenth sixteenth seventeenth eighteenth nineteenth twentieth").split()


def say_date(day):
    """2027-01-01 -> "January first"."""
    n = day.day
    word = ONES[n - 1] if n <= 20 else "thirtieth" if n == 30 else \
        ("twenty-" if n < 30 else "thirty-") + ONES[n % 10 - 1]
    return f"{day:%B} {word}"
