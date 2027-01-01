import { useCallback, useEffect, useState } from 'react'
import { api } from './api.js'
import { Controls, Settings, Tile } from './panels.jsx'
import { Activity, History, Market, Orders, Positions, Signal, Whales } from './sections.jsx'
import { money, num, pct } from './format.js'

export default function App() {
  const [state, setState] = useState(null)
  const [error, setError] = useState('')
  const [needToken, setNeedToken] = useState(false)

  const refresh = useCallback(async () => {
    try {
      setState(await api('state'))
      setError('')
      setNeedToken(false)
    } catch (e) {
      if (e.status === 401) setNeedToken(true)
      else setError('Cannot reach the bot. The figures below may be out of date.')
    }
  }, [])

  useEffect(() => {
    let timer
    let stopped = false
    const loop = async () => {
      await refresh()
      if (!stopped) timer = setTimeout(loop, 1000)
    }
    loop()
    return () => {
      stopped = true
      clearTimeout(timer)
    }
  }, [refresh])

  if (needToken)
    return (
      <form className="card token" onSubmit={(e) => { e.preventDefault(); sessionStorage.setItem('token', e.target.token.value); refresh() }}>
        <label>Dashboard token <input name="token" type="password" autoFocus /></label>
        <button>Unlock</button>
      </form>
    )
  if (!state) return <p className="loading">{error || 'Connecting to the bot…'}</p>

  const { stats, btc } = state
  return (
    <main className={state.mode}>
      <header>
        <h1>BTC 5-minute Up/Down bot</h1>
        <span className={`badge ${state.mode}`}>{state.mode === 'live' ? '● LIVE: REAL MONEY' : '○ PAPER TRADING'}</span>
        <span className="badge paper">{state.venue === 'us' ? 'Polymarket US' : 'polymarket.com'}</span>
        <span className={`badge ${state.halted ? 'critical' : state.enabled ? 'good' : 'warn'}`}>
          {state.halted ? '■ STOPPED' : state.enabled ? '▶ BOT ON' : '❚❚ BOT OFF'}
        </span>
        <Controls state={state} refresh={refresh} />
      </header>

      {error && <div className="banner critical" role="alert">✖ {error}</div>}
      {state.halted && <div className="banner critical">■ Emergency stop is active. No orders will be placed; open positions go to market resolution.</div>}
      {state.geoblock.blocked === true && <div className="banner warn">⚠ Polymarket blocks order placement from this server's location ({state.geoblock.country}). Live mode will refuse to start.</div>}
      <p className="status">Status: {state.status}</p>

      <section className="tiles">
        <Tile label={state.mode === 'live' ? (state.venue === 'us' ? 'Account balance (USD)' : 'Wallet balance (USDC)') : 'Paper balance'} value={money(state.balance)} note={`equity ${money(state.equity)}`} />
        <Tile label={state.venue === 'us' ? 'Available USD' : 'Available USDC'} value={money(state.available)} />
        {state.venue === 'us'
          ? <Tile label="BTC live price (BRTI)" value={money(state.market?.index)} note="the index Polymarket US settles on" />
          : <Tile label="BTC price" value={money(btc.price)} note={btc.source ? `source: ${btc.source}` : 'no fresh data'} />}
        <Tile label="Total P/L (realized)" value={money(stats.total_pnl, true)} tone={stats.total_pnl} />
        <Tile label="Today's P/L (UTC)" value={money(stats.daily_pnl, true)} tone={stats.daily_pnl} note={`unrealized ${money(state.unrealized, true)}`} />
        <Tile label="Total trades" value={stats.total_trades} note={`${stats.daily_trades} today`} />
        <Tile label="Win rate" value={pct(stats.win_rate)} note={`${stats.wins} won / ${stats.losses} lost`} />
        <Tile label="BTC volume, 60s" value={`${num(btc.volume_60s)} BTC`} note={`book imbalance ${num(btc.book_imbalance)}`} />
      </section>

      <div className="grid">
        <Market state={state} />
        <Signal signal={state.signal} />
      </div>
      <Orders title="Active limit orders" rows={state.orders} empty="No working orders." />
      <Positions rows={state.positions} />
      <Orders title="Filled orders" rows={state.filled_orders} empty="Nothing has filled yet." />
      <History rows={state.history} />
      <Whales whales={state.whales} />
      <div className="grid">
        <Settings state={state} refresh={refresh} />
        <Activity state={state} />
      </div>
    </main>
  )
}
