"""One page out of two: this gate's own facts and those of the old TSUMGI's page, while both are in use."""
import asyncio
import base64
import copy
import json
import logging
import re
import time
from pathlib import Path

import httpx
import pytest

from tsumgi_gate import old_console
from tsumgi_gate.__main__ import create_app
from tsumgi_gate.auth import hash_password
from tsumgi_gate.config import Config, ConfigError, MachineConfig, load
from tsumgi_gate.overview import _iso

PASSWORD = "a long enough password"
basic = lambda user, password: "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()  # noqa: E731
LOGIN = basic("me", PASSWORD)
UI = Path(old_console.__file__).with_name("ui")
NOW = time.time()
ago = lambda seconds: _iso(NOW - seconds)  # noqa: E731
line = lambda function, label, count, **more: {"count": count, "function": function, "label": label, **more}  # noqa: E731
CHAT, CODER = "llm.chat:m27", "llm.chat:coder"


def old_page():
    """What the old TSUMGI answers: `build_overview` in src/tsumgi/control/overview.py."""
    function = lambda key, label, where, **more: {"id": key, "label": label, "models": ["x"], "call": "POST /", "uses_7d": 1, "workers": ["w"],  # noqa: E731
                                                  "runs_on": [where], "state": "ready", **more}
    gpu = lambda *labels, **more: {"functions": list(labels), "name": "GTX 1080 Ti", "used_mb": 9000, "total_mb": 11264, "busy": False, **more}  # noqa: E731
    return {
        "generated_at": ago(1), "names_from": ago(9), "alerts": [],
        "functions": [
            function(CHAT, "文章を作る", "big", last_used={"at": ago(100), "client": "notes"}),
            function(CODER, "コードを書く", "rack", last_used={"at": ago(9000)}),
            function("text.embed", "検索用に数値化する", "voice", last_used={"at": ago(8000)}),
            function("audio.synthesize", "文字を読み上げる", "voice", state="off", reason="正常に止められています", since=ago(50), last_used={"at": ago(7000), "client": "reader"}),
            function("decision.system_one", "選択肢から選ぶ", "voice"),
            {"id": "llm.chat:gone", "label": "gone", "models": ["gone"], "call": "POST /", "uses_7d": 0, "state": "off", "reason": "動かす機械が登録されていません"},
        ],
        "machines": [
            {"name": "big", "state": "up", "gpus": [gpu("文章を作る"), gpu("文章を作る")]}, {"name": "rack", "state": "up", "gpus": [gpu("コードを書く")]},
            {"name": "voice", "state": "up", "gpus": [gpu("検索用に数値化する", "選択肢から選ぶ")], "cpu_functions": ["文字を読み上げる"]},
            {"name": "attic", "state": "stopped", "since": ago(9e6), "gpus": [{"functions": [], "name": "GTX 1080 Ti"}]},
        ],
        "usage": {w: [
            {"client": "notes", "last_at": ago(100), "by": [line(CHAT, "文章を作る", 14)]},
            {"last_at": ago(7000), "by": [line("audio.synthesize", "文字を読み上げる", 5, failed=1), {"count": 2}], "last_error": "時間切れ"},
            {"kind": "bench", "last_at": ago(7000), "by": [line(CODER, "コードを書く", 100)]},
        ] for w in ("d7", "d30")},
    }


class Both:
    """The gate with a llama-swap machine "voice" and the old TSUMGI, whose page is ``self.page``."""

    def __init__(self, folder, console="http://old-page:9"):
        self.page, self.status, self.wait, self.dead, self.asked, self.more = old_page(), 200, 0.0, set(), [], {}
        chat = lambda i, **more: {"id": i, "kind": "chat", **more}  # noqa: E731
        self.app = create_app(Config(str(folder / "u.db"), (
            MachineConfig("voice", "http://voice"),
            MachineConfig("旧", "http://old:9", "openai", "key", (chat("m27", name="文章生成"), chat("coder", name="Coder"), {"id": "e", "kind": "embedding"}), console),
        ), poll_seconds=60, admin_user="me", admin_hash=hash_password(PASSWORD)), httpx.MockTransport(self.answer))
        self.fleet = self.app.state.fleet

    async def answer(self, request):
        self.asked.append(request)
        if request.url.host in self.dead:
            raise httpx.ConnectError("no")
        match request.url.host, request.url.path:
            case "old-page", "/admin/api/overview":
                await asyncio.sleep(self.wait)
                return httpx.Response(self.status, json=self.page, headers={"location": "http://elsewhere/", **self.more})
            case "voice", "/v1/models":
                about = lambda kind, **more: {"meta": {"llamaswap": {"kind": kind, **more}}}  # noqa: E731
                return httpx.Response(200, json={"data": [{"id": "stt", **about("transcription", gpus=[0])}, {"id": "tts", **about("speech")}]})
            case "voice", "/running":
                return httpx.Response(200, json={"running": [{"model": "stt"}]})
            case "voice", "/metrics":
                return httpx.Response(200, text='llamaswap_gpu_memory_used_bytes{id="0",name="NVIDIA GeForce GTX 1080 Ti"} 1e9\nllamaswap_gpu_memory_total_bytes{id="0",name="NVIDIA GeForce GTX 1080 Ti"} 1.1e10\n')
        return httpx.Response(200, json={})

    def run(self, story):
        async def go():
            async with self.app.router.lifespan_context(self.app), httpx.AsyncClient(
                    transport=httpx.ASGITransport(self.app), base_url="http://gate", headers={"authorization": LOGIN}) as self.http:
                await story()
        asyncio.run(go())

    async def look(self, again=False):
        if again:  # as if the page had asked five seconds later
            self.console._asked_at = float("-inf")
        response = await self.http.get("/admin/api/overview")
        assert response.status_code == 200, response.text
        page = response.json()
        self.functions, self.machines = {f["id"]: f for f in page["functions"]}, {m["name"]: m for m in page["machines"]}
        return page

    @property
    def console(self):
        return self.app.state.console

    def reads(self):
        return [r for r in self.asked if r.url.path == "/admin/api/overview"]


@pytest.fixture
def both(tmp_path):
    return Both(tmp_path)


def test_one_page(both):
    async def story():
        page = await both.look()
        assert [(f["label"], f["state"], f["runs_on"]) for f in page["functions"]] == [
            ("文章生成", "ready", ["big"]), ("音声生成", "ready", ["voice"]), ("Embedding", "ready", ["voice"]), ("Coder", "ready", ["rack"]), ("文字起こし", "ready", ["voice"])]
        assert both.functions["chat:m27"]["last_used"]["client"] == "notes" and both.functions["speech"]["last_used"] == {"at": ago(7000), "client": "reader"}
        # The old TSUMGI is not a machine of its own any more, and one that is off and serves nothing here is left out.
        assert list(both.machines) == ["big", "rack", "voice"] and all(m["state"] == "up" for m in page["machines"])
        assert [(g["index"], g["functions"], g["used_mb"]) for g in both.machines["big"]["gpus"]] == [(0, ["文章生成"], 9000), (1, ["文章生成"], 9000)]
        assert both.machines["voice"]["gpus"][0]["functions"] == ["文字起こし", "Embedding"]  # not the decision model, which nothing here can call
        assert both.machines["voice"]["gpus"][0]["used_mb"] == 954  # the machine itself knows better than the old page
        assert not any("can_lend" in g for m in page["machines"] for g in m["gpus"])
        assert "missing" not in page["usage"] and page["alerts"] == []
    both.run(story)


def test_without_a_console_nothing_changes(tmp_path):
    both = Both(tmp_path, console=None)

    async def story():
        page = await both.look()
        assert not both.reads() and both.console is None
        assert list(both.machines) == ["voice", "旧"] and page["machines"][0]["gpus"][0]["can_lend"]
    both.run(story)


def test_what_the_old_page_says_about_a_function_wins(both):
    chat, coder, embed, *_ = both.page["functions"]
    chat |= {"state": "stopped", "reason": "bigから応答がありません", "since": ago(600)}
    both.page["machines"][0] = {"name": "big", "state": "stopped", "since": ago(600), "gpus": [{"functions": [], "name": "RTX 3060"}]}
    coder |= {"state": "busy", "running": {"since": ago(30), "client": "kagari"}}
    embed |= {"state": "off", "reason": "正常に止められています", "since": ago(60)}

    async def story():
        await both.look()
        f = both.functions
        assert {k: f["chat:m27"][k] for k in ("state", "reason", "since")} == {"state": "stopped", "reason": "bigが応答していません", "since": ago(600)}
        assert (f["chat:coder"]["state"], f["chat:coder"]["running"]) == ("busy", {"since": ago(30), "client": "kagari"})
        assert (f["embedding"]["state"], f["embedding"]["reason"]) == ("stopped", "「Embedding」は正常に止められています")
        assert f["speech"]["state"] == "ready"  # the old one is off, but this one has moved
        assert both.machines["big"] == {"name": "big", "state": "stopped", "since": ago(600), "gpus": [{"index": 0, "functions": [], "can_run": [], "name": "RTX 3060"}]}
        both.page["functions"] = [x for x in both.page["functions"] if x["id"] != CODER]
        await both.look(again=True)
        assert both.functions["chat:coder"]["reason"] == "旧に「Coder」がありません"
    both.run(story)


def test_a_machine_that_both_pages_know_is_lost_once(both):
    both.dead.add("voice")
    both.page["functions"][2] |= {"state": "stopped", "reason": "voiceから応答がありません", "since": ago(300)}

    async def story():
        both.fleet.machines["voice"].since = NOW - 310
        both.fleet.machines["voice"].models = old_console_models(both)
        page = await both.look()
        assert {(f["reason"], f["since"]) for f in page["functions"] if f["state"] == "stopped"} == {("voiceが応答していません", ago(310))}
        assert both.functions["embedding"]["state"] == "stopped" and both.machines["voice"]["state"] == "stopped"
    both.run(story)


def old_console_models(both):
    from tsumgi_gate.fleet import read_models
    return read_models(both.fleet.machines["voice"], {"data": [{"id": "tts", "meta": {"llamaswap": {"kind": "speech"}}}]})


def test_the_old_tsumgi_stops_and_comes_back(both):
    async def story():
        await both.look()
        both.dead.add("old")
        await both.fleet.poll_all()
        asked = len(both.reads())
        page = await both.look(again=True)
        assert len(both.reads()) == asked  # nobody waits for a server that is known to be gone
        assert {both.functions[k]["state"] for k in ("chat:m27", "chat:coder", "embedding")} == {"stopped"}
        assert both.functions["chat:m27"]["reason"] == "旧が応答していません" and both.functions["speech"]["state"] == "ready"
        assert both.functions["chat:m27"]["last_used"]["client"] == "notes"
        assert both.machines["big"] == {"name": "big", "state": "unknown", "gpus": [{"index": i, "functions": [], "can_run": [], "name": "GTX 1080 Ti"} for i in (0, 1)]}
        assert both.machines["voice"]["gpus"][0]["functions"] == ["文字起こし"] and page["usage"]["missing"] == "旧"
        both.dead.clear()
        await both.fleet.poll_all()
        page = await both.look(again=True)
        assert both.functions["chat:m27"]["state"] == "ready" and "missing" not in page["usage"]
    both.run(story)


def test_after_a_restart_with_the_old_tsumgi_gone_the_page_does_not_say_that_all_is_well(both):
    both.dead.add("old")

    async def story():
        await both.look()
        assert both.machines["旧"] == {"name": "旧", "state": "stopped", "gpus": []}
    both.run(story)


def test_a_slow_answer_does_not_hold_the_page(both, monkeypatch):
    monkeypatch.setattr(old_console, "PATIENCE", 0.1)

    async def story():
        both.wait = 0.4
        started = time.monotonic()
        page = await both.look()
        assert time.monotonic() - started < 0.35
        assert both.functions["chat:m27"]["state"] == "unknown" and both.functions["chat:m27"]["reason"] == "旧の状態を読めません"
        assert both.machines["旧"]["state"] == "unknown" and both.functions["speech"]["state"] == "ready" and page["usage"]["missing"] == "旧"
        await asyncio.gather(*(both.look(again=True) for _ in range(3)))
        assert len(both.reads()) == 1  # still the same read, for every open page
        await asyncio.sleep(0.4)
        await both.look()
        assert both.functions["chat:m27"]["state"] == "ready"
        both.wait = 5
        await both.look(again=True)
        assert both.functions["chat:m27"]["state"] == "ready"  # one slow answer changes nothing on the page
        monkeypatch.setattr(old_console, "FRESH", 0.0)
        await both.look()
        assert both.functions["chat:m27"]["state"] == "unknown" and both.machines["big"]["state"] == "unknown"
    both.run(story)


def test_a_read_that_never_ends_is_given_up(both, monkeypatch):
    monkeypatch.setattr(old_console, "LIMIT", 0.1)

    async def story():
        both.wait = 60
        await both.look()
        assert both.console.trouble == "TimeoutError" and both.functions["chat:m27"]["state"] == "unknown"
        both.wait = 0
        await both.look(again=True)
        assert both.functions["chat:m27"]["state"] == "ready"
    both.run(story)


def test_a_busy_old_page_is_asked_again_when_it_says_so(both):
    both.status, both.more = 429, {"retry-after": "1"}

    async def story():
        await both.look()
        assert both.functions["chat:m27"]["state"] == "unknown"
        both.status = 200
        await asyncio.sleep(1.1)
        await both.look(again=True)
        assert both.functions["chat:m27"]["state"] == "ready"
    both.run(story)


@pytest.mark.parametrize("status", [401, 403, 429])
def test_a_refused_login_is_not_repeated(both, status, caplog):
    both.status = status

    async def story():
        for _ in range(3):
            await both.look(again=True)
        assert len(both.reads()) == 1 and both.functions["chat:m27"]["state"] == "unknown"
        assert [r.getMessage() for r in caplog.records if "cannot be read" in r.getMessage()] == [f"旧: its page cannot be read: HTTP {status}"]
        both.status, both.console._quiet_until = 200, float("-inf")
        await both.look(again=True)
        assert both.functions["chat:m27"]["state"] == "ready"
    both.run(story)


@pytest.mark.parametrize("page", [[], {}, {"functions": None}, "x", {**old_page(), "machines": [{"name": "a"}]}, {**old_page(), "functions": [{"id": CHAT, "label": 3}]}])
def test_an_answer_of_another_shape_is_no_answer(both, page):
    both.page = page

    async def story():
        await both.look()
        assert both.functions["chat:m27"]["state"] == "unknown"
    both.run(story)


def test_the_login_goes_to_the_old_page_only_and_is_not_kept(both, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)

    async def story():
        await both.http.get("/admin/api/overview", headers={"authorization": basic("me", "not that one")})
        assert not both.reads()  # a wrong login never leaves the gate
        both.status = 302
        await both.look()
        both.status = 200
        await both.look(again=True)
        await both.http.post("/v1/chat/completions", json={"model": "m27", "messages": []})
        assert [str(r.url) for r in both.asked if r.headers.get("authorization") == LOGIN] == ["http://old-page:9/admin/api/overview"] * 2
        assert LOGIN not in repr(vars(both.console)) and PASSWORD not in repr(vars(both.console))
    both.run(story)
    kept = b"".join(p.read_bytes() for p in tmp_path.iterdir()) + caplog.text.encode()
    assert PASSWORD.encode() not in kept and LOGIN[6:].encode() not in kept


def test_a_call_is_counted_once(both):
    def add(client, kind, model, machine, status="succeeded", error=None, times=1):
        for _ in range(times):
            both.fleet.store.db.execute("INSERT INTO calls (started_at, client, kind, model, machine, status, error) VALUES (?, ?, ?, ?, ?, ?, ?)",
                                        (NOW - 60, client, kind, model, machine, status, error))

    async def story():
        add("notes", "chat", "m27", "旧", times=3)  # three of the old page's 14
        add("notes", "chat", "m27", "旧", "failed", "timeout")
        add("notes", "chat", "m27", "旧", "failed", "unreachable", times=2)  # the old one never heard of these
        add(None, "speech", "tts", "voice", times=4)
        add("new", "transcription", "stt", "voice")
        both.page["alerts"] = [{"level": "bad", "kind": "failures", "function": CHAT, "label": "文章を作る", "count": 2, "error": "時間切れ"},
                               {"level": "bad", "kind": "failures", "function": "decision.system_one", "label": "選択肢から選ぶ", "count": 1}]
        page = await both.look()
        usage = [(u.get("client"), u.get("kind"), [(b.get("label"), b["count"], b.get("failed")) for b in u["by"]]) for u in page["usage"]["d7"]]
        assert usage == [("notes", None, [("文章生成", 16, 2)]), ("new", None, [("文字起こし", 1, None)]),
                         (None, None, [("音声生成", 9, 1), (None, 2, None)]), (None, "bench", [("Coder", 100, None)])]
        # Three calls failed here within the hour, two of them also there: that is one alert.
        assert [(a["label"], a["count"]) for a in page["alerts"]] == [("文章生成", 3), ("選択肢から選ぶ", 1)]
        both.fleet.machines["旧"].up = False
        page = await both.look()
        assert [(u.get("client"), sum(b["count"] for b in u["by"])) for u in page["usage"]["d7"]] == [("notes", 6), ("new", 1), (None, 4)]
    both.run(story)


def test_a_hot_gpu_and_a_full_disk_there_are_shown_here(both):
    both.page["machines"][1]["gpus"][0]["temp_c"] = 91
    both.page["alerts"] = [{"level": "warn", "kind": "hot_gpu", "machine": "rack", "temp_c": 91, "labels": ["コードを書く"]},
                           {"level": "warn", "kind": "low_disk", "machine": "voice", "free_mb": 900}, {"level": "warn", "kind": "low_disk", "machine": "attic", "free_mb": 1}]

    async def story():
        page = await both.look()
        assert [(a["kind"], a["machine"]) for a in page["alerts"]] == [("hot_gpu", "rack"), ("low_disk", "voice")]
        assert both.machines["rack"]["gpus"][0]["temp_c"] == 91
    both.run(story)


def test_two_cards_of_one_name_are_not_guessed_apart():
    ours = [{"name": "A", "functions": []}, {"name": "A", "functions": []}, {"name": "B", "functions": ["x"]}]
    old_console._share(ours, copy.deepcopy([{"name": "A", "functions": ["y"]}, {"name": "B", "functions": ["x", "z"]}]))
    assert [g["functions"] for g in ours] == [[], [], ["x", "z"]]


OLD = 'database = "x"\n[[machines]]\nname = "old"\nurl = "http://old"\nkind = "openai"\nmodels = [{ id = "a", kind = "chat" }]\n'


@pytest.mark.parametrize("text, words", [
    (OLD + 'console = "ftp://old"', "console must be"), (OLD + "console = 3", "console must be"),
    ('database = "x"\n[[machines]]\nname = "a"\nurl = "http://a"\nconsole = "http://a"', "only for kind"),
    (OLD + 'console = "http://old"\n' + OLD.split("\n", 1)[1].replace('"old"', '"two"') + 'console = "http://two"', "only one machine"),
])
def test_a_console_in_the_config(tmp_path, text, words):
    (tmp_path / "c.toml").write_text(text)
    with pytest.raises(ConfigError, match=words):
        load(tmp_path / "c.toml")
    (tmp_path / "c.toml").write_text(OLD + 'console = "http://old:9000/"')
    assert load(tmp_path / "c.toml").machines[0].console == "http://old:9000"


def test_the_page_loads_only_its_own_files(both):
    async def story():
        css = await both.http.get("/admin/app.css")
        fonts = re.findall(r'url\("([^"]+)"\)', css.text)
        assert len(fonts) == 6 and not re.search(r"https?:|@import", css.text + (UI / "index.html").read_text())
        assert "font-src 'self'" in css.headers["content-security-policy"] and css.headers["cache-control"] == "no-store"
        for path in fonts:
            font = await both.http.get(path)
            assert font.status_code == 200 and font.content[:4] == b"wOF2" and font.headers["cache-control"].startswith("private")
            refused = await both.http.get(path, headers={"authorization": ""})
            assert refused.status_code == 401 and refused.headers["cache-control"] == "no-store"
        assert (await both.http.get("/admin/fonts/characters.txt")).status_code == 404
    both.run(story)


def test_every_character_of_the_page_is_in_its_fonts():
    known = set((UI / "fonts/characters.txt").read_text())
    texts = [re.sub(r"^\s*//.*$", "", (UI / name).read_text(), flags=re.M) for name in ("index.html", "app.js")]
    texts += [Path(old_console.__file__).with_name(f"{name}.py").read_text() for name in ("overview", "old_console", "fleet", "admin")]
    texts.append(json.dumps(old_page(), ensure_ascii=False))
    missing = {c for c in "".join(texts) if c > "\x7f"} - known
    assert missing <= {"℃"}, "run scripts/subset_fonts.py"  # the font has no ℃; the device's is used
