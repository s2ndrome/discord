import { randomUUID } from 'node:crypto'
import { redis, allow, KEY, KEEP_DAYS, DAY, MAX } from '../lib/db.js'
import { ipOf, bodyOf, safe } from '../lib/http.js'
import { isBot, device } from '../lib/ua.js'

const text = (v, n) => (typeof v === 'string' ? v.slice(0, n) : '')
const parse = (u) => { try { return new URL(u) } catch { return null } }

// BLOG_URL (쉼표로 여러 개) 에 적은 블로그만. 안 적었으면 *.tistory.com
function fromBlog(origin) {
  const o = parse(origin)
  if (!o) return false
  const list = (process.env.BLOG_URL || '').split(',').map((s) => s.trim()).filter(Boolean)
  if (!list.length) return o.hostname.endsWith('.tistory.com')
  return list.some((s) => parse(/^https?:/.test(s) ? s : 'https://' + s)?.hostname === o.hostname)
}

export default safe(async (req, res) => {
  if (req.method !== 'POST') return res.status(405).end()
  const ua = text(req.headers['user-agent'], 500)
  const ip = ipOf(req)
  if (!fromBlog(req.headers.origin)) return res.status(403).end()
  if (!ip || isBot(ua) || !(await allow('log', ip, 60, 60))) return res.status(204).end()

  const b = bodyOf(req)
  const page = parse(text(b.page, 2000))
  const ref = parse(text(b.ref, 2000))
  let city = text(req.headers['x-vercel-ip-city'], 100)
  try { city = decodeURIComponent(city) } catch {}
  const at = Date.now()
  const row = {
    id: randomUUID(), at, ip,
    country: text(req.headers['x-vercel-ip-country'], 2),
    city,
    host: page ? page.host : '',
    path: page ? page.pathname.slice(0, 500) : '',
    title: text(b.title, 200),
    // 블로그 안에서 옮겨 다닌 것은 유입 경로가 아님
    ref: ref && ref.host !== page?.host ? (ref.host + ref.pathname).slice(0, 300) : '',
    device: device(ua),
  }
  await redis(
    ['ZADD', KEY, at, JSON.stringify(row)],
    ['ZREMRANGEBYSCORE', KEY, 0, at - KEEP_DAYS * DAY],
    ['ZREMRANGEBYRANK', KEY, 0, -MAX - 1],
    ['EXPIRE', KEY, KEEP_DAYS * 86400],
  )
  res.status(204).end()
})
