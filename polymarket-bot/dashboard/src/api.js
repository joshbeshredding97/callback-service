const token = () => sessionStorage.getItem('token') || ''

export async function api(path, body, method = body === undefined ? 'GET' : 'POST') {
  const headers = { 'X-Bot-Request': '1' }
  if (token()) headers.Authorization = `Bearer ${token()}`
  if (body) headers['Content-Type'] = 'application/json'
  const res = await fetch(`/api/${path}`, { method, headers, body: body ? JSON.stringify(body) : undefined })
  if (!res.ok) {
    const detail = (await res.json().catch(() => ({}))).detail
    const error = new Error(typeof detail === 'string' ? detail : `Request failed (${res.status})`)
    error.status = res.status
    throw error
  }
  return res.json()
}
