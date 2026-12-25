// 블로그에 넣는 기록 코드. 블로그 주소 뒤에 ?visitlog=off 를 붙여 한 번 열면 그 브라우저는 기록 안 함 (on 이면 다시 기록)
(function () {
  try {
    var api = new URL('/api/log', document.currentScript.src).href
    var set = new URLSearchParams(location.search).get('visitlog')
    try {
      if (set === 'off') localStorage.setItem('visitlog', 'off')
      if (set === 'on') localStorage.removeItem('visitlog')
      if (localStorage.getItem('visitlog') === 'off') return
    } catch (e) {}
    fetch(api, {
      method: 'POST', mode: 'no-cors', credentials: 'omit', keepalive: true,
      body: JSON.stringify({ page: location.href, title: document.title, ref: document.referrer })
    }).catch(function () {})
  } catch (e) {}
})()
