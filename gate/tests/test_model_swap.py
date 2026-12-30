"""``tsumgi-model``: choosing, downloading, trying, changing and going back, also when it is cut off.

The trial and the change run against the real llama-swap and the gate, with ``fake_llama.py`` as the engine.
"""
import contextlib
import hashlib
import json
import signal
import struct
import subprocess
import sys
import threading
import time
from collections import namedtuple

import httpx
import pytest
from test_end_to_end import HERE, KEY, Stack, until
from test_end_to_end import pytestmark as needs_llama_swap

from tsumgi_gate import model_swap
from tsumgi_gate.config import ConfigError
from tsumgi_gate.gguf import cache_bytes_per_token, read_header
from tsumgi_gate.model_swap import Failed, Stopped, Swap, load

COMMIT = "b" * 40


def gguf(manner="", **about):
    """A file with a real GGUF header. ``manner`` tells fake_llama.py how to behave."""
    word = lambda s: struct.pack("<Q", len(s.encode())) + s.encode()  # noqa: E731
    about = {"block_count": 10, "context_length": 131072, "embedding_length": 1024, "attention.head_count": 16, "attention.head_count_kv": 4, **about}
    values = [word("general.architecture") + struct.pack("<I", 8) + word("toy")]
    for key, value in about.items():
        kind = struct.pack("<IIQ", 9, 4, len(value)) + b"".join(struct.pack("<I", v) for v in value) if isinstance(value, list) else struct.pack("<II", 4, value)
        values.append(word(f"toy.{key}") + kind)
    values.append(word("tokenizer.ggml.tokens") + struct.pack("<IIQ", 9, 8, 3) + word("a") + word("b") + word("c"))
    values.append(word("after") + struct.pack("<II", 4, 7))
    return b"GGUF" + struct.pack("<IQQ", 3, 0, len(values)) + b"".join(values) + b"#" + manner.encode()


def test_a_header_tells_what_a_token_costs():
    whole = gguf()
    header = read_header(whole)
    assert header["after"] == 7 and header["tokenizer.ggml.tokens"] == []
    assert cache_bytes_per_token(header, "f16") == 10 * 4 * (64 + 64) * 2
    assert cache_bytes_per_token(header, "q8_0") == 10 * 4 * 128 * 34 / 32
    some = read_header(gguf(**{"attention.head_count_kv": [4, 0, 0, 4], "attention.key_length": 100, "attention.value_length": 50}))
    assert cache_bytes_per_token(some, "f16") == 8 * 150 * 2
    cut = read_header(whole[:whole.index(b"tokenizer") + 60])
    assert "toy.block_count" in cut and "after" not in cut
    assert read_header(b"<html>" * 9) == read_header(b"GGUF") == {} and cache_bytes_per_token({}, "f16") is None


TOML = '''folder = "{folder}/models"
gate = "http://127.0.0.1:{gate}"
model = "chat-27b"
candidate = "chat-27b-candidate"
server = "{server}"
gpus = [0, 1]
context = 65536
[engine]
cache_type = "q8_0"
tensor_split = "1,1"
'''


@pytest.mark.parametrize(("old", "new", "word"), [
    ('"q8_0"', '"q8_0 --lora /x"', "cache_type"), ("[engine]", "[engine]\nlora = '/x'", "unknown"), ("[engine]", "[engine]\ngpu_layers = true", "gpu_layers"),
    ('"1,1"', '"1,1 --x"', "tensor_split"), ("65536", '"65536"', "context"), ("[0, 1]", "[]", "gpus"), ('"chat-27b-candidate"', '"chat-27b"', "two names"),
    ('folder = "/', 'folder = "', "whole paths"),
])
def test_only_known_settings_reach_the_engine(tmp_path, old, new, word):
    text = TOML.format(folder=tmp_path, gate=1, server="/bin/llama-server")
    (tmp_path / "ok.toml").write_text(text)
    assert load(tmp_path / "ok.toml").engine["cache_type"] == load(HERE.parent / "examples/models.toml").engine["cache_type"] == "q8_0"
    assert old in text
    (tmp_path / "bad.toml").write_text(text.replace(old, new, 1))
    with pytest.raises(ConfigError, match=word):
        load(tmp_path / "bad.toml")


class HuggingFace:
    """Two hosts: the site, which redirects, and its storage. ``files`` maps a path to what is really there."""

    def __init__(self, files, size=None, digest=None, storage="cas-bridge.xethub.hf.co", cut=None):
        self.files, self.size, self.digest, self.storage, self.cut = files, size or {}, digest, storage, cut
        self.fetched = []

    def __call__(self, request):
        path = request.url.path
        if path.startswith("/api/") and "/tree/" in path:
            return httpx.Response(200, json=[{"type": "file", "path": p, "lfs": {"oid": self.digest or hashlib.sha256(b).hexdigest(), "size": self.size.get(p, len(b))}}
                                             for p, b in self.files.items()])
        if path.startswith("/api/"):
            return httpx.Response(200, json={"sha": COMMIT, "cardData": {"license": "mit"}})
        name = path.split(COMMIT + "/")[1]
        if request.url.host == "huggingface.co":
            return httpx.Response(302, headers={"location": f"https://{self.storage}/{COMMIT}/{name}"})
        if "range" in request.headers:
            return httpx.Response(206, content=iter([self.files[name][:1024]]))
        self.fetched.append(name)

        def body():
            yield self.files[name][:100]
            if self.cut:
                self.cut()
            yield self.files[name][100:]
        return httpx.Response(200, content=body())


class SwapStack(Stack):
    first = "chat-27b"

    def models(self):
        (self.folder / "models").mkdir()
        self.config = self.folder / "models.toml"
        command = f"{sys.executable} -m tsumgi_gate.model_command --config {self.config} run"
        about = {"kind": "chat", "gpus": [0, 1], "limits": {"input_tokens": 65536}}
        return {"chat-27b": {"cmd": f"{command} current --port ${{PORT}}", "aliases": ["chat"], "metadata": about},
                "chat-27b-candidate": {"cmd": f"{command} candidate --port ${{PORT}}", "unlisted": True, "ttl": 600}}

    def __init__(self, folder):
        super().__init__(folder)
        self.config.write_text(TOML.format(folder=folder, gate=self.gate_port, server=HERE / "fake_llama.py"))
        (folder / "today.gguf").write_bytes(gguf("today"))
        self.said = []
        self.swap_with().adopt(folder / "today.gguf")

    def swap_with(self, hugging_face=None, **more):
        return Swap(load(self.config), f"http://127.0.0.1:{self.swap_port}", KEY, say=self.said.append, seconds=60,
                    hugging_face=httpx.MockTransport(hugging_face) if hugging_face else None, **more)

    def put(self, manner, name="next.gguf"):
        return self.swap_with(HuggingFace({name: gguf(manner)})).put("o/r")

    def who(self, model="chat-27b"):
        """The file behind the name, asked through the gate."""
        return self.chat("who", model=model).json()["choices"][0]["message"]["content"].split()[0]

    def command(self, *words):
        return subprocess.Popen([sys.executable, "-m", "tsumgi_gate.model_command", "--config", str(self.config), *words],
                                env={**self.env, "LISTEN": f"127.0.0.1:{self.swap_port}"}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


@pytest.fixture(scope="module")
def shared(tmp_path_factory):
    stack = SwapStack(tmp_path_factory.mktemp("swap"))
    yield stack
    stack.stop()


@pytest.fixture
def stack(shared):
    """The model of today in use, nothing else on the disk, whatever the test before did."""
    yield shared
    folder, swap = shared.folder / "models", shared.swap_with()
    (shared.folder / "today.gguf.die").unlink(missing_ok=True)
    if swap.view()["current"]["name"] != "today":
        swap.back()
    for which in ("candidate", "previous"):
        if swap.view().get(which):
            swap.drop(which)
    assert sorted(p.name for p in folder.iterdir()) == ["lock", "state.json"]
    assert shared.who() == "today.gguf"


@needs_llama_swap
def test_choosing_weighs_every_file(stack):
    big = {"next-Q4.gguf": gguf(), "next-Q8.gguf": gguf(), "next-Q6-00001-of-00002.gguf": gguf(), "next-Q6-00002-of-00002.gguf": b"x", "mmproj-F16.gguf": b"x"}
    gib = 1024**3
    size = {"next-Q4.gguf": 16 * gib, "next-Q8.gguf": 30 * gib, "next-Q6-00001-of-00002.gguf": 10 * gib, "next-Q6-00002-of-00002.gguf": 10 * gib + 300 * 1024**2}
    found = stack.swap_with(HuggingFace(big, size)).pick("o/r")
    assert [(f["path"], f["verdict"]) for f in found["files"]] == [("next-Q4.gguf", "fits"), ("next-Q6-00001-of-00002.gguf", "unsure"), ("next-Q8.gguf", "no")]
    assert "計算で確かなのは" in found["files"][1]["note"]
    short = stack.swap_with(HuggingFace({"a.gguf": gguf(context_length=32768)})).pick("o/r")["files"][0]
    assert short["verdict"] == "no" and "32,768" in short["note"]
    odd = stack.swap_with(HuggingFace({"a.gguf": b"not a header"})).pick("o/r")["files"][0]
    assert odd["verdict"] == "unsure"
    with pytest.raises(Failed, match="GGUF"):
        stack.swap_with(HuggingFace({"a.safetensors": b"x"})).pick("o/r")


@needs_llama_swap
def test_a_download_is_kept_only_when_it_is_whole(stack, monkeypatch):
    state = stack.swap_with().state()

    def refused(word, hugging_face, url="o/r", error=Failed):
        swap = stack.swap_with(hugging_face)
        with pytest.raises(error, match=word):
            swap.put(url)
        assert swap.state()["slots"] == state["slots"] and sorted(p.name for p in (stack.folder / "models").iterdir()) == ["lock", "state.json"]
        return hugging_face.fetched

    good = {"next.gguf": gguf("good")}
    refused("SHA-256と違います", HuggingFace(good, digest="a" * 64))
    refused("SHA-256と違います", HuggingFace(good, size={"next.gguf": 200}))  # more than announced
    refused("外（files.example）", HuggingFace(good, storage="files.example"))
    refused("外（evilhf.co）", HuggingFace(good, storage="evilhf.co"))

    def broken():
        raise httpx.ReadError("gone")
    refused("ReadError", HuggingFace(good, cut=broken))
    refused("量子化が複数", HuggingFace({"a-Q4.gguf": b"x", "a-Q8.gguf": b"x"}))
    assert refused("に載りません", HuggingFace(good, size={"next.gguf": 40 * 1024**3})) == []
    with monkeypatch.context() as patch:
        patch.setattr(model_swap.shutil, "disk_usage", lambda _: namedtuple("Usage", "free")(5 * 1000**3))
        assert refused("空きが足りません", HuggingFace(good)) == []
    stopper = HuggingFace(good)
    swap = stack.swap_with(stopper)
    stopper.cut = swap.may_stop.signal
    with pytest.raises(Stopped):
        swap.put("o/r")
    assert "candidate" not in swap.state()["slots"] and not (stack.folder / "models/incoming").exists()

    seen = []
    parts = {f"p/next-0000{n}-of-00002.gguf": gguf("good") for n in (1, 2)}
    slot = stack.swap_with(HuggingFace(parts)).put(f"https://huggingface.co/o/r/blob/{COMMIT}/p/next-00001-of-00002.gguf", {"cache_type": "f16"}, lambda *at: seen.append(at))
    assert slot["name"] == "next" and len(slot["files"]) == 2 and slot["engine"]["cache_type"] == "f16" and seen[-1][0] == seen[-1][1] == slot["bytes"]
    with pytest.raises(Failed, match="drop candidate"):
        stack.put("good")


@needs_llama_swap
def test_a_trial_waits_refuses_compares_and_goes_back(stack):
    stack.put("good")
    assert stack.who() == "today.gguf"
    with pytest.raises(Failed, match="まだ試していません"):
        stack.swap_with().switch()
    results = {}
    slow = threading.Thread(target=lambda: results.update(slow=stack.chat("slow 6", client="patient")))
    slow.start()
    until(lambda: stack.function("chat:chat-27b")["state"] == "busy")
    trial = threading.Thread(target=lambda: results.update(trial=stack.swap_with().attempt("who are you? zq91")))
    trial.start()
    refused = until(lambda: (r := stack.chat("hello", client="late")).status_code != 200 and r)
    assert refused.status_code == 503 and refused.json()["error"]["code"] == "model_held" and refused.headers["retry-after"]
    lend = stack.http.post("/admin/api/lend", json={"machine": "gpu-1", "gpus": [0]}, auth=("me", "a long enough password"))
    assert lend.status_code == 409
    with pytest.raises(Failed, match="別の入れ替え"):
        stack.swap_with().back()
    until(lambda: stack.loaded() == ["chat-27b-candidate"])
    slow.join()
    trial.join()
    assert results["slow"].status_code == 200  # it ran before, so it was not cut
    result = results["trial"]
    assert result["passed"] and len(result["candidate"]["checks"]) == 7, result
    assert result["current"]["answer"].startswith("today.gguf") and result["candidate"]["answer"].startswith("next.gguf")
    assert result["candidate"]["tokens_per_second"] > 0 and result["candidate"]["first_seconds"] > 0
    assert any("終わるのを待っています" in line for line in stack.said)
    assert stack.loaded() == ["chat-27b"] and stack.who() == "today.gguf"
    kept = (stack.folder / "models/state.json").read_text()
    assert "zq91" not in kept and json.loads(kept)["trial"]["passed"]
    assert [m["id"] for m in stack.http.get("/v1/models").json()["data"]] == ["chat-27b"]  # callers never see the candidate


@needs_llama_swap
def test_a_worse_candidate_is_named_and_needs_a_second_word(stack):
    stack.put("nojson")
    done = stack.command("try")
    text = done.communicate(timeout=60)[0]
    assert done.returncode == 1 and "JSON形式で答える: 合格 → 不合格" in text and "今のモデルのままです" in text, text
    assert stack.who() == "today.gguf"
    with pytest.raises(Failed, match="不合格"):
        stack.swap_with().switch()
    stack.swap_with().switch(anyway=True)
    assert stack.who() == "next.gguf"


@needs_llama_swap
def test_a_candidate_that_does_not_start(stack):
    stack.put("dies")
    with pytest.raises(Failed, match="out of memory"):
        stack.swap_with().attempt()
    assert stack.chat("hello").status_code == 200 and stack.who() == "today.gguf"
    with pytest.raises(Failed, match="前のモデルに戻しました"):
        stack.swap_with().switch(anyway=True)
    view = stack.swap_with().view()
    assert stack.who() == "today.gguf" and view["candidate"]["name"] == "next" and "previous" not in view and not view["unfinished"]


@needs_llama_swap
def test_changing_going_back_and_deleting(stack):
    placed = stack.put("good")
    stack.swap_with().attempt()
    with stack.http.stream("POST", "/v1/chat/completions", json={"model": "chat", "stream": True, "messages": [{"role": "user", "content": "hi"}]}) as r:
        names = {json.loads(line[6:])["model"] for line in r.iter_lines() if line.startswith("data: {")}
    assert names == {"chat"} == {stack.chat("hi", model="chat").json()["model"]}  # the engine calls itself chat-27b
    stack.swap_with().switch()
    assert stack.who() == "next.gguf" and "--cache-type-k q8_0" in stack.chat("who").json()["choices"][0]["message"]["content"]
    stack.put("good", "third.gguf")
    with pytest.raises(Failed, match="drop previous"):
        stack.swap_with().switch(anyway=True)
    for which, word in (("current", "だけです"), ("previous", "手で消した後")):  # today's file is not ours to delete
        with pytest.raises(Failed, match=word):
            stack.swap_with().drop(which)
    with pytest.raises(Failed, match="まだあります"):
        stack.swap_with().forget("previous")
    stack.swap_with().back()
    assert stack.who() == "today.gguf" and stack.swap_with().view()["previous"]["name"] == "next"
    asked = stack.command("drop", "previous")
    assert "--yes" in asked.communicate(timeout=20)[0] and asked.returncode == 1
    done = stack.command("drop", "previous", "--yes")
    assert "消し" in done.communicate(timeout=20)[0] and not (stack.folder / "models" / f"next-{COMMIT[:8]}").exists()
    assert "previous" not in stack.swap_with().view() and placed["name"] == "next"


@needs_llama_swap
@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP, signal.SIGKILL])
def test_a_trial_that_is_cut_off(stack, number):
    slot = stack.put("good")
    open(slot["files"][0]["path"] + ".slow", "w").close()
    trial = stack.command("try")
    until(lambda: stack.loaded() == ["chat-27b-candidate"])
    assert stack.chat("hello").status_code == 503
    trial.send_signal(number)
    text = trial.communicate(timeout=60)[0]
    (stack.folder / "models" / f"next-{COMMIT[:8]}" / "next.gguf.slow").unlink()
    if number != signal.SIGKILL:
        assert trial.returncode == 130 and "今のモデルのままです" in text, text
        assert stack.loaded() == ["chat-27b"]
    else:  # nobody told the gate, so it goes on refusing for up to 30 seconds; then the first call swaps
        stack.machine("/v1/chat/completions", model="chat-27b", messages=[{"role": "user", "content": "x"}])
        assert stack.loaded() == ["chat-27b"]
        until(lambda: stack.chat("hello").status_code == 200, 40)
    assert stack.who() == "today.gguf" and "trial" not in stack.swap_with().view()


@needs_llama_swap
def test_a_change_that_is_cut_off_starts_the_old_model(stack):
    slot = stack.put("good")
    slow = slot["files"][0]["path"] + ".slow"
    open(slow, "w").close()
    change = stack.command("switch", "--anyway")
    until(lambda: stack.swap_with().state().get("undo") and stack.loaded() == ["chat-27b"])
    assert not stack.swap_with().view()["unfinished"]
    change.kill()
    change.wait(20)
    assert stack.swap_with().view()["unfinished"] and stack.swap_with().view()["current"]["name"] == "today"
    # As after a power cut: llama-swap itself starts again, and nobody has repaired anything.
    stack.swap.terminate()
    stack.swap.wait(20)
    stack.swap = stack.start_swap()
    until(lambda: stack.machine("/running").status_code == 200)
    told = stack.machine("/v1/chat/completions", model="chat-27b", messages=[{"role": "user", "content": "who"}]).json()
    assert told["choices"][0]["message"]["content"].startswith("today.gguf")
    status = stack.command("status").communicate(timeout=20)[0]
    assert "途中で止まっています" in status and "今: today" in status
    until(lambda: stack.chat("hello").status_code == 200, 70)
    with contextlib.suppress(FileNotFoundError):
        (stack.folder / "models" / f"next-{COMMIT[:8]}" / "next.gguf.slow").unlink()
    with pytest.raises(Failed, match="まだ試していません"):  # the next command first repairs
        stack.swap_with().switch()
    view = stack.swap_with().view()
    assert not view["unfinished"] and view["candidate"]["name"] == "next" and stack.who() == "today.gguf"


@needs_llama_swap
def test_stopping_a_change_puts_the_old_model_back(stack):
    slot = stack.put("good")
    open(slot["files"][0]["path"] + ".slow", "w").close()
    change = stack.command("switch", "--anyway")
    until(lambda: stack.swap_with().state().get("undo") and stack.loaded() == ["chat-27b"])
    (stack.folder / "today.gguf.slow").touch()
    change.send_signal(signal.SIGINT)
    text = next(line for line in change.stdout if "戻します" in line)
    until(lambda: stack.loaded() == ["chat-27b"])
    change.send_signal(signal.SIGINT)  # impatience must not cut the way back
    text += change.communicate(timeout=60)[0]
    (stack.folder / "today.gguf.slow").unlink()
    (stack.folder / "models" / f"next-{COMMIT[:8]}" / "next.gguf.slow").unlink()
    assert change.returncode == 130 and "今のモデルのままです" in text, text
    assert [r["state"] for r in stack.machine("/running").json()["running"]] == ["ready"]  # it stayed until the old model answered
    assert stack.who() == "today.gguf" and stack.swap_with().view()["candidate"]["name"] == "next"


@needs_llama_swap
def test_nothing_starts_when_the_gpu_is_lent_or_the_gate_is_away(stack):
    stack.put("good")
    stack.admin("lend", machine="gpu-1", gpus=[1])
    until(lambda: stack.loaded() == [])
    with pytest.raises(Failed, match="貸しています"):
        stack.swap_with().attempt()
    assert stack.loaded() == []
    stack.admin("return", machine="gpu-1", gpus=[1])
    for headers, status in (({}, 401), ({"authorization": "Bearer guess"}, 401), ({"authorization": f"Bearer {KEY}"}, 404)):
        assert stack.http.post("/machine/hold", json={"model": "nope"}, headers=headers).status_code == status
    lost = stack.swap_with()
    object.__setattr__(lost.settings, "gate", "http://127.0.0.1:1")
    with pytest.raises(Failed, match="入口"):
        lost.attempt()
    with pytest.raises(Failed, match="入口"):
        lost.switch(anyway=True)
    assert stack.who() == "today.gguf" and not stack.swap_with().state().get("undo")


@needs_llama_swap
def test_the_model_in_use_that_does_not_come_back_is_said_loudly(stack, monkeypatch):
    stack.put("good")
    swap = stack.swap_with()
    monkeypatch.setattr(model_swap.time, "sleep", lambda _, sleep=time.sleep: sleep(0.05))
    measure = swap._measure

    def spoil(which, ask):
        if which == "candidate":
            (stack.folder / "today.gguf.die").touch()
        return measure(which, ask)
    monkeypatch.setattr(swap, "_measure", spoil)
    with pytest.raises(Failed, match="戻せませんでした"):
        swap.attempt()
    (stack.folder / "today.gguf.die").unlink()
    assert stack.chat("hello").status_code == 200  # the gate is open again, and nothing had been changed
