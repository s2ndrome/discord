"""봇 상태 (채널별 캐릭터 · 기억 수준 · 디스코드 기억 · 웹훅 · 사용량) — VM 디스크에 암호화해서 저장.

모양은 앱과 같은 "ENC1." + base64(iv 12바이트 + AES-256-GCM). 열쇠는 t 의 VAULT_KEY.
"""
import base64
import json
import os
import threading

TXT = 'ENC1.'
NSFW_MODES = {'off': '지침 없음 (기본, 앱 수위 지침은 뺌)', 'soft': '간접 서술 (예전 방식)', 'on': '앱 수위 지침 그대로'}
MEM_MODES = {'full': '전부 (장기 + 최근 기억 + 최근 카톡 많이)', 'summary': '기본 (장기 기억 + 최근 카톡)', 'none': '안 씀'}


class Store:
    def __init__(self, state_dir, aes):
        self.f = os.path.join(state_dir, 'state.enc')
        self.aes = aes
        self.lock = threading.Lock()
        self.d = self._read()
        for k in ('channels', 'hooks', 'mem', 'usage', 'export'):
            self.d.setdefault(k, {})

    def _read(self):
        try:
            with open(self.f, encoding='utf-8') as fh:
                raw = base64.b64decode(fh.read().strip()[len(TXT):])
            return json.loads(self.aes.decrypt(raw[:12], raw[12:], None).decode())
        except FileNotFoundError:
            return {}

    def save(self):
        with self.lock:
            iv = os.urandom(12)
            body = TXT + base64.b64encode(iv + self.aes.encrypt(iv, json.dumps(self.d, ensure_ascii=False).encode(), None)).decode()
            tmp = self.f + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as fh:
                fh.write(body)
            os.replace(tmp, self.f)

    # ------------------------------------------------------------ 채널 설정
    def channel(self, cid):
        return self.d['channels'].get(str(cid))

    def set_chars(self, cid, chars):
        c = self.d['channels'].setdefault(str(cid), {'chars': [], 'mem': 'summary'})
        c['chars'] = list(dict.fromkeys(chars))
        if not c['chars']:
            self.d['channels'].pop(str(cid), None)
        self.save()

    def set_mem(self, cid, mode):
        c = self.d['channels'].setdefault(str(cid), {'chars': [], 'mem': 'summary'})
        c['mem'] = mode if mode in MEM_MODES else 'summary'
        self.save()

    def set_nsfw(self, cid, mode):
        c = self.d['channels'].setdefault(str(cid), {'chars': [], 'mem': 'summary'})
        c['nsfw'] = mode if mode in NSFW_MODES else 'off'
        self.save()

    # ------------------------------------------------------------ 사용량 (하루 횟수 · 토큰만, 내용 없음)
    def used_today(self, day):
        return int((self.d['usage'].get(day) or {}).get('n') or 0)

    def add_usage(self, day, calls):
        u = self.d['usage'].setdefault(day, {'n': 0, 'in': 0, 'out': 0, 'think': 0, 'fail': 0})
        u['n'] += 1
        for c in calls:
            if c.get('fail'):
                u['fail'] += 1
                continue
            for k in ('in', 'out', 'think'):
                u[k] += int(c.get(k) or 0)
            ms = u.setdefault('models', {})                 # 모델 이름별 호출 횟수
            m = str(c.get('model') or '?')[:60]
            ms[m] = ms.get(m, 0) + 1
        for k in sorted(self.d['usage'])[:-60]:       # 60일치만
            self.d['usage'].pop(k, None)
        self.save()
