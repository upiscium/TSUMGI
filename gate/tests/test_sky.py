"""The sky behind the page, run as the browser runs it, against positions that sky.js had no part in."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from tsumgi_gate import admin
from tsumgi_gate.__main__ import create_app
from tsumgi_gate.auth import hash_password
from tsumgi_gate.config import Config, MachineConfig

UI = Path(admin.__file__).with_name("ui")
SKY = (UI / "sky.js").read_text()
WIDTH, HEIGHT = 1920, 1080
# Where PyEphem 4.2.1, with its own star list, puts them for Tokyo at 21:00 Japan time: height, and azimuth from north by east
WINTER = {"Sirius": (31.62, 149.18), "Betelgeuse": (58.70, 151.07), "Rigel": (45.95, 173.62), "Aldebaran": (70.35, 194.71), "Procyon": (41.74, 119.50)}
SUMMER = {"Antares": (27.62, 185.41), "Spica": (22.45, 236.11), "Arcturus": (51.98, 254.56), "Altair": (41.23, 112.01)}

# Just enough of a browser for sky.js. Prints the stars that twinkle, as [x, y, diameter], after each step.
BROWSER = """
const [file, width, height, ...steps] = process.argv.slice(1), listeners = {}, timers = [];
let now = 0, kids = [], drawings = 0, canvas;
const node = (tag) => ({ tag, style: {}, setAttribute() {}, replaceChildren(...all) { kids = all; drawings++; },
  getContext: () => ({ scale() {}, beginPath() {}, arc() {}, fill() {} }) });
globalThis.window = globalThis;
globalThis.document = { createElement: node, body: { prepend() {} } };
globalThis.addEventListener = (name, run) => { listeners[name] = run; };
globalThis.setInterval = (run) => { timers.push(run); };
globalThis.Date = class extends Date { constructor(...a) { super(...(a.length ? a : [now])); } };
[globalThis.innerWidth, globalThis.innerHeight] = [Number(width), Number(height)];
const out = [];
steps.forEach((step, i) => {
  if (step.includes("x")) [innerWidth, innerHeight] = step.split("x").map(Number); else now = Date.parse(step);
  if (i === 0) (0, eval)(require("fs").readFileSync(file, "utf8")); else if (step.includes("x")) listeners.resize({ type: "resize" }); else timers.forEach((run) => run());
  out.push({ drawings, stars: kids.filter((k) => k.tag === "i").map((k) => {
    const d = parseFloat(k.style.width);
    return [parseFloat(k.style.left) + d / 2, parseFloat(k.style.top) + d / 2, d];
  }) });
});
console.log(JSON.stringify(out));
"""
needs_node = pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")


def look(*steps, width=WIDTH, height=HEIGHT):
    done = subprocess.run(["node", "-e", BROWSER, str(UI / "sky.js"), str(width), str(height), *steps], capture_output=True, text=True, check=True)
    return json.loads(done.stdout)


def on_screen(up, azimuth):
    """The same view by another road: the horizontal direction as a vector, turned to the middle of the window."""
    from math import atan, cos, radians, sin
    scale = HEIGHT / 1.338
    middle = radians(4) + 2 * atan(HEIGHT / 4 / scale)
    a, z = radians(up), radians(azimuth - 180)  # from south towards west
    west, south, high = cos(a) * sin(z), cos(a) * cos(z), sin(a)
    ahead, above = south * cos(middle) + high * sin(middle), high * cos(middle) - south * sin(middle)
    return WIDTH / 2 + 2 * scale * west / (1 + ahead), HEIGHT / 2 - 2 * scale * above / (1 + ahead)


@needs_node
@pytest.mark.parametrize("moment, known", [("2027-01-15T03:00:00Z", WINTER), ("2026-07-15T03:00:00Z", SUMMER)])
def test_the_stars_stand_where_they_are_in_the_real_sky(moment, known):
    stars = look(moment)[0]["stars"]
    for name, place in known.items():
        x, y = on_screen(*place)
        assert min(abs(x - s[0]) + abs(y - s[1]) for s in stars) < 1, name  # 1 px is 0.07 degrees
    assert on_screen(45, 120)[0] < WIDTH / 2 < on_screen(45, 240)[0]  # looking south, east is on the left


@needs_node
def test_the_brightest_star_is_the_largest():
    x, y = on_screen(*WINTER["Sirius"])
    largest = max(look("2027-01-15T03:00:00Z")[0]["stars"], key=lambda s: s[2])
    assert abs(largest[0] - x) + abs(largest[1] - y) < 1


@needs_node
def test_the_day_changes_at_midnight_in_japan_even_on_a_page_left_open():
    morning, night, next_day, same_day = look("2026-12-30T15:00:00Z", "2026-12-31T14:59:59Z", "2026-12-31T15:00:00Z", "2027-01-01T14:59:59Z")
    assert morning == night and night["drawings"] == 1  # nothing is drawn again within a day
    assert next_day["stars"] != night["stars"] and same_day == next_day and same_day["drawings"] == 2


@needs_node
def test_it_is_drawn_again_only_when_the_window_really_changes():
    first, bar, back, turned = look("2027-01-15T03:00:00Z", "390x700", "390x844", "844x390", width=390, height=844)
    assert first == bar == back  # the address bar of a phone comes and goes
    assert turned["drawings"] == 2 and all(0 <= x <= 844 and 0 <= y <= 390 for x, y, _ in turned["stars"])


def test_the_star_list_keeps_its_licence_and_asks_no_other_site():
    licence = (UI / "sky.LICENSE.txt").read_text()
    assert "Copyright (c) 2015, Olaf Frohn" in licence and "Redistributions in binary form" in licence
    assert "Olaf Frohn, BSD 3-Clause" in SKY and "XHIP" in SKY
    # The page's own rules (CSP) refuse style attributes and code made from text.
    assert not re.search(r"https?:|fetch|import|innerHTML|\beval\b|Function|setAttribute\(\"style", SKY)
    assert len(re.search(r'const STARS = "([^"]*)"', SKY)[1]) == 6 * 2521


def test_only_the_bright_stars_move_and_not_for_who_asked_for_less_motion():
    css = (UI / "app.css").read_text()
    assert css.count("animation: twinkle") == 1 and "@media (prefers-reduced-motion: reduce) { .sky i { animation: none; } }" in css


def test_the_sky_is_behind_the_login_like_the_rest(tmp_path):
    import asyncio

    app = create_app(Config(str(tmp_path / "u.db"), (MachineConfig("m", "http://m"),), poll_seconds=60, admin_user="me", admin_hash=hash_password("a long enough password")),
                     httpx.MockTransport(lambda _: httpx.Response(500)))

    async def story():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gate") as http:
            assert (await http.get("/admin/sky.js")).status_code == 401
            answer = await http.get("/admin/sky.js", auth=("me", "a long enough password"))
            assert answer.status_code == 200 and answer.text == SKY and "javascript" in answer.headers["content-type"]
            assert "script-src 'self'" in answer.headers["content-security-policy"]
            page = (await http.get("/admin", auth=("me", "a long enough password"))).text
            assert page.index("/admin/sky.js") < page.index("/admin/app.js")
    asyncio.run(story())
