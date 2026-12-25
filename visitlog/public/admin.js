const $ = (id) => document.getElementById(id)
const PAGE = 100
let data = [], total = 0, days = '1', view = 'visit', shown = PAGE, seq = 0

const fmt = new Intl.DateTimeFormat('ko-KR', { timeZone: 'Asia/Seoul', month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false })
const regions = new Intl.DisplayNames('ko', { type: 'region' })
const place = (v) => {
  let c = v.country
  try { c = c && regions.of(c) } catch {}
  return [c, v.city].filter(Boolean).join(' ') || '모름'
}

async function call(url, opt) {
  const r = await fetch(url, opt)
  const body = r.status === 204 ? null : await r.json().catch(() => ({}))
  if (r.ok) return body
  const e = new Error(body?.error || '오류 ' + r.status)
  e.status = r.status
  throw e
}
function screen(login) {
  $('login').hidden = !login
  $('app').hidden = login
  if (login) { data = []; $('rows').replaceChildren(); $('pw').focus() }
}
function fail(e) {
  if (e.status === 401) screen(true)
  else { $('err').textContent = e.message; if ($('app').hidden) { screen(true); $('loginErr').textContent = e.message } }
}

async function load() {
  const my = ++seq
  try {
    const r = await call('/api/visits?days=' + days)
    if (my !== seq) return
    data = r.visits; total = r.total
    $('err').textContent = ''
    screen(false); draw()
  } catch (e) { if (my === seq) fail(e) }
}

const td = (label, ...kids) => {
  const e = document.createElement('td')
  e.dataset.l = label
  e.append(...kids.filter(Boolean))
  return e
}
const ipBtn = (ip) => {
  const b = document.createElement('button')
  b.className = 'ip'; b.textContent = ip; b.title = '이 IP의 방문만 보기'
  b.onclick = () => { $('q').value = ip; pick('view', 'visit') }
  return b
}
function pageLink(v) {
  const a = document.createElement('a')
  a.textContent = v.title || v.path || '모름'
  if (v.host) { a.href = 'https://' + v.host + v.path; a.target = '_blank'; a.rel = 'noreferrer noopener' }
  return a
}

function draw() {
  const q = $('q').value.trim().toLowerCase()
  const list = q ? data.filter((v) => [v.ip, v.title, v.path, v.ref, v.device, place(v)].join(' ').toLowerCase().includes(q)) : data
  const by = new Map()
  for (const v of list) by.has(v.ip) ? by.get(v.ip).push(v) : by.set(v.ip, [v])
  $('sum').textContent = `방문 ${list.length.toLocaleString()}번, IP ${by.size.toLocaleString()}개` +
    (total > data.length ? ` (전체 ${total.toLocaleString()}번 중 최근 ${data.length.toLocaleString()}번만 보여줘요)` : '')

  const heads = view === 'visit' ? ['시간', 'IP', '지역', '본 글', '유입 경로', '기기'] : ['IP', '방문', '마지막 방문', '지역', '기기', '']
  const tr = document.createElement('tr')
  tr.append(...heads.map((h) => { const e = document.createElement('th'); e.textContent = h; return e }))
  $('head').replaceChildren(tr)

  const all = view === 'visit' ? list : [...by].sort((a, b) => b[1].length - a[1].length)
  $('rows').replaceChildren(...all.slice(0, shown).map((x) => {
    const row = document.createElement('tr')
    if (view === 'visit') {
      const time = td('시간', fmt.format(x.at)); time.className = 't'
      row.append(time, td('IP', ipBtn(x.ip)), td('지역', place(x)), td('본 글', pageLink(x)), td('유입 경로', x.ref || '직접 또는 블로그 안'), td('기기', x.device))
    } else {
      const [ip, vs] = x
      const del = document.createElement('button')
      del.className = 'del'; del.textContent = '지우기'
      del.onclick = () => remove({ ip }, `${ip} 의 기록을 전부 지울까요?`)
      const time = td('마지막', fmt.format(vs[0].at)); time.className = 't'
      row.append(td('IP', ipBtn(ip)), td('방문', vs.length + '번'), time, td('지역', place(vs[0])), td('기기', [...new Set(vs.map((v) => v.device))].join(', ')), td('', del))
    }
    return row
  }))
  $('empty').hidden = all.length > 0
  document.querySelector('table').hidden = !all.length
  $('more').hidden = all.length <= shown
}

async function remove(what, msg) {
  if (!confirm(msg + ' 되돌릴 수 없어요.')) return
  try {
    await call('/api/visits', { method: 'DELETE', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(what) })
    await load()
  } catch (e) { fail(e) }
}
function pick(id, v) {
  for (const b of $(id).children) b.setAttribute('aria-pressed', String(b.dataset.v === v))
  shown = PAGE
  if (id === 'days') { days = v; load() } else { view = v; draw() }
}
for (const id of ['days', 'view']) $(id).onclick = (e) => e.target.dataset.v && pick(id, e.target.dataset.v)
$('q').oninput = () => { shown = PAGE; draw() }
$('more').onclick = () => { shown += PAGE; draw() }
$('reload').onclick = load
$('wipe').onclick = () => remove({ all: true }, '기록을 전부 지울까요?')
$('logout').onclick = async () => { try { await call('/api/login', { method: 'DELETE' }); seq++; screen(true) } catch (e) { fail(e) } }
$('login').onsubmit = async (e) => {
  e.preventDefault()
  $('loginErr').textContent = ''
  try {
    await call('/api/login', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ password: $('pw').value }) })
    $('pw').value = ''
    await load()
  } catch (err) { $('loginErr').textContent = err.message }
}
load()
