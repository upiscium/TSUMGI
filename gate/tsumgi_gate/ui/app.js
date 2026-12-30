"use strict";
// The page draws only from GET /admin/api/overview. A key that is missing there means "nobody
// reported it", and its line is left out: never print a placeholder for it.
// Words are for what is not already on the page: a state that is as it should be is said once, in the
// title, and only the exceptions carry a word of their own.
// Names come from machines, clients and Hugging Face, so every value is set as text, never as HTML.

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
  if (days <= 0) return clock(d);
  if (days === 1) return `昨日 ${clock(d)}`;
  return `${d.getMonth() + 1}/${d.getDate()}`;
}
function since(iso, now) {
  const d = new Date(iso);
  return daysAgo(d, now) > 0 ? `${d.getMonth() + 1}/${d.getDate()}から` : `${clock(d)}から`;
}
function elapsed(iso, now) {
  const seconds = Math.max(0, Math.round((now - new Date(iso)) / 1000));
  return seconds < 90 ? `${seconds}秒` : `${Math.round(seconds / 60)}分`;
}
function bar(ratio, label) {
  const fill = el("span");
  fill.style.width = `${Math.min(100, Math.max(0.6, ratio * 100))}%`;
  return el("div", { class: "meter", role: "img", "aria-label": label }, fill);
}

// ask: the card whose 「貸す」 or 「返す」 was pressed and still needs an answer, as "machine/index".
const state = { data: null, lost: false, open: null, ask: null, sending: false, days: "d7", bench: false };

/* ---- 状態 ---- */
const WORDS = { ready: "使える", asleep: "呼べば動く", busy: "処理中", stopped: "止まっている", lent: "貸し出し中" };
// Ready but not on a GPU: the first call loads it, so it is worth telling apart.
const look = (f) => (f.state === "ready" && f.loaded === false ? "asleep" : f.state);

const quoted = (names) => `「${names.join("」「")}」`;

function limitText(limits) {
  const l = limits || {};
  const parts = [];
  if (l.input_tokens) parts.push(`入力 ${number(l.input_tokens)}トークン`);
  if (l.output_tokens) parts.push(`出力 ${number(l.output_tokens)}トークン`);
  if (l.batch_items) parts.push(`1回に${number(l.batch_items)}件まで`);
  if (l.item_tokens) parts.push(`1件${number(l.item_tokens)}トークンまで`);
  if (l.file_bytes) parts.push(`1回${(l.file_bytes / 1048576).toFixed(1)}MBまで`);
  if (l.input_chars) parts.push(`1回${number(l.input_chars)}文字まで`);
  else if (l.input_bytes) parts.push(`1回${number(l.input_bytes)}バイトまで（日本語で約${Math.floor(l.input_bytes / 3)}文字）`);
  return parts.join("、");
}

function alertText(a) {
  if (a.kind === "failures") {
    return [`「${a.label}」がこの1時間に${number(a.count)}回失敗しました`, a.error || null];
  }
  if (a.kind === "hot_gpu") return [`${a.machine}のGPUが${a.temp_c}℃です`];
  if (a.kind === "low_memory") return [`${a.machine}の空きメモリが${gb(a.free_mb)}GBです`];
  return null;
}

function lead(title, text, bad) {
  return el("div", { class: bad ? "lead bad" : "lead" }, el("h2", null, title), text ? el("p", null, text) : null);
}

function summary(d, now) {
  const all = d.functions;
  const usable = all.filter((f) => f.state === "ready" || f.state === "busy");
  const down = all.filter((f) => f.state === "stopped");
  const lent = all.filter((f) => f.state === "lent");
  if (state.lost) return lead("TSUMGIにつながりません", `下は${clock(new Date(d.generated_at))}の内容です。自動でつなぎ直します。`, true);
  if (!all.length) return lead("機能がまだありません", "機械の設定にモデルを足してください。");
  // A function that stopped within a day is news and leads the page; an older stop is known already.
  const fresh = down.filter((f) => !f.since || now - new Date(f.since) < 86400000);
  const some = (list) => `「${list[0].label}」${list.length > 1 ? `など${list.length}つ` : ""}`;
  const title = fresh.length ? `${some(fresh)}が使えません`
    : usable.length === all.length ? "すべて使えます"
      : !down.length ? `${some(lent)}は貸し出し中です` : usable.length ? `${usable.length}つ使えます` : "使える機能がありません";
  // One sentence per reason: a lost machine takes several functions with it, and their rows are marked.
  const lines = new Set(down.map((f) => `${f.since ? since(f.since, now) : ""}${f.reason}。`));
  return el("div", null, lead(title, [...lines].join(""), fresh.length > 0 || !usable.length), el("ul", { class: "alerts" }, d.alerts.map((a) => {
    const text = alertText(a);
    return text && el("li", { class: `alert ${a.level}` }, el("b", null, text[0]), text[1] ? el("span", null, text[1]) : null);
  })));
}

function functionLine(f) {
  if (f.running) {
    return [f.state === "busy" ? "" : "処理中 ", f.running.client ? `${f.running.client}、` : "", el("span", { "data-since": f.running.since }),
      f.running.count > 1 ? `、${f.running.count}件` : ""];
  }
  const parts = f.refused ? [el("b", { class: "refused" }, `${number(f.refused)}件断りました`), "・"] : [];
  if (!f.last_used) return [...parts, "未使用"];
  return [...parts, "最後は", when(f.last_used.at, new Date(state.data.generated_at)), f.last_used.client ? `、${f.last_used.client}` : ""];
}

function functionRow(f) {
  const open = state.open === f.id;
  const button = el("button", { type: "button", class: "open", "aria-expanded": String(open), "data-open": f.id },
    el("span", { class: `dot ${state.lost ? "off" : look(f)}` }),
    // "使える" is the dot's meaning, so it is only spoken; every other state is also written.
    el("span", null, el("b", null, f.label), state.lost ? null : el("span", { class: look(f) === "ready" ? "spoken" : `word ${look(f)}` }, WORDS[look(f)])),
    el("span", { class: "sub" }, functionLine(f)));
  if (!open) return el("li", null, button);
  const limits = limitText(f.limits);
  const line = (name, ...value) => [el("dt", null, name), el("dd", null, ...value)];
  return el("li", null, button, el("dl", { class: "more" },
    line("呼び方", el("code", null, f.call)),
    line("モデル名", f.models.map((m) => el("span", { class: "model" }, el("code", null, m),
      el("button", { type: "button", class: "copy", "data-copy": m, "aria-label": `${m}をコピー` }, "コピー")))),
    limits ? line("長さ", limits) : null,
    line("機械", f.runs_on.join("、"))));
}

const card = (g) => `${g.index + 1}枚目`;

// The other cards that a two-card model ties to this one, lent or not as asked.
function partners(g, m, lent) {
  return m.gpus.filter((o) => o !== g && Boolean(o.lent) === lent && o.can_run.some((name) => g.can_run.includes(name) && m.shared.includes(name)));
}

function lendButton(action, gpus, text, main) {
  return el("button", { type: "button", class: main ? "go" : "copy", "data-do": action, "data-gpus": gpus.map((g) => g.index).join(","), disabled: state.sending }, text);
}

// What stops working while this card is away: a function that another machine also runs does not.
const stops = (g, d) => d.functions.filter((f) => g.can_run.includes(f.label) && f.runs_on.length === 1);

function question(g, m, d) {
  const others = partners(g, m, Boolean(g.lent));
  const all = [g, ...others].sort((a, b) => a.index - b.index);
  const [action, verb] = g.lent ? ["return", "返す"] : ["lend", "貸す"];
  const names = quoted(stops(g, d).map((f) => f.label));
  const running = stops(g, d).reduce((sum, f) => sum + (f.running ? f.running.count : 0), 0);
  return [
    el("p", null, g.lent ? `${names}は、${all.length}枚とも返すと使えます。` : `返すまで${names}が使えません。${running ? `実行中の${running}件は、終わるまで待ちます。` : ""}`),
    el("div", { class: "row" }, others.length ? lendButton(action, all, `${all.length}枚とも${verb}`, true) : null,
      lendButton(action, [g], others.length ? `1枚だけ${verb}` : verb, !others.length),
      el("button", { type: "button", class: "copy", "data-do": "cancel" }, "やめる"))];
}

function gpuRow(g, m, d, now) {
  const id = `${m.name}/${g.index}`;
  const asked = state.ask === id && !state.lost;
  const free = g.lent && g.lent.state === "free";
  const what = free ? ["貸し出し中", since(g.lent.since, now)]
    : g.lent ? [g.lent.waiting ? `実行中の${g.lent.waiting}件を待っています` : "モデルを降ろしています"]
      : [g.functions.join("、") || "空き"];
  const press = free ? "返す" : g.lent ? "取り消す" : "貸す";
  // An idle card holds a few MB; its size is already in the machine's title.
  const used = g.used_mb !== undefined && (g.lent || g.functions.length || g.used_mb / g.total_mb > 0.05);
  return el("li", { class: g.lent ? "lent" : null },
    el("div", { class: "split" }, el("span", null, el("small", null, card(g)), " ", el("b", null, what[0]), what[1] ? el("small", null, ` ${what[1]}`) : null),
      !state.lost && !asked ? el("button", { type: "button", class: "copy", "data-ask": id, disabled: state.sending, "aria-label": `${m.name}の${card(g)}を${press}` }, press) : null),
    g.used_mb !== undefined ? bar(g.used_mb / g.total_mb, `GPUメモリ ${Math.round((g.used_mb / g.total_mb) * 100)}%`) : null,
    used || g.busy || g.temp_c ? el("div", { class: "muted split" },
      el("span", null, used ? `${gb(g.used_mb)} / ${gb(g.total_mb)} GB` : null),
      el("span", null, g.busy ? "計算中 " : null, g.temp_c ? el("b", { class: "hot" }, `${g.temp_c}℃`) : null)) : null,
    asked ? el("div", { class: "ask", role: "group", "aria-label": `${m.name}の${card(g)}を${press}` }, question(g, m, d)) : null);
}

function machineBlock(m, d, now) {
  const kinds = new Map();
  for (const g of m.gpus) kinds.set(g.name || "GPU", (kinds.get(g.name || "GPU") || 0) + 1);
  const cards = [...kinds].map(([name, count]) => `${name} ${count}枚`).join("、");
  // A name on more than one card is one model that needs them together, so the cards are lent together.
  m.shared = m.gpus.flatMap((g) => g.can_run).filter((name, at, names) => names.indexOf(name) !== at);
  if (m.state !== "up") {
    return el("div", { class: `machine ${m.state}` },
      el("h3", { class: "split" }, m.name, el("small", null, "応答なし")),
      cards ? el("p", { class: "muted" }, cards) : null);
  }
  return el("div", { class: "machine" }, el("h3", { class: "split" }, m.name, el("small", null, cards)),
    m.gpus.length ? el("ul", { class: "gpus" }, m.gpus.map((g) => gpuRow(g, m, d, now))) : null);
}

function renderNow(d, now) {
  const head = (title) => el("h2", { class: "head" }, title);
  $("now").className = state.lost ? "lost" : "";
  $("now").replaceChildren(summary(d, now), el("div", { class: "columns" },
    d.functions.length ? el("section", null, head("機能"), el("ul", { class: "functions" }, d.functions.map(functionRow))) : null,
    d.machines.length ? el("section", null, head("GPUメモリ"), d.machines.map((m) => machineBlock(m, d, now))) : null));
}

/* ---- 利用 ---- */
function renderUsage(d, now) {
  const all = d.usage[state.days];
  const rows = all.filter((u) => state.bench || u.kind !== "bench");
  const failed = rows.reduce((sum, u) => sum + sumOf(u, "failed"), 0);
  const times = rows.reduce((sum, u) => sum + total(u), 0);
  $("usage-head").replaceChildren(lead(times ? `${number(times)}回使われました` : "使われていません", failed ? `うち失敗 ${number(failed)}回` : null));
  $("bench-box").hidden = !all.some((u) => u.kind === "bench");
  $("days-7").setAttribute("aria-pressed", String(state.days === "d7"));
  $("days-30").setAttribute("aria-pressed", String(state.days === "d30"));
  const most = Math.max(1, ...rows.map(total));
  $("usage").replaceChildren(...rows.map((u) => {
    const name = u.client || (u.kind === "bench" ? "計測" : "名前なし");
    const notes = [`最後は${when(u.last_at, now)}`];
    if (sumOf(u, "failed")) notes.push(`失敗 ${number(sumOf(u, "failed"))}${u.last_error ? `（${u.last_error}）` : ""}`);
    if (sumOf(u, "cancelled")) notes.push(`取り消し ${number(sumOf(u, "cancelled"))}`);
    return el("article", { class: u.client ? "client" : "client quiet" },
      // The name sits in its own element so it can shrink and wrap (a bare text node in a flex row keeps
      // its min-content width, and a long name pushed the count off a phone screen).
      el("h3", { class: "split" }, el("span", null, name), el("span", { class: "count" }, `${number(total(u))}回`)),
      bar(total(u) / most, `${total(u)}回`),
      el("p", null, u.by.map((line) => `${line.label || "今は無いモデル"}${u.by.length > 1 ? ` ${number(line.count)}` : ""}`).join("・")),
      el("p", { class: sumOf(u, "failed") ? "failed" : null }, notes.join("・")));
  }));
}

/* ---- 更新 ---- */
let drawn = "";
function draw() {
  const d = state.data;
  if (!d) return;
  const now = new Date(d.generated_at);
  // Redraw only when something changed, so reading, selecting and focus survive the refresh.
  const key = JSON.stringify([{ ...d, generated_at: now.toDateString() }, state.lost, state.open, state.ask, state.sending, state.days, state.bench]);
  if (key !== drawn) {
    drawn = key;
    const focused = Object.entries(document.activeElement?.dataset || {}).map(([name, value]) => `[data-${name}="${CSS.escape(value)}"]`).join("");
    renderNow(d, now);
    renderUsage(d, now);
    if (focused) document.querySelector(focused)?.focus();
  }
  for (const node of document.querySelectorAll("[data-since]")) node.textContent = elapsed(node.dataset.since, now);
  $("updated").textContent = state.lost ? "" : `${clock(now)}に更新`;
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
    if (!state.data) $("now").replaceChildren(lead("TSUMGIにつながりません", "自動でつなぎ直します。", true));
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

async function lend(action, gpus) {
  const asked = state.ask;
  const machine = asked.slice(0, asked.lastIndexOf("/"));
  const cards = gpus.map((index) => card({ index })).join("と");
  state.sending = true;
  draw();
  try {
    const response = await fetch(`/admin/api/${action}`, {
      method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ machine, gpus }),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(body.error);
    state.data = body; // the card itself now says what happened
  } catch (error) {
    const why = error instanceof TypeError || !error.message ? "もう一度押してください" : error.message; // TypeError: no connection
    toast(`${machine}の${cards}を${action === "lend" ? "貸せ" : "返せ"}ませんでした。${why}。`);
  }
  state.sending = false;
  closeQuestion(asked);
}

function closeQuestion(asked) {
  state.ask = null;
  draw();
  document.querySelector(`[data-ask="${CSS.escape(asked)}"]`)?.focus();
}

$("now").addEventListener("keydown", (event) => {
  if (event.key === "Escape" && state.ask && !state.sending) closeQuestion(state.ask);
});
$("now").addEventListener("click", async (event) => {
  const button = event.target.closest("button");
  if (!button) return;
  if (button.dataset.open) {
    state.open = state.open === button.dataset.open ? null : button.dataset.open;
    draw();
  } else if (button.dataset.ask) {
    state.ask = button.dataset.ask;
    const [name, index] = [state.ask.slice(0, state.ask.lastIndexOf("/")), Number(state.ask.slice(state.ask.lastIndexOf("/") + 1))];
    const m = state.data.machines.find((x) => x.name === name);
    const g = m.gpus.find((x) => x.index === index);
    // Ask only when there is something to know first: what stops, or a second card that belongs with this one.
    if (g.lent ? !partners(g, m, true).length : !stops(g, state.data).length) return lend(g.lent ? "return" : "lend", [index]);
    draw();
    document.querySelector(".ask button")?.focus();
  } else if (button.dataset.do === "cancel") {
    closeQuestion(state.ask);
  } else if (button.dataset.do) {
    lend(button.dataset.do, button.dataset.gpus.split(",").map(Number));
  } else if (button.dataset.copy) {
    try {
      await navigator.clipboard.writeText(button.dataset.copy); // needs HTTPS or localhost
      toast("コピーしました");
    } catch {
      toast("コピーできませんでした。モデル名を選んでコピーしてください。");
    }
  }
});
$("days-7").addEventListener("click", () => { state.days = "d7"; draw(); });
$("days-30").addEventListener("click", () => { state.days = "d30"; draw(); });
$("bench").addEventListener("change", (event) => { state.bench = event.target.checked; draw(); });

/* ---- モデルを調べる ---- */
const VERDICTS = { fits_gpu: "載ります", hybrid: "一部をふつうのメモリに置けば載ります（遅い）", too_large: "載りません", unknown: "見積もれません" };
const MARKS = { pass: "OK", warn: "注意", fail: "NG" };

function renderCheck(r) {
  const facts = [["ライセンス", r.license], ["種類", r.gguf && r.gguf.architecture],
    ["長さ", r.gguf && r.gguf.context_length && `${number(r.gguf.context_length)}トークン`]].filter(([, value]) => value);
  const list = (checks) => el("ul", { class: "checks" }, checks.map((c) => el("li", null, el("b", { class: c.status }, MARKS[c.status] || c.status), el("span", null, c.message))));
  const [passed, open] = [r.checks.filter((c) => c.status === "pass"), r.checks.filter((c) => c.status !== "pass")];
  const chosen = new Set(r.selected.map((f) => f.path));
  $("check-result").replaceChildren(...[
    el("p", { class: r.ok ? "alert good" : "alert bad" }, r.ok ? "候補にできます。中身は未確認です。" : "このままでは使えません"),
    open.length ? list(open) : null,
    ...r.fit.map((f) => el("div", { class: "machine" }, el("h3", { class: "split" }, f.machine, el("small", null, VERDICTS[f.verdict] || f.verdict)))),
    facts.length ? el("dl", { class: "more" }, facts.map(([name, value]) => [el("dt", null, name), el("dd", null, value)])) : null,
    passed.length ? el("details", null, el("summary", null, `問題のない項目 ${passed.length}件`), list(passed)) : null,
    r.files.length ? el("details", null, el("summary", null, `GGUF ファイル ${r.files.length}個`), el("ul", { class: "files" }, r.files.map((f) =>
      el("li", { class: chosen.has(f.path) ? "chosen" : null }, el("code", null, f.path), ` ${gb(f.size_bytes / 1048576)}GB`, chosen.has(f.path) ? "（選んだもの）" : null)))) : null,
    r.plan.length ? el("details", null, el("summary", null, "入れる手順"), el("ol", null, r.plan.map((step) => el("li", null, step)))) : null,
  ].filter(Boolean)); // replaceChildren would print a null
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
    if (!response.ok) throw new Error(body.error || "調べられませんでした。もう一度押してください。");
    renderCheck(body);
  } catch (error) {
    $("check-error").textContent = error instanceof TypeError ? "TSUMGIにつながりません。もう一度押してください。" : error.message;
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
