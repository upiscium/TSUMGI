"use strict";
// The page draws only from GET /admin/api/overview. A key that is missing there means "nobody
// reported it", and its line is left out: never print a placeholder for it.
// Names come from Workers, clients and Hugging Face, so every value is set as text, never as HTML.

const REFRESH_MS = 5000;
const $ = (id) => document.getElementById(id);

function el(tag, props, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else node.setAttribute(key, value === true ? "" : String(value));
  }
  for (const child of children.flat(2)) {
    if (child === null || child === undefined || child === false || child === "") continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

const number = (n) => n.toLocaleString("ja-JP");
const gb = (mb) => (mb / 1024).toFixed(1);
const pad = (n) => String(n).padStart(2, "0");
const total = (item) => item.by.reduce((sum, line) => sum + line.count, 0);
const sumOf = (item, key) => item.by.reduce((sum, line) => sum + (line[key] || 0), 0);

function daysAgo(then, now) {
  const midnight = (d) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  return Math.round((midnight(now) - midnight(then)) / 86400000);
}
function clock(d) { return `${d.getHours()}:${pad(d.getMinutes())}`; }
function when(iso, now) {
  const d = new Date(iso);
  const days = daysAgo(d, now);
  if (days <= 0) return `今日 ${clock(d)}`;
  if (days === 1) return `昨日 ${clock(d)}`;
  return `${days}日前（${d.getMonth() + 1}/${d.getDate()}）`;
}
function since(iso, now) {
  const d = new Date(iso);
  return daysAgo(d, now) > 0 ? `${d.getMonth() + 1}/${d.getDate()}から` : `${clock(d)}から`;
}
function elapsed(iso, now) {
  const seconds = Math.max(0, Math.round((now - new Date(iso)) / 1000));
  return seconds < 90 ? `${seconds}秒前` : `${Math.round(seconds / 60)}分前`;
}
function bar(ratio, label) {
  const fill = el("span");
  fill.style.width = `${Math.min(100, Math.max(0.6, ratio * 100))}%`;
  return el("div", { class: "meter", role: "img", "aria-label": label }, fill);
}

const state = { data: null, lost: false, open: null, days: "d7", bench: false };

/* ---- 状態 ---- */
const WORDS = { ready: "使える", busy: "処理中", stopped: "止まっている", off: "止めてある" };

function limitText(limits) {
  const l = limits || {};
  const parts = [];
  if (l.input_tokens) parts.push(`読める量 ${number(l.input_tokens)}トークン`);
  if (l.output_tokens) parts.push(`書ける量 ${number(l.output_tokens)}トークン`);
  if (l.batch_items) parts.push(`1回に${number(l.batch_items)}件まで`);
  if (l.item_tokens) parts.push(`1件${number(l.item_tokens)}トークンまで`);
  if (l.choice_count) parts.push(`選択肢は${number(l.choice_count)}つまで`);
  if (l.file_bytes) parts.push(`1回${(l.file_bytes / 1048576).toFixed(1)}MBまで`);
  if (l.input_chars) parts.push(`1回${number(l.input_chars)}文字まで`);
  else if (l.input_bytes) parts.push(`1回${number(l.input_bytes)}バイトまで（日本語で約${Math.floor(l.input_bytes / 3)}文字）`);
  return parts.join("、");
}

function alertText(a) {
  if (a.kind === "failures") {
    return [`「${a.label}」がこの1時間に${number(a.count)}回失敗しました`, a.error ? `最後の理由は「${a.error}」です。` : null];
  }
  if (a.kind === "hot_gpu") return [`${a.machine}のGPUが${a.temp_c}℃です`, a.labels.length ? `「${a.labels.join("」「")}」が使っています。` : null];
  if (a.kind === "low_disk") return [`${a.machine}のディスクの残りが${gb(a.free_mb)}GBです`, null];
  if (a.kind === "low_memory") return [`${a.machine}のメモリの残りが${gb(a.free_mb)}GBです`, null];
  return null;
}

function lead(title, text, bad) {
  return el("div", { class: bad ? "lead bad" : "lead" }, el("h2", null, title), text ? el("p", null, text) : null);
}

function summary(d, now) {
  const all = d.functions;
  const usable = all.filter((f) => f.state === "ready" || f.state === "busy");
  const down = all.filter((f) => f.state === "stopped");
  const off = all.filter((f) => f.state === "off");
  if (state.lost) {
    return lead("今の状態は分かりません", `${clock(new Date(d.generated_at))}から、TSUMGIの返事がありません。下は、最後に読めた内容です。自動でつなぎ直しています。`, true);
  }
  if (!all.length) return lead("使える機能がまだありません", "モデルの設定を読み込むと、ここに並びます。");
  // A function that stopped within a day is news and leads the page; an older stop is known already.
  const fresh = down.filter((f) => now - new Date(f.since) < 86400000);
  const title = fresh.length ? `「${fresh[0].label}」${fresh.length > 1 ? `など${fresh.length}つ` : ""}が使えません`
    : usable.length === all.length
      ? (all.length === 1 ? `「${all[0].label}」が使えます` : `${all.length}つの機能が全部使えます`)
      : usable.length ? `${all.length}つのうち${usable.length}つの機能が使えます` : "使える機能がありません";
  const lines = [
    ...down.map((f) => `「${f.label}」は${since(f.since, now)}止まっています。${f.reason}。`),
    ...off.map((f) => (f.since ? `「${f.label}」は${since(f.since, now)}止めてあります。` : `「${f.label}」は使えません。${f.reason}。`)),
  ];
  if (fresh.length && usable.length) lines.push(`ほかに${usable.length}つの機能は使えます。`);
  return el("div", null, lead(title, lines.join(""), fresh.length > 0 || !usable.length), el("ul", { class: "alerts" }, d.alerts.map((a) => {
    const text = alertText(a);
    return text && el("li", { class: `alert ${a.level}` }, el("b", null, text[0]), text[1] ? el("span", null, text[1]) : null);
  })));
}

function functionLine(f) {
  if (f.running) {
    const who = f.running.client ? `${f.running.client}の依頼を` : "";
    return [who, el("span", { "data-since": f.running.since }), "から処理中", f.waiting ? `・待ち${f.waiting}件` : ""];
  }
  const parts = [];
  if (f.waiting) parts.push(`待ち${f.waiting}件・`);
  if (!f.last_used) return [...parts, "まだ使われていません"];
  return [...parts, "最後に使ったのは", when(f.last_used.at, new Date(state.data.generated_at)), f.last_used.client ? `、${f.last_used.client}` : ""];
}

function functionRow(f, d) {
  const open = state.open === f.id;
  const button = el("button", { type: "button", class: "open", "aria-expanded": String(open), "data-open": f.id },
    el("span", { class: `dot ${state.lost ? "off" : f.state}` }),
    el("span", null, el("b", null, f.label), state.lost ? null : el("span", { class: `word ${f.state}` }, WORDS[f.state])),
    el("span", { class: "sub" }, functionLine(f)));
  if (!open) return el("li", null, button);
  const limits = limitText(f.limits);
  const line = (name, ...value) => [el("dt", null, name), el("dd", null, ...value)];
  return el("li", null, button, el("dl", { class: "more" },
    line("呼び方", el("code", null, f.call)),
    line("モデル名", f.models.map((m) => el("span", { class: "model" }, el("code", null, m),
      el("button", { type: "button", class: "copy", "data-copy": m, "aria-label": `${m}をコピー` }, "コピー")))),
    limits ? line("使える長さ", limits) : null,
    f.reason ? line("理由", f.reason) : null,
    line("この7日間", `${number(f.uses_7d)}回${d.names_from ? "（計測を除く）" : ""}`),
    f.runs_on ? line("動く場所", f.runs_on.join("、"), el("small", null, `登録名 ${f.workers.join("、")}`)) : null));
}

function gpuRow(g) {
  const what = g.functions.length ? g.functions.join("、") : "TSUMGIでは使っていません";
  return el("li", null,
    el("div", { class: "split" }, el("span", null, what), g.used_mb !== undefined ? el("span", { class: "muted" }, `${gb(g.used_mb)} / ${gb(g.total_mb)} GB`) : null),
    g.used_mb !== undefined ? bar(g.used_mb / g.total_mb, `GPUメモリ ${Math.round((g.used_mb / g.total_mb) * 100)}%`) : null,
    g.busy || g.temp_c ? el("div", { class: "muted" }, g.busy ? "計算中 " : null, g.temp_c ? el("b", { class: "hot" }, `${g.temp_c}℃`) : null) : null);
}

function machineBlock(m, now) {
  const kinds = new Map();
  for (const g of m.gpus) kinds.set(g.name || "GPU", (kinds.get(g.name || "GPU") || 0) + 1);
  const cards = [...kinds].map(([name, count]) => `${name} ${count}枚`).join("、");
  if (m.state !== "up") {
    return el("div", { class: `machine ${m.state}` },
      el("h3", { class: "split" }, m.name, el("small", null, `${since(m.since, now)}${m.state === "off" ? "止めてある" : "応答なし"}`)),
      cards ? el("p", { class: "muted" }, cards) : null);
  }
  return el("div", { class: "machine" }, el("h3", { class: "split" }, m.name, el("small", null, cards)),
    m.gpus.length ? el("ul", { class: "gpus" }, m.gpus.map(gpuRow)) : null,
    m.cpu_functions ? el("p", { class: "muted" }, `GPUを使わないもの：${m.cpu_functions.join("、")}`) : null);
}

function renderNow(d, now) {
  const gpus = d.machines.filter((m) => m.state === "up").flatMap((m) => m.gpus);
  const working = gpus.filter((g) => g.busy).length;
  const head = (title, note) => el("h2", { class: "head" }, title, note ? el("small", null, note) : null);
  $("now").className = state.lost ? "lost" : "";
  $("now").replaceChildren(summary(d, now), el("div", { class: "columns" },
    d.functions.length ? el("section", null, head("機能", "押すと呼び方が出ます"), el("ul", { class: "functions" }, d.functions.map((f) => functionRow(f, d)))) : null,
    d.machines.length ? el("section", null,
      head("機械とGPUメモリ", state.lost || !gpus.some((g) => g.busy !== undefined) ? null : working ? `${working}枚が計算中` : "今は計算していません"),
      d.machines.map((m) => machineBlock(m, now))) : null));
}

/* ---- 利用 ---- */
function renderUsage(d, now) {
  const all = d.usage[state.days];
  const rows = all.filter((u) => state.bench || u.kind !== "bench");
  const named = rows.filter((u) => u.client);
  const nameless = rows.some((u) => !u.client && !u.kind);
  const span = state.days === "d7" ? "この7日間" : "この30日間";
  const failed = rows.reduce((sum, u) => sum + sumOf(u, "failed"), 0);
  const title = !rows.length ? `${span}の利用はありません`
    : !named.length ? `${span}に${number(rows.reduce((sum, u) => sum + total(u), 0))}回使われました`
      : named.length === 1 && !nameless ? `${span}に使ったのは${named[0].client}だけです`
        : `${span}に${named.length}つのサービス${nameless ? "と、名前の無い呼び出し" : ""}がありました`;
  $("usage-head").replaceChildren(lead(title, failed ? `うまくいかなかったのは${number(failed)}回です。` : null));
  $("bench-box").hidden = !all.some((u) => u.kind === "bench");
  $("days-7").setAttribute("aria-pressed", String(state.days === "d7"));
  $("days-30").setAttribute("aria-pressed", String(state.days === "d30"));
  const most = Math.max(1, ...rows.map(total));
  $("usage").replaceChildren(...(rows.length ? rows.map((u) => {
    const name = u.client || (u.kind === "bench" ? "計測" : "名前が付いていない分");
    const notes = [`最後は${when(u.last_at, now)}`];
    if (sumOf(u, "failed")) notes.push(`失敗 ${number(sumOf(u, "failed"))}${u.last_error ? `（最後の理由は「${u.last_error}」）` : ""}`);
    if (sumOf(u, "cancelled")) notes.push(`途中で取り消し ${number(sumOf(u, "cancelled"))}`);
    return el("article", { class: u.client ? "client" : "client quiet" },
      // The name sits in its own element so it can shrink and wrap (a bare text node in a flex row keeps
      // its min-content width, and a long name pushed the count off a phone screen).
      el("h3", { class: "split" }, el("span", null, name), el("span", { class: "count" }, `${number(total(u))}回`)),
      bar(total(u) / most, `${total(u)}回`),
      el("p", null, u.by.map((line) => `${line.label || "今は無いモデル"} ${number(line.count)}`).join("・")),
      el("p", { class: sumOf(u, "failed") ? "failed" : null }, notes.join("・")),
      !u.client && !u.kind ? el("p", null, d.names_from ? `名前の記録は${new Date(d.names_from).getMonth() + 1}/${new Date(d.names_from).getDate()}に始まりました。それより前の分も入っています。` : "サービスが名乗ると、名前ごとに分かれます。") : null);
  }) : [el("p", { class: "empty" }, "使われると、サービスごとの回数と最後の時刻がここに出ます。")]));
}

/* ---- 更新 ---- */
let drawn = "";
function draw() {
  const d = state.data;
  if (!d) return;
  const now = new Date(d.generated_at);
  // Redraw only when something changed, so reading, selecting and focus survive the refresh.
  const key = JSON.stringify([{ ...d, generated_at: now.toDateString() }, state.lost, state.open, state.days, state.bench]);
  if (key !== drawn) {
    drawn = key;
    const focused = document.activeElement?.dataset?.open || document.activeElement?.dataset?.copy;
    renderNow(d, now);
    renderUsage(d, now);
    if (focused) document.querySelector(`[data-open="${CSS.escape(focused)}"], [data-copy="${CSS.escape(focused)}"]`)?.focus();
  }
  for (const node of document.querySelectorAll("[data-since]")) node.textContent = elapsed(node.dataset.since, now);
  $("updated").textContent = state.lost ? `最後に読めたのは${clock(now)}` : `${clock(now)}に更新`;
}

let refreshing = false;
async function refresh() {
  if (refreshing) return;
  refreshing = true;
  try {
    const response = await fetch("/admin/api/overview", { cache: "no-store", signal: AbortSignal.timeout(15000) });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    state.data = await response.json();
    state.lost = false;
  } catch {
    state.lost = true;
    if (!state.data) $("now").replaceChildren(lead("TSUMGIにつながりません", "自動でつなぎ直しています。", true));
  } finally {
    refreshing = false;
  }
  draw();
}

let toastTimer;
function toast(text) {
  $("toast").textContent = text;
  $("toast").hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $("toast").hidden = true; }, 2500);
}

$("now").addEventListener("click", async (event) => {
  const button = event.target.closest("button");
  if (!button) return;
  if (button.dataset.open) {
    state.open = state.open === button.dataset.open ? null : button.dataset.open;
    draw();
  } else if (button.dataset.copy) {
    try {
      await navigator.clipboard.writeText(button.dataset.copy); // needs HTTPS or localhost
      toast("モデル名をコピーしました。");
    } catch {
      toast("コピーできませんでした。モデル名を選んでコピーしてください。");
    }
  }
});
$("days-7").addEventListener("click", () => { state.days = "d7"; draw(); });
$("days-30").addEventListener("click", () => { state.days = "d30"; draw(); });
$("bench").addEventListener("change", (event) => { state.bench = event.target.checked; draw(); });

/* ---- モデルを調べる ---- */
const VERDICTS = { fits_gpu: "載ります", hybrid: "一部をメモリに置けば載る見込み（遅い）", too_large: "載りません", unknown: "見積もれません" };
const MARKS = { pass: "OK", warn: "注意", fail: "NG" };

function renderCheck(r) {
  const facts = [["リポジトリ", r.repo], ["コミット", r.commit], ["ライセンス", r.license || "書かれていません"],
    ["種類", r.gguf && r.gguf.architecture], ["学習時の長さ", r.gguf && r.gguf.context_length && `${number(r.gguf.context_length)}トークン`]];
  const chosen = new Set(r.selected.map((f) => f.path));
  const chat = (f) => ((f.capabilities || []).includes("llm.chat") ? 0 : 1);
  $("check-result").replaceChildren(
    el("p", { class: r.ok ? "alert good" : "alert bad" }, r.ok ? "このモデルは候補にできます。重みの中身は確かめていません。" : "このままでは使えません。下の項目を確かめてください。"),
    ...[...r.fit].sort((a, b) => chat(a) - chat(b) || a.worker_id.localeCompare(b.worker_id)).map((f) => el("div", { class: "machine" },
      el("h3", { class: "split" }, f.worker_id, el("small", null, VERDICTS[f.verdict] || f.verdict)), f.note ? el("p", { class: "muted" }, f.note) : null)),
    el("h2", { class: "head" }, "確かめたこと"),
    el("ul", { class: "checks" }, r.checks.map((c) => el("li", null, el("b", { class: c.status }, MARKS[c.status] || c.status), el("span", null, c.message)))),
    el("dl", { class: "more" }, facts.filter(([, value]) => value).map(([name, value]) => [el("dt", null, name), el("dd", null, value)])),
    r.files.length ? el("details", null, el("summary", null, `GGUF ファイル ${r.files.length}個`), el("ul", { class: "files" }, r.files.map((f) =>
      el("li", { class: chosen.has(f.path) ? "chosen" : null }, el("code", null, f.path), ` ${gb(f.size_bytes / 1048576)}GB`, chosen.has(f.path) ? "（選んだもの）" : null)))) : null,
    r.plan.length ? el("details", null, el("summary", null, "入れる手順（手作業）"), el("ol", null, r.plan.map((step) => el("li", null, step)))) : null);
}

$("check-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = $("check-button");
  button.disabled = true;
  button.textContent = "調べています…";
  $("check-error").hidden = true;
  try {
    const response = await fetch("/admin/api/model-check", {
      method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ url: $("hf-url").value.trim() }),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(body.error || `調べられませんでした（HTTP ${response.status}）。`);
    renderCheck(body);
  } catch (error) {
    $("check-error").textContent = error.message;
    $("check-error").hidden = false;
    $("check-result").replaceChildren();
  } finally {
    button.disabled = false;
    button.textContent = "調べる";
  }
});

/* ---- 画面の切り替え ---- */
function show() {
  const view = ["usage", "model"].includes(location.hash.slice(1)) ? location.hash.slice(1) : "now";
  for (const name of ["now", "usage", "model"]) {
    $(`view-${name}`).hidden = name !== view;
    if (name === view) $(`tab-${name}`).setAttribute("aria-current", "page");
    else $(`tab-${name}`).removeAttribute("aria-current");
  }
}
window.addEventListener("hashchange", show);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
show();
refresh();
setInterval(() => { if (!document.hidden) refresh(); }, REFRESH_MS);
