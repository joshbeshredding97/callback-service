import React, { useEffect, useMemo, useRef, useState } from 'react'
import { api, connect, getToken, setToken } from './api.js'

const f = (x, d = 2) => (x === null || x === undefined || Number.isNaN(x) ? '–' : Number(x).toFixed(d))
const pct = (x, d = 1) => (x === null || x === undefined ? '–' : `${(x * 100).toFixed(d)}%`)
const usd = (x) => (x === null || x === undefined ? '–' : `${x < 0 ? '-' : ''}$${Math.abs(x).toFixed(2)}`)
const cls = (x) => (x > 0 ? 'up' : x < 0 ? 'dn' : '')
const mmss = (s) => `${Math.floor(Math.max(0, s) / 60)}:${String(Math.floor(Math.max(0, s) % 60)).padStart(2, '0')}`
const short = (a) => (a ? `${a.slice(0, 6)}…${a.slice(-4)}` : '')

function useNow() {
  const [n, setN] = useState(Date.now() / 1000)
  useEffect(() => { const i = setInterval(() => setN(Date.now() / 1000), 500); return () => clearInterval(i) }, [])
  return n
}

export default function App() {
  const [state, setState] = useState(null)
  const [conn, setConn] = useState('connecting')
  const [tab, setTab] = useState('markets')
  const [, bump] = useState(0)
  useEffect(() => connect(setState, setConn), [conn === 'unauthorized' ? getToken() : ''])
  useNotifications(state)
  if (conn === 'unauthorized') return <Login onDone={() => { setConn('connecting'); bump((x) => x + 1) }} />
  if (!state) return <div className="app"><h1>WHALE AI SNIPER PRO</h1><p className="mut">Connecting to bot… ({conn})</p></div>
  const tabs = [['markets', '📊 Markets'], ['whales', '🐋 Whales'], ['ai', '🧠 AI'], ['trading', '💰 Trades'], ['backtest', '🧪 Test'], ['controls', '🎛 Control']]
  return (
    <div className="app">
      <Header s={state} conn={conn} />
      {tab === 'markets' && <Markets s={state} />}
      {tab === 'whales' && <Whales s={state} />}
      {tab === 'ai' && <AI s={state} />}
      {tab === 'trading' && <Trading s={state} />}
      {tab === 'backtest' && <Backtest />}
      {tab === 'controls' && <Controls s={state} />}
      <nav>{tabs.map(([k, l]) => <button key={k} className={tab === k ? 'on' : ''} onClick={() => setTab(k)}>{l}</button>)}</nav>
    </div>
  )
}

function Login({ onDone }) {
  const [t, setT] = useState('')
  return (
    <div className="login card">
      <h1 style={{ justifyContent: 'center' }}>WHALE AI SNIPER PRO</h1>
      <p className="mut">Enter the DASHBOARD_TOKEN from your backend .env</p>
      <input type="password" value={t} onChange={(e) => setT(e.target.value)} placeholder="dashboard token" />
      <button className="btn g" style={{ marginTop: 10, width: '100%' }} onClick={() => { setToken(t); onDone() }}>Unlock</button>
    </div>
  )
}

function useNotifications(s) {
  const last = useRef(0)
  useEffect(() => {
    if (!s) return
    const fresh = s.notifications.filter((n) => n.ts > last.current)
    if (last.current && 'Notification' in window && Notification.permission === 'granted') {
      fresh.filter((n) => n.kind !== 'info').slice(0, 3).forEach((n) => new Notification('WHALE AI SNIPER', { body: n.msg }))
    }
    if (s.notifications.length) last.current = Math.max(last.current, ...s.notifications.map((n) => n.ts))
  }, [s])
}

function Header({ s, conn }) {
  const real = s.exec_kind === 'live'
  return (
    <header>
      <h1><span>🐋 WHALE AI SNIPER PRO</span><span className={`chip ${conn === 'live' ? 'g' : 'y'}`}>{conn}</span></h1>
      <div className="chips">
        <span className={`chip ${s.running ? 'g' : ''}`}>{s.running ? '● RUNNING' : '○ STOPPED'}</span>
        <span className="chip b">{s.mode.toUpperCase()}</span>
        <span className={`chip ${real ? 'r' : 'b'}`}>{real ? 'REAL MONEY' : 'SIMULATED'}</span>
        {Object.entries(s.prices).map(([a, p]) => <span key={a} className="chip mono">{a} ${f(p.price, a === 'BTC' ? 0 : 2)}</span>)}
        <span className={`chip ${s.health.clob_ws ? 'g' : 'r'}`}>CLOB WS</span>
        <span className={`chip ${s.health.rtds ? 'g' : 'y'}`}>Chainlink</span>
      </div>
      {s.kill && <div className="banner halt">🛑 EMERGENCY SHUTDOWN active — press START to re-arm.</div>}
      {s.halted && <div className="banner halt">⛔ {s.halted}</div>}
      {!s.kill && real && <div className="banner real">⚠️ REAL MONEY trading is enabled for this mode.</div>}
      {!real && s.mode !== 'paper' && <div className="banner sim">{s.exec_note}</div>}
    </header>
  )
}

/* ------------------------------------------------------------------ markets */
function Markets({ s }) {
  const now = useNow()
  const ms = s.markets.filter((m) => m.active).concat(s.markets.filter((m) => !m.active))
  return (
    <div className="grid">
      {ms.length === 0 && <div className="card mut">No markets found yet. The scanner checks Polymarket every 15s. If this persists, see Health on the Control tab.</div>}
      {ms.map((m) => {
        const rem = m.end - now
        const d = m.decision
        const impl = m.implied_up
        return (
          <div className="card" key={m.slug}>
            <h3><span>{m.asset} · 15m {m.active ? '' : '(next)'}</span><span className="mono">{m.active ? mmss(rem) : `starts ${mmss(m.start - now)}`}</span></h3>
            <div className="row"><span className="mut">Open → Now</span><span className="mono">{f(m.open_price, 2)} → {f(m.price, 2)} <b className={cls(m.move_pct)}>{m.move_pct === null ? '' : `${m.move_pct >= 0 ? '+' : ''}${f(m.move_pct, 3)}%`}</b></span></div>
            <div className="px">
              <div><div className="up"><b>UP</b></div><div className="big mono">{f(m.up?.ask)}</div><small className="mut">bid {f(m.up?.bid)} · mid {f(m.up?.mid)}</small></div>
              <div><div className="dn"><b>DOWN</b></div><div className="big mono">{f(m.down?.ask)}</div><small className="mut">bid {f(m.down?.bid)} · mid {f(m.down?.mid)}</small></div>
            </div>
            <div className="row mut"><span>Market P(up)</span><span>Model P(up)</span></div>
            <div className="row mono"><b>{pct(impl, 0)}</b><b className="b">{d ? pct(d.p_up, 0) : '–'}</b></div>
            <div className="bar"><i style={{ width: `${(d ? d.p_up : impl || 0.5) * 100}%` }} /></div>
            <div className="row mut" style={{ marginTop: 6 }}><span>Vol ${f(m.volume, 0)} · Liq ${f(m.liquidity, 0)}</span><span>spread {f(m.up?.spread, 3)} · depth ${f(m.up?.depth_usd, 0)}</span></div>
            {d && (d.tradeable
              ? <div className="ok">✔ {d.side} qualifies — edge {pct(d.edge)} · p {pct(d.p_side, 0)} · max price {f(d.max_price)}{d.lastminute ? ' · LAST-MINUTE' : ''}</div>
              : <div className="reasons">{d.reasons.slice(0, 4).map((r, i) => <span key={i}>✕ {r}</span>)}</div>)}
          </div>
        )
      })}
    </div>
  )
}

/* ------------------------------------------------------------------ whales */
function Whales({ s }) {
  const [all, setAll] = useState(null)
  const [busy, setBusy] = useState(false)
  const rows = all || s.whales.top10
  return (
    <div className="grid">
      <div className="card">
        <h3><span>Whale consensus</span><span className="tag">{s.whales.tracked} tracked</span></h3>
        {s.markets.filter((m) => m.active).map((m) => (
          <div key={m.slug} className="row">
            <span>{m.asset}</span>
            <span className="mono"><b className="up">{m.whale.up_wallets}↑</b> <b className="dn">{m.whale.down_wallets}↓</b> <span className="mut">hedgers {m.whale.hedgers} · {m.whale.independence}</span> <b className={cls(m.whale.signal)}>{f(m.whale.signal, 2)}</b></span>
          </div>
        ))}
        <div className="reasons">{s.health.whales} · {s.health.wallets_scored} wallets scored from resolved-market results</div>
      </div>
      <div className="card">
        <h3><span>Large position alerts</span></h3>
        {s.whales.alerts.length === 0 && <div className="mut">None yet.</div>}
        {s.whales.alerts.slice(0, 12).map((a, i) => (
          <div className="note" key={i}><small>{new Date(a.ts * 1000).toLocaleTimeString()}</small><b className={a.dir === 'UP' ? 'up' : 'dn'}>{a.dir}</b> {a.asset} ${f(a.usd, 0)} @ {f(a.price)} <span className="mut">{a.name || short(a.wallet)} q{f(a.quality, 2)}</span>{a.large ? ' 🐋' : ''}</div>
        ))}
      </div>
      <div className="card" style={{ gridColumn: '1 / -1' }}>
        <h3><span>{all ? `Top ${all.length}` : 'Top 10'} wallets (verified results only)</span>
          <button className="btn" disabled={busy} onClick={async () => { setBusy(true); try { setAll((await api('/api/whales?n=100')).top) } finally { setBusy(false) } }}>Load top 100</button></h3>
        <div className="scroll"><table>
          <thead><tr><th>#</th><th>Wallet</th><th>Score</th><th>Win%</th><th>Wilson</th><th>n</th><th>PnL</th><th>ROI</th><th>Avg $</th><th>Entry</th><th>Recent</th><th>BTC</th><th>SOL</th></tr></thead>
          <tbody>{rows.map((w) => (
            <tr key={w.wallet}><td>{w.rank}</td><td>{w.name || short(w.wallet)}</td><td>{f(w.score, 0)}</td><td>{pct(w.win_rate, 0)}</td><td>{pct(w.wilson_lb, 0)}</td><td>{w.n}</td><td className={cls(w.pnl)}>{usd(w.pnl)}</td><td className={cls(w.roi)}>{pct(w.roi, 0)}</td><td>{f(w.avg_size, 0)}</td><td>{f(w.avg_entry)}</td><td>{pct(w.recent_wr, 0)}</td><td>{pct(w.btc_wr, 0)}/{w.btc_n}</td><td>{pct(w.sol_wr, 0)}/{w.sol_n}</td></tr>
          ))}</tbody>
        </table></div>
        {rows.length === 0 && <div className="mut">No wallets scored yet — the first universe build takes a few minutes after start (needs Data API access).</div>}
      </div>
    </div>
  )
}

/* ------------------------------------------------------------------ AI */
const COMP = { whale: 'Whale', momentum: 'Momentum', inefficiency: 'Inefficiency', technical: 'Technical', volume: 'Volume/Book' }
function CompBar({ v }) {
  return <div className="bar c" style={{ height: 8 }}><i className={v < 0 ? 'n' : ''} style={{ left: v >= 0 ? '50%' : `${50 + v * 50}%`, width: `${Math.abs(v) * 50}%` }} /></div>
}
function AI({ s }) {
  const c = s.calibration || {}
  return (
    <div className="grid">
      {s.markets.filter((m) => m.active && m.decision).map((m) => {
        const d = m.decision
        return (
          <div className="card" key={m.slug}>
            <h3><span>{m.asset} prediction</span><span className="tag">{d.calibrated ? 'calibrated' : 'UNCALIBRATED'}</span></h3>
            <div className="px"><div><b className="up">UP</b><div className="big">{pct(d.p_up, 0)}</div></div><div><b className="dn">DOWN</b><div className="big">{pct(1 - d.p_up, 0)}</div></div></div>
            <div className="row"><span className="mut">Opportunity score</span><b>{f(d.score, 0)}/100</b></div>
            <div className="row"><span className="mut">Whale score</span><b className={cls(d.components.whale)}>{f(d.components.whale, 2)}</b></div>
            <div className="row"><span className="mut">Market edge (best side {d.side || '–'})</span><b className={cls(d.edge)}>{pct(d.edge)}</b></div>
            <div className="row"><span className="mut">EV / share · fee</span><span className="mono">{f(d.ev, 3)} · {f(d.fee, 4)}</span></div>
            <div className="row"><span className="mut">Risk score</span><b className={d.risk > 60 ? 'dn' : d.risk > 35 ? 'warn' : 'up'}>{f(d.risk, 0)}/100</b></div>
            <div className="row"><span className="mut">Baseline (vol-distance) P(up)</span><span className="mono">{pct(d.p_base, 0)}</span></div>
            <div style={{ marginTop: 6 }}>{Object.entries(d.components).map(([k, v]) => (
              <div key={k}><div className="row"><span className="mut">{COMP[k]} <small>({Math.round((s.config.weights[k] / Object.values(s.config.weights).reduce((a, b) => a + b, 0)) * 100)}%)</small></span><span className="mono">{f(v, 2)}</span></div><CompBar v={v} /></div>
            ))}</div>
            {d.flash?.labels?.length > 0 && <div className="reasons">⚡ flash: {d.flash.labels.join(', ')}</div>}
          </div>
        )
      })}
      <div className="card">
        <h3><span>Calibration</span><span className={`tag ${c.ready ? 'ok' : ''}`}>{c.ready ? 'ready' : 'collecting data'}</span></h3>
        <div className="row"><span className="mut">Resolved markets recorded</span><span>{s.health.calib_markets}/{s.health.calib_needed}</span></div>
        <div className="row"><span className="mut">Brier raw / calibrated / coin-flip</span><span className="mono">{f(c.brier_raw, 3)} / {f(c.brier_calibrated, 3)} / 0.250</span></div>
        <div className="reasons">Model confidence is not treated as win probability until it has been calibrated against real outcomes. Until then, REAL-money modes stay blocked unless you explicitly override in .env.</div>
        {(c.reliability || []).map((r) => <div className="row mono" key={r.bin}><span className="mut">{r.bin} (n={r.n})</span><span>pred {pct(r.predicted, 0)} → actual {pct(r.actual, 0)}</span></div>)}
      </div>
    </div>
  )
}

/* ------------------------------------------------------------------ trading */
function Trading({ s }) {
  const t = s.trading, st = t.stats
  const act = async (id, what) => { try { await api(`/api/proposals/${id}/${what}`, { method: 'POST' }) } catch (e) { alert(e.message) } }
  return (
    <div className="grid">
      <div className="card">
        <h3><span>Performance ({s.exec_kind === 'live' ? 'real' : 'simulated'})</span></h3>
        <div className="row"><span className="mut">Balance</span><b className="big mono">{usd(t.balance)}</b></div>
        <div className="row"><span className="mut">Daily P&L</span><b className={cls(st.pnl_today)}>{usd(st.pnl_today)}</b></div>
        <div className="row"><span className="mut">Total P&L</span><b className={cls(st.pnl_total)}>{usd(st.pnl_total)}</b></div>
        <div className="row"><span className="mut">Win rate ({st.wins}/{st.settled})</span><b>{pct(st.win_rate, 0)}</b></div>
        <div className="row"><span className="mut">Open / exposure</span><span>{st.open} · {usd(st.open_cost)}</span></div>
        <div className="row"><span className="mut">Trades today</span><span>{st.trades_today}/{s.config.max_trades_per_day}</span></div>
      </div>
      {t.proposals.length > 0 && (
        <div className="card">
          <h3><span>⏳ Awaiting your approval</span></h3>
          {t.proposals.map((p) => (
            <div key={p.id}><div className="row"><b>{p.asset} <span className={p.side === 'UP' ? 'up' : 'dn'}>{p.side}</span></b><span>${f(p.usd)} @ ≤{f(p.max_price)}</span></div>
              <div className="reasons">p {pct(p.p_side, 0)} · edge {pct(p.edge)} · score {f(p.score, 0)} · {p.kind === 'live' ? 'REAL' : 'simulated'} · expires {mmss(p.expires - Date.now() / 1000)}</div>
              <div className="btns" style={{ marginTop: 6 }}><button className="btn g" onClick={() => act(p.id, 'approve')}>Approve</button><button className="btn r" onClick={() => act(p.id, 'reject')}>Reject</button></div></div>
          ))}
        </div>
      )}
      <div className="card" style={{ gridColumn: '1 / -1' }}>
        <h3><span>Open positions & orders</span></h3>
        <PosTable rows={t.positions} open />
      </div>
      <div className="card" style={{ gridColumn: '1 / -1' }}>
        <h3><span>Settled trades</span></h3>
        <PosTable rows={t.settled} />
      </div>
    </div>
  )
}
function PosTable({ rows, open }) {
  if (!rows.length) return <div className="mut">Nothing yet.</div>
  return <div className="scroll"><table><thead><tr><th>Market</th><th>Side</th><th>Entry</th><th>Shares</th><th>Cost</th><th>Fee</th><th>{open ? 'Status' : 'P&L'}</th><th>Mode</th></tr></thead>
    <tbody>{rows.map((p) => <tr key={p.id}><td>{p.asset} {new Date(p.opened_ts * 1000).toLocaleTimeString()}</td><td className={p.side === 'UP' ? 'up' : 'dn'}>{p.side}</td><td>{f(p.entry_price, 3)}</td><td>{f(p.shares)}</td><td>{usd(p.cost)}</td><td>{f(p.fee, 3)}</td><td className={open ? '' : cls(p.pnl)}>{open ? p.status : usd(p.pnl)}</td><td>{p.mode}</td></tr>)}</tbody></table></div>
}

/* ------------------------------------------------------------------ backtest */
function Backtest() {
  const [res, setRes] = useState(null)
  const [busy, setBusy] = useState('')
  const run = async (label, path) => { setBusy(label); try { setRes(await api(path, { method: 'POST' })) } catch (e) { setRes({ error: e.message }) } finally { setBusy('') } }
  const strat = res?.strategies
  return (
    <div className="grid">
      <div className="card" style={{ gridColumn: '1 / -1' }}>
        <h3><span>Historical backtesting</span></h3>
        <div className="btns">
          <button className="btn" disabled={!!busy} onClick={() => run('collect', '/api/collect?windows=100')}>{busy === 'collect' ? 'Downloading…' : '1 · Download history (100 windows)'}</button>
          <button className="btn g" disabled={!!busy} onClick={() => run('run', '/api/backtest/run')}>{busy === 'run' ? 'Running…' : '2 · Run backtest'}</button>
          <button className="btn y" disabled={!!busy} onClick={() => run('opt', '/api/backtest/optimize?iters=150')}>{busy === 'opt' ? 'Optimising…' : 'Optimise weights (out-of-sample)'}</button>
        </div>
        <div className="reasons">Results come only from real stored data. With no data you get an explicit "no data" message, never made-up numbers.</div>
      </div>
      {res?.message && <div className="card warn">{res.message}</div>}
      {res?.error && <div className="card dn">{res.error}</div>}
      {strat && (
        <div className="card" style={{ gridColumn: '1 / -1' }}>
          <h3><span>Strategy comparison · {res.markets} markets · {res.checkpoints} checkpoints</span></h3>
          <div className="scroll"><table><thead><tr><th>Strategy</th><th>Trades</th><th>Win%</th><th>95% CI</th><th>Avg win</th><th>Avg loss</th><th>P&L</th><th>ROI</th><th>Max DD</th></tr></thead>
            <tbody>{Object.entries(strat).map(([k, r]) => <tr key={k}><td>{k}</td><td>{r.trades}</td><td>{pct(r.win_rate, 1)}</td><td>{r.win_rate_95ci ? `${pct(r.win_rate_95ci[0], 0)}–${pct(r.win_rate_95ci[1], 0)}` : '–'}</td><td>{f(r.avg_profit_per_trade)}</td><td>{f(r.avg_loss_per_trade)}</td><td className={cls(r.total_pnl)}>{usd(r.total_pnl)}</td><td className={cls(r.roi)}>{pct(r.roi)}</td><td>{usd(r.max_drawdown)}</td></tr>)}</tbody></table></div>
          <h3 style={{ marginTop: 12 }}><span>Combined: by confidence · by time remaining · by asset</span></h3>
          <pre>{JSON.stringify({ by_confidence: strat.combined.by_confidence, by_time_remaining: strat.combined.by_time_remaining, by_asset: strat.combined.by_asset }, null, 1)}</pre>
          <h3><span>Assumptions</span></h3>
          <div className="reasons">{res.assumptions.map((a, i) => <span key={i}>• {a}</span>)}{res.notes.map((a, i) => <span key={i}>• {a}</span>)}</div>
        </div>
      )}
      {res?.best_weights && <div className="card" style={{ gridColumn: '1 / -1' }}><h3><span>Weight optimisation</span></h3><pre>{JSON.stringify(res, null, 1)}</pre></div>}
    </div>
  )
}

/* ------------------------------------------------------------------ controls */
const SETTINGS = [
  ['start_balance', 'Paper start balance $'], ['trade_amount', 'Trade amount $'], ['trade_pct', 'Trade size % of balance'], ['kelly_fraction', 'Kelly fraction cap'],
  ['max_daily_loss', 'Max daily loss $'], ['max_open_positions', 'Max open positions'], ['max_exposure_per_asset', 'Max exposure / asset $'], ['max_trades_per_day', 'Max trades / day'],
  ['max_balance_risk_pct', 'Max % balance / trade'], ['min_score', 'Min confidence score (0-100)'], ['min_edge', 'Min edge (EV per $1)'], ['max_entry_price', 'Max entry price'],
  ['max_spread', 'Max spread'], ['lm_seconds', 'Last-minute window (s)'], ['lm_min_edge', 'Last-minute min edge'], ['lm_cutoff', 'No orders in last (s)'],
]
function Controls({ s }) {
  const [msg, setMsg] = useState('')
  const [cfg, setCfg] = useState(s.config)
  const [dirty, setDirty] = useState(false)
  useEffect(() => { if (!dirty) setCfg(s.config) }, [s.config, dirty])
  const call = async (path, body) => { try { const r = await api(path, { method: 'POST', body }); setMsg(JSON.stringify(r)); return r } catch (e) { setMsg(e.message); alert(e.message) } }
  const setMode = async (mode) => {
    let confirm = ''
    if (mode !== 'paper' && s.health.live_gate) { if (!window.confirm(`Switch to ${mode.toUpperCase()}? This can place REAL orders with real money.`)) return; confirm = 'LIVE' }
    await call('/api/control/mode', { mode, confirm })
  }
  const save = async () => { const r = await api('/api/config', { method: 'PUT', body: cfg }); setMsg(`saved: ${r.changed.join(', ') || 'no changes'}`); setDirty(false) }
  const edit = (k, v) => { setDirty(true); setCfg({ ...cfg, [k]: v }) }
  const W = cfg.weights
  const wsum = Object.values(W).reduce((a, b) => a + b, 0) || 1
  return (
    <div className="grid">
      <div className="card">
        <h3><span>Bot control</span></h3>
        <div className="btns"><button className="btn g" onClick={() => call('/api/control/start')}>▶ START BOT</button><button className="btn" onClick={() => call('/api/control/stop')}>■ STOP BOT</button></div>
        <label>Operating mode</label>
        <div className="btns">{[['paper', 'PAPER'], ['semi', 'SEMI-AUTO'], ['auto', 'FULL AUTO']].map(([m, l]) => <button key={m} className={`btn ${s.mode === m ? 'sel' : ''}`} onClick={() => setMode(m)}>{l}</button>)}</div>
        <div className="reasons">{s.exec_note}</div>
        <button className="btn r kill" onClick={() => window.confirm('EMERGENCY SHUTDOWN: stop trading and cancel all open orders?') && call('/api/control/kill')}>🛑 EMERGENCY SHUTDOWN</button>
        {msg && <pre style={{ marginTop: 8 }}>{msg}</pre>}
      </div>
      <div className="card">
        <h3><span>Health</span></h3>
        <div className="row"><span className="mut">CLOB websocket</span><b className={s.health.clob_ws ? 'up' : 'dn'}>{s.health.clob_ws ? 'connected' : 'down'}</b></div>
        <div className="row"><span className="mut">Chainlink (RTDS)</span><b className={s.health.rtds ? 'up' : 'warn'}>{s.health.rtds ? 'connected' : 'exchange fallback'}</b></div>
        <div className="row"><span className="mut">Candles from</span><span>{Object.values(s.health.candle_src).join(', ') || '–'}</span></div>
        {Object.entries(s.prices).map(([a, p]) => <div className="row" key={a}><span className="mut">{a} basis (Chainlink−exch)</span><span>{p.basis_bps === null ? '–' : `${f(p.basis_bps, 1)} bps`}</span></div>)}
        <div className="row"><span className="mut">Live gate (.env)</span><b className={s.health.live_gate ? 'warn' : ''}>{s.health.live_gate ? 'OPEN' : 'closed'}</b></div>
        {s.health.live_blocked && <div className="reasons">Live blocked: {s.health.live_blocked}</div>}
        {s.health.last_error && <div className="reasons dn">last error: {s.health.last_error}</div>}
        <button className="btn" style={{ marginTop: 8 }} onClick={async () => { await api('/api/test-notification', { method: 'POST' }); setMsg('test notification sent') }}>Send test alert</button>{' '}
        {'Notification' in window && <button className="btn" onClick={() => Notification.requestPermission()}>Enable browser alerts</button>}
      </div>
      <div className="card" style={{ gridColumn: '1 / -1' }}>
        <h3><span>Settings</span><button className="btn g" disabled={!dirty} onClick={save}>Save</button></h3>
        <div className="grid" style={{ gridTemplateColumns: 'repeat(auto-fit,minmax(170px,1fr))' }}>
          {SETTINGS.map(([k, l]) => <div key={k}><label>{l}</label><input type="number" step="any" value={cfg[k]} onChange={(e) => edit(k, e.target.value === '' ? '' : Number(e.target.value))} /></div>)}
          <div><label>Sizing mode</label><select value={cfg.size_mode} onChange={(e) => edit('size_mode', e.target.value)}><option value="fixed">Fixed $</option><option value="pct">% of balance</option></select></div>
        </div>
        <label style={{ marginTop: 12 }}>Score weights (auto-normalised; defaults are untested priors — validate with the backtester)</label>
        {Object.keys(W).map((k) => <div className="row" key={k}><span style={{ width: 110 }}>{COMP[k]}</span><input type="range" min="0" max="1" step="0.05" value={W[k]} onChange={(e) => edit('weights', { ...W, [k]: Number(e.target.value) })} /><span style={{ width: 44, textAlign: 'right' }}>{Math.round((W[k] / wsum) * 100)}%</span></div>)}
      </div>
      <div className="card" style={{ gridColumn: '1 / -1' }}>
        <h3><span>Notifications</span></h3>
        {s.notifications.map((n, i) => <div className="note" key={i}><small>{new Date(n.ts * 1000).toLocaleTimeString()}</small><span className={n.level === 'bad' ? 'dn' : n.level === 'good' ? 'up' : n.level === 'warn' ? 'warn' : ''}>{n.msg}</span></div>)}
      </div>
    </div>
  )
}
