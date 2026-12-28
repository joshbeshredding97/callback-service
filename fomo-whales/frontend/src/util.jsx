export const usd = (v, signed) => v == null ? '—' : (v < 0 ? '-' : signed && v > 0 ? '+' : '') + '$' + Math.abs(v).toLocaleString('en-US', { maximumFractionDigits: Math.abs(v) < 1000 ? 2 : 0 })
export const num = (v) => v == null ? '—' : Number(v).toLocaleString('en-US', { maximumSignificantDigits: 6 })
export const pct = (v, signed) => v == null ? '—' : (signed && v > 0 ? '+' : '') + (v * 100).toFixed(1) + '%'
export const when = (t) => !t ? 'never' : new Date(t).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit' })
export const short = (w) => w.slice(0, 6) + '…' + w.slice(-4)
export const tone = (v) => v > 0 ? 'g' : v < 0 ? 'r' : ''
export const sideTone = (s) => /LONG/.test(s) ? 'g' : /SHORT/.test(s) ? 'r' : 'd'

export const Pnl = ({ v }) => <span className={tone(v)}>{usd(v, true)}</span>
export const Pill = ({ text }) => <span className={'pill ' + sideTone(text)}>{text}</span>

export function Table({ cols, rows, empty, onRow }) {
  if (!rows.length) return <div className="card d">{empty}</div>
  return (
    <div className="scroll"><table>
      <thead><tr>{cols.map((c) => <th key={c[0]} className={c[2]}>{c[0]}</th>)}</tr></thead>
      <tbody>{rows.map((r, i) => (
        <tr key={r.key ?? r.id ?? i} className={onRow ? 'click' : ''} onClick={onRow ? () => onRow(r) : undefined}>
          {cols.map((c) => <td key={c[0]} className={c[2]}>{c[1](r)}</td>)}
        </tr>))}
      </tbody>
    </table></div>
  )
}

export const Stat = ({ label, value, sub, className }) => (
  <div className="card"><small>{label}</small><b className={className}>{value}</b>{sub && <small>{sub}</small>}</div>
)
