"""비밀 읽기: Google Cloud Secret Manager (VM 의 서비스 계정으로). 로컬 시험 때만 환경변수.

비밀 값은 절대 출력 · 로그 · 파일로 남기지 않음. 메모리에만 둠.
"""
import base64
import json
import os
import time
import urllib.request

META = 'http://metadata.google.internal/computeMetadata/v1/'
NAMES = {                                   # Secret Manager 이름 → 로컬 시험용 환경변수 이름
    'discord-token': 'DISCORD_TOKEN',
    'vault-key-t': 'VAULT_KEY_T',
    'vault-key-cotalk': 'VAULT_KEY_COTALK',
    'github-token': 'GITHUB_TOKEN',
    'APP_TOKEN_T': 'APP_TOKEN_T',             # talk 서버 비밀번호 (앱 대화 파일 읽기 · 실행 요청)
    'APP_TOKEN_COTALK': 'APP_TOKEN_COTALK',
    'gemini-key-t': 'GEMINI_KEY_T',         # (선택) 앱마다 따로 쓸 AI Studio 키 (쉼표로 4개까지)
    'gemini-key-cotalk': 'GEMINI_KEY_COTALK',
    'vertex-json-t': 'VERTEX_JSON_T',       # (선택) 앱마다 따로 쓸 버텍스 서비스 계정 JSON
    'vertex-json-cotalk': 'VERTEX_JSON_COTALK',         # (선택) 디스코드 기억을 discord 저장소에 암호화해서 올릴 때만
}
_TOK = {}


def _meta(p):
    req = urllib.request.Request(META + p, headers={'Metadata-Flavor': 'Google'})
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.read().decode()


def on_gcp():
    try:
        _meta('project/project-id')
        return True
    except Exception:
        return False


def project():
    return os.environ.get('GCP_PROJECT') or _meta('project/project-id')


def token():
    """VM 서비스 계정의 접속 토큰 (1시간짜리, 만료 5분 전에 새로)"""
    if _TOK.get('exp', 0) - 300 > time.time():
        return _TOK['v']
    d = json.loads(_meta('instance/service-accounts/default/token'))
    _TOK.update(v=d['access_token'], exp=time.time() + int(d.get('expires_in') or 0))
    return _TOK['v']


def get(name, required=True, why=None):
    v = (os.environ.get(NAMES.get(name, '')) or '').strip()
    if v:
        return v
    try:
        url = f'https://secretmanager.googleapis.com/v1/projects/{project()}/secrets/{name}/versions/latest:access'
        req = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + token()})
        with urllib.request.urlopen(req, timeout=15) as r:
            v = base64.b64decode(json.load(r)['payload']['data']).decode().strip()
    except Exception as e:
        if required:
            raise SystemExit(f'비밀 {name} 를 읽지 못했어요 ({type(e).__name__}). README 의 "비밀 넣기"를 확인해 주세요.')
        if why is not None:                          # 왜 못 읽었는지 (404 = 비밀 없음, 403 = 읽을 권한 없음)
            why[name] = getattr(e, 'code', None) or type(e).__name__
        return ''
    return v
