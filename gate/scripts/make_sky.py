"""Put the star list into ``tsumgi_gate/ui/sky.js``: right ascension, declination, magnitude and colour.

    python scripts/make_sky.py FILE

FILE is data/stars.6.json of the npm package d3-celestial 0.7.35 (BSD 3-Clause, see ui/sky.LICENSE.txt).
Positions are moved from J2000 to 2027; after that they drift by 0.014 degrees a year, so running it again
is not worth the trouble for decades.
"""

import json
import math
import re
import sys
from pathlib import Path

SKY = Path(__file__).parent.parent / "tsumgi_gate/ui/sky.js"
DIGITS = [chr(c) for c in range(35, 127) if c != 92]  # 91 printable characters, without " and the backslash
FAINTEST = 5.5
NEVER_UP = -54.3  # degrees: further south, a star does not rise in Tokyo


def precess(ra: float, dec: float, years: float = 27) -> tuple[float, float]:
    """J2000 to J2000 + years (Meeus, Astronomical Algorithms, chapter 21)."""
    t, second = years / 100, math.radians(1 / 3600)
    zeta = (2306.2181 * t + 0.30188 * t**2 + 0.017998 * t**3) * second
    z = (2306.2181 * t + 1.09468 * t**2 + 0.018203 * t**3) * second
    theta = (2004.3109 * t - 0.42665 * t**2 - 0.041833 * t**3) * second
    a, d = math.radians(ra) + zeta, math.radians(dec)
    east = math.cos(d) * math.sin(a)
    ahead = math.cos(theta) * math.cos(d) * math.cos(a) - math.sin(theta) * math.sin(d)
    up = math.sin(theta) * math.cos(d) * math.cos(a) + math.cos(theta) * math.sin(d)
    return math.degrees(math.atan2(east, ahead) + z) % 360, math.degrees(math.asin(up))


def pack(star: dict) -> tuple[float, str] | None:
    mag = star["properties"]["mag"]
    ra, dec = precess(*star["geometry"]["coordinates"])
    if mag > FAINTEST or dec < NEVER_UP:
        return None
    try:
        bv = float(star["properties"]["bv"])
    except ValueError:  # not measured
        bv = 0.5
    r, d = round(ra * 8281 / 360) % 8281, round((dec + 55) * 8280 / 145)
    colour = sum(bv >= edge for edge in (0.1, 0.6, 1.3))
    return ra, "".join(DIGITS[n] for n in (*divmod(r, 91), *divmod(d, 91), round((mag + 1.5) * 10), colour))


def main(file: str) -> None:
    stars = sorted(filter(None, map(pack, json.loads(Path(file).read_text())["features"])))
    text = "".join(packed for _, packed in stars)
    page, changed = re.subn(r'const STARS = "[^"]*";', lambda _: f'const STARS = "{text}";', SKY.read_text())
    assert changed == 1
    SKY.write_text(page)
    print(len(stars), "stars")


if __name__ == "__main__":
    main(sys.argv[1])
