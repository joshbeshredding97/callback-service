import { money, num, outcome, pct, price, short, time } from './format.js'

function Table({ head, rows, empty }) {
  if (!rows.length) return <p className="note">{empty}</p>
  return (
    <div className="scroll">
      <table>
        <thead><tr>{head.map((h) => <th key={h}>{h}</th>)}</tr></thead>
        <tbody>{rows.map((cells, i) => <tr key={i}>{cells.map((c, j) => <td key={j}>{c}</td>)}</tr>)}</tbody>
      </table>
    </div>
  )
}

export function Market({ state }) {
  const m = state.market
  if (!m) return <div className="card"><h2>Current market</h2><p className="note">Looking for the active market…</p></div>
  const left = Math.max(0, Math.round(m.end - state.time))
  return (
    <div className="card">
      <h2>Current market</h2>
      <p><a href={m.url} target="_blank" rel="noreferrer">{m.title}</a></p>
      <p className="big">{Math.floor(left / 60)}:{String(left % 60).padStart(2, '0')} left</p>
      <Table head={['Outcome', 'Best bid', 'Best ask']} empty=""
        rows={[['▲ UP', price(m.up.bid), price(m.up.ask)], ['▼ DOWN', price(m.down.bid), price(m.down.ask)]]} />
      {state.venue === 'us'
        ? <p className="note">Price to beat: {money(m.strike)}. Bitcoin index (BRTI) now: {money(m.index)}.</p>
        : <p className="note">Opening 60s average ({m.price_source}): {money(m.strike)}. Settlement uses Chainlink, so this is an approximation.</p>}
      <p className="note">Feeds: {Object.entries(state.feeds).map(([k, v]) => `${k} ${v}`).join(' · ')}</p>
    </div>
  )
}

export function Signal({ signal }) {
  return (
    <div className="card">
      <h2>Prediction</h2>
      <p className="big">{signal.direction ? outcome(signal.direction) : 'NO TRADE'}</p>
      {[['▲ UP score', signal.up], ['▼ DOWN score', signal.down]].map(([label, value]) => (
        <div key={label} className="meter">
          <span>{label}</span>
          <div className="track" role="meter" aria-label={label} aria-valuemin="0" aria-valuemax="100" aria-valuenow={value}>
            <div style={{ width: `${value}%` }} />
          </div>
          <span>{num(value, 0)}/100</span>
        </div>
      ))}
      <p>Model estimate of P(Up): {pct(signal.fair_up)}</p>
      <p className="note">Scores measure how strongly signals agree. Neither number is a guaranteed or calibrated probability.</p>
      <Table head={['Signal group', 'Score (+ up, − down)']} empty="Collecting data…"
        rows={Object.entries(signal.groups).map(([k, v]) => [k, num(v)])} />
      <details>
        <summary>Individual signals</summary>
        <Table head={['Signal', 'Score']} empty="" rows={Object.entries(signal.components).map(([k, v]) => [k.replaceAll('_', ' '), num(v)])} />
      </details>
      {signal.reasons.map((r) => <p key={r} className="note">• {r}</p>)}
    </div>
  )
}

export function Orders({ title, rows, empty }) {
  return (
    <div className="card">
      <h2>{title}</h2>
      <Table empty={empty} head={['Time', 'Purpose', 'Side', 'Outcome', 'Price', 'Size', 'Filled', 'Type', 'Status']}
        rows={rows.map((o) => [time(o.created), o.intent, o.side, outcome(o.outcome), num(o.price), num(o.size), num(o.filled),
          `${o.order_type}${o.post_only ? ' post-only' : ''}`, o.status])} />
    </div>
  )
}

export function Positions({ rows }) {
  return (
    <div className="card">
      <h2>Open positions</h2>
      <Table empty="No open positions." head={['Market', 'Outcome', 'Shares', 'Avg price', 'Cost', 'Unrealized P/L', 'State']}
        rows={rows.map((p) => [p.market_slug, outcome(p.outcome), num(p.shares), num(p.avg_price, 3), money(p.cost), money(p.unrealized, true),
          p.status === 'SETTLING' ? 'awaiting resolution' : 'open'])} />
    </div>
  )
}

export function History({ rows }) {
  return (
    <div className="card">
      <h2>Trading history</h2>
      <Table empty="No closed trades yet." head={['Closed', 'Market', 'Outcome', 'Shares', 'Bought for', 'Returned', 'P/L', 'How']}
        rows={rows.map((p) => [time(p.closed), p.market_slug, outcome(p.outcome), num(p.bought_shares), money(p.bought_cost),
          money(p.proceeds), money(p.realized, true), p.close_reason])} />
    </div>
  )
}

export function Whales({ whales }) {
  if (!whales) return null
  return (
    <div className="card">
      <h2>Whale activity</h2>
      <p className="note">
        Net direction {num(whales.score)} (+ up, − down) · 30s exposure shift {money(whales.exposure_shift, true)} · {whales.tracked_wallets} leaderboard and watched wallets
      </p>
      <Table empty="No large trades seen recently." head={['Time', 'Venue', 'Trader', 'Trade', 'USD', 'Flags']}
        rows={whales.activity.slice(0, 15).map((a) => [time(a.ts), a.venue, a.name || short(a.wallet), a.text, money(a.usd), a.tags.join(', ')])} />
      <details>
        <summary>Largest positions in this market</summary>
        <Table empty="Not loaded yet." head={['Outcome', 'Wallet', 'Shares', 'Leaderboard']}
          rows={whales.holders.map((h) => [outcome(h.outcome), short(h.wallet), num(h.shares, 0), h.leaderboard ? '✓' : ''])} />
      </details>
    </div>
  )
}

export function Activity({ state }) {
  const a = state.proxy_agreement
  return (
    <div className="card">
      <h2>Bot log</h2>
      <p className="note">Exchange-price direction matched the official result in {a.same} of {a.n} watched markets.</p>
      <ul className="log">
        {state.events.map((e, i) => (
          <li key={i} className={e.level}>
            <time>{time(e.ts)}</time> {e.level === 'error' ? '✖ ' : e.level === 'warning' ? '⚠ ' : ''}{e.message}
          </li>
        ))}
      </ul>
    </div>
  )
}
