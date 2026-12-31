"""Put another model behind the chat name of this GPU machine.

    tsumgi-model status                    what runs, what can be gone back to, how the last trial went
    tsumgi-model pick OWNER/REPO           which files fit this machine
    tsumgi-model put FILE_URL [--set K=V]  download one and check it; nothing stops
    tsumgi-model try [--ask-file FILE]     compare it with the model in use, which is back afterwards
    tsumgi-model switch [--anyway]         use it; the old one stays on the disk
    tsumgi-model back                      use the old one again
    tsumgi-model drop previous|candidate --yes      delete its files
    tsumgi-model forget previous|candidate          after its files were deleted by hand
    tsumgi-model adopt FILE                once, at the start: the file in use today
    tsumgi-model run current|candidate --port N     only for llama-swap

Settings: --config, or /etc/tsumgi-machine/models.toml. LISTEN and LLAMA_SWAP_KEY as for llama-swap.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
from pathlib import Path
from typing import Any

from .config import ConfigError
from .model_swap import SETTINGS, Failed, Settings, Stopped, Swap, check_engine, gb, load


def _setting(text: str) -> tuple[str, Any]:
    key, _, value = text.partition("=")
    pair = key, int(value) if value.isdigit() and key != "tensor_split" else value
    check_engine(dict([pair]))
    return pair


def _arguments() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="tsumgi-model", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    top.add_argument("--config", default="/etc/tsumgi-machine/models.toml")
    to = top.add_subparsers(dest="action", required=True, metavar="ACTION")
    to.add_parser("status").add_argument("--json", action="store_true")
    for name in ("pick", "put"):
        one = to.add_parser(name)
        one.add_argument("url")
        one.add_argument("--set", action="append", type=_setting, default=[], metavar="KEY=VALUE", help=", ".join(SETTINGS))
    to.add_parser("adopt").add_argument("file")
    to.add_parser("try").add_argument("--ask-file", help="a text of your own to compare the answers to; - reads it from here")
    to.add_parser("switch").add_argument("--anyway", action="store_true", help="although the trial failed or never ran")
    to.add_parser("back")
    for name in ("drop", "forget"):
        one = to.add_parser(name)
        one.add_argument("which", choices=("previous", "candidate"))
        if name == "drop":
            one.add_argument("--yes", action="store_true")
    one = to.add_parser("run")
    one.add_argument("which", choices=("current", "candidate"))
    one.add_argument("--port", type=int, required=True)
    return top


def _compare(result: dict[str, Any]) -> None:
    now, new = result["current"], result["candidate"]
    rows = [(a["name"], *("合格" if c["ok"] else "不合格" for c in (a, b))) for a, b in zip(now["checks"], new["checks"], strict=False)]
    for key, label, unit in (("tokens_per_second", "速さ（1秒に作る量）", "トークン"), ("first_seconds", "最初の文字まで", "秒")):
        rows.append((label, *(f"{side[key]}{unit}" if key in side else "測れず" for side in (now, new))))
    print("\n項目: 今 → 候補")
    for label, a, b in rows:
        print(f"  {label}: {a} → {b}")
    for check in new["checks"]:
        if not check["ok"]:
            print(f"  候補の不合格の中身（{check['name']}）: {check['note']}")
    if "answer" in now:
        print(f"\n今の答え:\n{now['answer']}\n\n候補の答え:\n{new['answer']}")
    print(f"\n候補（{result['name']}）は{'全部合格しました' if result['passed'] else '不合格です'}。今のモデルのままです。")


def _status(view: dict[str, Any]) -> None:
    if "current" not in view:
        print("今のモデルがまだ登録されていません。adopt で、使っているファイルを登録してください")
    for which, label in (("current", "今"), ("previous", "前"), ("candidate", "候補")):
        if slot := view.get(which):
            print(f"{label}: {slot['name']}（{gb(slot['bytes'])}）")
    if trial := view.get("trial"):
        print(f"最後に試した物: {trial['name']}、{'合格' if trial['passed'] else '不合格'}（{trial['at']}）")
    if view["unfinished"]:
        print("切り替えが途中で止まっています。モデルは切り替える前の物で動きます。次の操作の時に、記録も元に戻します。")


def _progress() -> Any:
    last = -1

    def show(done: int, total: int) -> None:
        nonlocal last
        if (percent := done * 100 // total) // 5 != last:
            last = percent // 5
            print(f"  {percent}%（{gb(done)} / {gb(total)}）", flush=True)
    return show


def _act(swap: Swap, args: argparse.Namespace) -> int:
    match args.action:
        case "status":
            print(json.dumps(swap.view(), ensure_ascii=False, indent=1)) if args.json else _status(swap.view())
        case "pick":
            found = swap.pick(args.url, dict(args.set))
            print(f"{found['repo']}（ライセンス: {found['license'] or '書かれていません'}）")
            for file in found["files"]:
                print(f"{ {'fits': '○', 'unsure': '△', 'no': '×'}[file['verdict']]} {gb(file['bytes'])}  {file['note']}\n    {found['repo']}/blob/{found['commit']}/{file['path']}")
        case "adopt":
            print(f"{swap.adopt(args.file)['name']} を今のモデルとして登録しました")
        case "put":
            print(f"{swap.put(args.url, dict(args.set), _progress())['name']} を置き、SHA-256を確かめました。今のモデルのままです")
        case "try":
            ask = sys.stdin.read() if args.ask_file == "-" else Path(args.ask_file).read_text() if args.ask_file else None
            result = swap.attempt(ask)
            _compare(result)
            return 0 if result["passed"] else 1
        case "switch":
            print(f"{swap.switch(args.anyway)['name']} に切り替えました。前のモデルは残してあり、back で戻せます")
        case "back":
            print(f"{swap.back()['name']} に戻しました")
        case "drop" if not args.yes:
            slot = swap.view().get(args.which)
            print(f"消すには --yes を付けてください: {slot['name']}（{gb(slot['bytes'])}）" if slot else "消す物がありません")
            return 1
        case "drop":
            slot = swap.drop(args.which)
            print(f"{slot['name']} を消し、{gb(slot['bytes'])}空けました")
        case "forget":
            print(f"{swap.forget(args.which)['name']} の登録を外しました")
    return 0


def main() -> int:
    args = _arguments().parse_args()
    try:
        settings: Settings = load(args.config)
        if args.action == "run":
            command = Swap(settings).command(args.which, args.port)
            os.execv(command[0], command)
        swap = Swap(settings, f"http://{os.environ.get('LISTEN', '127.0.0.1:8080')}", os.environ.get("LLAMA_SWAP_KEY", ""), say=lambda text: print(text, flush=True))
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):  # HUP: the terminal went away
            signal.signal(number, swap.may_stop.signal)
        return _act(swap, args)
    except (ConfigError, Failed, OSError) as exc:
        print(f"できませんでした: {exc}", file=sys.stderr)
        return 1
    except Stopped:
        print("止めました。今のモデルのままです", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
