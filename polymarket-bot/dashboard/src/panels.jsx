import { useState } from 'react'
import { api } from './api.js'

export function Tile({ label, value, note, tone }) {
  return (
    <div className="card tile">
      <div className="label">{label}</div>
      <div className={`value ${tone > 0 ? 'up' : tone < 0 ? 'down' : ''}`}>{value}</div>
      {note && <div className="note">{note}</div>}
    </div>
  )
}

export function Controls({ state, refresh }) {
  const [message, setMessage] = useState('')
  const send = async (path, question) => {
    if (question && !window.confirm(question)) return
    try {
      await api(path, undefined, 'POST')
      setMessage('')
    } catch (e) {
      setMessage(e.message)
    }
    refresh()
  }
  return (
    <div className="controls">
      {message && <span className="down">✖ {message}</span>}
      <button onClick={() => send(`control/${state.enabled ? 'off' : 'on'}`)} disabled={state.halted}>
        Turn bot {state.enabled ? 'OFF' : 'ON'}
      </button>
      <button onClick={() => send('control/cancel-all')} title="Cancels resting orders and pauses new entries for this market. Exits are placed again.">
        CANCEL ALL ORDERS
      </button>
      {state.halted ? (
        <button onClick={() => send('control/resume', 'Allow the bot to place orders again?')}>Resume trading</button>
      ) : (
        <button className="stop" onClick={() => send('control/stop')}>STOP ALL TRADING</button>
      )}
    </div>
  )
}

const FIELDS = [
  ['starting_balance', 'Starting balance ($, paper)'],
  ['trade_size', 'Trade size ($)'],
  ['max_trade_size', 'Maximum trade size ($)'],
  ['max_open_positions', 'Maximum open positions'],
  ['max_daily_loss', 'Maximum daily loss ($)'],
  ['max_daily_trades', 'Maximum daily trades'],
  ['max_exposure_pct', 'Maximum exposure (%)'],
]

export function Settings({ state, refresh }) {
  const [draft, setDraft] = useState({})
  const [message, setMessage] = useState('')
  const submit = async (e) => {
    e.preventDefault()
    try {
      await api('settings', Object.fromEntries(Object.entries(draft).map(([k, v]) => [k, Number(v)])))
      setDraft({})
      setMessage('✓ Saved')
    } catch (err) {
      setMessage(`✖ ${err.message}`)
    }
    refresh()
  }
  const reset = async () => {
    if (!window.confirm('Erase all paper trades and restore the starting balance?')) return
    try {
      await api('paper/reset', undefined, 'POST')
      setMessage('✓ Paper account reset')
    } catch (err) {
      setMessage(`✖ ${err.message}`)
    }
  }
  return (
    <form className="card" onSubmit={submit}>
      <h2>Money management</h2>
      {FIELDS.map(([key, label]) => (
        <label key={key} className="field">
          {label}
          <input type="number" step="any" required value={draft[key] ?? state.settings[key]} onChange={(e) => setDraft({ ...draft, [key]: e.target.value })} />
        </label>
      ))}
      <div className="row">
        <button disabled={!Object.keys(draft).length}>Save settings</button>
        {state.mode === 'paper' && <button type="button" onClick={reset}>Reset paper account</button>}
        <span>{message}</span>
      </div>
    </form>
  )
}
