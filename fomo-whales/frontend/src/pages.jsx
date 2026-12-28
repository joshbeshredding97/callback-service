import { useState } from 'react'
import { usd, num, pct, when, short, tone, Pnl, Pill, Table, Stat } from './util.jsx'

const nameOf = (s, wallet) => {
  const w = s.whales.find((x) => x.wallet === wallet)
  return w ? `#${w.rank} ${w.username || short(wallet)}` : short(wallet)
}

const traderCols = (s) => {
  const of = (row) => s.whales.find((w) => w.wallet === row.wallet)
  return [['Win rate', (r) => pct(of(r)?.win_rate)], ['ROI (est.)', (r) => pct(of(r)?.roi)]]
}

const eventCols = (s) => [
  ['Time', (e) => when(e.time)],
  ['Whale', (e) => nameOf(s, e.wallet), 'l'],
  ['Action', (e) => <><Pill text={e.action} />{e.reversal && <span className="a"> direction change</span>}{e.liquidation && <span className="r"> liquidation</span>}</>, 'l'],
  ['Asset', (e) => e.coin, 'l'],
  ['Size', (e) => num(e.size)],
  ['Value', (e) => usd(e.notional)],
  ['Fill price', (e) => num(e.price)],
  ['Avg entry', (e) => num(e.entry_price)],
  ['Leverage', (e) => e.leverage ? e.leverage + 'x' : '—'],
  ['Realized', (e) => e.closed_pnl ? <Pnl v={e.closed_pnl - e.fee} /> : '—'],
  ...traderCols(s),
]

const tradeCols = (s) => [
  ['Closed', (t) => when(t.time)],
  ['Whale', (t) => nameOf(s, t.wallet), 'l'],
  ['Asset', (t) => t.coin, 'l'],
  ['Side', (t) => <Pill text={t.direction} />, 'l'],
  ['Value', (t) => usd(t.notional)],
  ['Exit price', (t) => num(t.px)],
  ['Net realized', (t) => <Pnl v={t.closed_pnl - t.fee} />],
]

const positions = (s, side) => s.whales.flatMap((w) => Object.entries(w.positions)
  .filter(([, p]) => !side || (side === 'LONG' ? p.size > 0 : p.size < 0))
  .map(([coin, p]) => ({ ...p, coin, wallet: w.wallet, key: w.wallet + coin })))
  .sort((a, b) => b.value - a.value)

function Positions({ s, side }) {
  const rows = positions(s, side)
  return (<>
    <h2>Open {side} positions</h2>
    <p className="note">{rows.length} positions · {usd(rows.reduce((a, p) => a + p.value, 0))} total exposure. Unrealized PNL is not profit until closed.</p>
    <Table rows={rows} empty={`No top whale holds a ${side} position right now.`} cols={[
      ['Whale', (p) => nameOf(s, p.wallet)],
      ['Asset', (p) => p.coin, 'l'],
      ['Size', (p) => num(Math.abs(p.size))],
      ['Value', (p) => usd(p.value)],
      ['Avg entry', (p) => num(p.entry)],
      ['Mark', (p) => num(s.markets[p.coin]?.mark)],
      ['Leverage', (p) => `${p.leverage}x ${p.margin}`],
      ['Liq. price', (p) => num(p.liquidation)],
      ['Unrealized', (p) => <Pnl v={p.unrealized} />],
      ...traderCols(s),
    ]} />
  </>)
}

function Overview({ s, go }) {
  const all = positions(s)
  const longs = all.filter((p) => p.size > 0).reduce((a, p) => a + p.value, 0)
  const shorts = all.filter((p) => p.size < 0).reduce((a, p) => a + p.value, 0)
  return (<>
    <div className="grid">
      <Stat label="Top whales tracked" value={s.whales.length} sub={s.health.ranking.builder_wallets ? `from ${s.health.ranking.builder_wallets.toLocaleString()} builder-address wallets` : null} />
      <Stat label="Long exposure" value={usd(longs)} className="g" />
      <Stat label="Short exposure" value={usd(shorts)} className="r" />
      <Stat label="Active signals" value={s.signals.filter((x) => x.direction !== 'WAIT').length} sub={`${s.signals.length} assets assessed`} />
    </div>
    <h2>Latest alerts</h2>
    <Table rows={s.alerts.slice(0, 15)} empty="No alerts yet. Alerts fire only on new, real whale activity seen after startup." cols={[
      ['Time', (a) => when(a.time)], ['Alert', (a) => a.title, 'l'], ['Detail', (a) => a.message, 'l'],
    ]} />
    <h2>Latest whale moves</h2>
    <Table rows={s.events.slice(0, 10)} cols={eventCols(s)} empty="No activity recorded yet." onRow={() => go('Live Whale Activity')} />
  </>)
}

function Whales({ s }) {
  const [open, setOpen] = useState(null)
  const [trades, setTrades] = useState([])
  const show = async (w) => {
    setOpen(w.wallet)
    setTrades([])
    const r = await fetch(`/api/whales/${w.wallet}/trades`)
    if (r.ok) setTrades(await r.json())
  }
  const w = s.whales.find((x) => x.wallet === open)
  const rename = async () => {
    const name = window.prompt('Label for this wallet (for example a username you know them by)', w.username || '')
    if (name !== null) await fetch('/api/alias', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ wallet: w.wallet, username: name }) })
  }
  return (<>
    <h2>Top 10 whales</h2>
    <p className="note">Ranked on profitability only; volume has no weight. Score: percentile of realized PNL 35%, ROI 20%, win rate 15%, profitable days 15%, recent 7d 10%, risk-adjusted 5%. A wallet must show profit both in its fills and in Hyperliquid’s own 30-day perp PNL. Scores are cut 40% when open losses exceed realized profit. Click a row for detail.</p>
    <Table rows={s.whales.map((x) => ({ ...x, key: x.wallet }))} onRow={show} empty={`Ranking in progress: ${s.health.ranking.stage} ${s.health.ranking.done ?? ''}/${s.health.ranking.total ?? ''}`} cols={[
      ['Rank', (x) => x.rank],
      ['Trader', (x) => <>{x.username || short(x.wallet)}{x.open_loss_warning && <span className="a" title="Open losses exceed realized profit"> ⚠</span>}</>, 'l'],
      ['Score', (x) => x.score],
      ['Realized PNL', (x) => <Pnl v={x.realized_pnl} />],
      ['Hyperliquid 30d PNL', (x) => x.hl_month_pnl == null ? <span className="a">awaiting re-rank</span> : <><Pnl v={x.hl_month_pnl} /> <span className="g">✓</span></>],
      ['Unrealized', (x) => <Pnl v={x.live ? x.live.unrealized : x.unrealized_pnl} />],
      ['ROI (est.)', (x) => <span className={tone(x.roi)}>{pct(x.roi)}</span>],
      ['Win rate', (x) => pct(x.win_rate)],
      ['Profitable days', (x) => pct(x.consistency)],
      ['7d realized', (x) => <Pnl v={x.recent_pnl} />],
      ['Max drawdown', (x) => usd(x.max_drawdown)],
      ['Volume', (x) => usd(x.volume)],
      ['Closes', (x) => x.closed_trades],
      ['Window', (x) => x.window_days + 'd' + (x.truncated ? '*' : '')],
    ]} />
    <p className="note">* Hyperliquid only returns a wallet's most recent fills, so this window is shorter than requested.</p>
    {w && (<>
      <h2>#{w.rank} {w.username || short(w.wallet)}</h2>
      <p className="note">Wallet <code>{w.wallet}</code> <button className="act" onClick={rename}>Set label</button></p>
      <div className="grid">
        <Stat label="Historical win rate" value={pct(w.win_rate)} sub={`${w.closed_trades} closing trades in ${w.window_days} days`} />
        <Stat label="ROI (estimated)" value={pct(w.roi)} className={tone(w.roi)} sub="profit / average account value" />
        <Stat label="LONG win rate" value={pct(w.long_win_rate)} sub={usd(w.long_pnl, true) + ' from longs'} />
        <Stat label="SHORT win rate" value={pct(w.short_win_rate)} sub={usd(w.short_pnl, true) + ' from shorts'} />
      </div>
      <Table rows={positions({ ...s, whales: [w] })} empty="No open positions." cols={[
        ['Asset', (p) => p.coin], ['Side', (p) => <Pill text={p.size > 0 ? 'LONG' : 'SHORT'} />, 'l'], ['Size', (p) => num(Math.abs(p.size))],
        ['Avg entry', (p) => num(p.entry)], ['Value', (p) => usd(p.value)], ['Leverage', (p) => p.leverage + 'x'], ['Unrealized', (p) => <Pnl v={p.unrealized} />],
      ]} />
      <h2>Historical closing trades</h2>
      <Table rows={trades.map((t) => ({ ...t, key: t.coin + t.oid }))} cols={tradeCols(s)} empty="Loading or none." />
    </>)}
  </>)
}

function Activity({ s }) {
  const [coin, setCoin] = useState('')
  const rows = s.events.filter((e) => !coin || e.coin.toLowerCase().includes(coin.toLowerCase()))
  return (<>
    <h2>Live whale activity</h2>
    <p><input placeholder="Filter asset (BTC, ETH, xyz:NVDA…)" value={coin} onChange={(e) => setCoin(e.target.value)} /> <span className="note">{Object.keys(s.markets).length} markets monitored</span></p>
    <Table rows={rows} cols={eventCols(s)} empty="No matching activity." />
  </>)
}

function Consensus({ s }) {
  const side = (k) => (r) => r[k + '_whales'] ? <span className={k === 'long' ? 'g' : 'r'}>{r[k + '_whales']} <span className="d">({r[k + '_new']} new / {r[k + '_existing']} held)</span></span> : '0'
  const found = s.consensus.filter((r) => r.detected)
  return (<>
    <h2>Consensus detected</h2>
    <div className="grid">{found.map((r) => {
      const k = r.detected.toLowerCase()
      return <Stat key={r.coin} label={`${r.coin} · ${r.detected}`} value={usd(r[k + '_exposure'])} className={k === 'long' ? 'g' : 'r'}
        sub={`${r[k + '_whales']} whales ${k} · ${pct(r.agreement)} agreement`} />
    })}</div>
    {!found.length && <div className="card d">No asset currently meets the rule.</div>}
    <p className="note">Rule: at least {s.settings.consensus_min_whales} top whales on one side, 60% or more of holders, and at least 40% of the combined dollars.</p>
    <h2>Combined whale exposure by asset</h2>
    <p className="note">“New” means the position was opened or flipped within the last {s.settings.consensus_window_min} minutes; “held” is older. Agreement is the majority side among whales holding that asset.</p>
    <Table rows={s.consensus.map((r) => ({ ...r, key: r.coin }))} empty="No open positions yet." cols={[
      ['Asset', (r) => r.coin],
      ['Whales long', side('long')], ['Whales short', side('short')],
      ['Direction', (r) => <Pill text={r.direction} />],
      ['Detector', (r) => r.detected ? <Pill text={r.detected} /> : r.contested ? <span className="a">contested by money</span> : '—', 'l'],
      ['Combined exposure', (r) => usd(r.gross_exposure)],
      ['Net (long − short)', (r) => <Pnl v={r.net_exposure} />],
      ['Agreement', (r) => pct(r.agreement)],
      ['Long exposure', (r) => usd(r.long_exposure)], ['Short exposure', (r) => usd(r.short_exposure)],
      ['Long avg entry', (r) => num(r.long_avg_entry)], ['Short avg entry', (r) => num(r.short_avg_entry)],
      ['Size change (window)', (r) => <Pnl v={r.net_change_usd} />],
    ]} />
  </>)
}

function Signals({ s }) {
  const rec = s.signal_record
  const decided = (rec.win || 0) + (rec.loss || 0)
  return (<>
    <h2>AI signals</h2>
    <div className="banner">Rule-based weighted-evidence model, not machine learning. “Confidence” is how strongly the inputs agree, not a probability of profit. Nothing is traded automatically.</div>
    <p className="note">Measured track record since install: {decided ? `${rec.win || 0} target / ${rec.loss || 0} stop (${pct((rec.win || 0) / decided)} of ${decided} resolved)` : 'no resolved signals yet'}.</p>
    <div className="grid" style={{ gridTemplateColumns: 'repeat(auto-fill,minmax(330px,1fr))' }}>
      {s.signals.map((x) => (
        <div className="card signal" key={x.coin}>
          <Pill text={x.direction === 'WAIT' ? 'WAIT' : x.direction + ' SIGNAL'} /> <b>{x.coin}</b>
          <small>Price {num(x.price)} · evidence {x.confidence}% · {when(x.time)}</small>
          <small>Whale avg entry {num(x.whale_entry)}</small>
          {x.direction === 'WAIT'
            ? <small className="a">Waiting: {x.wait_reason}</small>
            : <small>Observe entry {num(x.entry)} · stop {num(x.stop)} · target {num(x.target)}</small>}
          <ul>{x.evidence.map((e) => <li key={e}>{e}</li>)}{x.unavailable.map((e) => <li key={e} className="a">Unavailable: {e}</li>)}</ul>
          <small className="d">{x.risk}</small>
        </div>))}
    </div>
    {!s.signals.length && <div className="card d">Signals appear once whale positions and market data have loaded (about a minute after ranking).</div>}
  </>)
}

function Biggest({ s }) {
  return (<>
    <h2>Biggest recent moves</h2>
    <Table rows={[...s.events].sort((a, b) => b.notional - a.notional).slice(0, 50)} cols={eventCols(s)} empty="No activity recorded yet." />
    <h2>Biggest open positions</h2>
    <Table rows={positions(s).slice(0, 25)} empty="No open positions." cols={[
      ['Whale', (p) => nameOf(s, p.wallet)], ['Asset', (p) => p.coin, 'l'], ['Side', (p) => <Pill text={p.size > 0 ? 'LONG' : 'SHORT'} />, 'l'],
      ['Value', (p) => usd(p.value)], ['Unrealized', (p) => <Pnl v={p.unrealized} />],
    ]} />
  </>)
}

function Cumulative({ series }) {
  if (series.length < 2) return <span className="d">not enough days</span>
  let t = 0
  const v = series.map(([, x]) => (t += x))
  const lo = Math.min(0, ...v), hi = Math.max(0, ...v), y = (x) => 38 - ((x - lo) / (hi - lo || 1)) * 36
  const pts = v.map((x, i) => `${(i / (v.length - 1)) * 200},${y(x)}`).join(' ')
  return (<svg width="200" height="40" role="img" aria-label={`Cumulative realized PNL ${usd(t, true)}`}>
    <line x1="0" x2="200" y1={y(0)} y2={y(0)} stroke="#222a3a" />
    <polyline points={pts} fill="none" strokeWidth="2" stroke={t >= 0 ? '#2fd48a' : '#ff5c70'} />
  </svg>)
}

function History({ s }) {
  const best = (f) => s.whales.filter((w) => f(w) != null).sort((a, b) => f(b) - f(a))[0]
  const card = (label, f, fmt) => { const w = best(f); return <Stat label={label} value={w ? nameOf(s, w.wallet) : '—'} sub={w ? fmt(f(w)) : null} /> }
  const coins = {}
  s.whales.forEach((w) => Object.entries(w.coin_pnl).forEach(([c, v]) => { coins[c] = (coins[c] || 0) + v }))
  const top = Object.entries(coins).sort((a, b) => b[1] - a[1])[0]
  return (<>
    <h2>Leaderboard</h2>
    <div className="grid">
      {card('Best-performing trader', (w) => w.score, (v) => 'score ' + v)}
      {card('Highest ROI', (w) => w.roi, (v) => pct(v))}
      {card('Highest win rate', (w) => w.win_rate, (v) => pct(v))}
      <Stat label="Most profitable asset" value={top ? top[0] : '—'} sub={top ? usd(top[1], true) + ' realized' : null} />
      {card('Best LONG trader', (w) => w.long_trades ? w.long_pnl : null, (v) => usd(v, true) + ' from longs')}
      {card('Best SHORT trader', (w) => w.short_trades ? w.short_pnl : null, (v) => usd(v, true) + ' from shorts')}
    </div>
    <Table rows={s.whales.map((w) => ({ ...w, key: w.wallet }))} empty="Ranking in progress." cols={[
      ['Trader', (w) => nameOf(s, w.wallet)], ['Realized PNL', (w) => <Pnl v={w.realized_pnl} />],
      ['Cumulative realized', (w) => <Cumulative series={w.daily_pnl} />],
      ['Long PNL (win%)', (w) => <><Pnl v={w.long_pnl} /> <span className="d">{pct(w.long_win_rate)}</span></>],
      ['Short PNL (win%)', (w) => <><Pnl v={w.short_pnl} /> <span className="d">{pct(w.short_win_rate)}</span></>],
      ['Fees paid', (w) => usd(w.fees)],
    ]} />
    <p className="note">Realized = closed PNL minus trading fees. Funding payments are not included.</p>
    <h2>Recent winning trades</h2>
    <Table rows={s.recent_trades.filter((t) => t.closed_pnl - t.fee > 0).slice(0, 20).map((t) => ({ ...t, key: t.wallet + t.coin + t.oid }))} cols={tradeCols(s)} empty="None yet." />
    <h2>Recent losing trades</h2>
    <Table rows={s.recent_trades.filter((t) => t.closed_pnl - t.fee <= 0).slice(0, 20).map((t) => ({ ...t, key: t.wallet + t.coin + t.oid }))} cols={tradeCols(s)} empty="None yet." />
  </>)
}

function SideBoards({ s }) {
  const label = (wallet) => s.whales.find((w) => w.wallet === wallet)?.username || short(wallet)
  return (<>
    {['long', 'short'].map((k) => (<div key={k}>
      <h2>Best {k.toUpperCase()} traders</h2>
      <Table rows={(s.boards[k] || []).map((r, i) => ({ ...r, key: r.wallet, place: i + 1 }))} empty="Appears after the next ranking completes." cols={[
        ['Rank', (r) => r.place],
        ['Trader', (r) => <span title={r.wallet}>{label(r.wallet)}</span>, 'l'],
        [`${k.toUpperCase()} realized PNL`, (r) => <Pnl v={r.pnl} />],
        [`${k.toUpperCase()} win rate`, (r) => pct(r.win_rate)],
        [`${k.toUpperCase()} closes`, (r) => r.trades],
        ['Overall win rate', (r) => pct(r.overall_win_rate)],
        ['ROI (est.)', (r) => pct(r.roi)],
        ['Live alerts', (r) => r.monitored ? <span className="g">yes, in Top 10</span> : <span className="d">no</span>, 'l'],
      ]} />
    </div>))}
    <p className="note">Drawn from every wallet that passed the profit checks in the last ranking (not only the Top 10), with 5 or more closing trades on that side. Only Top 10 wallets are monitored live.</p>
  </>)
}

const LABELS = {
  discovery_days: 'Days of builder trades used to find candidates', history_days: 'Days of wallet history used to rank',
  candidates: 'Candidates analysed per ranking', min_closed_trades: 'Minimum closing trades to qualify',
  min_account_value: 'Minimum account value ($)', max_fills_per_day: 'Exclude bots above this many fills/day',
  rank_refresh_hours: 'Re-rank every (hours)', large_trade_usd: '“Large trade” alert size ($)',
  resize_alert_usd: 'Alert on increase/reduce above ($)', min_alert_usd: 'Ignore opens/closes below ($, 0 = alert all)',
  alert_cooldown_sec: 'Repeat-alert cooldown (seconds)', consensus_min_whales: 'Whales needed for consensus',
  consensus_window_min: 'Consensus window (minutes)', surge_min_whales: 'Whales needed for surge alert',
  surge_window_min: 'Surge window (minutes)', signal_min_score: 'Minimum evidence score for a signal',
  telegram_enabled: 'Send Telegram alerts (1 = yes)',
}

function Settings({ s, sound, setSound }) {
  const [draft, setDraft] = useState({})
  const [msg, setMsg] = useState('')
  const save = async () => {
    const r = await fetch('/api/settings', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(draft) })
    setMsg(r.ok ? 'Saved.' : (await r.json()).detail?.toString() || 'Invalid value')
    if (r.ok) setDraft({})
  }
  const t = s.health.telegram
  return (<>
    <h2>Settings</h2>
    <div className="card">
      <p><button className={'act ' + (sound ? 'on' : '')} onClick={() => setSound(!sound)}>Sound alerts {sound ? 'on' : 'off'}</button>{' '}
        <button className="act" onClick={() => window.Notification?.requestPermission()}>Enable desktop notifications</button>{' '}
        <button className="act" onClick={() => fetch('/api/rerank', { method: 'POST' })}>Re-rank now</button></p>
      <p className="note">Telegram: {t.configured ? (t.error || 'configured') : 'not configured (optional). Add TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID to .env and restart.'}</p>
      <table><tbody>{Object.entries(s.settings).map(([k, v]) => (
        <tr key={k}><td>{LABELS[k] || k}</td><td><input type="number" value={draft[k] ?? v} onChange={(e) => setDraft({ ...draft, [k]: Number(e.target.value) })} /></td></tr>))}
      </tbody></table>
      <p><button className="act" disabled={!Object.keys(draft).length} onClick={save}>Save</button> <span className="note">{msg}</span></p>
    </div>
    <p className="note">Builder address (attributed to FOMO, unverified): <code>{s.health.builder}</code></p>
  </>)
}

export const PAGES = {
  Overview, 'Top 10 Whales': Whales, 'Best LONG / SHORT': SideBoards, 'Live Whale Activity': Activity,
  'LONG Positions': (p) => <Positions {...p} side="LONG" />, 'SHORT Positions': (p) => <Positions {...p} side="SHORT" />,
  'Whale Consensus': Consensus, 'AI Signals': Signals, 'Biggest Trades': Biggest, 'Historical Performance': History, Settings,
}
