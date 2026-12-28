import { StrictMode, useEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { PAGES } from './pages.jsx'
import { when, forMarket, MarketFilter } from './util.jsx'
import './styles.css'

let audio
function beep() {
  if (!audio) return
  ;[880, 1175].forEach((f, i) => {
    const o = audio.createOscillator(), g = audio.createGain(), t = audio.currentTime + i * 0.18
    o.frequency.value = f
    g.gain.setValueAtTime(0.15, t)
    g.gain.exponentialRampToValueAtTime(0.001, t + 0.16)
    o.connect(g).connect(audio.destination)
    o.start(t)
    o.stop(t + 0.17)
  })
}

function App() {
  const [state, setState] = useState(null)
  const [online, setOnline] = useState(false)
  const [page, setPage] = useState('Overview')
  const [market, setMarket] = useState('')
  const [toasts, setToasts] = useState([])
  const [sound, setSoundState] = useState(false)
  const soundRef = useRef(false)

  const setSound = (on) => {
    soundRef.current = on
    setSoundState(on)
    // browsers only allow audio after a click
    if (on) { audio ||= new AudioContext(); audio.resume(); beep() }
  }

  useEffect(() => {
    let ws, timer, closed = false
    const connect = () => {
      ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`)
      ws.onopen = () => setOnline(true)
      ws.onmessage = (m) => {
        const msg = JSON.parse(m.data)
        if (msg.type === 'state') setState(msg.state)
        if (msg.type === 'alert') {
          const a = msg.alert
          setToasts((t) => [a, ...t].slice(0, 4))
          setTimeout(() => setToasts((t) => t.filter((x) => x.id !== a.id)), 12000)
          if (soundRef.current) beep()
          if (window.Notification?.permission === 'granted') new Notification(a.title, { body: a.message + '\nHyperliquid public data', tag: String(a.id) })
        }
      }
      ws.onclose = () => { setOnline(false); if (!closed) timer = setTimeout(connect, 2000) }
    }
    connect()
    return () => { closed = true; clearTimeout(timer); ws.close() }
  }, [])

  if (!state) return <main>Connecting to the whale tracker…</main>
  const h = state.health
  const Page = PAGES[page]
  const stale = !h.last.positions || state.now - h.last.positions > 120000
  return (
    <div className="layout">
      <nav>
        <h1>🐋 Perps Whale Tracker</h1>
        {Object.keys(PAGES).map((p) => <button key={p} className={p === page ? 'on' : ''} onClick={() => setPage(p)}>{p}</button>)}
      </nav>
      <main>
        <div className="status">
          <span><i className={'dot ' + (online ? 'ok' : '')} />Dashboard</span>
          <span><i className={'dot ' + (h.ws.connected ? 'ok' : '')} />Fill stream ({h.ws.subscribed} wallets)</span>
          <span>Positions: {when(h.last.positions)}</span>
          <span>Markets: {when(h.last.markets)}</span>
          <span>Ranking: {when(h.last.ranking)}</span>
          <button className={'act ' + (sound ? 'on' : '')} onClick={() => setSound(!sound)}>🔔 Sound {sound ? 'on' : 'off'}</button>
        </div>
        <div className="source"><b>Source: Hyperliquid public data.</b> Wallets are found through a builder address that third parties attribute to FOMO. Nothing here is verified FOMO activity.</div>
        {!['Top 10 Whales', 'Best LONG / SHORT', 'Settings'].includes(page) && <MarketFilter market={market} setMarket={setMarket} markets={state.markets} />}
        {!online && <div className="banner">Lost connection to the server. Data below is stale; reconnecting…</div>}
        {h.ranking.stage !== 'done' && <div className="banner">Ranking: {h.ranking.stage} {h.ranking.total ? `${h.ranking.done}/${h.ranking.total}` : ''}{state.whales.length ? ' (showing previous ranking)' : ''}</div>}
        {online && state.whales.length > 0 && stale && <div className="banner">Position data is more than 2 minutes old.</div>}
        {Object.entries(h.errors).map(([k, e]) => <div className="banner" key={k}>{k}: {e.message} ({when(e.time)})</div>)}
        <Page s={forMarket(state, page === 'Top 10 Whales' ? '' : market)} go={setPage} sound={sound} setSound={setSound} />
      </main>
      <div className="toasts">{toasts.map((a) => <div className="toast" key={a.id}><b>{a.title}</b><div>{a.message}</div></div>)}</div>
    </div>
  )
}

createRoot(document.getElementById('root')).render(<StrictMode><App /></StrictMode>)
