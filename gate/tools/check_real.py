#!/usr/bin/env python3
"""Ask a real chat model through the gate what stand-ins cannot show, and print one line per check.

    check_real.py http://127.0.0.1:9000 <model> [--tokens 60000] [--seconds 900]

Standard library only. It sends made-up text, changes nothing, and names itself ``bench-check-real``.
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

TOOL = {"type": "function", "function": {
    "name": "set_backup", "description": "Turn the nightly backup on or off.",
    "parameters": {"type": "object", "required": ["enabled", "keep_days"],
                   "properties": {"enabled": {"type": "boolean"}, "keep_days": {"type": "integer"}}}}}


def main() -> int:
    args = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    args.add_argument("url")
    args.add_argument("model")
    args.add_argument("--tokens", type=int, default=60000, help="length of the long request, roughly")
    args.add_argument("--answer-tokens", type=int, default=8192, help="a model that thinks first needs room for that too")
    args.add_argument("--seconds", type=float, default=900)
    args = args.parse_args()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    failed = 0

    def ask(messages, **more):
        body = {"model": args.model, "messages": messages, "max_tokens": args.answer_tokens, "temperature": 0, **more}
        request = urllib.request.Request(f"{args.url}/v1/chat/completions", json.dumps(body).encode(),
                                         {"content-type": "application/json", "x-tsumgi-client": "bench-check-real"})
        return opener.open(request, timeout=args.seconds)

    def answer(messages, **more):
        with ask(messages, **more) as response:
            data = json.load(response)
        return data["choices"][0]["message"], data.get("usage") or {}

    def user(text):
        return [{"role": "user", "content": text}]

    def report(name, check):
        nonlocal failed
        started = time.monotonic()
        try:
            good, note = check()
        except urllib.error.HTTPError as exc:
            good, note = False, f"HTTP {exc.code} {exc.read(300).decode(errors='replace')}"
        except Exception as exc:
            good, note = False, f"{type(exc).__name__}: {exc}"
        failed += not good
        print(f"{'合格' if good else '不合格'}  {name}  {time.monotonic() - started:.1f}秒  {note}", flush=True)

    def short():
        message, _ = answer(user("「はい」とだけ答えてください。"))
        return bool((message.get("content") or "").strip()), repr((message.get("content") or "")[:60])

    def long():
        line = "番号{:06d}の棚には、特に変わった物は置かれていない。\n"
        count = max(10, args.tokens // 18)  # a guess of tokens a line; the reply's usage tells the real length
        text = "".join(line.format(n) for n in range(count))
        middle = len(text) // 2
        text = text[:middle] + "\n合言葉は「紫の灯台」である。\n" + text[middle:]
        message, usage = answer(user(text + "\n上の文章に書かれた合言葉だけを答えてください。"))
        content = message.get("content") or ""
        return "紫の灯台" in content, f"入力{usage.get('prompt_tokens', '不明')}トークン  {content[:60]!r}"

    def tool():
        messages = user("夜のバックアップを有効にして、30日分残してください。")
        message, _ = answer(messages, tools=[TOOL], tool_choice="auto")
        call = (message.get("tool_calls") or [{}])[0]
        got = json.loads(call.get("function", {}).get("arguments") or "null")
        if got != {"enabled": True, "keep_days": 30}:  # "True" as text is the fault that the old TSUMGI repaired
            return False, f"{got!r}"
        messages += [message, {"role": "tool", "tool_call_id": call.get("id", ""), "content": "ok"}]
        after, _ = answer(messages, tools=[TOOL])
        return bool((after.get("content") or "").strip()), f"{got}  続き {(after.get('content') or '')[:40]!r}"

    def stream(tools=False):
        times, done, pieces = [], False, {}
        text = "夜のバックアップを止めてください。残す日数は7日です。" if tools else "1から40まで、読点で区切って書いてください。"
        with ask(user(text), stream=True, **({"tools": [TOOL]} if tools else {})) as response:
            for raw in response:
                if not raw.startswith(b"data: "):
                    continue
                if raw.strip() == b"data: [DONE]":
                    done = True
                    continue
                times.append(time.monotonic())
                data = json.loads(raw[6:])
                if "error" in data:
                    return False, str(data["error"])
                for choice in data.get("choices") or []:
                    for part in choice.get("delta", {}).get("tool_calls") or []:
                        at = part.get("index", 0)
                        pieces[at] = pieces.get(at, "") + (part.get("function", {}).get("arguments") or "")
        spread = times[-1] - times[0] if times else 0
        if tools:
            got = json.loads(pieces.get(0) or "null")
            return done and got == {"enabled": False, "keep_days": 7}, f"{got!r}"
        return done and len(times) > 5 and spread > 0.2, f"{len(times)}回に分かれ、最初から最後まで{spread:.1f}秒"

    def as_json():
        message, _ = answer(user('{"color": "..."} の形のJSONで、空の色を答えてください。'), response_format={"type": "json_object"})
        content = message.get("content") or ""
        return bool(json.loads(content).get("color")), repr(content[:60])  # {"color": ""} has the form and says nothing

    report("短い依頼（降りていれば、載せる時間を含む）", short)
    report("少しずつ届く", stream)
    report("道具を使う（true/false と、結果を渡した後の続き）", tool)
    report("道具を使う（少しずつ届く形）", lambda: stream(tools=True))
    report("JSON形式で答える", as_json)
    report("長い依頼", long)
    print("全部合格しました。" if not failed else f"{failed}項目が不合格です。")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
