export const isBot = (ua) =>
  !ua || /bot\b|bot\/|crawl|spider|slurp|yeti|headless|lighthouse|facebookexternalhit|preview|python|curl|wget/i.test(ua)

export function device(ua) {
  const os = /iPhone/.test(ua) ? 'iPhone' : /iPad/.test(ua) ? 'iPad' : /Android/.test(ua) ? 'Android'
    : /Windows/.test(ua) ? 'Windows' : /Mac OS X/.test(ua) ? 'Mac' : /CrOS/.test(ua) ? 'ChromeOS'
    : /Linux/.test(ua) ? 'Linux' : '기타'
  const br = /KAKAOTALK/i.test(ua) ? '카카오톡' : /NAVER\(/.test(ua) ? '네이버 앱' : /Instagram/.test(ua) ? '인스타그램'
    : /DaumApps/.test(ua) ? '다음 앱' : /SamsungBrowser/.test(ua) ? '삼성 인터넷' : /Whale/.test(ua) ? '웨일'
    : /Edg/.test(ua) ? 'Edge' : /OPR\//.test(ua) ? 'Opera' : /Firefox|FxiOS/.test(ua) ? 'Firefox'
    : /Chrome|CriOS/.test(ua) ? 'Chrome' : /Safari/.test(ua) ? 'Safari' : '기타'
  return `${os} · ${br}`
}
