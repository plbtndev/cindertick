"use strict";
/* Cindertick — mobile UI for the Alpaca trading bot. Vanilla JS, no build step. */

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];

const state = {
  view: "dashboard",
  period: "1M",
  orderStatus: "all",
  kinds: "trade,signal,risk,error,system,settings",
  settings: null,
  catalog: null,
  timer: null,
  status: null,
  account: null, // the last one we saw: /status has none while Alpaca can't be reached
};

// ------------------------------------------------------------------ utils
const esc = (v) =>
  String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

const usd = (n, opts = {}) =>
  n == null || isNaN(n)
    ? "—"
    : Number(n).toLocaleString("en-US", { style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 2, ...opts });
const signed = (n, f = usd) => (n == null ? "—" : (n > 0 ? "+" : n < 0 ? "−" : "") + f(Math.abs(n)));
const pct = (n, d = 2) => (n == null ? "—" : `${n > 0 ? "+" : n < 0 ? "−" : ""}${Math.abs(n).toFixed(d)}%`);
const qty = (n) => (n == null ? "—" : Number(n).toLocaleString("en-US", { maximumFractionDigits: 4 }));
const tone = (n) => (n > 0 ? "up" : n < 0 ? "down" : "");

function ago(ts) {
  if (!ts) return "—";
  const t = typeof ts === "number" ? ts * 1000 : Date.parse(ts);
  const s = Math.round((Date.now() - t) / 1000);
  if (s < -60) return "in " + dur(-s);
  if (s < 45) return "just now";
  return dur(s) + " ago";
}
function dur(s) {
  if (s < 90) return `${Math.max(1, Math.round(s / 60))}m`;
  if (s < 3600) return `${Math.round(s / 60)}m`;
  if (s < 86400 * 2) return `${Math.round(s / 3600)}h`;
  return `${Math.round(s / 86400)}d`;
}
function until(ts) {
  if (!ts) return "—";
  const t = typeof ts === "number" ? ts * 1000 : Date.parse(ts);
  const s = Math.round((t - Date.now()) / 1000);
  return s <= 30 ? "now" : "in " + dur(s);
}
function clockTime(ts) {
  const d = new Date(typeof ts === "number" ? ts * 1000 : ts);
  const today = new Date().toDateString() === d.toDateString();
  return today
    ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
    : d.toLocaleDateString([], { month: "short", day: "numeric" }) + " " + d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function toast(msg, err = false) {
  const el = document.createElement("div");
  el.className = "toast" + (err ? " err" : "");
  el.textContent = msg;
  $("#toasts").appendChild(el);
  setTimeout(() => el.remove(), err ? 5000 : 2800);
}

function confirmSheet(title, body, okLabel = "Confirm") {
  const d = $("#confirm");
  $("#confirm-title").textContent = title;
  $("#confirm-body").textContent = body;
  $("#confirm-ok").textContent = okLabel;
  d.returnValue = "cancel"; // it keeps its last value, and Escape doesn't set one
  d.showModal();
  return new Promise((res) => d.addEventListener("close", () => res(d.returnValue === "ok"), { once: true }));
}

// -------------------------------------------------------------------- api
async function api(path, { method = "GET", body } = {}) {
  const res = await fetch("/api" + path, {
    method,
    credentials: "same-origin",
    headers: { "X-Requested-With": "fetch", ...(body ? { "Content-Type": "application/json" } : {}) },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (res.status === 401 && path !== "/login") {
    showLogin();
    throw new Error("Signed out");
  }
  let data = null;
  try { data = await res.json(); } catch { /* empty */ }
  if (!res.ok) throw new Error((data && data.detail) || `${res.status} ${res.statusText}`);
  return data;
}

// ------------------------------------------------------------------- auth
function showLogin() {
  stopPolling();
  $("#app").hidden = true;
  $("#login").hidden = false;
  setTimeout(() => $("#login-password").focus(), 50);
}
function showApp() {
  $("#login").hidden = true;
  $("#app").hidden = false;
  go(state.view);
}

$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("#login-error").textContent = "";
  const btn = e.submitter || $("#login-form button");
  btn.disabled = true;
  try {
    await api("/login", { method: "POST", body: { password: $("#login-password").value } });
    $("#login-password").value = "";
    showApp();
  } catch (err) {
    $("#login-error").textContent = err.message;
  } finally {
    btn.disabled = false;
  }
});

$("#logout").addEventListener("click", async () => {
  await api("/logout", { method: "POST" }).catch(() => {});
  showLogin();
});

// -------------------------------------------------------------- navigation
function go(view) {
  state.view = view;
  $$(".view").forEach((v) => (v.hidden = v.dataset.view !== view));
  $$("#tabbar button").forEach((b) => b.classList.toggle("on", b.dataset.tab === view));
  window.scrollTo({ top: 0 });
  refresh();
  startPolling();
}
$$("#tabbar button").forEach((b) => b.addEventListener("click", () => go(b.dataset.tab)));

function startPolling() {
  stopPolling();
  const every = state.view === "settings" ? 30000 : 15000;
  state.timer = setInterval(() => document.visibilityState === "visible" && refresh(true), every);
}
function stopPolling() {
  if (state.timer) clearInterval(state.timer);
  state.timer = null;
}
document.addEventListener("visibilitychange", () => document.visibilityState === "visible" && !$("#app").hidden && refresh(true));

async function refresh(quiet = false) {
  const jobs = [loadStatus()];
  if (state.view === "dashboard") jobs.push(loadAccount(), loadChart(), loadSignals());
  if (state.view === "positions") jobs.push(loadPositions());
  if (state.view === "orders") jobs.push(loadOrders());
  if (state.view === "activity") jobs.push(loadEvents());
  if (state.view === "settings" && !quiet) jobs.push(loadSettings(), loadAccount());
  const results = await Promise.allSettled(jobs);
  const failed = results.find((r) => r.status === "rejected" && r.reason?.message !== "Signed out");
  if (failed && !quiet) console.warn(failed.reason);
}

// ------------------------------------------------------------------ status
// A Map, because it compares keys exactly: ["paper"] or "toString" is not a mode.
const MODES = new Map(Object.entries({
  live: { chip: "LIVE", css: "chip-live", about: "Live — real money", does: "place REAL orders with real money on your live account" },
  paper: { chip: "PAPER", css: "chip-paper", about: "Paper trading", does: "place orders on your paper account" },
}));
async function loadStatus() {
  const s = await api("/status");
  if (state.account && s.account && s.account !== state.account) {
    location.reload(); // another account: nothing on this page is right any more
    throw new Error("The Alpaca account has changed");
  }
  state.account = s.account || state.account;
  state.status = s;

  const known = MODES.get(s.mode);
  const mode = $("#mode-chip");
  mode.textContent = known ? known.chip : "MODE UNKNOWN";
  mode.className = "chip " + (known ? known.css : "chip-live");
  $("#about-mode").textContent = known ? known.about : "Unknown";
  const canTrade = !!known && !!s.account;

  const mk = $("#market-chip");
  if (s.clock) {
    mk.textContent = s.clock.is_open ? "Market open" : "Closed";
    mk.className = "chip " + (s.clock.is_open ? "chip-open" : "chip-quiet");
    mk.title = s.clock.is_open ? `Closes ${clockTime(s.clock.next_close)}` : `Opens ${clockTime(s.clock.next_open)}`;
  } else {
    mk.textContent = "—";
  }

  const banner = $("#broker-banner");
  banner.hidden = !s.broker_error;
  banner.textContent = s.broker_error ? `Not connected to Alpaca: ${s.broker_error}` : "";

  const e = s.engine;
  const bare = Object.values(e.unprotected || {});
  const warn = $("#unprotected-banner");
  warn.hidden = !bare.length;
  warn.textContent = bare.length ? `UNPROTECTED: ${bare.join(" ")}` : "";

  const lost = s.unknown_buys || [];
  $("#unknown-buys").hidden = !lost.length;
  $("#unknown-buys").innerHTML = lost
    .map(
      (o) => `<p>The bot lost track of a buy of ${esc(qty(o.qty))} ${esc(o.symbol)}: Alpaca doesn't show the order, or not all of its shares. It won't buy ${esc(o.symbol)} until this is clear. Look at your orders and positions in Alpaca.</p>
        <button class="btn btn-ghost btn-sm" data-release="${esc(o.id)}">It isn't at Alpaca</button>`
    )
    .join("");

  const card = $("#bot-card");
  card.classList.toggle("is-on", s.enabled);
  card.classList.toggle("is-halted", !!e.halted);
  $("#bot-toggle").checked = s.enabled;
  // Starting needs a known account, live or paper. Pausing always works.
  $("#bot-toggle").disabled = !canTrade && !s.enabled;
  let label = s.enabled ? "Running" : "Paused";
  if (s.enabled && e.halted) label = "Halted · loss limit";
  else if (s.enabled && s.clock && !s.clock.is_open) label = "Waiting for open";
  if (e.busy) label = "Scanning…";
  $("#bot-state").textContent = label;
  $("#bot-strategy").textContent = `${s.strategy} · ${s.timeframe}`;
  $("#bot-last").textContent = ago(e.last_run);
  $("#bot-next").textContent = s.enabled ? until(e.next_run) : "—";
  $("#bot-summary").textContent = e.last_summary || "";
  $("#bot-error").textContent = e.last_error || "";
  if (!state.running) {
    $("#run-now").textContent = s.enabled ? "Run cycle now" : "Scan signals (dry run)";
    $("#run-now").disabled = !canTrade;
  }
  return s;
}

// Ask the server again right before a confirmation: it may have been restarted with
// other keys, or switched on or off from another device, since the last poll. Actions
// send `account` back, and the server refuses if it has changed while the dialog was open.
async function freshStatus() {
  const s = await loadStatus();
  if (!MODES.has(s.mode)) throw new Error("Can't tell whether this is a live or paper account");
  if (!s.account) throw new Error(s.broker_error || "Can't reach your Alpaca account");
  return s;
}

$("#unknown-buys").addEventListener("click", async (e) => {
  const id = e.target.closest("[data-release]")?.dataset.release;
  if (!id) return;
  try {
    const { account } = await freshStatus();
    if (!(await confirmSheet("Not at Alpaca?", "Only confirm if you looked in Alpaca and this order, or the shares that are missing, aren't there. The bot may then buy this symbol again.", "It isn't there"))) return;
    await api(`/orders/unknown/${encodeURIComponent(id)}/release`, { method: "POST", body: { account } });
    toast("Released");
  } catch (err) {
    toast(err.message, true);
  }
  loadStatus().catch(() => {});
});

$("#bot-toggle").addEventListener("change", async (e) => {
  const on = e.target.checked;
  try {
    let account;
    if (on) {
      const s = await freshStatus();
      account = s.account;
      if (!(await confirmSheet("Start auto-trading?", `The bot will ${MODES.get(s.mode).does} during market hours.`, "Start"))) {
        e.target.checked = false;
        return;
      }
    }
    const r = await api("/bot/enable", { method: "POST", body: { enabled: on, account } });
    if (r.in_flight) toast("Paused, but one order was still being sent. Check Orders.", true);
    else toast(on ? "Auto-trading on" : "Auto-trading paused");
  } catch (err) {
    e.target.checked = !on;
    toast(err.message, true);
  }
  loadStatus().catch(() => {});
});

$("#run-now").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  state.running = true;
  btn.disabled = true;
  try {
    const s = await freshStatus();
    if (s.enabled && !(await confirmSheet("Run a cycle now?", `If there are signals, the bot will ${MODES.get(s.mode).does} right away.`, "Run now"))) return;
    btn.textContent = "Scanning…";
    const r = await api("/bot/run", { method: "POST", body: { dry_run: !s.enabled, account: s.account } });
    if (r.error) toast(r.error, true);
    else if (r.skipped) toast(r.skipped);
    else toast(`Done · ${r.orders.length} buy${r.orders.length === 1 ? "" : "s"}, ${r.exits.length} exit${r.exits.length === 1 ? "" : "s"}${r.dry_run ? " (dry run)" : ""}`);
  } catch (err) {
    toast(err.message, true);
  } finally {
    state.running = false;
    btn.disabled = false;
    refresh(true);
  }
});

// ----------------------------------------------------------------- account
async function loadAccount() {
  const [a, pos] = await Promise.all([api("/account"), state.view === "dashboard" ? api("/positions") : Promise.resolve(null)]);
  const [whole, cents] = usd(a.equity).split(".");
  $("#equity").innerHTML = `${esc(whole)}<span class="cents">.${esc(cents || "00")}</span>`;
  const chg = a.equity - a.last_equity;
  const chgPct = a.last_equity ? (chg / a.last_equity) * 100 : 0;
  $("#day-change").innerHTML = `<span class="${tone(chg)}">${esc(signed(chg))} (${esc(pct(chgPct))})</span><span class="when">today</span>`;
  $("#st-cash").textContent = usd(a.cash);
  $("#st-bp").textContent = usd(a.buying_power);
  $("#st-dt").textContent = `${a.daytrade_count ?? 0}${a.pattern_day_trader ? " · PDT" : ""}`;
  $("#about-acct").textContent = `${a.account_number} · ${a.status}`;
  if (pos) {
    const upl = pos.reduce((s, p) => s + (p.unrealized_pl || 0), 0);
    const el = $("#st-upl");
    el.textContent = signed(upl);
    el.className = tone(upl);
  }
}

// ------------------------------------------------------------------- chart
const chartCache = {};
async function loadChart() {
  const h = await api(`/history?period=${state.period}`);
  chartCache[state.period] = h;
  drawChart(h);
}

function drawChart(h) {
  const svg = $("#chart");
  const W = 400, H = 160, pad = 8;
  const pts = (h.points || []).filter((p) => p.equity > 0);
  if (pts.length < 2) {
    svg.innerHTML = `<text class="chart-empty" x="200" y="84" text-anchor="middle">No history yet</text>`;
    $("#chart-readout").innerHTML = "&nbsp;";
    return;
  }
  const ys = pts.map((p) => p.equity);
  const base = h.base_value || ys[0];
  let lo = Math.min(...ys, base), hi = Math.max(...ys, base);
  if (hi - lo < 1e-9) { hi += 1; lo -= 1; }
  const x = (i) => (i / (pts.length - 1)) * W;
  const y = (v) => pad + (1 - (v - lo) / (hi - lo)) * (H - pad * 2);
  const up = ys[ys.length - 1] >= base;
  const color = up ? "var(--gain)" : "var(--loss)";
  const d = pts.map((p, i) => `${i ? "L" : "M"}${x(i).toFixed(2)},${y(p.equity).toFixed(2)}`).join("");
  const grid = [0.25, 0.5, 0.75].map((f) => `<line class="grid" x1="0" x2="${W}" y1="${H * f}" y2="${H * f}"/>`).join("");
  svg.innerHTML = `
    <defs>
      <linearGradient id="fill" x1="0" x2="0" y1="0" y2="1">
        <stop offset="0" stop-color="${up ? "#63d69f" : "#ff6f5e"}" stop-opacity=".28"/>
        <stop offset="1" stop-color="${up ? "#63d69f" : "#ff6f5e"}" stop-opacity="0"/>
      </linearGradient>
    </defs>
    ${grid}
    <line class="base" x1="0" x2="${W}" y1="${y(base)}" y2="${y(base)}"/>
    <path d="${d}L${W},${H}L0,${H}Z" fill="url(#fill)"/>
    <path class="line" d="${d}" stroke="${color}"/>
    <line class="cursor" id="chart-cursor" x1="0" x2="0" y1="0" y2="${H}" visibility="hidden"/>`;

  const last = ys[ys.length - 1];
  const setReadout = (i) => {
    const p = pts[i];
    const diff = p.equity - base;
    const when = new Date(p.t * 1000);
    const label = ["1D", "1W"].includes(state.period)
      ? when.toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })
      : when.toLocaleDateString([], { month: "short", day: "numeric", year: "numeric" });
    $("#chart-readout").innerHTML = `${esc(label)} · <span style="color:var(--paper)">${esc(usd(p.equity))}</span> <span class="${tone(diff)}">${esc(signed(diff))}</span>`;
  };
  const periodChange = last - base;
  const resetReadout = () => {
    $("#chart-readout").innerHTML = `Period <span class="${tone(periodChange)}">${esc(signed(periodChange))} (${esc(pct((periodChange / base) * 100))})</span>`;
    $("#chart-cursor").setAttribute("visibility", "hidden");
  };
  resetReadout();

  const scrub = (ev) => {
    const r = svg.getBoundingClientRect();
    const fx = Math.min(Math.max((ev.clientX - r.left) / r.width, 0), 1);
    const i = Math.round(fx * (pts.length - 1));
    const c = $("#chart-cursor");
    c.setAttribute("x1", x(i));
    c.setAttribute("x2", x(i));
    c.setAttribute("visibility", "visible");
    setReadout(i);
  };
  svg.onpointermove = scrub;
  svg.onpointerdown = scrub;
  svg.onpointerleave = resetReadout;
  svg.onpointerup = (ev) => ev.pointerType !== "mouse" && setTimeout(resetReadout, 1200);
}

$$("#period-seg button").forEach((b) =>
  b.addEventListener("click", () => {
    state.period = b.dataset.period;
    $$("#period-seg button").forEach((x) => x.classList.toggle("on", x === b));
    if (chartCache[state.period]) drawChart(chartCache[state.period]);
    loadChart().catch((e) => toast(e.message, true));
  })
);

// ----------------------------------------------------------------- signals
async function loadSignals() {
  const { signals, last_run } = await api("/signals");
  const ul = $("#signals");
  ul.dataset.empty = state.status?.broker_error ? "Connect Alpaca to see signals" : "No scan yet — tap “Scan signals”.";
  $("#signals-age").textContent = last_run ? `scanned ${ago(last_run)}` : "";
  ul.innerHTML = signals
    .map((s) => {
      const ind = Object.entries(s.indicators || {})
        .filter(([k]) => k !== "close")
        .map(([k, v]) => `${esc(k)} ${esc(v)}`)
        .join(" · ");
      return `<li class="row">
        <div class="row-sym">${s.held ? '<span class="held-dot" title="Holding"></span>' : ""}${esc(s.symbol)}</div>
        <div class="row-right">${esc(usd(s.price))} <span class="pill pill-${esc(s.action)}">${esc(s.action)}</span></div>
        <div class="row-sub"><span>${esc(s.reason)}${ind ? ` <span class="mono">· ${ind}</span>` : ""}</span>${s.note ? `<span class="note">${esc(s.note)}</span>` : ""}</div>
      </li>`;
    })
    .join("");
}

// --------------------------------------------------------------- positions
async function loadPositions() {
  const list = await api("/positions");
  const ul = $("#positions");
  ul.dataset.empty = "No open positions.";
  const total = list.reduce((s, p) => s + (p.unrealized_pl || 0), 0);
  $("#pos-total").innerHTML = list.length ? `<span class="${tone(total)}">${esc(signed(total))}</span>` : "";
  ul.innerHTML = list
    .map(
      (p) => `<li class="row">
        <div class="row-sym">${esc(p.symbol)} <span class="muted small">${esc(qty(p.qty))} sh</span></div>
        <div class="row-right">${esc(usd(p.market_value))}</div>
        <div class="row-sub">
          <span>avg ${esc(usd(p.avg_entry_price))} → ${esc(usd(p.current_price))}</span>
          <span class="mono ${tone(p.unrealized_pl)}">${esc(signed(p.unrealized_pl))} (${esc(pct((p.unrealized_plpc || 0) * 100))})</span>
        </div>
        <div class="row-actions"><button class="btn btn-danger btn-sm" data-close="${esc(p.symbol)}">Close ${esc(p.symbol)}</button></div>
      </li>`
    )
    .join("");
}

$("#positions").addEventListener("click", async (e) => {
  const sym = e.target.closest("[data-close]")?.dataset.close;
  if (!sym) return;
  try {
    const s = await freshStatus();
    if (!(await confirmSheet(`Close ${sym}?`, `Cancels its stop-loss/take-profit orders and sells the whole position at market on your ${s.mode} account.`, "Sell all"))) return;
    await api(`/positions/${encodeURIComponent(sym)}/close`, { method: "POST", body: { account: s.account } });
    toast(`Closing ${sym}`);
  } catch (err) {
    toast(err.message, true);
  }
  setTimeout(loadPositions, 1200);
});

$("#close-all").addEventListener("click", async () => {
  try {
    const s = await freshStatus();
    if (!(await confirmSheet("Close everything?", `Cancels all open orders, sells every position at market on your ${s.mode} account and pauses auto-trading.`, "Close all"))) return;
    const r = await api("/positions/close-all", { method: "POST", body: { account: s.account } });
    const failed = Object.keys(r.failed);
    if (failed.length) toast(`NOT closed: ${failed.join(", ")}. See Activity and check Alpaca.`, true);
    if (r.unconfirmed) toast("Could not confirm the result. Check your positions in Alpaca.", true);
    if (!failed.length && !r.unconfirmed) toast(r.submitted.length ? `Closing ${r.submitted.join(", ")}` : "Nothing to close. Orders cancelled, bot paused.");
  } catch (err) {
    toast(err.message, true);
  }
  setTimeout(() => refresh(true), 1500);
});

// ------------------------------------------------------------------ orders
const OPEN = new Set(["new", "accepted", "pending_new", "partially_filled", "held", "accepted_for_bidding", "pending_replace"]);
async function loadOrders() {
  const list = await api(`/orders?status=${state.orderStatus}&limit=100`);
  const ul = $("#orders");
  ul.dataset.empty = state.orderStatus === "open" ? "No open orders." : "No orders yet.";
  ul.innerHTML = list
    .map((o) => {
      const px = o.filled_avg_price ?? o.limit_price ?? o.stop_price;
      const typ = o.type === "market" ? "MKT" : o.type === "limit" ? "LMT" : o.type === "stop" ? "STOP" : (o.type || "").toUpperCase();
      const statusPill = o.status === "filled" ? "pill-buy" : OPEN.has(o.status) ? "pill-amber" : "pill-hold";
      return `<li class="row">
        <div class="row-sym"><span class="pill ${o.side === "buy" ? "pill-buy" : "pill-sell"}">${esc(o.side)}</span>${esc(o.symbol)}</div>
        <div class="row-right">${esc(qty(o.filled_qty || o.qty))}${px ? ` @ ${esc(usd(px))}` : ""}</div>
        <div class="row-sub">
          <span>${esc(typ)}${o.order_class && o.order_class !== "simple" ? " · " + esc(o.order_class) : ""} · ${o.submitted_at ? esc(clockTime(o.submitted_at)) : ""}</span>
          <span class="pill ${statusPill}">${esc((o.status || "").replace(/_/g, " "))}</span>
        </div>
        ${OPEN.has(o.status) ? `<div class="row-actions"><button class="btn btn-ghost btn-sm" data-cancel="${esc(o.id)}">Cancel</button></div>` : ""}
      </li>`;
    })
    .join("");
}

$$("#orders-seg button").forEach((b) =>
  b.addEventListener("click", () => {
    state.orderStatus = b.dataset.status;
    $$("#orders-seg button").forEach((x) => x.classList.toggle("on", x === b));
    loadOrders().catch((e) => toast(e.message, true));
  })
);

$("#orders").addEventListener("click", async (e) => {
  const id = e.target.closest("[data-cancel]")?.dataset.cancel;
  if (!id) return;
  if (!(await confirmSheet("Cancel order?", "If this is a stop-loss or take-profit leg, the position loses that protection.", "Cancel order"))) return;
  try {
    await api(`/orders/${encodeURIComponent(id)}`, { method: "DELETE" });
    toast("Order cancelled");
  } catch (err) {
    toast(err.message, true);
  }
  setTimeout(loadOrders, 800);
});

// ---------------------------------------------------------------- activity
async function loadEvents() {
  const list = await api(`/events?limit=150&kinds=${encodeURIComponent(state.kinds)}`);
  const ul = $("#events");
  ul.dataset.empty = "Nothing here yet.";
  ul.innerHTML = list
    .map(
      (e) => `<li class="row ev lvl-${esc(e.level)} k-${esc(e.kind)}">
        <div class="ev-time">${esc(clockTime(e.ts))}</div>
        <div class="ev-msg"><span class="ev-kind">${esc(e.kind)}</span>${esc(e.message)}</div>
      </li>`
    )
    .join("");
}
$$("#activity-filters button").forEach((b) =>
  b.addEventListener("click", () => {
    state.kinds = b.dataset.kinds;
    $$("#activity-filters button").forEach((x) => x.classList.toggle("on", x === b));
    loadEvents().catch((e) => toast(e.message, true));
  })
);

// ---------------------------------------------------------------- settings
async function loadSettings() {
  const form = $("#settings-form");
  delete form.dataset.loaded;
  const r = await api("/settings");
  state.catalog = r;
  state.settings = structuredClone(r.settings);
  const s = state.settings;

  $("#f-strategy").innerHTML = r.strategies.map((x) => `<option value="${esc(x.key)}">${esc(x.name)}</option>`).join("");
  $("#f-strategy").value = s.strategy;
  $("#f-timeframe").innerHTML = r.timeframes.map((t) => `<option>${esc(t)}</option>`).join("");
  $("#f-timeframe").value = s.timeframe;
  $("#f-interval").value = s.interval_minutes;
  $("#f-size").value = s.position_size_pct;
  $("#f-maxpos").value = s.max_positions;
  $("#f-sl").value = s.stop_loss_pct;
  $("#f-tp").value = s.take_profit_pct;
  $("#f-dl").value = s.max_daily_loss_pct;
  $("#f-cd").value = s.cooldown_minutes;
  renderParams();
  renderWatchlist();
  form.dataset.loaded = "1";
}

function renderParams() {
  const key = $("#f-strategy").value;
  const strat = state.catalog.strategies.find((x) => x.key === key);
  $("#strategy-desc").textContent = strat?.description || "";
  const saved = state.settings.strategy_params?.[key] || {};
  $("#strategy-params").innerHTML = Object.entries(strat?.params || {})
    .map(
      ([k, p]) => `<label class="field">
        <span>${esc(p.label)}</span>
        <input type="number" data-param="${esc(k)}" min="${esc(p.min)}" max="${esc(p.max)}" step="${esc(p.step)}" value="${esc(saved[k] ?? p.default)}" inputmode="decimal"${p.help ? ` title="${esc(p.help)}"` : ""}>
      </label>`
    )
    .join("");
}
$("#f-strategy").addEventListener("change", renderParams);

function renderWatchlist() {
  $("#watchlist").innerHTML = state.settings.watchlist
    .map((s) => `<span class="tag">${esc(s)}<button type="button" data-remove="${esc(s)}" aria-label="Remove ${esc(s)}">×</button></span>`)
    .join("");
}
$("#watchlist").addEventListener("click", (e) => {
  const sym = e.target.closest("[data-remove]")?.dataset.remove;
  if (!sym) return;
  state.settings.watchlist = state.settings.watchlist.filter((x) => x !== sym);
  renderWatchlist();
});
function addSymbols() {
  const input = $("#f-symbol");
  const syms = input.value.toUpperCase().split(/[\s,]+/).filter((x) => /^[A-Z][A-Z0-9.]{0,9}$/.test(x));
  for (const s of syms) if (!state.settings.watchlist.includes(s)) state.settings.watchlist.push(s);
  input.value = "";
  renderWatchlist();
}
$("#add-symbol").addEventListener("click", addSymbols);
$("#f-symbol").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); addSymbols(); }
});

$("#settings-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("#settings-error").textContent = "";
  const key = $("#f-strategy").value;
  const params = {};
  $$("#strategy-params [data-param]").forEach((i) => (params[i.dataset.param] = Number(i.value)));
  const body = {
    strategy: key,
    strategy_params: { ...(state.settings.strategy_params || {}), [key]: params },
    timeframe: $("#f-timeframe").value,
    interval_minutes: Number($("#f-interval").value),
    watchlist: state.settings.watchlist,
    position_size_pct: Number($("#f-size").value),
    max_positions: Number($("#f-maxpos").value),
    stop_loss_pct: Number($("#f-sl").value),
    take_profit_pct: Number($("#f-tp").value),
    max_daily_loss_pct: Number($("#f-dl").value),
    cooldown_minutes: Number($("#f-cd").value),
  };
  const btn = e.submitter;
  if (btn) btn.disabled = true;
  try {
    const r = await api("/settings", { method: "PUT", body });
    state.settings = r.settings;
    toast("Settings saved");
  } catch (err) {
    $("#settings-error").textContent = err.message;
  } finally {
    if (btn) btn.disabled = false;
  }
});

// -------------------------------------------------------------------- boot
(async function boot() {
  try {
    const s = await api("/session");
    if (!s.configured) {
      $("#login-error").textContent = "APP_PASSWORD is not set on the server. Add it to .env and restart.";
    }
    s.authenticated ? showApp() : showLogin();
  } catch {
    showLogin();
  }
})();
