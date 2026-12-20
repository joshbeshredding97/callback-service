// All secrets (private keys, API secrets) live ONLY in the backend. The browser holds just the dashboard token.
export const getToken = () => localStorage.getItem('sniper_token') || ''
export const setToken = (t) => localStorage.setItem('sniper_token', t)

export async function api(path, opts = {}) {
  const r = await fetch(path, {
    method: opts.method || 'GET',
    headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${getToken()}` },
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  })
  if (r.status === 401) throw Object.assign(new Error('unauthorized'), { code: 401 })
  const j = await r.json().catch(() => ({}))
  if (!r.ok) throw Object.assign(new Error(j.detail || r.statusText), { code: r.status })
  return j
}

export function connect(onState, onStatus) {
  let ws, stop = false, timer
  const open = () => {
    const proto = location.protocol === 'https:' ? 'wss' : 'ws'
    ws = new WebSocket(`${proto}://${location.host}/ws?token=${encodeURIComponent(getToken())}`)
    ws.onopen = () => onStatus('live')
    ws.onmessage = (e) => onState(JSON.parse(e.data))
    ws.onclose = (e) => { onStatus(e.code === 4401 ? 'unauthorized' : 'reconnecting'); if (!stop) timer = setTimeout(open, 2000) }
    ws.onerror = () => ws.close()
  }
  open()
  return () => { stop = true; clearTimeout(timer); ws && ws.close() }
}
