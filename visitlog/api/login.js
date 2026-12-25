import { allow } from '../lib/db.js'
import { ipOf, bodyOf, safe, password, checkPassword, loginCookie, logoutCookie } from '../lib/http.js'

export default safe(async (req, res) => {
  if (req.method === 'DELETE') {
    res.setHeader('Set-Cookie', logoutCookie())
    return res.status(204).end()
  }
  if (req.method !== 'POST') return res.status(405).end()
  if (!password()) return res.status(500).json({ error: 'Vercel 환경 변수 ADMIN_PASSWORD 를 8자 이상으로 넣고 다시 배포하세요.' })
  if (!(await allow('login', ipOf(req), 10, 600))) return res.status(429).json({ error: '너무 많이 시도했어요. 10분 뒤에 다시 하세요.' })
  if (!checkPassword(bodyOf(req).password)) return res.status(401).json({ error: '비밀번호가 달라요.' })
  res.setHeader('Set-Cookie', loginCookie())
  res.status(204).end()
})
