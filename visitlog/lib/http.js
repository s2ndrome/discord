import { createHmac, createHash, timingSafeEqual } from 'node:crypto'

const LOGIN_DAYS = 7
const COOKIE = 'vl'

// Vercel 이 직접 채우는 헤더라 방문자가 꾸며 보낼 수 없음
export const ipOf = (req) =>
  String(req.headers['x-real-ip'] || req.headers['x-forwarded-for'] || '').split(',')[0].trim()

export function bodyOf(req) {
  try {
    const b = typeof req.body === 'string' ? JSON.parse(req.body) : req.body
    return b && typeof b === 'object' ? b : {}
  } catch {
    return {}
  }
}

const same = (a, b) => {
  const h = (s) => createHash('sha256').update(String(s)).digest()
  return timingSafeEqual(h(a), h(b))
}
export const password = () => {
  const p = process.env.ADMIN_PASSWORD || ''
  return p.length >= 8 ? p : null
}
const sign = (exp) => createHmac('sha256', 'visitlog:' + password()).update(String(exp)).digest('hex')

export const checkPassword = (p) => !!password() && typeof p === 'string' && same(p, password())

const cookie = (v, age) => `${COOKIE}=${v}; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=${age}`
export function loginCookie() {
  const exp = Date.now() + LOGIN_DAYS * 86400_000
  return cookie(`${exp}.${sign(exp)}`, LOGIN_DAYS * 86400)
}
export const logoutCookie = () => cookie('', 0)

export function loggedIn(req) {
  if (!password()) return false
  const m = /(?:^|;\s*)vl=(\d+)\.([0-9a-f]+)/.exec(req.headers.cookie || '')
  return !!m && Number(m[1]) > Date.now() && same(m[2], sign(m[1]))
}

// 오류가 나도 자세한 내용은 Vercel 로그에만
export const safe = (fn) => async (req, res) => {
  res.setHeader('Cache-Control', 'no-store')
  try {
    await fn(req, res)
  } catch (e) {
    console.error(e.message)
    res.status(500).json({ error: '서버 오류. DB 연결을 확인하세요.' })
  }
}
