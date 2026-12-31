"""The parts that need no llama-swap: settings, the password, reading odd answers, the page's JSON."""
import asyncio
import base64
import json
import time

import httpx
import pytest

from tsumgi_gate.__main__ import create_app
from tsumgi_gate.auth import MAX_FAILURES, Door, hash_password, parse_hash
from tsumgi_gate.config import Config, ConfigError, MachineConfig, load
from tsumgi_gate.fleet import Fleet, Machine, read_metrics, read_models
from tsumgi_gate.overview import build
from tsumgi_gate.store import Store

HASH = hash_password("a long enough password", b"0" * 16)
BASE = 'database = "x"\n[[machines]]\nname = "a"\nurl = "http://gpu-1:8080"\n'


@pytest.mark.parametrize(("text", "word"), [
    ("[[machines]]\nname='a'\nurl='http://a'", "database"), ('database="x"', "machine"), (BASE + "surprise = 1", "unknown"),
    ("port = true\n" + BASE, "port"), (BASE.replace("http:", "ftp:"), "url"), (BASE + "[admin]\nuser='me'", "password_hash"),
    (BASE + "[admin]\nuser='me'\npassword_hash='plain'", "password_hash"), (BASE + "token_file='/nowhere'", "token_file"),
    (BASE + "[[machines]]\nname='a'\nurl='http://b'", "own name"), (BASE + "kind='openai'", "models"),
])
def test_a_wrong_setting_is_named(tmp_path, text, word):
    (tmp_path / "c.toml").write_text(text)
    with pytest.raises(ValueError, match=word):
        load(tmp_path / "c.toml")


def test_the_example_loads(tmp_path):
    from pathlib import Path
    text = (Path(__file__).parents[1] / "examples/gate.toml").read_text()
    (tmp_path / "gpu-1.key").write_text("secret\n")
    (tmp_path / "c.toml").write_text(text.replace("PASTE_THE_HASH_HERE", HASH).replace("/etc/tsumgi-gate", str(tmp_path)))
    config = load(tmp_path / "c.toml")
    assert [(m.kind, m.token) for m in config.machines] == [("llama-swap", "secret"), ("openai", None)]


def request(header=None, peer="10.0.0.9", forwarded=None):
    from starlette.requests import Request
    headers = [(b"authorization", header.encode())] if header else []
    if forwarded:
        headers.append((b"x-forwarded-for", forwarded.encode()))
    return Request({"type": "http", "headers": headers, "client": (peer, 1), "method": "GET", "path": "/"})


def basic(user, password):
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def test_the_password_and_the_brake():
    now = [0.0]
    door = Door("me", HASH, frozenset({"10.0.0.1"}), clock=lambda: now[0])
    ask = lambda *a, **k: asyncio.run(door.refuse(request(*a, **k)))
    good, bad = basic("me", "a long enough password"), basic("me", "wrong")
    assert ask(good) is None and ask(basic("you", "a long enough password")).status_code == 401
    for _ in range(MAX_FAILURES + 2):  # the first visit has no password and is not a guess
        assert ask(None, "10.0.0.7").status_code == 401
    assert ask(good, "10.0.0.7") is None
    for _ in range(MAX_FAILURES):
        assert ask(bad, "10.0.0.8", forwarded="1.1.1.1").status_code == 401
    assert ask(good, "10.0.0.8").status_code == 429  # not the proxy, so its header is not believed
    assert ask(good, "10.0.0.1", forwarded="2.2.2.2") is None
    now[0] = 301
    assert ask(good, "10.0.0.8") is None
    for wrong in ("scrypt$1$8$1$AA==$AA==", "x", HASH.replace("16384", "1048576")):
        with pytest.raises(ValueError, match="password_hash"):
            parse_hash(wrong)


def test_odd_answers_from_a_machine_do_not_hide_the_good_ones():
    machine = Machine(MachineConfig("a", "http://a"))
    listed = {"data": [None, {"id": 3}, {"id": "ok", "meta": {"llamaswap": {"gpus": "zero", "limits": [], "aliases": None}}},
                       {"id": "odd", "meta": {"llamaswap": {"kind": "painting"}}}, {"id": "far", "meta": {"llamaswap": {"type": "peer"}}}, {"id": "bare"}]}
    assert list(read_models(machine, listed)) == ["ok", "bare"] and read_models(machine, None) == {}
    # The same four readings under both forms of labels that llama-swap has used (249 and 280).
    for labels in ('id="1",name="NVIDIA RTX 4090",uuid="GPU-1"', 'gpu="pci:0",id="1",name="NVIDIA RTX 4090"'):
        gpus, memory = read_metrics(f'# HELP x\nllamaswap_gpu_memory_used_bytes{{{labels}}} 1.048576e+06\nllamaswap_memory_total_bytes 2097152\nnoise\n')
        assert gpus == {1: {"name": "NVIDIA RTX 4090", "used_mb": 1.0}} and memory is None


def app_with(tmp_path, answers, **more):
    seen = []

    def machine(req):
        seen.append(req)
        return answers(req)
    config = Config(str(tmp_path / "u.db"), (MachineConfig("old", "http://old", "openai", "key", ({"id": "m27", "kind": "chat"}, {"id": "e", "kind": "embedding"})),),
                    poll_seconds=60, **more)
    return create_app(config, httpx.MockTransport(machine)), seen


def test_the_old_tsumgi_as_a_machine(tmp_path):
    """During the move the 27B stays behind the old TSUMGI: names, token and its own fields must reach it."""
    app, seen = app_with(tmp_path, lambda r: httpx.Response(200, json={"path": r.url.path}), client_token="secret", admin_user="me", admin_hash=HASH)

    async def go():
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gate") as http:
            body = {"model": "m27", "messages": []}
            assert (await http.post("/v1/chat/completions", json=body)).status_code == 401
            http.headers["authorization"] = "Bearer secret"
            for name in ("kagari", "No Good"):
                assert (await http.post("/v1/chat/completions", json=body, headers={"x-tsumgi-client": name})).json() == {"path": "/v1/chat/completions"}
            await http.post("/v1/embeddings", json={"model": "e", "input": "a", "x_tsumgi_input_type": "query"})
            assert [r.headers.get("x-tsumgi-client") for r in seen if r.method == "POST"] == ["kagari", None, None]
            assert all(r.headers["authorization"] == "Bearer key" for r in seen)
            assert json.loads(seen[-1].content)["x_tsumgi_input_type"] == "query"
            for path, body, status in (("chat/completions", b"[]", 400), ("chat/completions", b'{"model":"e"}', 400), ("audio/transcriptions", b"x", 400)):
                assert (await http.post(f"/v1/{path}", content=body)).status_code == status, (path, body)
            page = (await http.get("/admin/api/overview", headers={"authorization": basic("me", "a long enough password")})).json()
            assert {f["id"] for f in page["functions"]} == {"chat:m27", "embedding"} and all("loaded" not in f for f in page["functions"])
            assert page["usage"]["d7"][0]["client"] == "kagari" and "client" not in page["usage"]["d7"][1]
            signed = {"authorization": basic("me", "a long enough password")}
            assert (await http.get("/admin", headers=signed)).status_code == 200 and (await http.get("/admin")).status_code == 401
            foreign = {**signed, "sec-fetch-site": "cross-site"}
            assert (await http.post("/admin/api/lend", json={"machine": "old", "gpus": [0]}, headers=foreign)).status_code == 403
            assert (await http.post("/admin/api/lend", content=b"{}", headers=signed)).status_code == 403
            assert (await http.post("/admin/api/lend", json={"machine": "old", "gpus": [0]}, headers=signed)).status_code == 400
    asyncio.run(go())


def test_a_model_is_weighed_against_each_machine():
    from tsumgi_gate.model_check import HuggingFaceClient, ModelCheckError, check_model
    size = 20 * 1024**3
    files = [{"type": "file", "path": f"m-{q}.gguf", "lfs": {"oid": "a" * 64, "size": size}} for q in ("Q4", "Q8")]

    def hugging_face(req):
        return httpx.Response(200, json=files if "/tree/" in req.url.path else {"sha": "b" * 40, "cardData": {"license": "mit"}})
    machines = [{"name": n, "vram_mb": v, "ram_mb": r} for n, v, r in (("big", 24576, 0), ("mixed", 12288, 32768), ("small", 11264, 8192), ("silent", 0, 0))]
    check = lambda text: asyncio.run(check_model(text, machines, HuggingFaceClient(transport=httpx.MockTransport(hugging_face))))
    one = check("https://huggingface.co/o/r/blob/main/m-Q4.gguf")
    assert one["ok"] and [f["verdict"] for f in one["fit"]] == ["fits_gpu", "hybrid", "too_large", "unknown"] and len(one["plan"]) == 3
    several = check("o/r")
    assert not several["ok"] and "量子化が複数" in next(c["message"] for c in several["checks"] if c["status"] == "warn")
    with pytest.raises(ModelCheckError):
        check("https://example.com/o/r")


def test_a_wrong_key_is_named_once_in_the_log(tmp_path, caplog):
    app, _ = app_with(tmp_path, lambda r: httpx.Response(401))
    fleet = app.state.fleet
    asyncio.run(fleet.poll_all())
    asyncio.run(fleet.poll_all())
    assert [r.getMessage() for r in caplog.records if "does not answer" in r.getMessage()] == ["old does not answer: HTTP 401"]


def test_without_a_password_there_is_no_page(tmp_path):
    app, _ = app_with(tmp_path, lambda r: httpx.Response(200))
    assert not any(route.path.startswith("/admin") for route in app.routes)


def test_the_page_counts_and_leaves_out_what_nobody_reported(tmp_path):
    store = Store(str(tmp_path / "u.db"))
    fleet = Fleet(Config("", (MachineConfig("a", "http://a"),)), store)
    machine, now = fleet.machines["a"], time.time()
    machine.models = read_models(machine, {"data": [{"id": "m", "name": "文章生成", "meta": {"llamaswap": {"gpus": [0]}}}]})
    add = lambda client, status, age, error=None: store.db.execute(
        "INSERT INTO calls (started_at, client, kind, model, status, error) VALUES (?, ?, 'chat', 'm', ?, ?)", (now - age, client, status, error))
    add("kagari", "succeeded", 60)
    add("kagari", "failed", 30, "timeout")
    add("bench-a", "failed", 10 * 86400, "timeout")
    add("bench-b", "succeeded", 60)
    add("bench-b", "failed", 20, "bad_request")
    add(None, "succeeded", 20 * 86400)
    add("old", "succeeded", 40 * 86400)
    add("kagari", "refused", 5)
    page = build(fleet, now)
    assert [(u.get("client"), u.get("kind"), sum(b["count"] for b in u["by"])) for u in page["usage"]["d30"]] == [("kagari", None, 2), (None, None, 1), (None, "bench", 3)]
    assert [u.get("client") for u in page["usage"]["d7"]] == ["kagari", None]
    function = page["functions"][0]
    assert function["state"] == "stopped" and "since" not in function and function["last_used"]["client"] == "kagari"
    assert page["machines"] == [{"name": "a", "state": "stopped", "gpus": [{"index": 0, "functions": [], "can_run": ["文章生成"], "can_lend": True}]}]
    assert page["alerts"] == [{"level": "bad", "kind": "failures", "label": "文章生成", "count": 1, "error": "時間切れ"}]


def test_a_call_cut_by_a_restart_is_a_failure(tmp_path):
    store = Store(str(tmp_path / "u.db"))
    store.begin("kagari", "chat", "m", "a")
    store.close()
    row = Store(str(tmp_path / "u.db")).usage(time.time())[0]
    assert (row["status"], row["last_error"]) == ("failed", "interrupted")
