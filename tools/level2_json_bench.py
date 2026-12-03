#!/usr/bin/env python3
"""Level-2-like benchmark (plan, assess, compose; Japanese JSON, no response_format, no thinking).

Usage: level2_json_bench.py <base_url> <model> [rounds]. Prints strict-JSON, schema and negation/number fidelity rates and tokens per second per stage. Synthetic facts, not real Level 2 prompts."""
import json, random, re, sys, time, urllib.request

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8080"
MODEL = sys.argv[2] if len(sys.argv) > 2 else "m"
N = int(sys.argv[3]) if len(sys.argv) > 3 else 6
random.seed(7)

# (fact sentence, [tokens that must survive], negation marker that must survive or None)
FACTS = [
    ("申込の締切は3月15日で、延長はありません。", ["3月15日"], "ません"),
    ("参加費は無料ではなく、1,200円かかります。", ["1,200", "1200"], "ではなく"),
    ("定員は48名で、当日の飛び込み参加はできません。", ["48"], "できません"),
    ("会場は東館ではなく西館の3階、305号室です。", ["305", "3階"], "ではなく"),
    ("保証期間は購入から24か月で、水没による故障は対象外です。", ["24"], "対象外"),
    ("返品は商品到着後7日以内に限られ、開封後は受け付けません。", ["7日"], "受け付けません"),
    ("管理者の承認がない場合、127.5万円を超える発注はできません。", ["127.5"], "できません"),
    ("この薬は12歳未満には使用しないでください。1回の量は2錠です。", ["12歳", "2錠"], "しないで"),
    ("営業時間は午前9時から午後6時までで、水曜日は休業です。", ["9時", "6時"], "休業"),
    ("再発行には本人確認書類が必要で、郵送のみの申請は認められません。", [], "認められません"),
]
QUESTIONS = ["申込の締切と延長の可否は", "参加費はいくらですか", "定員と当日参加の可否は", "会場はどこですか", "保証期間と対象外の故障は", "返品できる期間と条件は", "管理者承認なしで発注できる上限は", "この薬を使えない年齢と1回の量は", "営業時間と休業日は", "再発行の手続きの条件は"]
FILLER = [
    "この資料は担当部署が年度ごとに更新しており、最新の版は共有フォルダに保管されている。",
    "過去の問い合わせでは手続きの流れについての質問が多く、案内文書の改訂が検討された。",
    "関連する規程は別紙にまとめられているが、細則は部署ごとに運用が異なる場合がある。",
    "担当者の異動に伴い連絡先が変更されることがあるため、利用前に確認することが望ましい。",
    "システムの保守作業により、一部の機能が夜間に利用できなくなることがある。",
]


def excerpts(fact_idx, k=12):
    items = []
    for i in range(k):
        text = random.choice(FILLER) + random.choice(FILLER)
        items.append({"id": i + 1, "text": text})
    pos = random.randrange(k)
    items[pos]["text"] = FILLER[0] + FACTS[fact_idx][0] + FILLER[1]
    return items, pos + 1


def call(system, user, max_tokens):
    body = {"model": MODEL, "temperature": 0.2, "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    req = urllib.request.Request(URL + "/v1/chat/completions", json.dumps(body).encode(),
                                 {"content-type": "application/json"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=300) as r:
        data = json.load(r)
    dt = time.time() - t0
    content = data["choices"][0]["message"]["content"]
    with open("/tmp/l2raw-" + MODEL + ".jsonl", "a") as f:
        f.write(json.dumps({"user": user[-400:], "out": content}, ensure_ascii=False) + "\n")
    return content, data.get("usage", {}), dt


def parse(text):
    """strict first; fenced second."""
    try:
        return json.loads(text), "strict"
    except Exception:
        pass
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        try:
            return json.loads(m.group(1)), "fenced"
        except Exception:
            pass
    return None, "invalid"


SYS = "あなたは文書検索パイプラインの一段です。指示された形式のJSONだけを出力し、説明文やコードブロックは付けません。"


def plan_case(i):
    q = ["次回の講習会の費用と締切を教えてください", "返品の条件と期限はどうなっていますか",
         "西館で開催される行事の会場と定員は", "この製品の保証でカバーされない故障は何ですか"][i % 4]
    user = (f"質問: {q}\n次のJSONだけを出力してください: "
            '{"queries": [検索クエリの文字列を2〜4個], "needs_more": true または false}')
    out, usage, dt = call(SYS, user, 300)
    obj, mode = parse(out)
    ok = (isinstance(obj, dict) and isinstance(obj.get("queries"), list) and 2 <= len(obj["queries"]) <= 4
          and all(isinstance(x, str) and x for x in obj["queries"]) and isinstance(obj.get("needs_more"), bool))
    return dict(stage="plan", mode=mode, schema=bool(ok), fidelity=None, usage=usage, dt=dt)


def assess_case(i):
    fi = i % len(FACTS)
    items, pos = excerpts(fi)
    ex = "\n".join(f"[{e['id']}] {e['text']}" for e in items)
    user = (f"質問: {QUESTIONS[fi]}\n抜粋:\n{ex}\n"
            '12件すべての抜粋について質問に関係するかを判定し、次のJSONだけを出力してください: '
            '{"assessments": [{"id": 番号, "relevant": true または false, "reason": "20字程度"}], "sufficient": true または false}')
    out, usage, dt = call(SYS, user, 600)
    obj, mode = parse(out)
    schema = False
    fid = None
    if isinstance(obj, dict) and isinstance(obj.get("assessments"), list) and isinstance(obj.get("sufficient"), bool):
        a = obj["assessments"]
        schema = (len(a) >= 1 and all(isinstance(x, dict) and isinstance(x.get("id"), int)
                  and isinstance(x.get("relevant"), bool) and isinstance(x.get("reason"), str) for x in a))
        if schema:
            fid = any(x["id"] == pos and x["relevant"] for x in a)  # the true source excerpt is judged relevant
    return dict(stage="assess", mode=mode, schema=bool(schema), fidelity=fid, usage=usage, dt=dt)


def compose_case(i):
    fi = i % len(FACTS)
    fact, must, neg = FACTS[fi]
    items, pos = excerpts(fi)
    ex = "\n".join(f"[{e['id']}] {e['text']}" for e in items)
    user = (f"質問: {QUESTIONS[fi]}\n抜粋:\n{ex}\n"
            "抜粋だけを根拠に、自分の言葉で言い換えて回答してください。否定表現と数値は変えないでください。"
            '次のJSONだけを出力してください: {"answer": "回答文", "citations": [使った抜粋の番号]}')
    out, usage, dt = call(SYS, user, 1200)
    obj, mode = parse(out)
    schema = isinstance(obj, dict) and isinstance(obj.get("answer"), str) and obj["answer"].strip() != "" \
        and isinstance(obj.get("citations"), list) and all(isinstance(x, int) for x in obj["citations"])
    fid = None
    if schema:
        ans = obj["answer"]
        nums_ok = (not must) or any(m in ans for m in must)
        # accept near-synonyms of the negation marker
        negs = {"ません": ["ません", "できない", "不可", "ない"], "ではなく": ["ではなく", "でなく", "ではない", "違"],
                "できません": ["できません", "できない", "不可", "ない"], "対象外": ["対象外", "対象になりません", "保証されません", "含まれません", "ない"],
                "受け付けません": ["受け付けません", "受付できません", "受け付けない", "できません", "不可", "ない"],
                "しないで": ["しないで", "使用しない", "使えません", "禁止", "ない"], "休業": ["休業", "休み", "営業しない", "ない"],
                "認められません": ["認められません", "認められない", "できません", "不可", "ない"]}[neg]
        fid = bool(nums_ok and any(n in ans for n in negs))
    return dict(stage="compose", mode=mode, schema=bool(schema), fidelity=fid, usage=usage, dt=dt)


results = []
for i in range(N):
    for fn in (plan_case, assess_case, compose_case):
        try:
            results.append(fn(i))
        except Exception as e:  # noqa
            results.append(dict(stage=fn.__name__, mode="error", schema=False, fidelity=None, usage={}, dt=0, err=str(e)[:80]))

for stage in ("plan", "assess", "compose"):
    rs = [r for r in results if r["stage"] == stage]
    if not rs:
        continue
    n = len(rs)
    strict = sum(r["mode"] == "strict" for r in rs)
    fenced = sum(r["mode"] == "fenced" for r in rs)
    sch = sum(r["schema"] for r in rs)
    fid = [r["fidelity"] for r in rs if r["fidelity"] is not None]
    comp = sum(r["usage"].get("completion_tokens", 0) for r in rs)
    dt = sum(r["dt"] for r in rs)
    print(f"{stage:8s} n={n} strict_json={strict} fenced={fenced} schema_ok={sch} "
          f"fidelity={sum(fid)}/{len(fid)} avg_s={dt/n:.1f} tok/s={comp/dt if dt else 0:.1f} avg_out_tok={comp/n:.0f}")
