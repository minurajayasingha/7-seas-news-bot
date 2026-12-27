"""Golden test for the New Year look (bot/newyear_design.py): the pages of the Shorts and of the long video.

    python tests/test_newyear_design.py             compare with tests/golden/newyear_*.png
    python tests/test_newyear_design.py --make      make the golden images again (only after the owner approved a new look)

Small differences between computers (map edges, fonts) are allowed: the average difference must stay under MEAN and almost no
pixel may differ a lot. Needs numpy + opencv-python-headless (requirements-voice.txt) and Pillow with raqm.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "bot"))
os.environ.setdefault("FONT_DIR", os.path.join(ROOT, "fonts"))
os.environ.setdefault("LOGO", os.path.join(ROOT, "assets", "logo.png"))
os.environ.setdefault("MAP_DATA", os.path.join(ROOT, "assets", "map_data.json"))
import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402
import newyear_design as ND  # noqa: E402

GOLDEN = os.path.join(HERE, "golden")
SLIDES = os.path.join(ROOT, "docs", "new-year-samples", "slides")
MEAN, FAR, FAR_SHARE = 1.0, 40, .004


def photo(name, box, w, h, cx):
    im = Image.open(os.path.join(SLIDES, name)).convert("RGB").crop(box)
    s = max(w / im.width, h / im.height)
    im = im.resize((round(im.width * s), round(im.height * s)), Image.LANCZOS)
    x, y = round((im.width - w) * cx), (im.height - h) // 2
    return im.crop((x, y, x + w, y + h))


def pages():
    """The approved sample pages (docs/new-year-samples/sample_video.py): cover, photo box, key facts card, end."""
    court = ("p2/04.jpg", (0, 140, 1080, 800))
    yield "cover", ND.cover("WORLD NEWS", "Dutch court bans Meta smart glasses in the Netherlands", "DEC", "24",
                            photo(*court, 1210, 1333, .5))(3)
    clip = ND.pan(Image.open(os.path.join(SLIDES, court[0])).convert("RGB").crop(court[1]), 660, 372)
    box, lab = ND.box_frame(660, 372, "COURTROOM", ""), ND.place("NETHERLANDS")

    def e1(f, s):
        ND.unfold(f, 64, 306, box, clip, s - 1.2)
        lab(f, 390, 812, s - 1.7)
    yield "short_photo", ND.shortnews("WORLD NEWS", "Dutch court bans Meta smart glasses in the Netherlands",
                                      "ABC News, BBC, The Guardian", "Map: Natural Earth", 1, 2,
                                      ND.Cam((9, 48, 60), (5.4, 52.2, 17)), (830, 800), "Netherlands", e1, 1.4)(4, 6)
    cam, an, _ = ND.frame("Bolivia", (340, 690, 860, 1050), ND.S2)
    card, _ = ND.factcard("THE RESCUE", [("26", "miners rescued"), ("2", "days trapped"), ("1", "miner died")], 700)
    lab2 = ND.place("SORATA, BOLIVIA")

    def e2(f, s):
        x, y = ND.xy(cam, ND.S2, an, s, -68.65, -15.77)
        ND.rings(f, x, y, s - 1.5)
        lab2(f, x + 30, y - 29, s - 1.7)
        card(f, 64, 306, s - 1.6)
    yield "short_facts", ND.shortnews("WORLD NEWS", "Bolivian rescuers free twenty-six miners trapped underground for two days",
                                      "The Guardian, UPI", "Map: Natural Earth", 2, 2, cam, an, "Bolivia", e2, 1.4)(4.5, 6)
    yield "end", ND.endpage(ND.S2)(2)
    # the long video, 1920x1080
    yield "long_home", ND.longhome(photo(*court, 1568, 1152, .7), "DEC", "24", "Dutch court bans Meta smart glasses")(3)
    yield "long_category", ND.catpage("WORLD NEWS", "WORLD")(2)
    c2, a2, _ = ND.frame("Netherlands", (1080, 548, 1850, 862), ND.SL, 4, 26)

    def e3(f, s):
        ND.unfold(f, 1190, 86, box, clip, s - 1.1)
        lab(f, 1100, 690, s - 1.6)
    yield "long_photo", ND.longnews("WORLD NEWS", "WORLD", "Dutch court bans Meta smart glasses in the Netherlands",
                                    ["The court ordered an immediate ban on sales.", "Meta plans to appeal."], "ABC News, BBC, The Guardian",
                                    "Map: Natural Earth", c2, a2, "Netherlands", e3, 0, .5)(4, 12, (1, 1))
    tour = ND.Tour([("South Africa", (25, -29, 60), "SOUTH AFRICA"), ("United Kingdom", (-3, 54.5, 46), "UNITED KINGDOM")])
    tour.t = [0, 5]
    yield "long_quick", ND.quick([("Lightning strike kills six people in South Africa", "ABC News, UPI"),
                                  ("UK announces funding for mothers and newborn babies in Gaza", "France 24")], tour)(8, 12)


def test_pages(make=False):
    for name, frame in pages():
        assert frame.shape == ((1080, 1920, 3) if name.startswith("long") else (1920, 1080, 3)), name
        small = Image.fromarray(frame).resize((frame.shape[1] // 2, frame.shape[0] // 2), Image.BOX)
        path = os.path.join(GOLDEN, f"newyear_{name}.png")
        if make:
            small.save(path, optimize=True)
            continue
        d = abs(np.asarray(small, int) - np.asarray(Image.open(path).convert("RGB"), int)).max(2)
        assert d.mean() < MEAN and (d > FAR).mean() < FAR_SHARE, \
            f"{name}: differs from the golden image (mean {d.mean():.2f}, far {(d > FAR).mean():.4f})"
        print("ok", name, f"mean {d.mean():.3f}")


if __name__ == "__main__":
    test_pages("--make" in sys.argv)
    print("NEW YEAR DESIGN TEST PASSED" if "--make" not in sys.argv else "golden images made")
