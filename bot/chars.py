"""t · cotalk 의 캐릭터를 그 앱의 ai.py 그대로 불러와서 씀 (프롬프트 · 단체방 규칙 · 이모티콘 · 사진 코드 재사용).

- 두 앱 저장소는 공개라 토큰 없이 필요한 폴더만 받아 옴 (STATE_DIR/apps/<앱>, 저장소에 안 올라감)
- 앱마다 VAULT_KEY 가 달라도 되게, 불러온 모듈마다 열쇠를 따로 끼움 (_aes 바꿔 끼우기)
- Vertex 는 VM 서비스 계정 토큰으로 (VERTEX_JSON 필요 없음)
- 로그에는 오류 종류 · 개수만
"""
import base64, contextlib
import hashlib
import importlib.util
import io
import json
import logging
import os
import random
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import secrets_src

log = logging.getLogger('chars')
LOCK = threading.RLock()            # ai.py 는 전역 변수를 쓰므로 한 번에 하나씩만

APPS = {
    't': {'secret': 'vault-key-t', 'token': 'APP_TOKEN_T', 'label': 't'},
    'cotalk': {'secret': 'vault-key-cotalk', 'token': 'APP_TOKEN_COTALK', 'label': 'cotalk'},
    # 연동 사이트(zzun.world/discord)에서 만든 디코 전용 캐릭터: t 앱의 코드 · 열쇠 · AI 계정을 같이 씀
    'dc': {'secret': 'vault-key-t', 'token': 'APP_TOKEN_T', 'label': '디코', 'base': 't'},
}
DC_DIR = 'data/discord/chars'          # t 앱 안: 사이트 캐릭터 하나 = <id>.json (잠금)


def base_app(app):
    return APPS.get(app, {}).get('base', app)
# 앱은 이제 talk 서버(Cloud Run)에서 돎: 코드는 s2ndrome/talk 저장소(비공개)의 <앱>/.github/scripts, 대화 파일은 talk 서버 파일 API
TALK_REPO = os.environ.get('TALK_REPO') or 'https://github.com/s2ndrome/talk'
TALK_API = (os.environ.get('TALK_API') or 'https://talk-638521697509.asia-northeast3.run.app').rstrip('/')
TALK_OWNER = os.environ.get('TALK_OWNER') or 's2ndrome'

DC_RULE_FROM = '인스타그램 단체 디엠방이야.'
DC_RULE_TO = '디스코드 서버의 채널이야 (여러 사람이 같이 쓰는 단체 대화방).'
OWN_HOW = '{user} 본인이야. 디스코드 채널에서 같이 얘기하고 있어. 평소 {user}를 대하는 그대로.'
HUMAN_HOW = '디스코드 서버에 같이 있는 사람이야. {user}와는 다른 사람이고, 처음 알게 된 사이처럼 캐릭터 성격대로 대해.'
HUMAN_OF_HOW = ('{of}의 주인이야 ({of}이(가) 이 사람을 부르는 이름: {of_user}). {user}와는 다른 사람이야. '
                '너와는 따로 정해진 관계가 없으니 처음 알게 된 사이처럼, 캐릭터 성격대로 대해.')
CHAR_OTHER_HOW = '디스코드에 같이 있는 {owner}의 캐릭터야 ({app} 쪽). {user}의 캐릭터가 아니야. 따로 정해진 관계가 없으니 처음 알게 된 사이처럼, 캐릭터 성격대로 대해.'
AFF_MARK = re.compile(r'\[\s*호감도\s*-\s*(\d{1,2})\s*[:：]?\s*([^\]\n]{1,40})\]')
REPLY = re.compile(r'\[\s*답장\s*(?:[=:：]\s*([^\]\n]{0,40}?))?\s*\]')
REACT = re.compile(r'\[\s*반응\s*[=:：]\s*([^\]\n]{1,40}?)\s*\]')
DSTK = re.compile(r'\[\s*서버스티커\s*=\s*([^\]]{1,40}?)\s*\]')
PIC_NOTE = ("\n\n# 첨부한 그림\n대화 속 '(… N번 · 첨부)' 표시가 붙은 것들을 순서대로 1번부터 {n}장 첨부했어. "
            "'사진 N번' 은 사람이 디스코드에 올린 실제 사진이야. '스티커 · 이모지 = 그림 N번' 은 디스코드 스티커 · 이모지 그림이야 (실제 사진 아님, 기분 · 반응 표현). "
            "직접 보고 무엇인지 알아본 뒤 그 내용에 맞게 반응해. 안 보이는 걸 지어내지는 마.")
MEDIA_NOTE = ("\n\n# 첨부한 음성 · 동영상\n대화 속 '(음성 파일 N번 · 첨부)', '(동영상 파일 N번 · 첨부)' 표시가 붙은 것들을 순서대로 1번부터 {n}개 첨부했어 (그림 뒤에). "
              "직접 듣고 · 보고 무슨 말 · 무슨 장면인지 알아들은 뒤 그 내용에 자연스럽게 반응해. 음성 메시지면 그 사람이 너한테 말로 한 거야. "
              "들리지 않거나 알아듣기 어려운 건 지어내지 말고 솔직하게.")
CHAR_HOW = '{user}와(과) 친한 다른 캐릭터야 ({app} 쪽). 따로 정해진 관계가 없으니 처음 알게 된 사이처럼, 캐릭터 성격대로 대해.'
SUM_SP = '너는 대화 기록을 간결하게 정리하는 비서야.'


def git(*a, cwd=None):
    """git 실행 (출력은 안 찍음). 성공 여부만"""
    r = subprocess.run(['git', *a], cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600)
    return r.returncode == 0


def gh_header():
    """비공개 talk 저장소를 받을 때 쓰는 GitHub 토큰 (git 설정으로만 넘기고 기록에는 안 남김)"""
    tok = secrets_src.get('github-token', required=False)
    if not tok:
        return []
    return ['-c', 'http.extraHeader=Authorization: Basic ' + base64.b64encode(f'x-access-token:{tok}'.encode()).decode()]


SYNC_NOTE = {}       # 앱 → 마지막으로 못 받은 이유 (/진단 에 보임)
SYNC_OK = {}         # 앱 → 마지막으로 잘 받은 때 · 코드 출처 (상태 파일에)


def sync_code(state_dir):
    """앱 코드(ai.py 등): talk 서버에서 지금 도는 것 그대로 받기 → state/talk/<앱>/.github/scripts.
    서버에서 못 받으면 talk 저장소(GitHub 토큰)로"""
    root = os.path.join(state_dir, 'talk')
    ok = True
    for a in APPS:
        try:
            st, b, _ = talk_req(a, 'scripts')
            if st != 200:
                raise RuntimeError(f'scripts-{st}')
            d = os.path.join(root, a, '.github', 'scripts')
            os.makedirs(d, exist_ok=True)
            for name in json.loads(b):
                st, b2, _ = talk_req(a, 'scripts/' + urllib.parse.quote(name))
                if st == 200 and re.fullmatch(r'[\w.-]+\.py', name):
                    with open(os.path.join(d, name + '.tmp'), 'wb') as f:
                        f.write(b2)
                    os.replace(os.path.join(d, name + '.tmp'), os.path.join(d, name))
        except Exception as e:
            log.info('[앱 코드를 talk 서버에서 못 받음] %s %s', a, str(e) if isinstance(e, RuntimeError) else type(e).__name__)
            ok = False
    SYNC_OK['code'] = 'talk 서버' if ok else 'talk 저장소(예비)'
    if not ok:
        sync_code_git(state_dir)
    return root


def sync_code_git(state_dir):
    """talk 저장소에서 앱 코드(ai.py)만 받기 → state/talk-git/<앱>/.github/scripts"""
    root = os.path.join(state_dir, 'talk-git')
    h = gh_header()
    if not os.path.isdir(os.path.join(root, '.git')):
        os.makedirs(state_dir, exist_ok=True)
        ok = (git(*h, 'clone', '-q', '--depth', '1', '--filter=blob:none', '--no-checkout', TALK_REPO, root) and
              git('sparse-checkout', 'set', '--no-cone', *[f'/{a}/.github/scripts/' for a in APPS], cwd=root) and
              git('checkout', '-q', cwd=root))
        if not ok:
            import shutil
            shutil.rmtree(root, ignore_errors=True)
    else:
        ok = git(*h, 'fetch', '-q', '--depth', '1', 'origin', 'HEAD', cwd=root) and git('reset', '-q', '--hard', 'FETCH_HEAD', cwd=root)
    if not ok:
        log.warning('[앱 코드를 못 받음] talk 서버도, talk 저장소도 안 됨')
        for a in APPS:
            SYNC_NOTE[a] = '앱 코드를 못 받음 (talk 서버가 아직 새 버전이 아니거나, GitHub 토큰에 talk 저장소 권한이 없음)'
    return root if os.path.isdir(os.path.join(root, '.git')) else None


ID_TOK = {}
APP_PW = {}


def app_pw(app):
    """talk 서버 비밀번호 (Secret Manager APP_TOKEN_<앱>, 10분 동안 다시 씀. 못 읽으면 빈 값)"""
    t, v = APP_PW.get(app, (0, ''))
    if time.time() - t < 600:
        return v
    try:
        v = secrets_src.get(APPS[app]['token'], required=False) or ''
    except (SystemExit, Exception):
        v = ''
    APP_PW[app] = (time.time(), v)
    return v


def bot_id_token():
    """talk 서버 비밀번호(APP_TOKEN_*)를 못 읽으면: 이 VM 계정의 구글 ID 토큰 (서버가 talk-discord-bot 계정이면 받아 줌). 50분 씀"""
    if ID_TOK.get('exp', 0) > time.time():
        return ID_TOK['v']
    try:
        v = secrets_src._meta('instance/service-accounts/default/identity?audience=talk-discord&format=full').strip()
    except Exception:
        return ''
    ID_TOK.update(v=v, exp=time.time() + 3000)
    return v


def talk_req(app, path, etag=None, method='GET', body=None):
    """talk 서버 파일 · 실행 API (예전 GitHub API 모양). → (상태, 바이트, ETag)"""
    tok = app_pw(app) or bot_id_token()
    if not tok:
        raise RuntimeError('no-app-token')
    hd = {'Authorization': 'Bearer ' + tok, 'Accept': 'application/vnd.github.raw', 'User-Agent': 'discord-bot'}
    if etag:
        hd['If-None-Match'] = etag
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        hd['Content-Type'] = 'application/json'
        hd['Accept'] = 'application/vnd.github+json'
    req = urllib.request.Request(f'{TALK_API}/repos/{TALK_OWNER}/{base_app(app)}/{path}', headers=hd, method=method, data=data)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, r.read(), r.headers.get('ETag')
    except urllib.error.HTTPError as e:
        return e.code, b'', None


def talk_file(app, root, p):
    """파일 하나를 talk 서버에서 받아 root/p 에 (없으면 False)"""
    st, b, _ = talk_req(app, 'contents/' + urllib.parse.quote(p))
    if st != 200:
        return False
    fp = os.path.join(root, p)
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    with open(fp + '.tmp', 'wb') as f:
        f.write(b)
    os.replace(fp + '.tmp', fp)
    return True


def sync_files(name, root, paths, idx=None):
    """talk 서버 파일 몇 개를 바뀐 것만 받기 (ETag). 파일은 통째로 바꿔 끼워서 읽는 쪽이 반쯤 쓴 걸 볼 일 없음 → 바꾼 수"""
    idx_f = os.path.join(root, '.mirror.json')
    if idx is None:
        try:
            idx = json.load(open(idx_f))
        except Exception:
            idx = {}
    n = 0
    for p in paths:
        fp = os.path.join(root, p)
        st, b, tag = talk_req(name, 'contents/' + urllib.parse.quote(p), etag=idx.get(p) if os.path.exists(fp) else None)
        if st != 200:
            continue
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        with open(fp + '.tmp', 'wb') as f:
            f.write(b)
        os.replace(fp + '.tmp', fp)
        idx[p] = tag
        n += 1
    if n:
        with open(idx_f + '.tmp', 'w') as f:
            json.dump(idx, f)
        os.replace(idx_f + '.tmp', idx_f)
    return n


def sync_app(name, root, code_root):
    """앱 하나: 코드 복사 + 대화 · 설정 파일(data/*.json, data/chars/<캐릭터>/*.json)을 talk 서버에서 (바뀐 것만)"""
    import shutil
    if code_root:                                    # talk 서버에서 받은 것 → 없으면 talk 저장소에서 받은 것
        sd = os.path.dirname(os.path.dirname(root))
        for base in (code_root, os.path.join(sd, 'talk'), os.path.join(sd, 'talk-git')):
            src = os.path.join(base, name, '.github', 'scripts')
            if os.path.isfile(os.path.join(src, 'ai.py')):
                shutil.copytree(src, os.path.join(root, '.github', 'scripts'), dirs_exist_ok=True)
                break
    idx_f = os.path.join(root, '.mirror.json')
    try:
        idx = json.load(open(idx_f))
    except Exception:
        idx = {}
    try:
        def ls(d):
            st, b, _ = talk_req(name, 'contents/' + d)
            if st != 200:
                raise RuntimeError(f'list-{st}')
            return json.loads(b)
        top = ls('data')
        want = [x['path'] for x in top if x['type'] == 'file' and x['name'].endswith('.json')]
        if any(x['name'] == 'chars' and x['type'] == 'dir' for x in top):
            for d in ls('data/chars'):
                if d['type'] == 'dir':
                    want += [x['path'] for x in ls(d['path']) if x['type'] == 'file' and x['name'].endswith('.json')]
        sync_files(name, root, want, idx)
        SYNC_NOTE.pop(name, None)
        SYNC_OK[name] = {'at': int(time.time()), 'files': len(want)}
        return True
    except Exception as e:
        why = str(e) if isinstance(e, RuntimeError) else type(e).__name__
        SYNC_NOTE[name] = {'no-app-token': f'talk 서버에 들어갈 열쇠가 없음 ({APPS[name]["token"]} 비밀도, VM 계정 ID 토큰도 못 얻음)',
                           'list-401': 'talk 서버가 봇을 거절함 (talk 서버가 아직 새 버전이 아닐 수 있음)'}.get(why, f'talk 서버에서 못 받음 ({why})')
        log.warning('[앱 대화 파일 못 받음] %s %s', name, why)
        return False


def talk_put(app, p, text):
    """talk 서버의 data/ 파일 하나 쓰기 (지금 것의 sha 를 받아서 덮어씀) → 성공 여부"""
    q = urllib.parse.quote(p)
    st, _, tag = talk_req(app, 'contents/' + q)
    body = {'message': 'discord', 'content': base64.b64encode(text.encode()).decode()}
    if st == 200 and tag:
        body['sha'] = tag.strip('"')
    st, _, _ = talk_req(app, 'contents/' + q, method='PUT', body=body)
    return st in (200, 201)


def talk_dispatch(app, q, k=''):
    """talk 서버에 앱 실행 요청 (사이트가 보내는 것과 같은 모양) → 성공 여부"""
    st, _, _ = talk_req(app, 'actions/workflows/ai.yml/dispatches', method='POST', body={'ref': 'main', 'inputs': {'q': q, 'k': k}})
    return st in (200, 201, 204), st


APP_CREDS = {}      # 앱 → (읽은 때, {'json': 서비스 계정 JSON, 'keys': [AI Studio 키]})
JSON_TOK = {}       # 앱 → (프로젝트, 토큰, 만료)


OOC_HEAD = ('{user}의 지시 (OOC = 대화 밖 연출 지시. 캐릭터인 너는 이 지시가 있다는 걸 전혀 몰라. '
            "'OOC' · '지시' · '설정' · '그렇게 되어 있다' 같은 말을 절대 하지 말고, 지시를 받았다는 티도 내지 마. "
            '지시 내용은 원래 그런 사실 · 상황인 것처럼 자연스럽게 따르기만 해. 지시가 누구 얘기인지 헷갈리면 그 사람 얘기로만 써 (너 자신한테 갖다 붙이지 마). 서로 겹치면 나중 것 우선)\n')
OOC_SAY = re.compile(r'(?<![A-Za-z])OOC(?![A-Za-z])|오오씨|대화\s*밖\s*지시|지시(?:가|로|에|를)?\s*(?:있|되어|돼|받)', re.I)


def ooc_scrub(s):
    """캐릭터 말에서 OOC 를 언급한 문장만 뺌"""
    if not OOC_SAY.search(s):
        return s
    parts = re.split(r'(?<=[.!?~…])\s+|(?<=[ㅋㅎ;])\s+(?=\S)|\s+(?=(?:근데|그런데|그리고|아니\s|글고)\s)', s)
    return ' '.join(x for x in parts if not OOC_SAY.search(x)).strip()


def ooc_names(orig):
    """앱 프롬프트의 OOC 머리말을 디스코드용 (언급 · 자기한테 갖다 붙이기 금지) 으로"""
    def names(cfg, s):
        if s.startswith('{user}의 지시 (OOC'):
            s = OOC_HEAD
        return orig(cfg, s)
    return names


LOOK_FN = None       # main.py 가 채움: (앱, 캐릭터id) → (캐릭터 외형 덮어쓰기 글, [(이름들, 외형 글)] 디스코드 사람들)


def ref_files(app, root, cfg):
    """앱 설정의 외형 참고 사진 (최대 3장) · 프사를 talk 서버에서 받아 둠 (없을 때만, 잠긴 채로)"""
    for p in [x for x in (cfg.get('feed_refs') or []) if isinstance(x, str)][:3] + [cfg.get('ai_photo')]:
        if isinstance(p, str) and p.startswith('data/') and '..' not in p and not os.path.exists(os.path.join(root, p)):
            try:
                talk_file(app, root, p)
            except Exception as e:
                print(f'[참고 사진 못 받음] {type(e).__name__}')


def look_pic(m, cfg, app, cid, desc, root=None):
    """(사진: …) → 그림. 앱 dm_pic 과 같되 디스코드에서 정한 외형 (캐릭터 · 사진 설명에 이름이 나온 사람) 을 같이 넣음.
    앱 설정의 외형 참고 사진도 받아 둬서 같이 씀"""
    if root:
        ref_files(app, root, cfg)
    cl, ul = LOOK_FN(app, cid) if LOOK_FN else ('', [])
    low = desc.lower()
    who = [(next(n for n in ns if n and n.lower() in low), t) for ns, t in ul if any(n and n.lower() in low for n in ns)][:3]
    if not cl and not who:
        return m.dm_pic(cfg, desc)
    me = bool(m.PERSON_RE.search(desc)) or m.C(cfg, 'ai_name') in desc
    look = (cl or str(m.C(cfg, 'feed_look') or '')).strip() if me else ''
    d2 = desc + ''.join(f"\n(Fixed appearance of {n}, keep exactly this: {t[:500]})" for n, t in who)
    try:
        img, _im = m.gemini_image(cfg, d2, m.profile_ref(cfg) if me else None, person=bool(me or who), look=look)
    except (SystemExit, Exception) as e:
        print(f'[사진 못 그림] {type(e).__name__}')
        return None
    raw = m.sb_jpeg(img) if img else b''
    return base64.b64encode(raw).decode() if raw else None


CUR_CHAR = ['']      # 지금 말하는 캐릭터 '<앱>-<캐릭터id>' (speak 는 LOCK 안에서 하나씩만 돌아서 전역으로 충분)


def read_creds(name):
    """Secret Manager gemini-key-<name> · vertex-json-<name>. 있으면 10분, 없으면 1시간 동안 다시 안 읽음. 값은 메모리에만"""
    t, v = APP_CREDS.get(name, (0, None))
    if v is not None and time.time() - t < (600 if v['json'] or v['keys'] else 3600):
        return v
    keys = secrets_src.get(f'gemini-key-{name}', required=False)
    v = {'json': secrets_src.get(f'vertex-json-{name}', required=False),
         'keys': list(dict.fromkeys(k for k in re.split(r'[\s,]+', keys) if k))[:4]}
    APP_CREDS[name] = (time.time(), v)
    return v


def app_creds(app, char=None):
    """구글 AI 키: 캐릭터 전용 (gemini-key-<앱>-<캐릭터id> · vertex-json-<앱>-<캐릭터id>) → 없으면 앱 전용 (gemini-key-<앱> · vertex-json-<앱>)"""
    char = CUR_CHAR[0] if char is None else char
    if char:
        v = read_creds(char)
        if v['json'] or v['keys']:
            return dict(v, who='char')
    return dict(read_creds(base_app(app)), who='app')


def json_token(app, raw):
    """서비스 계정 JSON → 1시간짜리 토큰 (50분 동안 다시 씀)"""
    app = hashlib.sha1(raw.encode()).hexdigest()           # 같은 JSON 이면 토큰 같이 씀 (앱 · 캐릭터 상관없이)
    c = JSON_TOK.get(app)
    if c and c[2] > time.time():
        return c[0], c[1]
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    sa = json.loads(raw)
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b'=')
    t = int(time.time())
    aud = sa.get('token_uri') or 'https://oauth2.googleapis.com/token'
    head = b64(json.dumps({'alg': 'RS256', 'typ': 'JWT', 'kid': sa.get('private_key_id', '')}).encode())
    claim = b64(json.dumps({'iss': sa['client_email'], 'scope': 'https://www.googleapis.com/auth/cloud-platform',
                            'aud': aud, 'iat': t, 'exp': t + 3600}).encode())
    pk = serialization.load_pem_private_key(sa['private_key'].encode(), password=None)
    sig = b64(pk.sign(head + b'.' + claim, padding.PKCS1v15(), hashes.SHA256()))
    req = urllib.request.Request(aud, method='POST', headers={'Content-Type': 'application/x-www-form-urlencoded'},
                                 data=urllib.parse.urlencode({'grant_type': 'urn:ietf:params:oauth:grant-type:jwt-bearer',
                                                              'assertion': (head + b'.' + claim + b'.' + sig).decode()}).encode())
    with urllib.request.urlopen(req, timeout=30) as r:
        tok = json.load(r)['access_token']
    JSON_TOK[app] = (sa['project_id'], tok, time.time() + 3000)
    return sa['project_id'], tok


VOICES = ['Achernar', 'Achird', 'Algenib', 'Algieba', 'Alnilam', 'Aoede', 'Autonoe', 'Callirrhoe', 'Charon', 'Despina',
          'Enceladus', 'Erinome', 'Fenrir', 'Gacrux', 'Iapetus', 'Kore', 'Laomedeia', 'Leda', 'Orus', 'Puck',
          'Pulcherrima', 'Rasalgethi', 'Sadachbia', 'Sadaltager', 'Schedar', 'Sulafat', 'Umbriel', 'Vindemiatrix',
          'Zephyr', 'Zubenelgenubi']          # 구글 Chirp 3 HD 목소리 (앱 통화 목소리 이름과 같음)


def tts(app, voice, text):
    """글 → 48kHz 스테레오 16비트 PCM (구글 Cloud Text-to-Speech, Chirp 3 HD 한국어).
    앱 전용 버텍스 JSON 이 있으면 그 계정, 없으면 VM 계정으로. 실패하면 (None, 오류 종류)"""
    from array import array
    cr = app_creds(app)
    try:
        proj, tok = json_token(app, cr['json']) if cr['json'] else (secrets_src.project(), secrets_src.token())
    except Exception as e:
        return None, f'접속 {type(e).__name__}'
    voice = voice if voice in VOICES else 'Charon'
    body = {'input': {'text': text}, 'voice': {'languageCode': 'ko-KR', 'name': f'ko-KR-Chirp3-HD-{voice}'},
            'audioConfig': {'audioEncoding': 'LINEAR16', 'sampleRateHertz': 48000}}
    req = urllib.request.Request('https://texttospeech.googleapis.com/v1/text:synthesize', method='POST',
                                 data=json.dumps(body).encode(),
                                 headers={'Authorization': 'Bearer ' + tok, 'Content-Type': 'application/json',
                                          'x-goog-user-project': proj})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            wav = base64.b64decode(json.load(r)['audioContent'])
    except urllib.error.HTTPError as e:
        try:
            st = json.load(e).get('error', {}).get('status', '')
        except Exception:
            st = ''
        return None, f'HTTP {e.code} {st}'.strip()
    except Exception as e:
        return None, type(e).__name__
    i, pcm = 12, b''
    while i + 8 <= len(wav):                         # WAV 머리말 건너뛰고 data 부분만
        cid, n = wav[i:i + 4], int.from_bytes(wav[i + 4:i + 8], 'little')
        if cid == b'data':
            pcm = wav[i + 8:i + 8 + n]
            break
        i += 8 + n + (n & 1)
    if wav[:4] != b'RIFF':
        pcm = wav
    mono = array('h')
    mono.frombytes(pcm[:len(pcm) // 2 * 2])
    st_ = array('h', bytes(len(mono) * 4))
    st_[0::2] = mono
    st_[1::2] = mono
    return st_.tobytes(), ''


def cred_info(app, char=''):
    """이 앱(캐릭터)이 지금 쓰는 구글 AI 계정 (비밀 값은 빼고 프로젝트 · 계정 이름만)"""
    cr = app_creds(app, char)
    out = ['캐릭터 전용'] if cr.get('who') == 'char' else []
    kk = [] if cr.get('who') == 'char' else kakao_keys(app)
    if kk:
        ps = []
        for raw in kk:
            try:
                ps.append(json.loads(raw).get('project_id', '?'))
            except Exception:
                ps.append('?')
        out.append(f"카톡과 같은 버텍스 키 {len(kk)}개 (위부터: {', '.join(ps)})")
    if cr['json']:
        try:
            sa = json.loads(cr['json'])
            out.append(f"{'그다음 ' if kk else ''}버텍스 전용 JSON · 프로젝트 {sa.get('project_id')} · {sa.get('client_email')}")
        except Exception:
            out.append('버텍스 전용 JSON (내용을 못 읽음)')
    if cr['keys']:
        out.append(f"AI Studio 키 {len(cr['keys'])}개 (끝자리 " + ', '.join('…' + k[-4:] for k in cr['keys']) + ')')
    if not out or out == ['캐릭터 전용']:
        try:
            email = secrets_src._meta('instance/service-accounts/default/email')
            out.append(f'버텍스 VM 계정 · 프로젝트 {secrets_src.project()} · {email}')
        except Exception:
            out.append('버텍스 VM 계정 (정보를 못 읽음)' if not os.environ.get('VERTEX_JSON') else '버텍스 VERTEX_JSON 환경변수')
    return ' + '.join(out)


KAKAO_KEYS = {}      # 앱 → (읽은 때, [버텍스 JSON]) 카톡 쪽(talk 서버)과 같은 키. 메모리에만


def kakao_keys(app):
    """talk 서버가 카톡에서 쓰는 버텍스 키들 (사이트에서 넣은 키 → VERTEX_JSON_<앱>). VM 계정 ID 토큰으로만 받음, 10분마다"""
    app = base_app(app)
    t, v = KAKAO_KEYS.get(app, (0, None))
    if v is not None and time.time() - t < 600:
        return v
    tok = bot_id_token()
    out = v or []
    if tok:
        req = urllib.request.Request(f'{TALK_API}/{app}/botkeys', headers={'Authorization': 'Bearer ' + tok, 'User-Agent': 'discord-bot'})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                out = [x for x in json.load(r).get('keys') or [] if isinstance(x, str) and x.strip().startswith('{')]
        except Exception as e:
            print(f'[버텍스] {app} 카톡 키를 못 받음 ({type(e).__name__})')
    KAKAO_KEYS[app] = (time.time(), out)
    return out


def vertex_list(app, orig=None):
    """버텍스 [(프로젝트, 토큰)] 쓸 순서: 캐릭터 전용 JSON → 카톡과 같은 키들 (한도 · 결제가 막히면 다음 키) → 앱 전용 JSON → (AI Studio 키만 있으면 없음) → VM 계정"""
    cr = app_creds(app)
    raws = [cr['json']] if cr.get('who') == 'char' and cr['json'] else []
    if not raws and not (cr.get('who') == 'char' and cr['keys']):
        raws = kakao_keys(app) + ([cr['json']] if cr['json'] else [])
    out, seen = [], set()
    for raw in dict.fromkeys(raws):
        try:
            sa = json.loads(raw)
            k = (sa.get('client_email'), sa.get('private_key_id'))   # 같은 키를 두 군데 넣었으면 (줄바꿈만 달라도) 한 번만
        except Exception:
            k = raw
        if k in seen:
            continue
        seen.add(k)
        try:
            out.append(json_token(app, raw))
        except Exception as e:
            print(f'[버텍스] {app} JSON 키로 접속 못 함 ({type(e).__name__})')
    if out or raws or cr['keys']:
        return out
    if os.environ.get('VERTEX_JSON') and orig:
        v = orig()
        return [v] if v else []
    try:
        return [(secrets_src.project(), secrets_src.token())]
    except Exception as e:
        print(f'[버텍스] VM 서비스 계정 토큰을 못 받았어요 ({type(e).__name__})')
        return []


def vertex_patch(orig, app):
    """버텍스 접속: 앱 전용 키(vertex-json-<앱>)가 있으면 그걸로. 앱 전용 키가 하나라도 있으면 VM 계정은 안 씀.
    없으면 VM 서비스 계정 토큰 (로컬 시험 땐 VERTEX_JSON 환경변수)"""
    def vt():
        cr = app_creds(app)
        if cr['json']:
            try:
                return json_token(app, cr['json'])
            except Exception as e:
                print(f'[버텍스] {app} 전용 JSON 키로 접속 못 함 ({type(e).__name__})')
                return None
        if cr['keys']:
            return None                                  # 이 앱은 AI Studio 키만
        if os.environ.get('VERTEX_JSON'):
            return orig()
        try:
            return secrets_src.project(), secrets_src.token()
        except Exception as e:
            print(f'[버텍스] VM 서비스 계정 토큰을 못 받았어요 ({type(e).__name__})')
            return None
    return vt


def keys_patch(m, app):
    """AI Studio 키: 앱 전용 키(gemini-key-<앱>)가 있으면 그걸로 (환경변수 대신). 순서 규칙은 앱 api_keys 와 같음"""
    orig = m.api_keys

    def api_keys():
        cr = app_creds(app)
        if not cr['keys']:
            return orig()
        out = [(n, 'studio', k) for n, k in zip(m.KEY_NAMES, cr['keys'])]
        v = m.vertex_token()
        if v:
            locs = [x.strip() for x in str(m.VERTEX['location'] or 'global').replace('，', ',').split(',') if x.strip()] or ['global']
            vs = [(f'VERTEX@{loc}', 'vertex', (v[0], v[1], loc)) for loc in dict.fromkeys(locs)]
            out = vs if m.VERTEX.get('only') else vs + out if m.VERTEX['first'] else out + vs
        return out
    return api_keys


def app_recent(m, cfg, store, n=12, hours=24):
    """앱 카톡의 최근 대화 → 단기 기억 한 칸 모양 (없으면 빈 칸)"""
    cut = (datetime.now(m.TZ) - timedelta(hours=hours)).isoformat(timespec='seconds')
    rows = [r for r in store.get('view') or [] if str(r.get('at') or '') >= cut and r.get('text') and not r.get('cmd')][-n:]
    if not rows:
        return None
    u, a = m.C(cfg, 'user_name'), m.C(cfg, 'ai_name')
    lines = ' / '.join(f"{a if r.get('from') == 'ai' else u}: {m.clip(str(r['text']), 150)}" for r in rows)
    return {'from': rows[0]['at'], 'upto': rows[-1]['at'],
            'summary': m.fix_josa(f"(네가 카톡에서 {u}와(과) 최근 나눈 대화. 네가 직접 한 얘기니까 기억하고 이어서 자연스럽게 얘기해. "
                                  f"다만 다른 사람도 있는 방이라 아주 사적인 건 {u}에게만 넌지시) ") + lines}


def dc_model_cfg(cfg, dc_models):
    """디스코드에서만 쓸 모델 (/캐릭터 모델). 정했으면 그 모델만 차례로 씀 (앱 모델로 안 넘어감)"""
    if not dc_models:
        return cfg
    return dict(cfg, models={'light': list(dc_models), 'main': []})


class Char:
    """캐릭터 하나 (key 예: t:main, cotalk:cmx8...)"""

    def __init__(self, app, cid, cfg, store):
        m = app.mod
        self.app, self.cid = app, cid
        self.key = f'{app.name}:{cid}'
        self.name = str(m.C(cfg, 'ai_name') or '캐릭터')[:40]
        self.real = str(cfg.get('ai_real_name') or '').strip()[:40]
        self.handle = app.handle_of(cid, store)
        self.user_name = str(m.C(cfg, 'user_name') or '나')[:30]
        self.avatar = app.avatar_of(cfg)
        self.avatar_hash = hashlib.sha1(self.avatar).hexdigest()[:12] if self.avatar else ''

    def called(self, text, extra=''):
        """이 캐릭터 이름(앱 이름 · 본명 · 디스코드 이름)이 불렸나"""
        t = re.sub(r'\s+', '', text or '').lower()
        cand = {self.name, self.real, extra, *(self.real.split() if self.real else []), *(extra.split() if extra else [])}
        cand |= {n[1:] for n in cand if n and re.fullmatch(r'[가-힣]{3}', n)}      # 성유진 → 유진 (이름만 불러도)
        for n in cand:
            n = re.sub(r'\s+', '', n or '').lower()
            if len(n) >= 2 and n in t:
                return True
        return False


class App:
    def __init__(self, name, state_dir):
        self.name = name
        self.root = os.path.join(state_dir, 'apps', base_app(name))
        self.code_root = self.root
        self.key = None
        self.mod = None

    # ------------------------------------------------------------ 불러오기
    def ensure_key(self):
        if self.key is None:
            k = ''.join(secrets_src.get(APPS[self.name]['secret']).split())
            raw = base64.b64decode(k + '=' * (-len(k) % 4))
            if len(raw) != 32:
                raise SystemExit(f'{self.name} 열쇠 모양이 틀려요 (앱 설정 화면에서 만든 VAULT_KEY 를 그대로 넣어 주세요).')
            self.key = AESGCM(raw)
        return self.key

    def load(self):
        self.ensure_key()
        f = os.path.join(self.code_root, '.github', 'scripts', 'ai.py')
        spec = importlib.util.spec_from_file_location(f'ai_{self.name}_{int(time.time() * 1000)}', f)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        aes = self.key
        m._aes = lambda: aes                                  # 이 앱의 열쇠로 풀고 잠금
        orig_vt, name_ = m.vertex_token, self.name
        m.vertex_token = lambda: (vertex_list(name_, orig_vt) or [None])[0]
        if hasattr(m, 'vertex_tokens'):                       # 새 앱 코드: 키 여러 개 → 카톡과 같은 순서로 (막히면 다음 키)
            m.vertex_tokens = lambda: vertex_list(name_, orig_vt)
            m.has_vertex = lambda: bool(vertex_list(name_, orig_vt))
        m.api_keys = keys_patch(m, self.name)
        if hasattr(m, 'names'):
            m.names = ooc_names(m.names)
        if DC_RULE_FROM in m.GRP_RULE:
            m.GRP_RULE = m.GRP_RULE.replace(DC_RULE_FROM, DC_RULE_TO)
        else:
            log.warning('[단체방 규칙 문구가 바뀜] %s — 원래 문구 그대로 씀', self.name)
        orig_who = m.sb_who
        label = APPS[self.name]['label']

        def sb_who(cfg, p):                                   # 디스코드 사람 · 캐릭터 설명
            dc = p.get('dc')
            if dc == 'own':
                return '{user}', OWN_HOW
            if dc == 'human':
                if p.get('of'):                              # 다른 캐릭터의 주인
                    return str(p.get('name') or '누군가')[:30], m.fix_josa(
                        HUMAN_OF_HOW.replace('{of}', p['of']).replace('{of_user}', p.get('of_user') or p['of']))
                return str(p.get('name') or '누군가')[:30], HUMAN_HOW
            if dc == 'char':
                if p.get('handle'):
                    nm, how = orig_who(cfg, p)
                    if '친구가 만든 캐릭터' not in how:        # 로어북 · 인스타 관계에 있는 캐릭터 → 그 관계대로
                        return nm, how
                if p.get('owner'):
                    return str(p.get('name') or '캐릭터')[:30], m.fix_josa(CHAR_OTHER_HOW.replace('{owner}', p['owner']).replace('{app}', p.get('app') or ''))
                return str(p.get('name') or '캐릭터')[:30], CHAR_HOW.replace('{app}', p.get('app') or '')
            return orig_who(cfg, p)
        m.sb_who = sb_who
        m.sticker_rule = lambda: ''                       # 디스코드에선 앱 이모티콘 안 씀
        if hasattr(m, 'discord_lines'):                     # 앱이 읽는 디스코드 기억 → 봇은 이미 직접 넣으니 안 읽음
            m.discord_lines = lambda after='': []
        if hasattr(m, 'discord_doc'):
            m.discord_doc = lambda: {}
        self.grp_rule = m.GRP_RULE                            # 디스코드 문구로 바꾼 원래 규칙 (수위 옵션은 말할 때마다 여기서)
        self.mod = m

    def ids(self):
        m = self.mod
        return m.char_ids() if hasattr(m, 'char_ids') else ['main']

    def ctx(self, cid):
        """이 캐릭터의 설정 · 대화 파일 (앱이 실행할 때와 같은 준비)"""
        m = self.mod
        if hasattr(m, 'use_char'):
            m.use_char(cid)
        cfg = m.load(m.CONFIG, None) or {}
        try:
            m.TZ = ZoneInfo(m.C(cfg, 'timezone'))
            lvl = m.SAFETY_LEVEL.get(str(cfg.get('safety') or 'off'), 'OFF')
            for x in m.SAFETY:
                x['threshold'] = lvl
        except Exception:
            pass
        m.VERTEX['first'] = m.C(cfg, 'provider') != 'studio'
        m.VERTEX['only'] = m.C(cfg, 'provider') == 'vertex_only'
        m.VERTEX['location'] = str(m.C(cfg, 'vertex_location')).strip()
        m.SPENT.clear()
        return cfg, m.load_store()

    def user_rows(self, cid, after):
        """앱 카톡에서 after 뒤에 사람이 보낸 말 [(시각, 글)] (디스코드로 와 달라는 말 찾기)"""
        m = self.mod
        _, store = self.ctx(cid)
        rows = [r for r in store.get('view') or [] if r.get('from') != 'ai' and not r.get('cmd') and r.get('text')]
        return [(str(r.get('at') or ''), str(r['text'])) for r in rows if str(r.get('at') or '') > after][-5:], \
            max([str(r.get('at') or '') for r in rows] or [''])

    def voice_of(self, cid):
        """앱의 통화 목소리 (call_voice, 기본 Charon)"""
        cfg = self.ctx(cid)[0]
        return str(self.mod.C(cfg, 'call_voice') or 'Charon')

    def handle_of(self, cid, store):
        try:
            fp = (self.mod.load('data/feed.json', None) or {}).get('feed_prof') or {}
            h = (fp.get(cid) or {}).get('handle')
        except Exception:
            h = None
        h = h or ((store.get('feed_prof') or {}).get('ai') or {}).get('handle')
        return str(h or '').lstrip('@').lower()

    def avatar_of(self, cfg):
        """앱 프사 → 256px PNG (웹훅 프사로)"""
        p = cfg.get('ai_photo')
        if not (isinstance(p, str) and p.startswith('data/') and '..' not in p):
            return b''
        try:
            if not os.path.exists(os.path.join(self.root, p)):
                talk_file(self.name, self.root, p)        # 사진은 필요할 때만 받음
            with open(os.path.join(self.root, p), encoding='utf-8') as f:
                raw = self.mod.unseal(f.read())
            from PIL import Image
            im = Image.open(io.BytesIO(raw)).convert('RGBA')
            im.thumbnail((256, 256))
            b = io.BytesIO()
            im.save(b, 'PNG', optimize=True)
            return b.getvalue()
        except Exception as e:
            log.warning('[프사 못 읽음] %s', type(e).__name__)
            return b''

    def seal(self, obj):
        return self.mod.seal(json.dumps(obj, ensure_ascii=False).encode())

    def unseal(self, text):
        return json.loads(self.mod.unseal(text).decode())

    # ------------------------------------------------------------ 말하기
    def speak(self, cid, ms, info, thread, mem_mode, extra_short, scan, dc_name='', dc_models=None, pics=(), nsfw='off', extra_rule='', room='', peek=False, note='', ooc=(), aff=''):
        """sb_grp_write 그대로 → [('text', 글) | ('photo', jpg)], 사용량"""
        CUR_CHAR[0] = f'{self.name}-{cid}'
        try:
            return self._speak(cid, ms, info, thread, mem_mode, extra_short, scan, dc_name, dc_models, pics, nsfw, extra_rule, room, peek, note, ooc, aff)
        finally:
            CUR_CHAR[0] = ''

    def _speak(self, cid, ms, info, thread, mem_mode, extra_short, scan, dc_name, dc_models, pics, nsfw, extra_rule, room, peek, note, ooc, aff):
        m = self.mod
        cfg, store = self.ctx(cid)
        if ooc and hasattr(m, 'OOC'):                    # 디스코드 채널 OOC 지시 (앱 카톡의 OOC 뒤에, 겹치면 나중 것 우선)
            m.OOC[:] = list(m.OOC) + list(ooc)
        if dc_name:                                      # 디스코드에서 쓰는 이름 (앱 설정은 안 바뀜)
            cfg = dict(cfg, ai_name=dc_name)
        cfg = dc_model_cfg(cfg, dc_models)
        st = dict(store)
        if mem_mode == 'none':                           # 앱 기억 안 씀
            st['memory'], st['short'] = {'summary': '', 'upto': ''}, []
        elif mem_mode != 'full':                         # 요약만: 장기 기억만 (최근 일 자세한 건 빼고)
            st['short'] = []
        st['short'] = list(st.get('short') or []) + list(extra_short)      # 이 채널의 디스코드 기억
        if mem_mode != 'none':                           # 앱 카톡에서 최근 나눈 대화도 늘 (앱 ↔ 디스코드 바로 이어지게). 전부 · "카톡 봐" 면 더 많이
            big = peek or mem_mode == 'full'
            st['short'] += [x for x in [app_recent(m, cfg, store, n=25 if big else 15, hours=72 if big else 36)] if x]
        st['view'] = [{'text': t} for t in scan]         # 로어북 키워드는 디스코드 대화에서 찾음
        m.USAGE.clear()
        gem, sfw0, sfw_sp0 = m.gemini, m.sfw, m.sfw_sp
        if nsfw != 'soft':                               # 간접 서술 지침 줄 빼기 (기본)
            m.GRP_RULE = '\n'.join(x for x in self.grp_rule.split('\n') if not re.search(r'(?i)nsfw', x)) or self.grp_rule
        else:
            m.GRP_RULE = self.grp_rule
        if nsfw == 'on':                                 # 앱 수위 지침 그대로 (/수위 로 고른 채널)
            m.sfw, m.sfw_sp = (lambda t: t), (lambda sp: sp)

        def wrapped(model_list, system, prompt, *a, **k):
            ims = [p for p in pics if p[0].startswith('image/')]
            med = [p for p in pics if not p[0].startswith('image/')]
            if ims:                                      # 사람이 올린 사진: 앱 디엠처럼 직접 보여 줌
                k['images'] = list(k.get('images') or []) + ims
                prompt += PIC_NOTE.format(n=len(ims))
            if med:                                      # 음성 · 동영상: Gemini 만 들을 수 있음 (Claude 모델이면 안 감)
                k['extra'] = list(k.get('extra') or []) + [{'inlineData': {'mimeType': t, 'data': d}} for t, d in med]
                prompt += MEDIA_NOTE.format(n=len(med))
            if extra_rule.strip():                       # 서버 이모지 · 스티커 쓰는 법
                prompt += '\n\n# 디스코드에서 쓰는 것 (글씨 꾸미기 · 서버 이모지 · 스티커)' + extra_rule
            if aff:                                      # 호감도 (짝 없는 캐릭터만)
                prompt += ('\n\n# 호감도 (네가 이 사람들에게 느끼는 마음. 숫자는 말하지 말고 태도로만)\n' + aff +
                           '\n- 방금 누가 너한테 무례하게 굴었으면 (욕 · 비하 · 무시 · 조롱 · 막말 · 괴롭힘. 친한 사이의 가벼운 장난은 빼고) '
                           '보내는 메시지와 따로 마지막 줄에 [호감도-N 그 사람 이름] 을 써 (예: [호감도-3 민수]) (N 은 1~10, 심할수록 크게). 그 줄은 사람들에게 안 보여. '
                           '무례한 사람이 없으면 쓰지 마. 반응은 캐릭터답게 (서운해하거나, 정색하거나, 차갑게).')
            if note:                                     # 이번 차례에만 알려 줄 상황 (카톡 봐 · 카톡으로 부탁받음 등)
                prompt += '\n\n# 지금 상황\n' + note
            if room:                                     # /수위지침: 캐릭터 설정과 같은 시스템 지침 자리에 (더 잘 따름)
                system = (m.SysPrompt(system.stable, (str(system.rest or '') + room).strip()) if hasattr(system, 'stable')
                          else str(system) + room)
            try:
                return gem(model_list, system, prompt, *a, **k)
            except SystemExit as e:                      # 전부 실패: 오류 종류만 (모델N · 버텍스: HTTP 403 PERMISSION_DENIED 등) 기록
                for ln in str(e).split('\n')[1:4]:
                    if ln.strip():
                        m.USAGE.append({'model': '?', 'fail': ln.strip()[:80]})
                raise
        m.gemini = wrapped
        try:
            msgs = m.sb_grp_write(cfg, st, ms, info, thread)
        finally:
            m.gemini, m.sfw, m.sfw_sp, m.GRP_RULE = gem, sfw0, sfw_sp0, self.grp_rule
        out, pic_left = [], 1
        for x in msgs:
            for am in AFF_MARK.finditer(x):              # 호감도 깎기 표시 → 보내지 않고 따로
                out.append(('aff', (am.group(2).strip()[:32], -min(10, max(1, int(am.group(1)))))))
            x = AFF_MARK.sub('', x)
            for rm in REACT.finditer(x):                 # 이모지 반응 (한 차례 1개, 메시지로는 안 보냄)
                if not any(k == 'react' for k, _ in out):
                    out.append(('react', rm.group(1).strip()))
            x = REACT.sub('', x)
            for rm in REPLY.finditer(x):                 # 답장할 사람 (한 차례 1번, 첫 메시지에 붙임)
                if not any(k == 'reply' for k, _ in out):
                    out.append(('reply', (rm.group(1) or '').strip()))
            x = REPLY.sub('', x)
            if not x.strip():
                continue
            dm_ = DSTK.fullmatch(x.strip())
            if dm_:                                      # 서버 스티커 (한 차례 1개)
                if not any(k == 'dsticker' for k, _ in out):
                    out.append(('dsticker', dm_.group(1)))
                continue
            s = DSTK.sub('', m.STK.sub('', x)).strip()   # 앱 이모티콘은 디스코드에선 안 보냄 (말 중간에 있어도 뺌)
            pics_here = [pm.group(1).strip() for pm in m.PHOTO.finditer(s)]
            s = re.sub(r'\s{2,}', ' ', m.PHOTO.sub('', s)).strip()      # (사진: …) 는 말 끝 · 중간에 붙어도 떼어 냄
            s = ooc_scrub(s)                             # 'OOC · 지시 · 설정' 을 입에 올린 문장은 뺌 (캐릭터는 OOC 를 모름)
            if s and not m.grp_dup(s, [v for k, v in out if k == 'text']):      # 한 차례 안에서도 같은 말 반복 안 함
                out.append(('text', s[:1900]))
            for desc in pics_here:                       # 사진 (앱에서 카톡 사진을 켠 캐릭터만, 한 번에 1장)
                if pic_left <= 0 or not m.C(cfg, 'chat_img'):
                    break
                pic_left -= 1
                b = look_pic(m, cfg, self.name, cid, desc, self.root)
                if b:
                    out.append(('photo', base64.b64decode(b)))
        use = list(m.USAGE)
        m.USAGE.clear()
        return out, use

    def nsfw_info(self, cid, dc_models=None):
        """/진단 수위 부분: 디스코드에서 쓰는 모델 · 앱 안전 필터 · 앱 설정에 수위 지침 줄이 몇 개인지 (내용은 안 보임)"""
        m = self.mod
        cfg, _ = self.ctx(cid)
        cfg = dc_model_cfg(cfg, dc_models)
        try:
            sp = m.system_prompt(cfg, '')
            full = (str(getattr(sp, 'stable', '')) + '\n' + str(getattr(sp, 'rest', ''))) if hasattr(sp, 'stable') else str(sp)
            n = sum(1 for x in full.split('\n') if m.SFW_RX.search(x))
        except Exception:
            n = -1
        try:
            mods = [str(x) for x in m.models(cfg, 'light')][:3]
        except Exception:
            mods = []
        return {'models': mods, 'safety': str(cfg.get('safety') or 'off'), 'lines': n}

    def diagnose(self, cid, dc_models=None):
        """AI 접속 시험: 모델마다 짧은 호출 한 번 → [(모델, 접속, 결과)] (오류는 구글이 준 문구 앞부분만, 대화 내용 없음)"""
        m = self.mod
        cfg, _ = self.ctx(cid)
        cfg = dc_model_cfg(cfg, dc_models)
        out = []
        try:
            keys = m.api_keys()
        except (SystemExit, Exception) as e:
            return [('-', '-', f'키 없음: {str(e)[:150] or type(e).__name__}')]
        for model in m.models(cfg, 'light')[:3]:
            for name, kind, cred in keys[:3]:
                if model.startswith('claude-') and kind != 'vertex':
                    continue
                url, head = m.endpoint(kind, cred, model)
                body = {'contents': [{'role': 'user', 'parts': [{'text': 'ping'}]}], 'generationConfig': {'maxOutputTokens': 8}}
                req = urllib.request.Request(url, data=json.dumps(body).encode(), method='POST',
                                             headers={'Content-Type': 'application/json', **head})
                try:
                    with urllib.request.urlopen(req, timeout=30) as r:
                        r.read()
                    res = '성공'
                except urllib.error.HTTPError as e:
                    try:
                        err = json.loads(e.read().decode()).get('error') or {}
                        msg = f"{err.get('status', '')} {err.get('message', '')}".strip()
                    except Exception:
                        msg = ''
                    res = f'HTTP {e.code} {msg}'[:300]
                except Exception as e:
                    res = type(e).__name__
                out.append((model, name, res))
        return out

    def summarize(self, cid, ch_name, lines, dc_models=None):
        """디스코드 대화 한 구간 요약 (앱의 make_memory 와 같은 식)"""
        m = self.mod
        cfg, _ = self.ctx(cid)
        cfg = dc_model_cfg(cfg, dc_models)
        u = str(m.C(cfg, 'user_name'))
        lines = [x.replace('{user}', u) for x in lines]
        prompt = (f"아래는 디스코드 서버의 #{ch_name} 채널에서 여러 사람과 캐릭터가 나눈 대화의 한 구간이야. 이 구간에 있었던 일을 600자 안쪽으로 요약해 줘.\n"
                  f"- 무슨 일이 있었는지, 누가 누구인지 · 어떤 사이인지, 새로 알게 된 것, 약속 · 앞으로 있을 일(날짜 포함), 감정 · 관계의 변화 위주.\n"
                  "- 짧은 문장 목록으로, 대화에 실제로 나온 것만. 지어내지 마. 노골적인 표현은 쓰지 마.\n\n"
                  "# 대화\n" + '\n'.join(lines[-300:]))
        m.USAGE.clear()
        text, _ = m.gemini(m.models(cfg, 'light'), SUM_SP, prompt, temperature=0.3, think_level='low')
        use = list(m.USAGE)
        m.USAGE.clear()
        return m.sfw(text.strip()), use


class DcApp(App):
    """연동 사이트에서 만든 디코 전용 캐릭터들. t 앱 코드로 말하지만 설정은 사이트 것, 앱 기억 · 카톡은 없음"""

    def __init__(self, state_dir):
        super().__init__('dc', state_dir)
        self.defs = {}

    def sync(self):
        """사이트 캐릭터 파일 목록 → 바뀐 것만 받기 → self.defs"""
        st, b, _ = talk_req('dc', 'contents/' + DC_DIR)
        if st == 404:
            names = []
        elif st != 200:
            raise RuntimeError(f'dc-list-{st}')
        else:
            names = [x['name'] for x in json.loads(b) if x.get('type') == 'file' and re.fullmatch(r'd[0-9a-f]{6,16}\.json', x.get('name', ''))]
        sync_files('dc', self.root, [f'{DC_DIR}/{n}' for n in names])
        d = os.path.join(self.root, DC_DIR)
        for n in (os.listdir(d) if os.path.isdir(d) else []):      # 사이트에서 지운 것
            if n.endswith('.json') and n not in names:
                with contextlib.suppress(OSError):
                    os.remove(os.path.join(d, n))

    def load(self):
        super().load()
        defs = {}
        d = os.path.join(self.root, DC_DIR)
        for n in sorted(os.listdir(d) if os.path.isdir(d) else []):
            if not n.endswith('.json'):
                continue
            try:
                x = self.mod.load(f'{DC_DIR}/{n}', None)
                if isinstance(x, dict) and str(x.get('name') or '').strip() and not x.get('off'):
                    defs[n[:-5]] = x
            except Exception as e:
                log.warning('[사이트 캐릭터 못 읽음] %s', type(e).__name__)
        self.defs = defs

    def ids(self):
        return list(self.defs)

    def ctx(self, cid):
        m, dd = self.mod, self.defs.get(cid) or {}
        base, store = super().ctx('main')
        if hasattr(m, 'OOC'):
            m.OOC[:] = []                                # t 앱 카톡의 OOC 는 안 씀
        p = dict(base.get('prompt') or {})
        for k in ('character', 'scenario', 'user', 'style', 'examples', 'rules'):
            p[k] = str(dd.get(k) or '').strip()
        if dd.get('main'):
            p['main'] = str(dd['main']).strip()
        cfg = dict(base, ai_name=str(dd.get('name') or '캐릭터').strip()[:40], ai_real_name=str(dd.get('real') or '').strip()[:40],
                   prompt=p, lorebook=[], ai_photo='', call_voice=str(dd.get('voice') or 'Charon'), _dc=dd)
        for k in [k for k in cfg if k.startswith('world')]:
            cfg.pop(k, None)
        if dd.get('models'):
            cfg['models'] = {'light': [x for x in dd['models'] if isinstance(x, str)][:3], 'main': []}
        st = dict(store, chat=[], view=[], memory={'summary': '', 'upto': ''}, short=[])
        st.pop('feed_prof', None)
        return cfg, st

    def handle_of(self, cid, store):
        return ''

    def avatar_of(self, cfg):
        a = str((cfg.get('_dc') or {}).get('avatar') or '')
        if not a.startswith('data:image/'):
            return b''
        try:
            from PIL import Image
            im = Image.open(io.BytesIO(base64.b64decode(a.split(',', 1)[1]))).convert('RGBA')
            im.thumbnail((256, 256))
            b = io.BytesIO()
            im.save(b, 'PNG', optimize=True)
            return b.getvalue()
        except Exception as e:
            log.warning('[사이트 캐릭터 프사 못 읽음] %s', type(e).__name__)
            return b''

    def user_rows(self, cid, after):
        return [], after

    def speak(self, cid, ms, info, thread, mem_mode, extra_short, scan, dc_name='', dc_models=None, pics=(), nsfw='off', extra_rule='',
              room='', peek=False, note='', ooc=(), aff=''):
        return super().speak(cid, ms, info, thread, 'none', extra_short, scan, dc_name, dc_models, pics, nsfw, extra_rule, room, False, note, ooc, aff)


class Roster:
    """모든 앱 · 캐릭터. 5분마다 앱 저장소를 새로 받고 다시 불러옴"""

    def __init__(self, state_dir):
        self.state_dir = state_dir
        self.apps = {n: (DcApp(state_dir) if n == 'dc' else App(n, state_dir)) for n in APPS}
        self.chars = {}
        self.only = {
            't': [x.strip() for x in (os.environ.get('T_ONLY') or '').split(',') if x.strip()],
            'cotalk': [x.strip() for x in (os.environ.get('COTALK_ONLY', '코드,이동하')).split(',') if x.strip()],
        }

    def allowed(self, app, c):
        want = self.only.get(app)
        if not want:
            return True
        return any(w in (c.name, c.real) or (c.real and w in c.real.split()) for w in want)

    def refresh(self):
        """앱 저장소 새로 받기 → 모듈 다시 불러오기 → 캐릭터 목록 (실패한 앱은 예전 것 유지)"""
        code = sync_code(self.state_dir)
        for n, a in self.apps.items():
            if isinstance(a, DcApp):
                try:
                    a.sync()
                    SYNC_NOTE.pop(n, None)
                    SYNC_OK[n] = {'at': int(time.time()), 'files': len(a.defs) if hasattr(a, 'defs') else 0}
                except Exception as e:
                    SYNC_NOTE[n] = f'사이트 캐릭터 목록을 못 받음 ({str(e) if isinstance(e, RuntimeError) else type(e).__name__})'
                continue
            sync_app(n, a.root, code)
        with LOCK:
            chars = {}
            for n, a in self.apps.items():
                try:
                    a.load()
                    for cid in a.ids():
                        cfg, store = a.ctx(cid)
                        if not cfg:
                            continue
                        c = Char(a, cid, cfg, store)
                        if self.allowed(n, c):
                            chars[c.key] = c
                except SystemExit:
                    raise
                except Exception as e:
                    log.warning('[앱 못 불러옴] %s %s', n, type(e).__name__)
                    chars.update({k: v for k, v in self.chars.items() if k.startswith(n + ':')})
            self.chars = chars
        log.info('캐릭터 %d명 준비', len(self.chars))
