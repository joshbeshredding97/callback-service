"use strict";
const $ = (id) => document.getElementById(id);
let state = null, asset = "BTC", tf = 1, candles = null, hover = null;

// All text goes through textContent, so market data can never inject markup.
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === "class") node.className = v; else if (k === "text") node.textContent = v;
    else if (k === "onclick") node.onclick = v; else node.setAttribute(k, v);
  }
  node.append(...children.filter((c) => c !== null && c !== undefined));
  return node;
}
const DASH = "—";
const has = (v) => v !== null && v !== undefined;
const px = (v) => has(v) ? Number(v).toFixed(4) : DASH;
const usd = (v, d = 0) => has(v) ? "$" + Number(v).toLocaleString(undefined, {minimumFractionDigits: d, maximumFractionDigits: d}) : DASH;
const money = (v) => has(v) ? (v < 0 ? "-" : "+") + usd(Math.abs(v), 2) : DASH;
const pct = (v, d = 0) => has(v) ? Number(v).toFixed(d) + "%" : DASH;
const clock = (ms) => ms ? new Date(ms).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", second: "2-digit"}) : DASH;
const assetOf = (ticker) => Object.keys(state.markets).find((a) => state.markets[a].ticker === ticker) || ticker;
const sideWord = (s) => s === "buy" ? "BUY" : s === "sell" ? "SELL" : "block";

// replaceChildren would print "null" for absent elements, so filter them out.
const fill = (id, ...children) => $(id).replaceChildren(...children.filter(Boolean));

const ACTIONS = {"STRONG LONG": "STRONG BUY", "LONG": "BUY", "WAIT": "WAIT", "SHORT": "SELL", "STRONG SHORT": "STRONG SELL"};
function badge(signal) {
  const cls = ["badge", signal.endsWith("LONG") ? "long" : signal.endsWith("SHORT") ? "short" : "", signal.startsWith("STRONG") ? "strong" : ""];
  return el("span", {class: cls.join(" "), text: ACTIONS[signal], title: signal});
}
function pressure(buy) {
  const bar = el("div", {class: "pressure"});
  if (has(buy)) {
    const b = el("i", {class: "buy"}), s = el("i", {class: "sell"});
    b.style.width = buy + "%"; s.style.width = (100 - buy) + "%";
    bar.append(b, s);
  }
  return bar;
}
function table(headers, rows, empty) {
  if (!rows.length) return el("p", {class: "note", text: empty});
  return el("table", {},
    el("thead", {}, el("tr", {}, ...headers.map((h) => el("th", {text: h})))),
    el("tbody", {}, ...rows.map((r) => el("tr", {}, ...r.map((c) => el("td", {}, c))))));
}

function renderStatus() {
  const chip = (text, ok) => el("span", {class: "chip " + (ok ? "ok" : "bad"), text});
  $("status").replaceChildren(
    chip("Feed: " + state.mode, !state.mode.includes("down")),
    chip("Kalshi " + state.env + (state.exchange_trading ? " trading" : " not confirmed open"), state.exchange_trading === true),
    state.polymarket.enabled ? chip(state.polymarket.stale ? "Polymarket stale" : "Polymarket connected", !state.polymarket.stale) : el("span", {class: "chip", text: "Polymarket off"}),
    el("span", {class: "chip", text: "PAPER TRADING (simulated)"}));
  renderSources();
}

function renderCards() {
  const cards = Object.entries(state.markets).map(([a, m]) => {
    const s = m.signal, f = m.flow || {};
    return el("button", {class: "card", "aria-pressed": String(a === asset), onclick: () => select(a)},
      el("div", {class: "top"}, el("strong", {text: a}), badge(s ? s.confirmed_signal : "WAIT")),
      el("div", {class: "price", text: usd(m.underlying, m.underlying > 100 ? 2 : 4)}),
      el("div", {class: "sub", text: `${px(m.mid)} per contract (${m.title})`}),
      el("div", {class: "entry", text: !s ? "Waiting for data" : s.confirmed_signal === "WAIT" ? `WAIT confidence ${s.shown_confidence}/100 · no entry` : `Confidence ${s.shown_confidence}/100 · ${s.shown_plan ? "entry " + px(s.shown_plan.entry) : "no entry"}`}),
      el("div", {class: "sub pending", text: s && s.pending ? s.pending : s && s.entry_missed ? "Price has left the entry" : " "}),
      pressure(f.buy_pct),
      el("div", {class: "row sub"}, el("span", {text: "Buy " + pct(f.buy_pct)}), el("span", {text: "Sell " + pct(f.sell_pct)})),
      el("div", {class: "row sub"}, el("span", {text: "Whale score"}), el("span", {text: has(f.whale_score) ? f.whale_score + "/100" : DASH})),
      s && !s.data_ok ? el("div", {class: "sub", text: "▲ data not reliable"}) : null);
  });
  for (const [a, why] of Object.entries(state.unavailable))
    cards.push(el("div", {class: "card"}, el("strong", {text: a}), el("p", {class: "sub", text: why})));
  $("cards").replaceChildren(...cards);
}

function renderSignal() {
  const m = state.markets[asset];
  if (!m || !m.signal) { $("signal").replaceChildren(el("p", {class: "note", text: "Waiting for data."})); return; }
  const s = m.signal, f = m.flow, plan = s.shown_plan;
  const box = (label, value) => el("div", {}, el("span", {class: "sub", text: label}), el("b", {text: value}));
  fill("signal",
    el("div", {class: "row"}, el("strong", {text: `${asset} ${s.ticker}`}), badge(s.confirmed_signal)),
    el("p", {class: "note", text: "BUY = open a long. SELL = open a short. You place any order yourself."}),
    el("p", {class: "note", text: [
      s.signal !== s.confirmed_signal ? `Latest reading: ${ACTIONS[s.signal]}.` : "",
      s.pending ? s.pending + "." : "",
      s.since_ms ? `Active since ${clock(s.since_ms)}.` : "",
      s.plan_ts_ms ? `Entry set at ${clock(s.plan_ts_ms)}.` : "",
      s.entry_missed ? "Price has moved well past that entry: do not chase it." : ""].filter(Boolean).join(" ")}),
    el("div", {class: "levels"},
      box("Current price", px(s.price)), box("Suggested entry", px(plan && plan.entry)),
      box("Stop loss", px(plan && plan.stop)), box("Confidence", s.shown_confidence + "/100"),
      box("Take profit 1", px(plan && plan.tp1)), box("Take profit 2", px(plan && plan.tp2)),
      box("R:R gross / net", plan ? `${plan.risk_reward} / ${plan.net_risk_reward}` : DASH),
      box("Whale score", has(f.whale_score) ? f.whale_score + "/100" : DASH)),
    el("p", {class: "sub", text: `Buy ${pct(f.buy_pct)} · Sell ${pct(f.sell_pct)} · book imbalance ${has(f.imbalance) ? pct(f.imbalance * 100) : DASH} · large trade threshold ${usd(f.large_threshold)} · funding ${has(m.funding_rate) ? (m.funding_rate * 100).toFixed(4) + "%" : DASH}`}),
    componentRow(s, f),
    plan ? el("p", {class: "sub", text: `Costs counted: fees ${plan.fee_bps} bps and slippage ${plan.slippage_bps} bps per side, spread ${plan.spread_bps} bps, funding ${plan.funding_bps} bps. Net of costs: stop ${plan.net_stop_pct}%, TP1 ${plan.net_tp1_pct}%, TP2 ${plan.net_tp2_pct}%.`}) : null,
    el("ul", {class: "why"}, ...s.explanation.map((t) => el("li", {text: t}))),
    el("p", {class: "note", text: "Confidence measures how strongly factors agree. It is not a probability of profit."}));
}

function componentRow(s, f) {
  const c = s.components || {}, w = s.whale_consensus;
  const lean = (v) => !has(v) ? DASH : v >= 0.25 ? "bullish" : v <= -0.25 ? "bearish" : "neutral";
  const parts = [["Order flow", c.order_flow], ["Volume", c.volume], ["Momentum", c.momentum], ["Liquidity", c.liquidity]]
    .map(([label, v]) => `${label}: ${lean(v)}`);
  const oi = has(c.open_interest_change) ? ` · open interest ${(c.open_interest_change * 100).toFixed(1)}% in 5m` : "";
  const depth = has(c.band_depth_usd) ? ` · depth ${usd(c.band_depth_usd)}` : "";
  const whales = !w ? "" : w.direction ? ` · proven wallets ${w.direction > 0 ? "bullish" : "bearish"} (${w.agreeing}/${w.wallets})` : ` · proven wallets: no consensus (${w.wallets} with a view)`;
  return el("p", {class: "sub", text: parts.join(" · ") + depth + oi + whales});
}

function feed(id, items, empty, time, text) {
  $(id).replaceChildren(...(items.length ? items.map((i) =>
    el("li", {}, el("time", {text: clock(time(i))}), text(i))) : [el("li", {class: "note", text: empty})]));
}

function renderTables() {
  feed("whales", state.whale_feed, "No unusual activity recorded yet.", (e) => e.ts_ms, (e) => e.message);
  renderNotifications(); renderPolymarket(); renderAllMarkets();
  $("largest").replaceChildren(table(["Market", "Time", "Side", "Price", "Value"],
    state.largest_trades.map((t) => [assetOf(t.ticker), clock(t.ts_ms), sideWord(t.side), px(t.price), usd(t.notional)]),
    "No trades above the large-trade threshold yet."));
  const p = state.paper.stats;
  const stat = (label, value) => el("div", {}, el("span", {class: "sub", text: label}), el("b", {text: value}));
  $("stats").replaceChildren(
    stat("Equity", usd(p.equity, 2)), stat("Total P&L", money(p.total_pnl)), stat("Today (UTC)", money(p.daily_pnl)),
    stat("Win rate", pct(p.win_rate, 1)), stat("Won / lost", `${p.winning_trades} / ${p.losing_trades}`),
    stat("Max drawdown", pct(p.max_drawdown_pct, 2)), stat("Fees", usd(p.fees_paid, 2)),
    stat("Funding paid", usd(p.funding_paid, 2)), stat("Track record", p.closed_trades < 30 ? "Too few trades" : "Paper only"), stat("Signals recorded", String(p.signals_recorded)),
    stat(`Max per trade (${p.max_position_pct}%)`, usd(p.max_position_value, 2)), stat("Open exposure", usd(p.open_exposure, 2)));
  const bps = [...new Set(Object.values(state.fee.bps))].join(", ");
  $("fee-note").textContent = `Taker fee ${bps} bps per side: ${state.fee.source}.` + (p.halted_daily_loss ? " Daily loss limit reached: no new paper entries." : "");
  $("trades").replaceChildren(table(["Market", "Side", "Status", "Opened", "Entry", "Stop", "TP1", "TP2", "Exit", "Fees", "Funding", "Net P&L", "Reason"],
    state.paper.trades.map((t) => [t.asset, t.direction === "LONG" ? "BUY (long)" : "SELL (short)", t.status, clock(t.opened_ms), px(t.entry), px(t.stop), px(t.tp1), px(t.tp2), px(t.exit), usd(t.fees, 2), usd(t.funding, 2), money(t.net_pnl), (t.exit_reason || DASH).replaceAll("_", " ")]),
    "No paper trades yet. One opens when a confirmed signal passes the risk checks."));
  $("history").replaceChildren(table(["Market", "Time", "Signal", "Price", "Entry", "Stop", "TP1", "TP2", "Confidence", "Whale"],
    state.signal_history.map((s) => [s.asset, clock(s.ts_ms), badge(s.signal), px(s.price), px(s.entry), px(s.stop), px(s.tp1), px(s.tp2), has(s.confidence) ? String(s.confidence) : DASH, has(s.whale_score) ? String(s.whale_score) : DASH]),
    "No confirmed signal changes yet."));
}

// --- data source labels: LIVE only while data is actually arriving ---
let connected = false;
function renderSources() {
  const kalshiOk = connected && Object.values(state.markets).every((m) => m.signal && m.signal.data_ok);
  const polyOk = connected && state.polymarket.enabled && !state.polymarket.stale;
  for (const node of document.querySelectorAll(".src[data-src]")) {
    const poly = node.dataset.src === "polymarket", ok = poly ? polyOk : kalshiOk;
    node.textContent = `${ok ? "LIVE" : "STALE"} · ${poly ? "Polymarket" : "Kalshi"}`;
    node.className = "src " + (ok ? "live" : "stale");
  }
}

// --- notifications and sound ---
const TONES = {buy: [[660, 0], [880, 0.16]], sell: [[880, 0], [550, 0.16]], warning: [[440, 0], [440, 0.2], [440, 0.4]], whale: [[300, 0]]};
let audio = null, lastId = null;
const soundOn = () => audio !== null && audio.state === "running";
function play(kind) {
  if (!soundOn() || !TONES[kind]) return;
  for (const [frequency, delay] of TONES[kind]) {
    const osc = audio.createOscillator(), gain = audio.createGain(), at = audio.currentTime + delay;
    osc.type = kind === "warning" ? "square" : "sine";
    osc.frequency.value = frequency;
    gain.gain.setValueAtTime(0.0001, at);
    gain.gain.exponentialRampToValueAtTime(kind === "warning" ? 0.12 : 0.25, at + 0.02);
    gain.gain.exponentialRampToValueAtTime(0.0001, at + 0.15);
    osc.connect(gain).connect(audio.destination);
    osc.start(at); osc.stop(at + 0.16);
  }
}
function soundButton() {
  $("sound").textContent = soundOn() ? "🔊 Sound on" : "🔇 Enable sound";
  $("sound").setAttribute("aria-pressed", String(soundOn()));
}
const tag = (source) => source === "paper" ? el("span", {class: "src sim", text: "SIMULATED"})
  : source === "test" ? el("span", {class: "src test", text: "TEST"})
  : el("span", {class: "src", text: source === "polymarket" ? "Polymarket" : "Kalshi"});

function toast(n) {
  const node = el("div", {class: "toast " + (n.sound || "")}, tag(n.source), el("div", {text: n.message.split("\n").slice(0, 4).join("\n")}));
  node.onclick = () => node.remove();
  $("toasts").append(node);
  while ($("toasts").children.length > 4) $("toasts").firstChild.remove();
  setTimeout(() => node.remove(), n.sound === "warning" ? 30000 : 12000);
}
function announce(items) {
  const newest = items.reduce((max, n) => Math.max(max, n.id), 0);
  if (lastId === null) { lastId = newest; return; }  // the backlog stays silent
  const fresh = items.filter((n) => n.id > lastId && n.popup).reverse();
  lastId = Math.max(lastId, newest);
  fresh.slice(-4).forEach(toast);
  // One sound per update, the most urgent first.
  const wanted = fresh.map((n) => n.sound).filter((s) => s && $(s === "whale" ? "snd-whales" : "snd-signals").checked);
  const pick = ["warning", "buy", "sell", "whale"].find((s) => wanted.includes(s));
  if (pick) play(pick);
}
function renderNotifications() {
  $("unread").textContent = String(state.unread);
  document.title = (state.unread ? `(${state.unread}) ` : "") + "Kalshi Perps Whale Desk";
  $("notifications").replaceChildren(...(state.notifications.length ? state.notifications.map((n) =>
    el("li", {class: n.read || !n.popup ? "" : "unread"}, el("time", {text: clock(n.ts * 1000)}), tag(n.source), " " + n.message.split("\n")[0]))
    : [el("li", {class: "note", text: "No notifications yet."})]));
}

// --- Polymarket (a separate exchange; information only) ---
const ago = (s) => { const d = Math.max(0, Date.now() / 1000 - s); return d < 90 ? Math.round(d) + "s ago" : d < 5400 ? Math.round(d / 60) + "m ago" : d < 172800 ? Math.round(d / 3600) + "h ago" : Math.round(d / 86400) + "d ago"; };
function trader(wallet, name) {
  return /^0x[0-9a-fA-F]{40}$/.test(wallet)
    ? el("a", {href: "https://polymarket.com/profile/" + wallet, target: "_blank", rel: "noopener noreferrer", text: name})
    : el("span", {text: name});
}
function polyTrades(id, trades, empty) {
  $(id).replaceChildren(table(["Trader", "Side", "Value", "Price", "Market", "When"],
    trades.map((t) => [
      el("span", {}, t.rank ? `#${t.rank} ` : "", trader(t.wallet, t.name)),
      `${t.side} ${t.outcome}`, usd(t.usd), Number(t.price).toFixed(3),
      el("span", {text: t.title.length > 60 ? t.title.slice(0, 58) + "…" : t.title, title: t.title}), ago(t.ts)]), empty));
}
function renderPolymarket() {
  const p = state.polymarket;
  if (!p.enabled) { $("poly-note").textContent = "Turned off (POLYMARKET_ENABLED=false)."; return; }
  const windows = {day: "last day", week: "last week", month: "last month", all: "all time"};
  $("poly-note").textContent = `Ranked on profit and portfolio size together, ${p.category} category (${windows[p.window]}; profit ${p.window === "all" ? "is realized only" : "includes unrealized gains"}). Weight reflects lifetime realized profit, markets traded and account age. Past results do not predict future ones. Polymarket is a different exchange: it can only nudge a Kalshi confidence score. Its data can lag up to ${p.cache_s / 60} minutes.` + (p.last_error ? ` Last error: ${p.last_error}` : "");
  $("poly-whales").replaceChildren(table(["Wallet", "Rank", "Profit (USDC)", "Portfolio", "Weight", "Realized, lifetime", "Markets"],
    p.whales.map((w) => [trader(w.wallet, w.name), String(w.rank), money(w.pnl), usd(w.value), `${w.weight.toFixed(2)} ${w.proven ? "proven" : "unproven"}`, money(w.realized_pnl), has(w.markets_traded) ? w.markets_traded.toLocaleString() : DASH]),
    "Leaderboard not loaded. Nothing is shown rather than guessed."));
  $("poly-moves").replaceChildren(table(["Wallet", "Change", "Value", "Position", "Market", "When"],
    p.moves.map((m) => [trader(m.wallet, m.name), m.kind, usd(m.usd), m.outcome, el("span", {text: m.title}), ago(m.ts)]),
    p.positions_at ? "No position changes since the bot started watching." : "Reading current positions…"));
  polyTrades("poly-trades", p.whale_trades, `No top-10 trades of ${usd(p.whale_min_usd)} or more seen yet.`);
  polyTrades("poly-large", p.large_trades, `No trades of ${usd(p.large_usd)} or more seen yet.`);
}

// --- every Kalshi perpetual ---
function renderAllMarkets() {
  const select = $("class-filter");
  const classes = ["All", ...[...new Set(state.all_markets.map((m) => m.asset_class))].sort()];
  if (select.options.length !== classes.length) {
    const chosen = select.value || "All";
    select.replaceChildren(...classes.map((c) => el("option", {value: c, text: c})));
    select.value = classes.includes(chosen) ? chosen : "All";
  }
  const rows = state.all_markets.filter((m) => select.value === "All" || m.asset_class === select.value);
  $("markets-note").textContent = `${rows.length} of ${state.all_markets.length} priced perpetual markets, busiest first. Updated ${state.all_markets_at ? ago(state.all_markets_at) : DASH}. Kalshi event contracts are not included.`;
  $("all-markets").replaceChildren(table(["Market", "Class", "Price/contract", "24h volume", "24h taker buy", "Open interest", "Status"],
    rows.map((m) => [el("span", {text: m.ticker, title: m.title}), m.asset_class, px(m.price), usd(m.volume_24h), pct(m.buy_pct_24h), usd(m.open_interest), m.status]),
    "No market data yet."));
}

const LINES = [["ema9", "EMA 9"], ["ema21", "EMA 21"], ["ema50", "EMA 50"], ["vwap", "VWAP 24h"]];
const css = (name) => getComputedStyle(document.documentElement).getPropertyValue("--" + name).trim();

function draw() {
  const canvas = $("chart"), ratio = window.devicePixelRatio || 1;
  const W = canvas.clientWidth, H = canvas.clientHeight;
  canvas.width = W * ratio; canvas.height = H * ratio;
  const g = canvas.getContext("2d"); g.scale(ratio, ratio); g.clearRect(0, 0, W, H);
  g.font = "11px system-ui";
  if (!candles || !candles.bars.length) { g.fillStyle = css("muted"); g.fillText("No candle data yet", 10, 20); return; }
  const n = Math.min(candles.bars.length, Math.max(40, Math.floor((W - 64) / 7)));
  const bars = candles.bars.slice(-n), series = LINES.map(([k]) => candles[k].slice(-n));
  const plan = state && state.markets[asset] && state.markets[asset].signal && state.markets[asset].signal.shown_plan;
  const values = bars.flatMap((b) => [b[2], b[3]]).concat(series.flat().filter(has));
  if (plan) values.push(plan.entry, plan.stop, plan.tp1, plan.tp2);
  let lo = Math.min(...values), hi = Math.max(...values);
  const pad = (hi - lo) * 0.05 || hi * 0.001; lo -= pad; hi += pad;
  const right = 62, plotW = W - right, priceH = H * 0.8, volTop = H * 0.83, volH = H * 0.11;
  const x = (i) => (i + 0.5) * plotW / n, y = (v) => priceH - (v - lo) / (hi - lo) * priceH;
  g.strokeStyle = css("line"); g.fillStyle = css("muted"); g.lineWidth = 1;
  for (let i = 0; i <= 4; i++) {
    const v = lo + (hi - lo) * i / 4, yy = y(v);
    g.beginPath(); g.moveTo(0, yy); g.lineTo(plotW, yy); g.stroke();
    g.fillText(v.toFixed(4), plotW + 6, Math.min(priceH, Math.max(10, yy + 4)));
  }
  const bw = Math.max(2, plotW / n - 2), vmax = Math.max(...bars.map((b) => b[5]), 1);
  bars.forEach((b, i) => {
    const [, o, h, l, c, v] = b, up = c >= o, color = css(up ? "up" : "down");
    g.strokeStyle = g.fillStyle = color;
    const top = y(Math.max(o, c)), height = Math.max(1, y(Math.min(o, c)) - top);
    g.beginPath(); g.moveTo(x(i), y(h)); g.lineTo(x(i), top); g.moveTo(x(i), top + height); g.lineTo(x(i), y(l)); g.stroke();
    if (up) g.strokeRect(x(i) - bw / 2 + 0.5, top, bw - 1, height); else g.fillRect(x(i) - bw / 2, top, bw, height);
    g.globalAlpha = 0.45; g.fillRect(x(i) - bw / 2, volTop + volH * (1 - v / vmax), bw, volH * v / vmax); g.globalAlpha = 1;
  });
  series.forEach((values, k) => {
    g.strokeStyle = css(LINES[k][0]); g.lineWidth = 2; g.beginPath(); let pen = false;
    values.forEach((v, i) => { if (!has(v)) { pen = false; return; } pen ? g.lineTo(x(i), y(v)) : g.moveTo(x(i), y(v)); pen = true; });
    g.stroke();
  });
  if (plan) for (const [label, v] of [["Entry", plan.entry], ["Stop", plan.stop], ["TP1", plan.tp1], ["TP2", plan.tp2]]) {
    g.strokeStyle = css("text"); g.lineWidth = 1; g.setLineDash([4, 4]);
    g.beginPath(); g.moveTo(0, y(v)); g.lineTo(plotW, y(v)); g.stroke(); g.setLineDash([]);
    g.fillStyle = css("text"); g.fillText(`${label} ${v.toFixed(4)}`, 4, y(v) - 3);
  }
  g.fillStyle = css("muted");
  g.fillText(clock(bars[0][0] * 1000), 0, H - 3);
  g.textAlign = "right"; g.fillText(clock(bars[n - 1][0] * 1000), plotW, H - 3); g.textAlign = "left";
  const tip = $("tooltip");
  if (hover === null) { tip.hidden = true; return; }
  const i = Math.max(0, Math.min(n - 1, Math.floor(hover / plotW * n))), b = bars[i];
  g.strokeStyle = css("muted"); g.lineWidth = 1; g.beginPath(); g.moveTo(x(i), 0); g.lineTo(x(i), volTop + volH); g.stroke();
  tip.hidden = false;
  tip.textContent = `${clock(b[0] * 1000)}\nO ${px(b[1])}  H ${px(b[2])}\nL ${px(b[3])}  C ${px(b[4])}\nVol ${Math.round(b[5]).toLocaleString()} contracts\n` +
    LINES.map(([, label], k) => `${label} ${px(series[k][i])}`).join("\n");
  tip.style.left = hover > plotW / 2 ? "6px" : "auto"; tip.style.right = hover > plotW / 2 ? "auto" : right + 6 + "px";
}

async function loadCandles() {
  const wanted = `${asset}:${tf}`;
  try {
    const response = await fetch(`/api/candles/${asset}?tf=${tf}&limit=160`);
    if (response.ok && wanted === `${asset}:${tf}`) candles = await response.json();
  } catch (e) { /* the status banner already reports a lost connection */ }
  draw();
}
function chartControls() {
  $("chart-title").textContent = `${asset} price chart`;
  $("timeframes").replaceChildren(...[1, 5, 15].map((t) => el("button", {text: t + "m", "aria-pressed": String(t === tf), onclick: () => { tf = t; candles = null; chartControls(); loadCandles(); }})));
}
function select(a) { asset = a; candles = null; chartControls(); loadCandles(); if (state) { renderCards(); renderSignal(); } }

function connect() {
  const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`);
  ws.onmessage = (event) => {
    state = JSON.parse(event.data);
    connected = true;
    $("banner").hidden = true;
    announce(state.notifications);
    if (!state.markets[asset]) asset = Object.keys(state.markets)[0];
    renderStatus(); renderCards(); renderSignal(); renderTables(); draw();
  };
  ws.onclose = () => {
    connected = false;
    if (state) renderSources();
    play("warning");
    $("banner").hidden = false;
    $("banner").textContent = "Connection to the bot lost. Numbers below are OLD. Reconnecting…";
    setTimeout(connect, 3000);
  };
}
$("sound").onclick = async () => {
  if (soundOn()) { await audio.close(); audio = null; }
  else {
    audio = audio || new (window.AudioContext || window.webkitAudioContext)();
    await audio.resume(); play("buy");
  }
  soundButton();
};
$("bell").onclick = () => {
  $("center").hidden = !$("center").hidden;
  $("bell").setAttribute("aria-expanded", String(!$("center").hidden));
};
$("mark-read").onclick = () => fetch("/api/notifications/read", {method: "POST"});
for (const button of document.querySelectorAll("[data-test]"))
  button.onclick = () => fetch("/api/notifications/test?kind=" + button.dataset.test, {method: "POST"});
for (const id of ["snd-signals", "snd-whales"]) {
  $(id).checked = localStorage.getItem(id) !== "off";
  $(id).onchange = () => localStorage.setItem(id, $(id).checked ? "on" : "off");
}
$("class-filter").onchange = () => state && renderAllMarkets();
const canvas = $("chart");
canvas.addEventListener("pointermove", (e) => { hover = e.offsetX; draw(); });
canvas.addEventListener("pointerdown", (e) => { hover = e.offsetX; draw(); });
canvas.addEventListener("pointerleave", () => { hover = null; draw(); });
window.addEventListener("resize", draw);
$("legend").replaceChildren(...LINES.map(([key, label]) => {
  const swatch = el("i"); swatch.style.background = `var(--${key})`;
  return el("span", {}, swatch, label);
}));
chartControls(); connect(); loadCandles(); setInterval(loadCandles, 10000);
