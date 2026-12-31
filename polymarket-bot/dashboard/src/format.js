const dash = '—'
export const money = (v, sign = false) =>
  v == null ? dash : `${v < 0 ? '−' : sign && v > 0 ? '+' : ''}$${Math.abs(v).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
export const num = (v, digits = 2) => (v == null ? dash : Number(v).toFixed(digits))
export const price = (v) => (v == null ? dash : Number(v).toFixed(v < 0.01 || v > 0.99 ? 3 : 2))
export const pct = (v) => (v == null ? dash : `${(v * 100).toFixed(1)}%`)
export const time = (ts) => (ts ? new Date(ts * 1000).toLocaleTimeString() : dash)
export const short = (w) => (w ? `${w.slice(0, 6)}…${w.slice(-4)}` : '')
export const outcome = (o) => (o === 'UP' ? '▲ UP' : o === 'DOWN' ? '▼ DOWN' : dash)
