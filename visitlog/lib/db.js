// Upstash Redis 를 REST 로 씀 (설치할 패키지 없음)
export const KEY = 'visits'
export const KEEP_DAYS = 30
export const DAY = 86400_000
export const MAX = 20000 // 이보다 많아지면 오래된 것부터 지움

export async function redis(...cmds) {
  const url = process.env.KV_REST_API_URL || process.env.UPSTASH_REDIS_REST_URL
  const token = process.env.KV_REST_API_TOKEN || process.env.UPSTASH_REDIS_REST_TOKEN
  if (!url || !token) throw new Error('DB 가 연결되지 않음')
  const r = await fetch(url.replace(/\/$/, '') + '/pipeline', {
    method: 'POST',
    headers: { Authorization: 'Bearer ' + token, 'Content-Type': 'application/json' },
    body: JSON.stringify(cmds),
  })
  if (!r.ok) throw new Error('DB 오류 ' + r.status)
  return (await r.json()).map((x) => {
    if (x.error) throw new Error('DB 오류: ' + x.error)
    return x.result
  })
}

// 한 IP 가 sec 초 안에 max 번을 넘으면 false
export async function allow(name, ip, max, sec) {
  const k = `rate:${name}:${ip}`
  const [, n] = await redis(['SET', k, 0, 'EX', sec, 'NX'], ['INCR', k])
  return n <= max
}
