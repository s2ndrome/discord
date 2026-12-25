import { redis, KEY, KEEP_DAYS, DAY } from '../lib/db.js'
import { loggedIn, bodyOf, safe } from '../lib/http.js'

const LIMIT = 3000
const KST = 9 * 3600_000

export default safe(async (req, res) => {
  if (!loggedIn(req)) return res.status(401).json({ error: '로그인이 필요해요.' })
  const now = Date.now()

  if (req.method === 'GET') {
    // days=1 은 한국 시간 오늘 0시부터
    const days = Math.min(KEEP_DAYS, Math.max(1, parseInt(req.query.days, 10) || 1))
    const today = Math.floor((now + KST) / DAY) * DAY - KST
    const from = Math.max(today - (days - 1) * DAY, now - KEEP_DAYS * DAY)
    const [, rows, total] = await redis(
      ['ZREMRANGEBYSCORE', KEY, 0, now - KEEP_DAYS * DAY],
      ['ZRANGE', KEY, '+inf', from, 'BYSCORE', 'REV', 'LIMIT', 0, LIMIT],
      ['ZCOUNT', KEY, from, '+inf'],
    )
    return res.status(200).json({ total, visits: rows.map((r) => JSON.parse(r)) })
  }

  if (req.method === 'DELETE') {
    const b = bodyOf(req)
    if (b.all === true) {
      await redis(['DEL', KEY])
    } else if (typeof b.ip === 'string' && b.ip) {
      const [rows] = await redis(['ZRANGE', KEY, 0, -1])
      const hit = rows.filter((r) => JSON.parse(r).ip === b.ip)
      if (hit.length) await redis(['ZREM', KEY, ...hit])
    } else return res.status(400).json({ error: '지울 것을 고르세요.' })
    return res.status(204).end()
  }
  res.status(405).end()
})
