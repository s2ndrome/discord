"""디스코드 봇: 채널마다 정한 t · cotalk 캐릭터가 앱의 단체방 규칙 그대로 대화함.

  python -m bot.main            # VM 에서는 systemd 가 실행 (deploy/ 참고)

- 사람이 말하면 몇 초 기다렸다가(연달아 쓰는 것 기다림) 캐릭터가 답함. 이름이 불린 캐릭터는 꼭, 나머지는 확률로
- 캐릭터끼리도 받아침. 사람 말 없이 캐릭터 메시지가 GRP_BOT_MAX(8)개 쌓이면 쉼 (앱 단체방과 같음)
- 캐릭터마다 웹훅 하나 (이름 · 앱 프사로 보임)
- 로그에는 오류 종류 · 개수만. 대화 내용 · 채널 이름 · 비밀은 안 찍음
"""
import asyncio
import base64
import contextlib
import hashlib
import io
import json
import logging
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

import discord
from discord import app_commands

from . import chars, secrets_src
from .chars import LOCK, SYNC_NOTE, SYNC_OK, VOICES, Roster, app_creds, cred_info, sync_files, talk_dispatch, talk_put, tts
from .store import MEM_MODES, NSFW_MODES, Store

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
logging.getLogger('discord').setLevel(logging.WARNING)
logging.getLogger('discord.client').setLevel(logging.ERROR)      # 음성 기능 없음 경고는 안 찍음
log = logging.getLogger('bot')


class VoiceTrace(logging.Handler):
    """디스코드 음성 접속 단계 기록 (최근 12줄, 메모리에만). 못 들어갔을 때 어디서 멈췄는지 보여 주려고"""
    def __init__(self):
        super().__init__(logging.INFO)
        self.lines = []

    def emit(self, r):
        msg = r.getMessage().split('\n')[0][:160]
        if r.exc_info and r.exc_info[1] is not None:
            msg += f' ({type(r.exc_info[1]).__name__}: {str(r.exc_info[1])[:80]})'
        self.lines = (self.lines + [msg])[-12:]


VTRACE = VoiceTrace()
for _n in ('discord.voice_state', 'discord.voice_client', 'discord.gateway'):
    _lg = logging.getLogger(_n)
    _lg.setLevel(logging.INFO)
    _lg.addHandler(VTRACE)
for _h in logging.getLogger().handlers:                       # 저널에는 예전처럼 discord 경고 이상만
    _h.addFilter(lambda r: not (r.name.startswith('discord') and r.levelno < logging.WARNING))

STATE_DIR = os.environ.get('STATE_DIR') or '/var/lib/cotalk-discord'
OWNER = str(os.environ.get('OWNER_DISCORD_ID') or '').strip()
DAILY_MAX = int(os.environ.get('DAILY_MAX') or 150)          # 하루 최대 AI 호출 (답 + 기억 정리)
DEBOUNCE = float(os.environ.get('DEBOUNCE_SEC') or 6)
CHAIN_P = float(os.environ.get('CHAIN_P') or 0.6)            # 캐릭터끼리 한 번 더 받아칠 확률
CHAIN_ROUNDS = 3
SUM_AT, SUM_KEEP = 60, 20       # 기억 정리: 정리 안 된 메시지가 60개 넘으면 최근 20개 빼고 요약
EXPORT_REPO = os.environ.get('EXPORT_REPO') or 's2ndrome/discord'
EXPORT_EVERY = int(os.environ.get('EXPORT_EVERY') or 600)      # 바뀐 게 있을 때만 올림
RECENT_N, RECENT_DAYS = 40, 3       # 앱으로 넘길 최근 디스코드 대화 (요약 전 날것)
REFRESH_EVERY = 300
KST = ZoneInfo('Asia/Seoul')

intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents, allowed_mentions=discord.AllowedMentions.none())
tree = app_commands.CommandTree(client)

roster: Roster = None
store: Store = None
HOOK_OWNER = {}          # 웹훅 id → 캐릭터 key
BOT_OWNER = {}           # 캐릭터 전용 봇의 user id → 캐릭터 key
CHAR_BOTS = {}           # 캐릭터 key → 그 캐릭터 전용 봇 (discord.Client). 없으면 웹훅으로
BOT_TRIED = {}           # 캐릭터 key → 전용 봇 토큰을 마지막으로 찾아본 때
PIC_MAX, PIC_PX = 4, 1024     # 한 번에 AI 에게 보여 줄 그림 수 (사진 · 스티커 · 이모지) · 긴 변 크기
EMOJI_RE = re.compile(r'<(a?):(\w{2,32}):(\d{5,25})>')
HOOKS = {}               # (채널 id, 캐릭터 key) → Webhook
CH = {}                  # 채널 id → 진행 상태
NOTED = set()
LAST_FAIL = {}           # 앱 → (시각, 실패 이유들) 최근 것 (/사용량 에 보임)
VOICE_SRC = {}           # (캐릭터 key, 서버 id) → 소리 내 읽을 글 채널 id 들 (/음성 들어가기 한 채널 + 그 음성채팅 채팅창)
VOICE_Q = {}             # 캐릭터 key → 읽을 글 대기열
VOICE_OF = {}            # 캐릭터 key → (읽은 때, 앱 통화 목소리)
TTS_MAX = 300            # 한 메시지에서 읽는 최대 글자 수 (비용 아끼기)


def today():
    return datetime.now(KST).strftime('%Y-%m-%d')


def warn(what, e):
    log.warning('[%s] %s', what, type(e).__name__)


def locked(fn, *a):
    with LOCK:
        return fn(*a)


# ---------------------------------------------------------------- 채널 · 대화
def conf_id(ch):
    """설정이 실제로 저장된 채널 id (스레드는 따로 정한 게 없으면 부모 채널)"""
    if not store.channel(ch.id) and isinstance(ch, discord.Thread) and store.channel(ch.parent_id):
        return ch.parent_id
    return ch.id


def conf_for(ch):
    c = store.channel(ch.id)
    if not c and isinstance(ch, discord.Thread):
        c = store.channel(ch.parent_id)
    return c


def active(conf):
    return [roster.chars[k] for k in (conf or {}).get('chars') or [] if k in roster.chars]


OOC_RXS = [re.compile(r'\*\s*ooc\s*[:：]\s*(.+?)\s*\*', re.I | re.S),
           re.compile(r'[(\[（]{1,2}\s*ooc\s*[:：)）]?\s*(.+?)\s*[)\]）]{1,2}', re.I | re.S),
           re.compile(r'^\s*ooc\s*[:：)）]\s*(.+?)\s*$', re.I | re.M)]
OOC_MAX = 15


def split_ooc(text):
    """사람 말에서 OOC (대화 밖 지시: ooc: … · (ooc: …) · *OOC: …*) 를 떼어 냄 → (남은 말, [지시])"""
    out = []
    for rx in OOC_RXS:
        out += [x.strip() for x in rx.findall(text) if x.strip()]
        text = rx.sub(' ', text)
    return re.sub(r'[ \t]{2,}', ' ', text).strip(), out


OOC_TTL = {'1': '1시간', '6': '6시간', '24': '하루', '72': '3일', '168': '일주일', '0': '계속 (직접 지울 때까지)'}


def ooc_ttl():
    """OOC 가 저절로 사라지기까지 시간(시간 단위, 0 = 계속). /ooc 유지시간 으로 바꿈, 기본 하루"""
    return int(store.d.get('ooc_ttl', 24))


def ooc_end(x):
    """이 OOC 가 사라지는 시각 (0 = 계속). 예전에 넣은 것(exp 없음)은 넣은 때 + 기본 시간"""
    if 'exp' in x:
        return x['exp']
    return x.get('at', 0) + ooc_ttl() * 3600 if ooc_ttl() else 0


def ooc_prune(chid):
    """유지 시간이 지난 OOC 지우기 → 남은 목록"""
    lst = (store.d.get('ooc') or {}).get(str(chid), [])
    now = int(time.time())
    left = [x for x in lst if not ooc_end(x) or ooc_end(x) > now]
    if len(left) != len(lst):
        lst[:] = left
        store.save()
        log.info('[OOC] 시간 지나서 지움')
    return lst


def ooc_exp(hours=None):
    h = ooc_ttl() if hours is None else hours
    return int(time.time()) + h * 3600 if h else 0


def ooc_of(ch):
    return [f"({x['by']}) {x['t']}" for x in ooc_prune(ch.id)]


def entry(msg):
    """디스코드 메시지 → sb_grp_write 가 읽는 모양"""
    if msg.type not in (discord.MessageType.default, discord.MessageType.reply):
        return None
    key = HOOK_OWNER.get(msg.webhook_id) if msg.webhook_id else BOT_OWNER.get(msg.author.id)
    if not key and (msg.author.bot or msg.webhook_id):
        return None                                   # 다른 봇 · 다른 웹훅은 무시
    text, lid = (msg.clean_content or '').strip(), ''
    imgs, call = [], []
    if not key:                                       # OOC 는 대화에서 빼고 지시로만 (/ooc 보기)
        text, ooc = split_ooc(text)
        if not text and not msg.attachments and not msg.stickers:
            return None
    if not key:                                       # 사람이 쓴 서버 이모지: 그림도 따로 보여 줌
        emo = list(dict.fromkeys(EMOJI_RE.findall(text)))[:2]
        imgs += [{'kind': 'emoji', 'name': n, 'url': f"https://cdn.discordapp.com/emojis/{i}.{'gif' if a else 'png'}"} for a, n, i in emo]
    text = EMOJI_RE.sub(lambda m_: '{' + m_.group(2) + '}', text)      # 서버 이모지 <:이름:id> → {이름} (캐릭터가 쓰는 모양과 같게)
    raw = text
    if key and msg.stickers:                          # 캐릭터가 보낸 서버 스티커
        tag = f"(스티커 '{msg.stickers[0].name}' 보냄)"
        text = f'{text} {tag}' if text else tag
    if key:
        if msg.attachments and msg.attachments[0].filename.startswith('stk'):
            text, lid = '', 'stk' + str(msg.id)       # 캐릭터가 보낸 이모티콘 (실제 사진 아님)
    else:
        if msg.stickers:                             # 디스코드 스티커 = 그림 이모티콘 (이름 · 그림)
            st_ = msg.stickers[0]
            tag = f"(스티커 '{st_.name}' · 그림 이모티콘, 실제 사진 아님)"
            text = f'{text} {tag}' if text else tag
            if not raw:
                lid = 'stk' + str(msg.id)
            if st_.format != discord.StickerFormatType.lottie:
                imgs.append({'kind': 'sticker', 'name': st_.name, 'url': st_.url})
        imgs += [{'kind': 'photo', 'att': a} for a in msg.attachments
                 if (a.content_type or '').startswith('image/') and a.size < 15_000_000]
        imgs += [{'kind': media_kind(a), 'att': a} for a in msg.attachments if media_kind(a) and a.size <= MEDIA_BYTES]
        if msg.attachments and text:
            ks = {media_kind(a) or 'photo' for a in msg.attachments}
            text += ' (' + '·'.join(x for k_, x in (('photo', '사진'), ('audio', '음성'), ('video', '동영상')) if k_ in ks) + '도 보냄)'
        for em in [e for e in msg.embeds if e.title or e.description][:2]:          # 링크 미리보기 (유튜브 등): 제목 · 채널 · 썸네일
            site = (em.provider.name if em.provider and em.provider.name else '') or '링크'
            who = em.author.name if em.author and em.author.name else ''
            desc = re.sub(r'\s+', ' ', em.description or '')[:160] if site != 'YouTube' else ''
            tag = f"({'유튜브' if site == 'YouTube' else site} 링크: '{(em.title or '')[:120]}'" + (f' · {who[:40]}' if who else '') + (f' · {desc}' if desc else '') + ')'
            text, raw = f'{text} {tag}'.strip(), f'{raw} {tag}'.strip()
            th = (em.thumbnail.proxy_url or em.thumbnail.url) if em.thumbnail else ''
            if th and str(th).startswith('https://media.discordapp.net/'):
                imgs.append({'kind': 'link', 'name': (em.title or site)[:60], 'url': str(th)})
        call = [BOT_OWNER[u.id] for u in msg.mentions if u.id in BOT_OWNER]       # @캐릭터봇 멘션
        r = msg.reference.resolved if msg.reference else None
        if isinstance(r, discord.Message):                                          # 캐릭터 말에 답장 = 그 캐릭터 부름
            k = HOOK_OWNER.get(r.webhook_id) if r.webhook_id else BOT_OWNER.get(r.author.id)
            if k:
                call.append(k)
    r = msg.reference.resolved if msg.reference else None
    if isinstance(r, discord.Message):                # 누구의 어떤 말에 답장했는지
        k = HOOK_OWNER.get(r.webhook_id) if r.webhook_id else BOT_OWNER.get(r.author.id)
        rn = dname(roster.chars[k]) if k and k in roster.chars else (getattr(r.author, 'display_name', '') or r.author.name)
        q = re.sub(r'\s+', ' ', split_ooc(r.clean_content or '')[0])[:60] or '사진 · 이모티콘'
        tag = f"({rn}의 '{q}'에 답장)"
        text, raw = f'{tag} {text}'.strip(), f'{tag} {raw}'.strip()
    uid = str(msg.author.id)
    return {'id': msg.id, 'from_acc': f'c:{key}' if key else f'u:{uid}', 'text': text[:1500], 'lid': lid, 'bot': bool(key),
            'at': msg.created_at, 'name': getattr(msg.author, 'display_name', '') or msg.author.name, 'uid': uid,
            'raw': raw[:1500], 'imgs': imgs, 'call': call}


async def get_thread(ch, limit=40):
    out = []
    async for m in ch.history(limit=limit):
        e = entry(m)
        if e:
            out.append(e)
    out.reverse()
    return out


def owner_of(c):
    """이 캐릭터의 주인 (= 앱 속 {user}) 디스코드 ID. /캐릭터 주인 으로 정한 것, 없으면 봇 주인"""
    return str((store.d.get('owners') or {}).get(c.key) or OWNER)


def owned_by(uid, chars):
    """이 사람을 주인으로 둔 캐릭터 (없으면 None)"""
    return next((c for c in chars if owner_of(c) == uid), None)


def build_info(ch, chars, thread, me):
    """me = 지금 말하는 캐릭터. 그 캐릭터의 주인만 {user} 로, 다른 캐릭터의 주인은 '그 캐릭터의 사람' 으로"""
    own, ppl = {}, {}
    seen = {d['uid']: d['name'] for d in thread if d.get('uid')}
    for c in chars:
        ppl[f'c:{c.key}'] = {'dc': 'char', 'name': dname(c), 'handle': c.handle, 'ckey': c.key, 'app': c.app.name}
        if owner_of(c) != owner_of(me):                 # 다른 사람이 주인인 캐릭터
            ppl[f'c:{c.key}']['owner'] = seen.get(owner_of(c)) or '다른 사람'
    for d in thread:
        a = d['from_acc']
        if a in own or a in ppl:
            continue
        if a.startswith('c:') and a[2:] in roster.chars:          # 이 채널에서 빠진 캐릭터가 예전에 한 말
            c = roster.chars[a[2:]]
            ppl[a] = {'dc': 'char', 'name': dname(c), 'handle': c.handle, 'ckey': c.key, 'app': c.app.name}
        elif a.startswith('u:') and d['uid'] == owner_of(me):
            own[a] = {'dc': 'own', 'own': True}
        elif a.startswith('u:'):
            x = owned_by(d['uid'], [c for c in chars if c.key != me.key])
            ppl[a] = {'dc': 'human', 'name': d['name']}
            if x:
                ppl[a].update(of=dname(x), of_user=x.user_name)
    members = [k for k in ppl if k[2:] in {c.key for c in chars} or not k.startswith('c:')] + list(own)
    return {'grp': {'name': getattr(ch, 'name', '') or '채널', 'members': members}, 'own': own, 'ppl': ppl}


def dname(c):
    """디스코드에서 쓰는 이름 (/캐릭터 이름 으로 정한 것, 없으면 앱 이름)"""
    return (store.d.get('names') or {}).get(c.key) or c.name


def avatar(c):
    """디스코드 프사 (/캐릭터 프사 로 정한 것, 없으면 앱 프사) → (PNG, 해시)"""
    b = (store.d.get('avatars') or {}).get(c.key)
    if b:
        raw = base64.b64decode(b)
        return raw, hashlib.sha1(raw).hexdigest()[:12]
    return c.avatar, c.avatar_hash


def talk(c):
    """말 수: 안 불렸을 때 답할 확률 (/캐릭터 말수, 기본 55%)"""
    return int((store.d.get('talk') or {}).get(c.key, 55)) / 100


def dc_models(c):
    """디스코드에서만 쓸 모델 목록 (없으면 None = 앱 설정 그대로)"""
    return (store.d.get('dc_models') or {}).get(c.key) or None


def chan_mem(ch):
    return store.d['mem'].setdefault(str(ch.id), {'list': [], 'upto': 0})


def extra_short(ch):
    return [{'from': i['from'], 'upto': i['upto'], 'summary': f"(디스코드 #{i.get('ch') or ''} 채널에서) {i['summary']}"}
            for i in chan_mem(ch)['list']]


# ---------------------------------------------------------------- 웹훅 (캐릭터마다 이름 · 프사)
def hook_name(c):
    n = re.sub(r'(?i)discord|clyde', '', dname(c)).strip()
    return (n or '캐릭터')[:80]


async def hook_for(ch, c):
    parent = ch.parent if isinstance(ch, discord.Thread) else ch
    k = (parent.id, c.key)
    saved = store.d['hooks'].setdefault(str(parent.id), {})
    info = saved.get(c.key) or {}
    wh = HOOKS.get(k)
    if wh is None and info.get('id'):
        try:
            wh = await client.fetch_webhook(int(info['id']))
        except (discord.NotFound, discord.Forbidden):
            wh = None
    if wh is None:
        wh = await parent.create_webhook(name=hook_name(c), avatar=avatar(c)[0] or None, reason='캐릭터 대화')
    elif info.get('av') != avatar(c)[1] or info.get('name') != dname(c):
        try:
            await wh.edit(name=hook_name(c), avatar=avatar(c)[0] or None)
        except discord.HTTPException as e:
            warn('웹훅 프사 못 바꿈', e)
    HOOKS[k] = wh
    HOOK_OWNER[wh.id] = c.key
    if saved.get(c.key) != {'id': wh.id, 'av': avatar(c)[1], 'name': dname(c)}:
        saved[c.key] = {'id': wh.id, 'av': avatar(c)[1], 'name': dname(c)}
        store.save()
    return wh


def bot_chan(ch, c):
    """캐릭터 전용 봇이 이 서버에 있으면 그 봇으로 보낼 채널, 없으면 None (→ 웹훅)"""
    cb = CHAR_BOTS.get(c.key)
    if not cb or not cb.is_ready() or not ch.guild or not cb.get_guild(ch.guild.id):
        return None
    return cb.get_partial_messageable(ch.id, guild_id=ch.guild.id, type=ch.type)


@contextlib.asynccontextmanager
async def typing(ch, c):
    """'○○ 님이 입력하고 있어요': 전용 봇이 있으면 그 캐릭터 이름으로"""
    cm = (bot_chan(ch, c) or ch).typing()
    try:
        await cm.__aenter__()
    except discord.HTTPException:
        cm = None
    try:
        yield
    finally:
        if cm:
            with contextlib.suppress(Exception):
                await cm.__aexit__(None, None, None)


def fill_emoji(ch, text):
    """{이름} → 이 서버의 이모지 (없는 이름이면 빼기)"""
    ems = {e.name.lower(): e for e in getattr(getattr(ch, 'guild', None), 'emojis', ()) if e.available}

    def one(m_):
        e = ems.get(m_.group(1).lower())
        return str(e) if e else ''
    return re.sub(r'\s{2,}', ' ', re.sub(r'\{(\w{2,32})\}', one, text)).strip()


def react_client(ch, c):
    """이모지 반응을 남길 봇: 캐릭터 전용 봇, 아니면 메인 봇이 그 캐릭터일 때만 (웹훅은 반응을 못 남김)"""
    if not getattr(ch, 'guild', None):
        return None
    cb = CHAR_BOTS.get(c.key)
    if cb and cb.is_ready() and cb.get_guild(ch.guild.id):
        return cb
    if store.d.get('main_char') == c.key and client.is_ready():
        return client
    return None


def react_emoji(ch, v):
    """[반응=…] 값 → 디스코드에 넣을 이모지 (유니코드 이모지 하나, 또는 {서버이모지})"""
    v = v.strip()
    m_ = re.fullmatch(r'\{?:?(\w{2,32}):?\}?', v)
    if m_:
        for e in getattr(ch.guild, 'emojis', ()):
            if e.available and e.name.lower() == m_.group(1).lower():
                return e
        return None
    if len(v) > 8 or re.search(r'[\w\s]', v):
        return None
    return v


async def react(ch, c, thread, v):
    cl = react_client(ch, c)
    e = react_emoji(ch, v) if cl else None
    d = next((x for x in reversed(thread) if x.get('from_acc') != f'c:{c.key}'), None)
    if not e or not d:
        return
    try:
        await cl.get_partial_messageable(ch.id, guild_id=ch.guild.id, type=ch.type).get_partial_message(d['id']).add_reaction(e)
    except Exception as ex:                          # 반응 실패는 말하기에 영향 없게
        warn('반응 못 남김', ex)


def find_sticker(ch, name):
    sts = [x for x in getattr(getattr(ch, 'guild', None), 'stickers', ()) if x.available]
    n = name.strip().lower()
    return (next((x for x in sts if x.name.lower() == n), None) or next((x for x in sts if n in x.name.lower() or x.name.lower() in n), None))


def room_rule(conf):
    """/수위지침 으로 이 방에 직접 써 넣은 지침 (방의 캐릭터 전부에게)"""
    t = str((conf or {}).get('nsfw_text') or '').strip()
    return ('\n\n# 이 방의 수위 지침 (방 주인이 직접 정함. 이 방에서는 이 지침을 따라)\n' + t) if t else ''


MD_LEVELS = {0: '안 씀', 1: '아주 가끔', 2: '가끔 (기본)', 3: '자주'}
MD_KEEP = {0: 0.0, 1: 0.35, 2: 0.75, 3: 1.0}           # 꾸민 메시지를 그대로 둘 확률 (나머지는 꾸밈만 떼고 보냄)
MD_HOW = {1: '정말 감정이 클 때만 아주 드물게 (열 번 중 한 번도 안 되게)', 2: '소리 지르거나 강조할 때, 작게 중얼거릴 때처럼 어울릴 때만 가끔. 모든 메시지에 쓰지는 마',
          3: '캐릭터 말투의 일부처럼 자주 써도 돼 (그래도 매 메시지는 아니게)'}
MD_RX = re.compile(r'^\s*(?:#{1,3}|-#)\s+')


def md_level(c):
    return int((store.d.get('md') or {}).get(c.key, 2))


def md_rule(c):
    lv = md_level(c)
    if not lv:
        return '\n- 디스코드 글씨 꾸미기(# 큰 글씨, -# 작은 글씨, **굵게**, ~~취소선~~, ||스포일러||)는 쓰지 마. 평범한 글로만.'
    return ('\n- 디스코드 글씨 꾸미기를 쓸 수 있어 (메시지 한 줄 맨 앞에):'
            ' "# 글" 아주 큰 글씨, "## 글" 큰 글씨, "### 글" 조금 큰 글씨, "-# 글" 작고 흐린 글씨 (속삭임 · 혼잣말 · 덧붙이는 말).'
            ' 문장 안에서는 **굵게**, ~~취소선~~, ||스포일러|| 도 돼. 얼마나: ' + MD_HOW[lv] + '.'
            ' 행동 묘사용 *별표* 는 여전히 쓰지 마.')


def md_fit(c, v):
    """설정보다 자주 꾸미면 꾸밈만 떼고 보냄 (안 씀이면 늘 뗌)"""
    if not (MD_RX.match(v) or re.search(r'\*\*|~~|\|\|', v)):
        return v
    if random.random() < MD_KEEP[md_level(c)]:
        return v
    v = MD_RX.sub('', v)
    return re.sub(r'\*\*(.+?)\*\*|~~(.+?)~~|\|\|(.+?)\|\|', lambda m: m.group(1) or m.group(2) or m.group(3) or '', v).strip()


def server_rule(ch, c):
    """글씨 꾸미기 · 이 서버 이모지 · 스티커를 쓰는 법 (말하는 차례마다 프롬프트 끝에 붙임)"""
    g = getattr(ch, 'guild', None)
    if not g:
        return md_rule(c)
    ems = [e.name for e in g.emojis if e.available][:60]
    sts = [x for x in g.stickers if x.available][:30] if bot_chan(ch, c) else []      # 스티커는 봇으로 말할 때만 (웹훅은 못 보냄)
    out = md_rule(c)
    if ems:
        out += ("\n- 이 디스코드 서버의 이모지를 쓸 수 있어: 문장 안에 {이름} 처럼 중괄호로 써 (예: 진짜 웃기다 {" + ems[0] + "}). "
                f"쓸 수 있는 이름은 이것뿐: {', '.join(ems)}. 가끔, 어울릴 때만. 대화 속 {{이름}} 도 서버 이모지야.")
    out += ("\n- 대화 속 (○○의 '…'에 답장) 은 누가 그 말에 답장했다는 뜻이야. 너한테 답장한 거면 그 말에 이어서 대답해."
            "\n- 드물게, 사람(캐릭터 말고)의 좀 전 말을 집어서 대답할 때만 첫 메시지 맨 앞에 [답장=그 사람 디스코드 이름 그대로] 를 붙여. "
            "보통은 쓰지 마 (바로 위 말에 대답하거나 그냥 이어서 말할 때, 다른 캐릭터한테 말할 때는 절대 안 씀).")
    if store.d.get('looks_user'):
        out += "\n- (사진: …) 에 사람이 나오면 설명에 그 사람 이름을 디스코드 이름 그대로 써 (외형은 따로 맞춰서 그려 줌)."
    if react_client(ch, c):
        out += ("\n- 메시지에 이모지 반응을 남길 수 있어: 아무 줄에 [반응=😂] 처럼 써 (이모지 하나" + (", 서버 이모지는 [반응={" + ems[0] + "}]" if ems else '') +
                "). 가장 최근에 남이 한 말에 달려. 사람들한테 안 보이는 표시야. 가끔, 말 대신 반응만 해도 돼 (그땐 그 줄만 써).")
    if sts:
        names = ', '.join(x.name + (f'({x.emoji})' if getattr(x, 'emoji', '') else '') for x in sts)
        out += ("\n- 이 서버의 스티커를 보낼 수 있어: 메시지 한 줄을 통째로 [서버스티커=이름] 으로 써 (다른 글과 섞지 말고). "
                f"쓸 수 있는 이름: {names}. 아주 가끔, 정말 어울릴 때만.")
    return out


async def send(ch, c, kind, v, ref=None):
    if kind == 'text':
        v = fill_emoji(ch, md_fit(c, v))
        if not v:
            return
    bc = bot_chan(ch, c)
    if kind == 'dsticker':                           # 서버 스티커: 봇으로만 보낼 수 있음 (웹훅은 안 됨 → 건너뜀)
        st_ = find_sticker(ch, v)
        if bc and st_:
            await bc.send(stickers=[st_])
        return
    if bc:
        file = discord.File(io.BytesIO(v), filename='stk.png' if kind == 'sticker' else 'photo.jpg') if kind != 'text' else None
        try:
            rk = {'reference': discord.MessageReference(message_id=ref['id'], channel_id=ch.id, fail_if_not_exists=False), 'mention_author': False} if ref else {}
            await bc.send(content=v if kind == 'text' else None, file=file, allowed_mentions=discord.AllowedMentions.none(), **rk)
            if kind == 'text':
                read_aloud(ch, c, v)
            return
        except (discord.Forbidden, discord.NotFound) as e:
            warn('전용 봇으로 못 보냄 → 웹훅으로', e)
    if kind == 'text' and getattr(ch, 'guild', None) and VOICE_SRC.get((c.key, ch.guild.id)):
        vstat(c, '웹훅으로보내서_안읽음' if not bc else '봇으로못보내서_안읽음')
    wh = await hook_for(ch, c)
    kw = {'username': hook_name(c), 'wait': True, 'allowed_mentions': discord.AllowedMentions.none()}
    if isinstance(ch, discord.Thread):
        kw['thread'] = ch
    if kind == 'text':
        if ref:                                      # 웹훅은 진짜 답장을 못 해서 인용으로
            q = re.sub(r'\s+', ' ', ref.get('raw') or ref.get('text') or '')[:50]
            v = f"> {ref['name'][:20]}: {q}\n{v}"[:2000]
        await wh.send(content=v, **kw)
    elif kind == 'sticker':
        await wh.send(file=discord.File(io.BytesIO(v), filename='stk.png'), **kw)
    elif kind == 'photo':
        await wh.send(file=discord.File(io.BytesIO(v), filename='photo.jpg'), **kw)


# ---------------------------------------------------------------- 말하기
def over_cap():
    if store.used_today(today()) < DAILY_MAX:
        return False
    if today() not in NOTED:
        NOTED.add(today())
        log.warning('[오늘 AI 호출 한도 %d번 다 씀] 내일 다시', DAILY_MAX)
    return True


MEDIA_BYTES, MEDIA_MAX = 12_000_000, 2          # 음성 · 동영상: 한 파일 12MB 까지, 한 번에 2개까지 (Gemini 에 직접 보여 줌)
MEDIA_OK = {'audio/ogg', 'audio/mpeg', 'audio/mp3', 'audio/wav', 'audio/x-wav', 'audio/aac', 'audio/flac', 'audio/mp4', 'audio/x-m4a', 'audio/webm',
            'video/mp4', 'video/quicktime', 'video/webm', 'video/mpeg', 'video/3gpp', 'video/x-msvideo'}


def media_kind(a):
    t = (a.content_type or '').split(';')[0].strip().lower()
    if not t and a.filename.lower().endswith('.ogg'):
        t = 'audio/ogg'
    return ('audio' if t.startswith('audio/') else 'video') if t in MEDIA_OK else ''


def media_mime(a):
    t = (a.content_type or '').split(';')[0].strip().lower() or 'audio/ogg'
    return {'audio/x-m4a': 'audio/mp4', 'audio/x-wav': 'audio/wav', 'audio/mpeg': 'audio/mp3', 'video/x-msvideo': 'video/avi'}.get(t, t)


def jpeg(raw):
    from PIL import Image
    im = Image.open(io.BytesIO(raw))
    im.seek(0)                                       # 움짤이면 첫 장만
    im = im.convert('RGB')
    im.thumbnail((PIC_PX, PIC_PX))
    b = io.BytesIO()
    im.save(b, 'JPEG', quality=85)
    return base64.b64encode(b.getvalue()).decode()


async def pics_for(thread, c):
    """이 캐릭터가 마지막으로 말한 뒤 사람이 올린 사진 (최근 PIC_MAX장) → AI 에게 직접 보여 줌.
    대화 줄에는 '(사진 N번 · 첨부)' 로 표시. 사진은 메모리에서만 쓰고 저장 안 함"""
    k = len(thread)
    while k and thread[k - 1]['from_acc'] != f'c:{c.key}':
        k -= 1
    recent = [(d, a) for d in thread[max(k, len(thread) - 24):] for a in d.get('imgs') or []]
    want = ([x for x in recent if x[1]['kind'] not in ('audio', 'video')][-PIC_MAX:] +
            [x for x in recent if x[1]['kind'] in ('audio', 'video')][-MEDIA_MAX:])
    pics, label, nm = [], {}, 0
    for d, a in want:
        if a['kind'] in ('audio', 'video'):
            try:
                raw = await a['att'].read()
            except Exception as e:
                warn('음성 · 동영상 못 받음', e)
                continue
            pics.append((media_mime(a['att']), base64.b64encode(raw).decode()))
            nm += 1
            label.setdefault(id(d), []).append(f"{'음성' if a['kind'] == 'audio' else '동영상'} 파일 {nm}번")
            continue
        try:
            raw = await a['att'].read() if a['kind'] == 'photo' else await asyncio.to_thread(fetch_img, a['url'])
            pics.append(('image/jpeg', await asyncio.to_thread(jpeg, raw)))
        except Exception as e:
            warn('그림 못 받음', e)
            continue
        n = len(pics) - nm
        label.setdefault(id(d), []).append(f'사진 {n}번' if a['kind'] == 'photo' else
                                           f"스티커 '{a['name']}' = 그림 {n}번 (실제 사진 아님)" if a['kind'] == 'sticker' else
                                           f"링크 '{a['name']}' 썸네일 = 그림 {n}번" if a['kind'] == 'link' else
                                           '{' + a['name'] + '}' + f" 이모지 = 그림 {n}번 (실제 사진 아님)")
    for d in thread:
        if id(d) in label:
            d['text'] = f"({', '.join(label[id(d)])} · 첨부)" + (' ' + d['raw'] if d.get('raw') else '')
    return pics


def fetch_img(url):
    if not url.startswith(('https://cdn.discordapp.com/', 'https://media.discordapp.net/')):
        raise ValueError('url')
    req = urllib.request.Request(url, headers={'User-Agent': 'discord-bot'})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read(8_000_000)


async def nsfw_of(ch, conf, c=None):
    """수위 옵션: 캐릭터마다 정한 것 (/캐릭터 수위) → 없으면 이 채널 것 (/수위)"""
    own = (store.d.get('nsfw_char') or {}).get(c.key) if c else None
    return own or (conf or {}).get('nsfw') or 'off'


async def speak(ch, conf, c, peek=False, note=''):
    """캐릭터 c 가 한 차례 말함 → 보낸 메시지 수. peek: 앱 카톡을 방금 확인함, note: 이번 차례 상황"""
    if over_cap():
        return 0
    thread = await get_thread(ch)
    chars = active(conf)
    info = build_info(ch, chars, thread, c)
    scan = [d['text'] for d in thread[-8:] if d['text']]
    nsfw = await nsfw_of(ch, conf, c)
    try:
        async with typing(ch, c):
            pics = await pics_for(thread, c)
            out, use = await asyncio.to_thread(locked, c.app.speak, c.cid, f'c:{c.key}', info, thread,
                                               conf.get('mem') or 'summary', extra_short(ch), scan,
                                               (store.d.get('names') or {}).get(c.key, ''), dc_models(c), pics, nsfw,
                                               server_rule(ch, c), '' if (store.d.get('nsfw_char') or {}).get(c.key) == 'off' else room_rule(conf),
                                               peek, note, ooc_of(ch), aff_text(c, thread))
    except Exception as e:
        warn(f'{c.app.name} 답 못 씀', e)
        tb = e.__traceback__
        while tb and tb.tb_next:
            tb = tb.tb_next
        where = f"{os.path.basename(tb.tb_frame.f_code.co_filename)}:{tb.tb_lineno}" if tb else ''
        LAST_FAIL[c.app.name] = (datetime.now(KST).strftime('%m-%d %H:%M'), f'{type(e).__name__} {where}')    # 오류 종류 · 코드 위치만
        return 0
    store.add_usage(today(), use)
    if not out:                                      # AI 실패 (키 · 권한 · 모델) 또는 빈 답 → 로그에 앱 이름 · 실패 수만
        why = sorted({(f"{x['model']}: " if x.get('model') else '') + str(x.get('fail'))[:80] for x in use if isinstance(x, dict) and x.get('fail')})   # 모델 이름 + 실패 종류
        log.warning('[%s 답 없음] 실패 %s', c.app.name, ', '.join(why) or '이유 모름 (빈 답이거나 키 · 권한 문제)')
        LAST_FAIL[c.app.name] = (datetime.now(KST).strftime('%m-%d %H:%M'), ', '.join(why) or '이유 모름 (빈 답)')
    for name, delta in [v for k, v in out if k == 'aff']:      # 무례하게 군 사람 호감도 깎기 (짝 없는 캐릭터만)
        d = next((x for x in reversed(thread) if not x['bot'] and (x['name'] == name or name in x['name'] or x['name'] in name)), None)
        if d and aff_on(c):
            aff_add(c, d['uid'], d['name'], delta)
            RUDE.setdefault(c.key, set()).add(d['uid'])
            log.info('[호감도] %s %d', c.key, delta)
    for v in [v for k, v in out if k == 'react']:
        await react(ch, c, thread, v)
    ref = None
    for name in [v for k, v in out if k == 'reply']:  # 답장: 이름이 딱 맞는 사람(캐릭터 말고)의 최근 말. 못 찾거나 바로 위 말이면 그냥 보냄
        nm = re.sub(r'\s+', '', name).lower()
        ppl = [x for x in thread[-15:] if not x['bot']]
        ref = next((x for x in reversed(ppl) if nm and re.sub(r'\s+', '', x['name']).lower() == nm), None)
        if ref is thread[-1] or (ref and ref['uid'] == thread[-1].get('uid')):
            ref = None
        log.info('[답장] %s', '함' if ref else '안 함')
    out = [x for x in out if x[0] not in ('aff', 'react', 'reply')]
    n = 0
    for i, (kind, v) in enumerate(out):
        if i:
            wait = min(0.8 + (len(v) / 12 if kind == 'text' else 1.5), 6) * random.uniform(0.7, 1.2)
            async with typing(ch, c):
                await asyncio.sleep(wait)
        try:
            await send(ch, c, kind, v, ref if n == 0 and kind == 'text' else None)
            n += 1
            store.d.setdefault('last_ch', {})[c.key] = ch.id       # 앱에서 "디코에 말해" 하면 여기로
        except discord.HTTPException as e:
            warn('못 보냄', e)
            break
    return n


async def round_(ch, st):
    conf = conf_for(ch)
    chars = active(conf)
    if not chars:
        return
    thread = await get_thread(ch)
    tail, calls, tail_m = [], set(), []
    for d in reversed(thread):                       # 마지막 캐릭터 말 뒤로 사람이 한 말
        if d['bot']:
            break
        tail.append(d['text'])
        calls.update(d.get('call') or [])
        tail_m.append(d)
    if not tail:
        return
    txt = ' '.join(tail)
    called = [c for c in chars if c.key in calls or c.called(txt, dname(c))]
    who_ = [c for c in (called or (chars if len(chars) == 1 else [])) if c.app.name != 'dc']      # "카톡 봐 / 보내" 를 들을 캐릭터 (사이트 캐릭터는 카톡 없음)
    see = who_ if KT_SEE.search(txt) else []
    kt_send = who_ if KT_SEND.search(txt) else []
    for c in see:                                    # 앱 카톡 최신으로 받기 (그 캐릭터 카톡 파일만)
        with contextlib.suppress(Exception):
            await asyncio.to_thread(sync_files, c.app.name, c.app.root, [chat_path(c)])
    resp = called or kt_send or see or [c for c in chars if random.random() < talk(c)] or [random.choices(chars, [talk(c) + 0.05 for c in chars])[0]]
    random.shuffle(resp)
    for i, c in enumerate(resp):
        if st['dirty']:
            return
        if i:
            await asyncio.sleep(random.uniform(1.5, 4))
        nt = []
        if c in see:
            nt.append('방금 디스코드에서 카톡(앱)을 확인해 보라는 말을 듣고 휴대폰으로 카톡을 열어 봤어. 위 기억의 "앱 카톡에서 최근 나눈 대화" 가 방금 본 카톡이야. 본 내용에 맞게 반응해 (없는 내용은 지어내지 말고).')
        if c in kt_send:
            nt.append('방금 디스코드에서 카톡을 보내 달라는 말을 들었어. 카톡은 따로 바로 보낼 거니까 여기선 짧게 반응만 해 (예: 보낼게, 보냈어 같은 식으로 캐릭터 말투대로).')
        sent_n = await speak(ch, conf, c, peek=c in see, note='\n'.join(nt))
        if sent_n and aff_on(c):                     # 호감도: 이 캐릭터한테 말을 건 사람 +2, 같이 얘기한 사람 +1
            rude = RUDE.pop(c.key, set())
            for d in tail_m:
                if d['uid'] in rude:
                    continue
                aff_gain(c, d['uid'], d['name'], 2 if (c.key in (d.get('call') or []) or c.called(d['text'], dname(c))) else 1)
        if c in kt_send:
            asyncio.create_task(kakao_send(ch, c, tail))
    bot_max = int(getattr(chars[0].app.mod, 'GRP_BOT_MAX', 8) or 8)
    for _ in range(CHAIN_ROUNDS):                    # 캐릭터끼리 받아치기
        if len(chars) < 2 or st['dirty'] or random.random() > CHAIN_P:
            break
        thread = await get_thread(ch)
        n_bot = 0
        for d in reversed(thread):
            if not d['bot']:
                break
            n_bot += 1
        if n_bot >= bot_max:
            break
        last = thread[-1]['from_acc'] if thread else ''
        pool = [c for c in chars if f'c:{c.key}' != last]
        if not pool:
            break
        await asyncio.sleep(random.uniform(2, 6))
        await speak(ch, conf, random.choices(pool, [talk(c) + 0.05 for c in pool])[0])
    await keep_recent(ch, chars)
    await summarize(ch, chars)


# ---------------------------------------------------------------- 호감도 (짝 없는 캐릭터만, 디스코드 사람마다)
AFF_DAY_MAX, AFF_MAX = 20, 100
RUDE = {}            # 캐릭터 → 이번 차례에 무례해서 깎인 사람 (그 차례엔 +1 · +2 안 줌)
AFF_LV = [(0, '처음 봄', '아직 낯설어. 조심스럽고 예의 있게, 거리를 두고 대해.'),
          (10, '아는 사이', '얼굴은 아는 사이. 가볍게 말은 하지만 아직 깊은 얘기는 안 해.'),
          (30, '친구', '편한 친구. 농담도 하고 반갑게 대해.'),
          (50, '친한 친구', '많이 친해. 먼저 말 걸고 챙겨 주고, 속얘기도 조금 해.'),
          (70, '설렘', '은근히 신경 쓰이고 설레. 티 안 내려 하지만 자꾸 챙기고 다른 사람과 다르게 대해.'),
          (90, '좋아함', '좋아하는 마음이 커. 숨기기 어려울 만큼 다정하고 특별하게 대해.')]


def partner_of(c):
    """이 캐릭터의 짝 (있으면 호감도 안 쌓임). /캐릭터 짝 으로 정한 것 → 사이트 설정 → 앱 캐릭터는 기본으로 주인이 짝"""
    ov = (store.d.get('partner') or {}).get(c.key)
    if ov is not None:
        return ov
    if c.app.name == 'dc':
        return str((getattr(c.app, 'defs', {}).get(c.cid) or {}).get('partner') or '').strip()
    return '주인'


def aff_on(c):
    return not partner_of(c)


def aff_get(c, uid):
    return (store.d.get('aff') or {}).get(c.key, {}).get(str(uid)) or {'p': 0, 'day': '', 'got': 0}


def aff_gain(c, uid, name, pts):
    d = store.d.setdefault('aff', {}).setdefault(c.key, {})
    x = d.setdefault(str(uid), {'p': 0, 'day': '', 'got': 0})
    if x['day'] != today():
        x['day'], x['got'] = today(), 0
    add = max(0, min(pts, AFF_DAY_MAX - x['got'], AFF_MAX - x['p']))
    x['p'] += add
    x['got'] += add
    x['name'] = str(name or '')[:32]
    if add:
        store.save()


def aff_add(c, uid, name, delta):
    """호감도 깎기 (무례): 하루 한도와 상관없이, 0 아래로는 안 감"""
    x = store.d.setdefault('aff', {}).setdefault(c.key, {}).setdefault(str(uid), {'p': 0, 'day': '', 'got': 0})
    x['p'] = max(0, min(AFF_MAX, x['p'] + delta))
    x['name'] = str(name or '')[:32]
    x['minus'] = x.get('minus', 0) - delta
    store.save()


def aff_lv(p):
    return [x for x in AFF_LV if p >= x[0]][-1]


def aff_text(c, thread):
    """지금 대화에 있는 사람들 → 호감도 태도 (프롬프트용)"""
    if not aff_on(c):
        return ''
    seen, out = set(), []
    for d in reversed(thread):
        if d['bot'] or d['uid'] in seen:
            continue
        seen.add(d['uid'])
        _, lab, how = aff_lv(aff_get(c, d['uid'])['p'])
        out.append(f"- {d['name']}: {lab}. {how}")
    return '\n'.join(out[:8])


KT_SEE = re.compile(r'(카톡|카카오톡|톡방)\s*(?:을|를|좀|한\s*번|다시|방금|지금)*\s*(?:봐|봤|확인|체크|읽)')
KT_SEND = re.compile(r'(카톡|카카오톡)\s*(?:을|를|좀|으로|한\s*번|하나|나한테|한테|에)*\s*(?:보내|해|남겨|날려|줘|걸어)')
DC_SAY = re.compile(r'(디코|디스코드)\S{0,3}\s*(?:에|에서|방|채널)?\s*(?:좀|가서|들어가서|한\s*번|와서)*\s*(?:말|얘기|보내|올려|남겨|인사|가봐|가 봐|가서|와|들어가)')


def chat_path(c):
    return 'data/chat.json' if c.cid == 'main' else f'data/chars/{c.cid}/chat.json'


async def kakao_send(ch, c, tail):
    """디스코드에서 \"카톡 보내\" → 디스코드 기억을 앱 서버에 먼저 넣고, 앱에 \"카톡 먼저 보내기\" 실행 요청"""
    try:
        await asyncio.to_thread(talk_export_once)
        hint = f"디스코드 #{getattr(ch, 'name', '')} 에서 누군가 '{' / '.join(tail[-3:])[:300]}' 라고 하면서 카톡 보내 달라고 했어"
        q = await asyncio.to_thread(locked, c.app.mod.seal, json.dumps({'mode': 'dcnudge', 'hint': hint, 'c': c.cid}, ensure_ascii=False).encode())   # LOCK 을 기다리는 동안 봇 전체가 멈추지 않게
        ok, st_ = await asyncio.to_thread(talk_dispatch, c.app.name, q)
        if not ok:
            log.warning('[카톡 보내기 요청 실패] %s HTTP %s', c.app.name, st_)
            LAST_FAIL[f'{c.app.name} 카톡 보내기'] = (datetime.now(KST).strftime('%m-%d %H:%M'), f'talk 서버 HTTP {st_}')
    except Exception as e:
        warn('카톡 보내기 요청 실패', e)


def talk_export_once():
    """디스코드 기억 → talk 서버의 그 캐릭터 data/(chars/<id>/)discord.json (앱이 다음 실행 때 바로 읽음). 바뀐 것만"""
    sent = store.d.setdefault('talk_sent', {})
    n = 0
    for key in set(store.d['export']) | set(store.d.get('recent') or {}):
        c = roster.chars.get(key)
        if c and c.app.name == 'dc':                     # 사이트 캐릭터는 카톡 앱이 없음
            continue
        items, recent = store.d['export'].get(key) or [], recent_for(key)
        h = hashlib.sha1(json.dumps([items, recent], ensure_ascii=False).encode()).hexdigest()
        if not c or not (items or recent) or sent.get(key) == h:
            continue
        with LOCK:
            body = c.app.seal({'list': items, 'recent': recent, 'updated_at': datetime.now(KST).isoformat(timespec='seconds')})
        p = 'data/discord.json' if c.cid == 'main' else f'data/chars/{c.cid}/discord.json'
        if talk_put(c.app.name, p, body):
            sent[key] = h
            n += 1
            TALK_PUT_N[0] += 1
        else:
            TALK_PUT_N[1] += 1
    if n:
        store.save()


async def talk_export_loop():
    """30초마다: 디스코드 기억이 바뀌었으면 talk 서버에 (앱에서 \"디코 봤어?\" 하면 거의 바로 앎)"""
    while True:
        await asyncio.sleep(30)
        try:
            await asyncio.to_thread(talk_export_once)
        except Exception as e:
            warn('디스코드 기억을 talk 서버에 못 넣음', e)
        try:
            await asyncio.to_thread(dc_status_once)
        except Exception as e:
            warn('사이트 캐릭터 상태 못 올림', e)


LAG = {'max': 0.0, 'n': 0}     # 봇이 멈칫한 정도 (초). 3초 넘으면 디스코드 명령이 '응답하지 않았어요' 가 됨


async def lag_watch():
    """1초마다 깨어나서 늦게 깨어난 만큼 = 봇 전체가 멈춰 있던 시간. 2초 넘게 멈추면 로그 · 상태 파일에"""
    loop = asyncio.get_running_loop()
    while True:
        t = loop.time()
        await asyncio.sleep(1)
        d = loop.time() - t - 1
        if d > 2:
            LAG['n'] += 1
            LAG['max'] = max(LAG['max'], round(d, 1))
            log.warning('[봇 멈칫] %.1f초', d)


def dc_status_once():
    """연동 사이트에 보여 줄 것: 사이트 캐릭터마다 전용 봇이 붙었는지 · 쓰는 채널 수 (대화 내용 없음) → t 앱 data/discord/bots.json"""
    a = roster.apps.get('dc')
    if not a or not a.mod:
        return
    chans = {}
    for cid_, conf in (store.d.get('channels') or {}).items():
        for k in (conf or {}).get('chars') or []:
            chans[k] = chans.get(k, 0) + 1
    out = {}
    for cid in getattr(a, 'defs', {}):
        key = f'dc:{cid}'
        cb = CHAR_BOTS.get(key)
        own = bool(cb and cb is not client and cb.is_ready())
        out[cid] = {'bot': own, 'bot_name': str(cb.user) if own and cb.user else '', 'channels': chans.get(key, 0),
                    'guilds': len(cb.guilds) if own else 0, 'bot_id': str(cb.user.id) if own and cb.user else '',
                    'ai': app_creds('dc', f'dc-{cid}').get('who', 'app'), 'ai_secret': f'gemini-key-dc-{cid}',
                    'secret': f'discord-token-dc-{cid}', 'invite': f'https://discord.com/oauth2/authorize?client_id={cb.user.id}&scope=bot&permissions=70632560'
                    if own and cb.user else ''}
    out = {'chars': out, 'bot_sa': f'talk-discord-bot@{secrets_src.project()}.iam.gserviceaccount.com', 'project': secrets_src.project()}
    h = hashlib.sha1(json.dumps(out, sort_keys=True).encode()).hexdigest()
    if store.d.get('dc_status_sent') == h:
        return
    with LOCK:
        body = a.seal(dict(out, at=datetime.now(KST).isoformat(timespec='seconds')))
    if talk_put('dc', 'data/discord/bots.json', body):
        store.d['dc_status_sent'] = h
        store.save()


async def app_watch_loop():
    """40초마다: 앱 카톡에서 \"디코에 말해 / 디스코드 가서 …\" 같은 말이 오면, 그 캐릭터가 마지막으로 말한 디스코드 채널에 와서 말함"""
    seen = store.d.setdefault('app_seen', {})
    while True:
        await asyncio.sleep(40)
        for a in list(roster.apps.values()):
            if a.name == 'dc':
                continue
            cs = [x for x in roster.chars.values() if x.app is a]
            try:                                         # 캐릭터 카톡 파일만 (바뀐 것만, 보통 0개)
                if not cs or not await asyncio.to_thread(sync_files, a.name, a.root, [chat_path(x) for x in cs]):
                    if all(seen.get(x.key) for x in cs):
                        continue
            except Exception as e:
                warn('앱 카톡 못 받음', e)
                continue
            for c in cs:
                try:
                    rows, last = await asyncio.to_thread(locked, c.app.user_rows, c.cid, seen.get(c.key) or '~')
                except (SystemExit, Exception) as e:
                    warn('앱 카톡 못 읽음', e)
                    continue
                if not seen.get(c.key):                  # 처음엔 지금까지 것은 건너뜀
                    seen[c.key] = last
                    store.save()
                    continue
                if last <= seen[c.key]:
                    continue
                seen[c.key] = last
                store.save()
                want = [t for at, t in rows if DC_SAY.search(t)]
                if want:
                    asyncio.create_task(dc_from_app(c, want[-1]))


async def dc_from_app(c, text):
    """앱 카톡에서 디스코드로 가 달라고 함 → 그 캐릭터가 마지막으로 말한 채널에서 한 차례 말함"""
    cid = (store.d.get('last_ch') or {}).get(c.key)
    ch = client.get_channel(int(cid)) if cid else None
    if not ch:
        log.info('[앱 → 디스코드] %s: 말할 채널을 모름 (디스코드에서 한 번 말한 뒤부터 됨)', c.app.name)
        return
    conf = conf_for(ch)
    if c not in active(conf):
        return
    note = (f"방금 {c.user_name}이(가) 카톡(앱)으로 '{text[:300]}' 라고 했어. 그래서 지금 이 디스코드 채널에 와서 말하는 거야. "
            '카톡에서 부탁받은 대로 자연스럽게 말해.')
    await speak(ch, conf, c, peek=True, note=note)
    await keep_recent(ch, active(conf))


def who_for(c, d, chars):
    """앱 쪽 캐릭터 c 가 읽을 이름표"""
    if d['bot']:
        k = d['from_acc'][2:]
        if k == c.key:
            return c.name
        return dname(roster.chars[k]) if k in roster.chars else '캐릭터'
    if d['uid'] == owner_of(c):
        return c.user_name
    x = owned_by(d['uid'], chars)
    return f"{d['name']}({dname(x)}의 주인)" if x else d['name']


def pic(d):
    """글과 함께 실제 사진도 올린 메시지"""
    return bool(d.get('raw')) and any(a['kind'] == 'photo' for a in d.get('imgs') or [])


async def keep_recent(ch, chars):
    """요약 전 최근 디스코드 대화를 캐릭터마다 모아 둠 → export 때 앱으로 (앱이 바로 알게)"""
    try:
        thread = await get_thread(ch, limit=RECENT_N)
    except discord.HTTPException as e:
        warn('최근 대화 못 읽음', e)
        return
    rc = store.d.setdefault('recent', {})
    for c in chars:
        rows = [{'at': d['at'].astimezone(KST).isoformat(timespec='seconds'), 'who': who_for(c, d, chars),
                 'text': (d['raw'] if pic(d) else d['text']) or ('(이모티콘)' if d['lid'] else '(사진)'),
                 **({'pic': True} if pic(d) else {})} for d in thread]
        rc.setdefault(c.key, {})[str(ch.id)] = {'ch': getattr(ch, 'name', ''), 'rows': rows}
    store.save()


def recent_for(key):
    cut = datetime.now(KST).timestamp() - RECENT_DAYS * 86400
    out = []
    for v in (store.d.get('recent') or {}).get(key, {}).values():
        out += [dict(r, ch=v.get('ch') or '') for r in v.get('rows') or [] if datetime.fromisoformat(r['at']).timestamp() >= cut]
    return sorted(out, key=lambda r: r['at'])[-RECENT_N:]


async def summarize(ch, chars):
    """정리 안 된 디스코드 대화가 많아지면 요약해서 채널 기억으로 (앱 기억으로 넘길 몫도)"""
    mem = chan_mem(ch)
    if not mem['upto'] or over_cap():
        return
    try:
        msgs = [m async for m in ch.history(limit=200, after=discord.Object(id=int(mem['upto'])), oldest_first=True)]
    except discord.HTTPException as e:
        warn('기억 정리용 대화 못 읽음', e)
        return
    rows = [e for e in (entry(m) for m in msgs) if e]
    if len(rows) < SUM_AT:
        return
    part = rows[:-SUM_KEEP]
    def nm(d):
        if d['bot']:
            k = d['from_acc'][2:]
            return dname(roster.chars[k]) if k in roster.chars else '캐릭터'
        x = owned_by(d['uid'], chars)
        return f"{x.user_name}({d['name']}, {dname(x)}의 주인)" if x else d['name']
    lines = [f"[{d['at'].astimezone(KST).strftime('%m-%d %H:%M')}] {nm(d)}: "
             f"{d['text'] or ('(이모티콘)' if d['lid'] else '(사진)')}" for d in part]
    c = chars[0]
    try:
        text, use = await asyncio.to_thread(locked, c.app.summarize, c.cid, getattr(ch, 'name', ''), lines, dc_models(c))
    except (SystemExit, Exception) as e:
        warn('기억 정리 못 함', e)
        return
    store.add_usage(today(), use)
    iso = lambda d: d['at'].astimezone(KST).isoformat(timespec='seconds')
    item = {'from': iso(part[0]), 'upto': iso(part[-1]), 'summary': text, 'ch': getattr(ch, 'name', ''), 'at': datetime.now(KST).isoformat(timespec='seconds')}
    mem['list'] = (mem['list'] + [item])[-8:]
    mem['upto'] = part[-1]['id']
    for c in chars:                                  # 앱 기억으로 넘길 몫 (캐릭터마다)
        ex = store.d['export'].setdefault(c.key, [])
        ex.append(item)
        store.d['export'][c.key] = ex[-50:]
    store.save()
    log.info('채널 기억 하나 정리함')


async def run_channel(ch):
    st = CH[ch.id]
    try:
        await asyncio.sleep(DEBOUNCE)
        st['running'] = True
        while st['dirty']:
            st['dirty'] = False
            try:
                await round_(ch, st)
            except Exception as e:
                warn('차례 진행 실패', e)
            if st['dirty']:
                await asyncio.sleep(DEBOUNCE)
    except asyncio.CancelledError:
        pass
    finally:
        st['running'] = False


@client.event
async def on_message(msg):
    if msg.author.bot or msg.webhook_id or not msg.guild:
        return
    conf = conf_for(msg.channel)
    if not active(conf):
        return
    rest, ooc = split_ooc(msg.clean_content or '')
    if ooc and str(msg.author.id) != OWNER:          # OOC 는 봇 주인만: 다른 사람 것은 저장 안 하고 대화에서도 뺌
        log.info('[OOC] 주인 아님, 무시')
        if not rest and not msg.attachments and not msg.stickers:
            return
        ooc = []
    if ooc:                                          # 대화 밖 지시: 이 채널 캐릭터 모두가 이후 답에 따름
        lst = store.d.setdefault('ooc', {}).setdefault(str(msg.channel.id), [])
        name = getattr(msg.author, 'display_name', '') or msg.author.name
        lst += [{'t': x[:500], 'by': name[:32], 'at': int(time.time()), 'mid': msg.id, 'exp': ooc_exp()} for x in ooc]
        del lst[:-OOC_MAX]
        store.save()
        with contextlib.suppress(Exception):
            await msg.add_reaction('\u2705')
        if not rest and not msg.attachments and not msg.stickers:
            return                                   # 지시만 있는 메시지면 캐릭터는 답 안 함
    st = CH.setdefault(msg.channel.id, {'task': None, 'running': False, 'dirty': False})
    st['dirty'] = True
    t = st['task']
    if t and not t.done():
        if st['running']:
            return                                   # 진행 중인 차례가 끝나면 이어서 봄
        t.cancel()
    st['task'] = asyncio.create_task(run_channel(msg.channel))


@client.event
async def on_raw_message_delete(ev):
    """OOC 를 쓴 디스코드 메시지를 지우면 그 지시도 같이 지움"""
    lst = (store.d.get('ooc') or {}).get(str(ev.channel_id))
    if not lst:
        return
    left = [x for x in lst if x.get('mid') != ev.message_id]
    if len(left) != len(lst):
        lst[:] = left
        store.save()
        log.info('[OOC] 메시지 삭제로 지시 뺌')


@client.event
async def on_error(event, *a, **kw):
    log.warning('[이벤트 오류] %s %s', event, type(sys.exc_info()[1]).__name__)


# ---------------------------------------------------------------- 슬래시 명령 (주인만)
def is_owner(it):
    return bool(OWNER) and str(it.user.id) == OWNER


async def deny(it):
    await it.response.send_message('이 명령은 봇 주인만 쓸 수 있어요.', ephemeral=True)


def char_label(c):
    n = dname(c)
    extra = [x for x in (c.name if n != c.name else '', c.real if c.real != n else '') if x]
    return f"{n}{' (' + ' · '.join(extra) + ')' if extra else ''} · {c.app.name}"


grp = app_commands.Group(name='캐릭터', description='이 채널에서 대화할 캐릭터')


async def ac_all(it, cur):
    return [app_commands.Choice(name=char_label(c)[:100], value=k) for k, c in roster.chars.items() if cur in char_label(c)][:25]


async def ac_here(it, cur):
    return [app_commands.Choice(name=char_label(c)[:100], value=c.key) for c in active(store.channel(it.channel_id)) if cur in char_label(c)][:25]


@grp.command(name='목록', description='쓸 수 있는 캐릭터와 이 채널에 있는 캐릭터')
async def cmd_list(it: discord.Interaction):
    if not is_owner(it):
        return await deny(it)
    here = {c.key for c in active(store.channel(it.channel_id))}
    conf = store.channel(it.channel_id) or {}
    who = lambda c: f"<@{owner_of(c)}>" if owner_of(c) else '(없음)'
    lines = [('● ' if k in here else '○ ') + char_label(c) + f' · 주인 {who(c)}' for k, c in roster.chars.items()]
    await it.response.send_message('\n'.join(lines or ['(불러온 캐릭터 없음)']) +
                                   f"\n\n● = 이 채널에 있음 · 기억 쓰기: {MEM_MODES.get(conf.get('mem') or 'summary')}", ephemeral=True)


@grp.command(name='넣기', description='이 채널에 캐릭터 넣기')
@app_commands.rename(key='캐릭터')
@app_commands.autocomplete(key=ac_all)
async def cmd_add(it: discord.Interaction, key: str):
    if not is_owner(it):
        return await deny(it)
    if key not in roster.chars:
        return await it.response.send_message('그런 캐릭터가 없어요. 목록에서 골라 주세요.', ephemeral=True)
    conf = store.channel(it.channel_id) or {}
    store.set_chars(it.channel_id, list(conf.get('chars') or []) + [key])
    mem = store.d['mem'].setdefault(str(it.channel_id), {'list': [], 'upto': 0})
    if not mem['upto']:                               # 기억 정리는 지금부터의 대화만
        mem['upto'] = discord.utils.time_snowflake(discord.utils.utcnow())
        store.save()
    await it.response.send_message(f'{char_label(roster.chars[key])} 넣었어요.', ephemeral=True)


@grp.command(name='빼기', description='이 채널에서 캐릭터 빼기')
@app_commands.rename(key='캐릭터')
@app_commands.autocomplete(key=ac_here)
async def cmd_del(it: discord.Interaction, key: str):
    if not is_owner(it):
        return await deny(it)
    conf = store.channel(it.channel_id) or {}
    store.set_chars(it.channel_id, [k for k in conf.get('chars') or [] if k != key])
    await it.response.send_message('뺐어요.', ephemeral=True)


@grp.command(name='주인', description='이 캐릭터가 주인({user})으로 대할 사람 (비우면 봇 주인)')
@app_commands.rename(key='캐릭터', who='사람')
@app_commands.autocomplete(key=ac_all)
async def cmd_owner(it: discord.Interaction, key: str, who: discord.User = None):
    if not is_owner(it):
        return await deny(it)
    if key not in roster.chars:
        return await it.response.send_message('그런 캐릭터가 없어요. 목록에서 골라 주세요.', ephemeral=True)
    owners = store.d.setdefault('owners', {})
    if who and str(who.id) != OWNER:
        owners[key] = str(who.id)
    else:
        owners.pop(key, None)
    store.save()
    c = roster.chars[key]
    await it.response.send_message(f'{dname(c)} 의 주인: <@{owner_of(c)}>', ephemeral=True,
                                   allowed_mentions=discord.AllowedMentions.none())


@grp.command(name='모델', description='디스코드에서만 쓸 모델 (쉼표로 여러 개, 위부터 차례로. 비우면 앱 설정 그대로)')
@app_commands.rename(key='캐릭터', models='모델')
@app_commands.autocomplete(key=ac_all)
async def cmd_model(it: discord.Interaction, key: str, models: str = ''):
    if not is_owner(it):
        return await deny(it)
    if key not in roster.chars:
        return await it.response.send_message('그런 캐릭터가 없어요. 목록에서 골라 주세요.', ephemeral=True)
    ml = list(dict.fromkeys(x.strip() for x in re.split(r'[,\n]', models) if re.fullmatch(r'[A-Za-z0-9._@/-]{2,80}', x.strip())))[:6]
    dm = store.d.setdefault('dc_models', {})
    if ml:
        dm[key] = ml
    else:
        dm.pop(key, None)
    store.save()
    c = roster.chars[key]
    await it.response.send_message(f"{dname(c)} 디스코드 모델: " + (', '.join(ml) if ml else '앱 설정 그대로'), ephemeral=True)


@grp.command(name='이름', description='디스코드에서만 쓸 캐릭터 이름 (비우면 앱 이름으로)')
@app_commands.rename(key='캐릭터', name='이름')
@app_commands.autocomplete(key=ac_all)
async def cmd_name(it: discord.Interaction, key: str, name: str = ''):
    if not is_owner(it):
        return await deny(it)
    if key not in roster.chars:
        return await it.response.send_message('그런 캐릭터가 없어요. 목록에서 골라 주세요.', ephemeral=True)
    c = roster.chars[key]
    name = re.sub(r'\s+', ' ', name).strip()[:40]
    names = store.d.setdefault('names', {})
    if name and name != c.name:
        names[key] = name
    else:
        names.pop(key, None)
    store.save()
    await it.response.send_message(f'디스코드 이름: {dname(c)} (앱 이름 {c.name} 은 그대로예요)', ephemeral=True)
    asyncio.create_task(fit_bot(key))


def square_png(raw):
    from PIL import Image, ImageOps
    im = Image.open(io.BytesIO(raw))
    im.seek(0)
    im = ImageOps.fit(im.convert('RGBA'), (256, 256))
    b = io.BytesIO()
    im.save(b, 'PNG')
    return b.getvalue()


@grp.command(name='프사', description='디스코드에서만 쓸 캐릭터 프사 (사진을 안 넣으면 앱 프사로)')
@app_commands.rename(key='캐릭터', pic='사진')
@app_commands.autocomplete(key=ac_all)
async def cmd_avatar(it: discord.Interaction, key: str, pic: discord.Attachment = None):
    if not is_owner(it):
        return await deny(it)
    if key not in roster.chars:
        return await it.response.send_message('그런 캐릭터가 없어요. 목록에서 골라 주세요.', ephemeral=True)
    c = roster.chars[key]
    avs = store.d.setdefault('avatars', {})
    if pic:
        if not (pic.content_type or '').startswith('image/') or pic.size > 15_000_000:
            return await it.response.send_message('사진 파일(15MB 이하)만 돼요.', ephemeral=True)
        await it.response.defer(ephemeral=True)
        try:
            png = await asyncio.to_thread(square_png, await pic.read())
        except Exception as e:
            warn('프사 못 읽음', e)
            return await it.followup.send('사진을 못 읽었어요. 다른 사진으로 해 주세요.', ephemeral=True)
        avs[key] = base64.b64encode(png).decode()
    else:
        await it.response.defer(ephemeral=True)
        avs.pop(key, None)
    store.save()
    await fit_bot(key)
    await it.followup.send(f"{dname(c)} 디스코드 프사: " + ('바꿨어요' if pic else '앱 프사로 돌렸어요') +
                           ('' if c.key in CHAR_BOTS else ' (다음에 말할 때 보여요)') +
                           ('\n· 전용 봇 프사는 디스코드가 자주 못 바꾸게 막아서, 연달아 바꾸면 잠깐 뒤에 바뀔 수 있어요' if c.key in CHAR_BOTS else ''),
                           ephemeral=True)


@grp.command(name='말수', description='이름을 안 불렀을 때 이 캐릭터가 끼어들 확률 (0~100, 기본 55)')
@app_commands.rename(key='캐릭터', pct='퍼센트')
@app_commands.autocomplete(key=ac_all)
async def cmd_talk(it: discord.Interaction, key: str, pct: app_commands.Range[int, 0, 100] = 55):
    if not is_owner(it):
        return await deny(it)
    if key not in roster.chars:
        return await it.response.send_message('그런 캐릭터가 없어요. 목록에서 골라 주세요.', ephemeral=True)
    t_ = store.d.setdefault('talk', {})
    if pct == 55:
        t_.pop(key, None)
    else:
        t_[key] = pct
    store.save()
    await it.response.send_message(f'{dname(roster.chars[key])} 말 수: {pct}% (이름을 부르면 항상 답해요)', ephemeral=True)


@grp.command(name='꾸미기', description='이 캐릭터가 # 큰 글씨 · -# 작은 글씨 · **굵게** 같은 글씨 꾸미기를 얼마나 쓸지')
@app_commands.rename(key='캐릭터', lv='빈도')
@app_commands.choices(lv=[app_commands.Choice(name=v, value=k) for k, v in MD_LEVELS.items()])
@app_commands.autocomplete(key=ac_all)
async def cmd_md(it: discord.Interaction, key: str, lv: app_commands.Choice[int]):
    if not is_owner(it):
        return await deny(it)
    if key not in roster.chars:
        return await it.response.send_message('그런 캐릭터가 없어요. 목록에서 골라 주세요.', ephemeral=True)
    m_ = store.d.setdefault('md', {})
    if lv.value == 2:
        m_.pop(key, None)
    else:
        m_[key] = lv.value
    store.save()
    await it.response.send_message(f'{dname(roster.chars[key])} 글씨 꾸미기: {MD_LEVELS[lv.value]}', ephemeral=True)


@grp.command(name='수위', description='이 캐릭터만 따로 수위 정하기 (비우면 채널 /수위 를 따름)')
@app_commands.rename(key='캐릭터', mode='수위')
@app_commands.choices(mode=[app_commands.Choice(name='채널 설정 따름 (기본)', value='')] +
                      [app_commands.Choice(name=v + (' · /수위지침도 안 씀' if k == 'off' else ''), value=k) for k, v in NSFW_MODES.items()])
@app_commands.autocomplete(key=ac_all)
async def cmd_char_nsfw(it: discord.Interaction, key: str, mode: app_commands.Choice[str]):
    if not is_owner(it):
        return await deny(it)
    if key not in roster.chars:
        return await it.response.send_message('그런 캐릭터가 없어요. 목록에서 골라 주세요.', ephemeral=True)
    m_ = store.d.setdefault('nsfw_char', {})
    if mode.value:
        m_[key] = mode.value
    else:
        m_.pop(key, None)
    store.save()
    await it.response.send_message(f'{dname(roster.chars[key])} 수위: ' + (NSFW_MODES[mode.value] + (' (방의 /수위지침도 안 씀)' if mode.value == 'off' else '')
                                   if mode.value else '채널 /수위 설정을 따름'), ephemeral=True)


@grp.command(name='짝', description='이 캐릭터의 짝 (짝이 있으면 호감도가 안 쌓임. "없음" 이면 쌓임, 비우면 기본값)')
@app_commands.rename(key='캐릭터', who='짝')
@app_commands.autocomplete(key=ac_all)
async def cmd_partner(it: discord.Interaction, key: str, who: str = ''):
    if not is_owner(it):
        return await deny(it)
    if key not in roster.chars:
        return await it.response.send_message('그런 캐릭터가 없어요. 목록에서 골라 주세요.', ephemeral=True)
    p_ = store.d.setdefault('partner', {})
    who = who.strip()
    if not who:
        p_.pop(key, None)
    else:
        p_[key] = '' if who in ('없음', 'x', '-', '없어') else who[:40]
    store.save()
    c = roster.chars[key]
    await it.response.send_message(f'{dname(c)} 짝: ' + (f'{partner_of(c)} (호감도 안 쌓임)' if partner_of(c) else '없음 (호감도 쌓임)'), ephemeral=True)


@grp.command(name='대표봇', description='이 봇(명령 받는 봇)이 직접 이 캐릭터로 말하기 (프사 · 별명도 그 캐릭터로. 비우면 끔)')
@app_commands.rename(key='캐릭터')
@app_commands.autocomplete(key=ac_all)
async def cmd_main(it: discord.Interaction, key: str = ''):
    if not is_owner(it):
        return await deny(it)
    if key and key not in roster.chars:
        return await it.response.send_message('그런 캐릭터가 없어요. 목록에서 골라 주세요.', ephemeral=True)
    await it.response.defer(ephemeral=True)
    old = store.d.get('main_char') or ''
    store.d['main_char'] = key
    store.save()
    use_main_bot()
    if key:
        await fit_bot(key)
        msg = f'이제 이 봇이 {dname(roster.chars[key])} 로 말해요 (프사 · 서버 별명도 바꿨어요)'
    else:
        for g in client.guilds:                        # 별명 원래대로
            if g.me and g.me.nick:
                with contextlib.suppress(discord.HTTPException):
                    await g.me.edit(nick=None)
        msg = '대표 봇은 이제 캐릭터로 말 안 해요 (그 캐릭터는 웹훅 · 전용 봇으로). 프사는 개발자 포털에서 바꿔 주세요'
    if old and old != key:
        BOT_TRIED.pop(old, None)
    await it.followup.send(msg, ephemeral=True)


tree.add_command(grp)


@tree.command(name='기억', description='이 채널에서 캐릭터가 앱 기억을 얼마나 쓸지')
@app_commands.rename(mode='수준')
@app_commands.choices(mode=[app_commands.Choice(name=v, value=k) for k, v in MEM_MODES.items()])
async def cmd_mem(it: discord.Interaction, mode: app_commands.Choice[str]):
    if not is_owner(it):
        return await deny(it)
    store.set_mem(conf_id(it.channel), mode.value)
    await it.response.send_message(f'기억 쓰기: {mode.name}', ephemeral=True)


@tree.command(name='기억보기', description='이 채널의 디스코드 기억 (나만 보임)')
async def cmd_mem_view(it: discord.Interaction):
    if not is_owner(it):
        return await deny(it)
    ch = it.channel
    mem = chan_mem(ch) if ch else {'list': []}
    items = mem['list']
    if not items:
        return await it.response.send_message('아직 이 채널의 디스코드 기억이 없어요. 정리 안 된 대화가 60개 넘게 쌓이면 앞부분을 요약해서 생겨요.', ephemeral=True)
    sent = {k: len(v) for k, v in (store.d.get('export') or {}).items()}
    parts = [f"**{i['from'][5:16].replace('T', ' ')} ~ {i['upto'][5:16].replace('T', ' ')}**\n{i['summary']}" for i in items]
    head = f"이 채널 기억 {len(items)}개 (최근 8개까지 둠, 오래된 순)\n앱으로 넘길 몫: " + (', '.join(f"{dname(roster.chars[k])} {n}개" for k, n in sent.items() if k in roster.chars) or '없음')
    chunks, cur = [], head
    for p_ in parts:
        if len(cur) + len(p_) + 2 > 1900:
            chunks.append(cur)
            cur = ''
        cur += ('\n\n' if cur else '') + p_[:1900]
    chunks.append(cur)
    await it.response.send_message(chunks[0], ephemeral=True)
    for c_ in chunks[1:5]:
        await it.followup.send(c_, ephemeral=True)


@tree.command(name='수위', description='이 채널의 수위 지침')
@app_commands.rename(mode='수준')
@app_commands.choices(mode=[app_commands.Choice(name=v, value=k) for k, v in NSFW_MODES.items()])
async def cmd_nsfw(it: discord.Interaction, mode: app_commands.Choice[str]):
    if not is_owner(it):
        return await deny(it)
    conf = conf_for(it.channel) if it.channel else None
    if not conf:
        return await it.response.send_message('이 채널엔 캐릭터가 없어요. 먼저 /캐릭터 넣기 로 넣어 주세요.', ephemeral=True)
    store.set_nsfw(conf_id(it.channel), mode.value)
    await it.response.send_message(f'수위: {mode.name} (지금부터 이 채널에 적용돼요)', ephemeral=True)


@tree.command(name='진단', description='캐릭터마다 AI 접속 시험 (짧은 호출 몇 번, 나만 보임)')
async def cmd_diag(it: discord.Interaction):
    if not is_owner(it):
        return await deny(it)
    await it.response.defer(ephemeral=True)
    lines = ['**앱 파일 (talk 서버)**'] + [f"· {n}: {SYNC_NOTE.get(n) or '잘 받고 있음'}" for n in roster.apps]
    for c in roster.chars.values():
        try:
            res = await asyncio.to_thread(locked, c.app.diagnose, c.cid, dc_models(c))
        except Exception as e:
            res = [('-', '-', type(e).__name__)]
        lines.append(f'**{dname(c)}** ({c.app.name})')
        lines += [f'· {mdl} · {nm}: {r}' for mdl, nm, r in res] or ['· (시험할 모델 없음)']
        lines += await nsfw_diag(it, c)
        lines += await voice_diag(it, c)
    txt = '\n'.join(lines)
    for i in range(0, min(len(txt), 5700), 1900):
        await it.followup.send(txt[i:i + 1900], ephemeral=True, suppress_embeds=True)


class RoomRule(discord.ui.Modal, title='이 방의 수위 지침'):
    text = discord.ui.TextInput(label='지침 (비우고 저장하면 지움)', style=discord.TextStyle.paragraph,
                                required=False, max_length=3000,
                                placeholder='예: 수위 높은 상황도 자연스럽게 묘사한다. 다만 …')

    def __init__(self, cid, cur):
        super().__init__()
        self.cid = cid
        self.text.default = cur

    async def on_submit(self, it: discord.Interaction):
        c = store.d['channels'].setdefault(str(self.cid), {'chars': [], 'mem': 'summary'})
        t = str(self.text.value or '').strip()
        if t:
            c['nsfw_text'] = t
        else:
            c.pop('nsfw_text', None)
        store.save()
        await it.response.send_message(f'이 방 수위 지침: ' + (f'저장했어요 ({len(t)}자). 이 방 캐릭터 전부에게 적용돼요.' if t else '지웠어요.'),
                                       ephemeral=True)


@tree.command(name='수위지침', description='이 방(채널)의 수위 지침을 직접 써 넣기 (방의 캐릭터 전부에게)')
async def cmd_room_rule(it: discord.Interaction):
    if not is_owner(it):
        return await deny(it)
    conf = conf_for(it.channel) if it.channel else None
    if not conf:
        return await it.response.send_message('이 채널엔 캐릭터가 없어요. 먼저 /캐릭터 넣기 로 넣어 주세요.', ephemeral=True)
    await it.response.send_modal(RoomRule(conf_id(it.channel), str(conf.get('nsfw_text') or '')))


# ---------------------------------------------------------------- 음성채팅 (들어가 있기만. 듣기 · 말하기는 아직 없음)
agrp = app_commands.Group(name='호감도', description='짝 없는 캐릭터와 나의 호감도')


def aff_bar(p):
    return '■' * (p // 10) + '□' * (10 - p // 10)


@agrp.command(name='보기', description='캐릭터들이 나(또는 고른 사람)를 얼마나 좋아하는지')
@app_commands.rename(who='사람')
async def cmd_aff(it: discord.Interaction, who: discord.Member = None):
    u = who or it.user
    lines = []
    for c in roster.chars.values():
        if not aff_on(c):
            continue
        p = aff_get(c, u.id)['p']
        lines.append(f'· {dname(c)}: {aff_bar(p)} {p}/100 · {aff_lv(p)[1]}')
    paired = [dname(c) for c in roster.chars.values() if not aff_on(c)]
    msg_ = (f'**{u.display_name}** 호감도\n' + '\n'.join(lines)) if lines else '호감도를 쌓을 수 있는 캐릭터가 없어요 (짝 없는 캐릭터만 쌓여요).'
    if paired:
        msg_ += '\n(짝이 있어서 안 쌓임: ' + ', '.join(paired) + ')'
    msg_ += '\n캐릭터한테 말을 걸면 +2, 같이 얘기하면 +1 (하루 캐릭터마다 20까지) · 무례하게 굴면 캐릭터가 판단해서 -1~-10'
    await it.response.send_message(msg_[:1900], ephemeral=True)


@agrp.command(name='순위', description='이 캐릭터가 좋아하는 사람 순위')
@app_commands.rename(key='캐릭터')
@app_commands.autocomplete(key=ac_all)
async def cmd_aff_rank(it: discord.Interaction, key: str):
    c = roster.chars.get(key)
    if not c:
        return await it.response.send_message('그런 캐릭터가 없어요.', ephemeral=True)
    if not aff_on(c):
        return await it.response.send_message(f'{dname(c)} 은(는) 짝({partner_of(c)})이 있어서 호감도가 안 쌓여요.', ephemeral=True)
    rows = sorted(((v['p'], v.get('name') or '?') for v in (store.d.get('aff') or {}).get(key, {}).values() if v['p']), reverse=True)[:10]
    await it.response.send_message((f'**{dname(c)}** 호감도 순위\n' + '\n'.join(f'{i}. {n} {aff_bar(p)} {p} · {aff_lv(p)[1]}' for i, (p, n) in enumerate(rows, 1)))
                                   if rows else f'아직 {dname(c)} 호감도를 쌓은 사람이 없어요.', ephemeral=True)


@agrp.command(name='초기화', description='호감도 지우기 (봇 주인만, 사람을 비우면 이 캐릭터 전부)')
@app_commands.rename(key='캐릭터', who='사람')
@app_commands.autocomplete(key=ac_all)
async def cmd_aff_reset(it: discord.Interaction, key: str, who: discord.Member = None):
    if not is_owner(it):
        return await deny(it)
    a = store.d.setdefault('aff', {})
    if who:
        a.get(key, {}).pop(str(who.id), None)
    else:
        a.pop(key, None)
    store.save()
    await it.response.send_message('지웠어요.', ephemeral=True)


# ---------------------------------------------------------------- 외형 (캐릭터가 사진을 그릴 때 참고)
lgrp = app_commands.Group(name='외형', description='캐릭터가 사진을 그릴 때 참고할 외형 (캐릭터 · 나)')


def looks_of(app, cid):
    cl = (store.d.get('looks_char') or {}).get(f'{app}:{cid}', '')
    ul = []
    for uid, v in (store.d.get('looks_user') or {}).items():
        names = [x.strip() for x in str(v.get('names') or '').replace('，', ',').split(',') if x.strip()]
        if names and v.get('text'):
            ul.append((names, v['text']))
    return cl, ul


chars.LOOK_FN = looks_of


class LookModal(discord.ui.Modal):
    names = discord.ui.TextInput(label='사진 설명에 나올 이름 (쉼표로 여러 개)', required=False, max_length=100)
    text = discord.ui.TextInput(label='외형 (비우고 저장하면 지움)', style=discord.TextStyle.paragraph, required=False, max_length=1500,
                                placeholder='예: 20대 여자, 검은 단발, 앞머리, 큰 눈, 160cm, 마른 편, 오른쪽 눈 밑 점 (영어로 써도 돼요)')

    def __init__(self, kind, key, title, names, cur):
        super().__init__(title=title[:45])
        self.kind, self.key = kind, key
        self.text.default = cur
        if kind == 'char':
            self.remove_item(self.names)
        else:
            self.names.default = names

    async def on_submit(self, it: discord.Interaction):
        t = str(self.text.value or '').strip()
        d = store.d.setdefault('looks_' + self.kind, {})
        if not t:
            d.pop(self.key, None)
        elif self.kind == 'char':
            d[self.key] = t
        else:
            d[self.key] = {'names': str(self.names.value or '').strip() or (it.user.display_name if self.key == str(it.user.id) else '?'), 'text': t}
        store.save()
        await it.response.send_message(f'외형: ' + (f'저장했어요 ({len(t)}자). 다음 사진부터 반영돼요.' if t else '지웠어요.'), ephemeral=True)


@lgrp.command(name='나', description='내 외형 (캐릭터가 나를 사진에 그릴 때 참고). 주인은 사람을 골라 친구 것도')
@app_commands.rename(who='사람')
@app_commands.describe(who='비우면 나. 주인만 다른 사람 것을 넣을 수 있어요')
async def cmd_look_me(it: discord.Interaction, who: discord.Member = None):
    u = who or it.user
    if u.id != it.user.id and not is_owner(it):
        return await it.response.send_message('다른 사람 외형은 주인만 넣을 수 있어요. 그 친구한테 /외형 나 를 써 달라고 해 주세요.', ephemeral=True)
    v = (store.d.get('looks_user') or {}).get(str(u.id)) or {}
    names = v.get('names') or ', '.join(dict.fromkeys([u.display_name, u.name]))
    await it.response.send_modal(LookModal('user', str(u.id), '내 외형' if u.id == it.user.id else f'{u.display_name} 외형', names, v.get('text') or ''))


@lgrp.command(name='캐릭터', description='캐릭터 외형 (디스코드 사진에서만, 비우면 앱 설정의 외형 그대로)')
@app_commands.rename(key='캐릭터')
@app_commands.autocomplete(key=ac_all)
async def cmd_look_char(it: discord.Interaction, key: str):
    if not is_owner(it):
        return await deny(it)
    if key not in roster.chars:
        return await it.response.send_message('그런 캐릭터가 없어요.', ephemeral=True)
    c = roster.chars[key]
    cur = (store.d.get('looks_char') or {}).get(key, '')
    if not cur:
        try:
            cur = str(await asyncio.wait_for(asyncio.to_thread(locked, lambda: c.app.mod.C(c.app.ctx(c.cid)[0], 'feed_look')), 2) or '')
        except Exception:
            cur = ''
    await it.response.send_modal(LookModal('char', key, f'{dname(c)} 외형', '', cur[:1500]))


@lgrp.command(name='보기', description='저장된 외형 (나만 보임)')
async def cmd_look_view(it: discord.Interaction):
    lc, lu = store.d.get('looks_char') or {}, store.d.get('looks_user') or {}
    own = is_owner(it)
    rows = [f"**{dname(roster.chars[k]) if k in roster.chars else k}** (캐릭터)\n{v[:300]}" for k, v in lc.items()] if own else []
    rows += [f"**{v.get('names')}**\n{str(v.get('text'))[:300]}" for u, v in lu.items() if own or u == str(it.user.id)]
    await it.response.send_message(('\n\n'.join(rows) or '저장된 외형이 없어요. /외형 나 · /외형 캐릭터 로 넣어요.')[:1990], ephemeral=True)


tree.add_command(lgrp)


ogrp = app_commands.Group(name='ooc', description='대화 밖 지시 (채팅에 ooc: … 라고 쓰면 저장돼서 캐릭터들이 계속 따름)')


@ogrp.command(name='쓰기', description='OOC 지시 넣기 (나한테만 보이고 채팅엔 안 남음)')
@app_commands.rename(text='지시')
@app_commands.describe(text='캐릭터들이 이후 답에 따를 대화 밖 지시')
@app_commands.rename(keep='유지시간')
@app_commands.describe(keep='이 지시가 저절로 사라지기까지 (비우면 기본값, /ooc 유지시간)')
@app_commands.choices(keep=[app_commands.Choice(name=v, value=k) for k, v in OOC_TTL.items()])
async def cmd_ooc_add(it: discord.Interaction, text: str, keep: str = ''):
    if not is_owner(it):
        return await deny(it)
    text = text.strip()[:500]
    if not text or not it.channel:
        return await it.response.send_message('지시를 넣어 주세요.', ephemeral=True)
    ooc_prune(it.channel_id)
    lst = store.d.setdefault('ooc', {}).setdefault(str(it.channel_id), [])
    h = int(keep) if keep else ooc_ttl()
    lst.append({'t': text, 'by': (getattr(it.user, 'display_name', '') or it.user.name)[:32], 'at': int(time.time()), 'exp': ooc_exp(h)})
    del lst[:-OOC_MAX]
    store.save()
    await it.response.send_message(f'OOC {len(lst)}번으로 넣었어요. 이 채널 캐릭터 모두가 다음 답부터 따라요. '
                                   f"({OOC_TTL.get(str(h), f'{h}시간')}{' 뒤 저절로 사라져요' if h else ' 유지'} · 다른 사람한텐 안 보여요)", ephemeral=True)


@ogrp.command(name='유지시간', description='OOC 가 저절로 사라지기까지 기본 시간 (채팅 ooc: · /ooc 쓰기 기본값)')
@app_commands.rename(keep='시간')
@app_commands.choices(keep=[app_commands.Choice(name=v, value=k) for k, v in OOC_TTL.items()])
async def cmd_ooc_ttl(it: discord.Interaction, keep: str):
    if not is_owner(it):
        return await deny(it)
    store.d['ooc_ttl'] = int(keep)
    store.save()
    await it.response.send_message(f'이제 새 OOC 는 기본으로 {OOC_TTL[keep]}{" 뒤 저절로 사라져요" if keep != "0" else " 남아요"}. (이미 넣은 건 넣을 때 정한 대로)', ephemeral=True)


@ogrp.command(name='보기', description='이 채널에 저장된 OOC 지시')
async def cmd_ooc_list(it: discord.Interaction):
    if not is_owner(it):
        return await deny(it)
    raw = ooc_prune(it.channel_id) if it.channel else []

    def left(x):
        e = ooc_end(x)
        if not e:
            return '계속'
        m_ = max(0, e - int(time.time())) // 60
        return f'{m_ // 60}시간 {m_ % 60}분 남음' if m_ >= 60 else f'{m_}분 남음'
    lst = [f"({x['by']}) {x['t']} · {left(x)}" for x in raw]
    await it.response.send_message(('이 채널 OOC 지시 (캐릭터 모두가 따름, 겹치면 나중 것 우선):\n' + '\n'.join(f'{i}. {x}' for i, x in enumerate(lst, 1)))[:1900]
                                   if lst else '이 채널에 저장된 OOC 지시가 없어요. 채팅에 `ooc: 지시` 처럼 쓰면 저장돼요.', ephemeral=True)


@ogrp.command(name='지우기', description='이 채널 OOC 지시 지우기 (번호를 비우면 전부)')
@app_commands.rename(n='번호')
async def cmd_ooc_clear(it: discord.Interaction, n: int = 0):
    if not is_owner(it):
        return await deny(it)
    ooc_prune(it.channel_id)
    lst = (store.d.get('ooc') or {}).get(str(it.channel_id), [])
    if n:
        if not 1 <= n <= len(lst):
            return await it.response.send_message('그 번호가 없어요. /ooc 보기 로 번호를 확인해 주세요.', ephemeral=True)
        lst.pop(n - 1)
        msg_ = f'{n}번 지시를 지웠어요.'
    else:
        (store.d.get('ooc') or {}).pop(str(it.channel_id), None)
        msg_ = '이 채널 OOC 지시를 전부 지웠어요.'
    store.save()
    await it.response.send_message(msg_, ephemeral=True)


vgrp = app_commands.Group(name='음성', description='캐릭터가 음성채팅에 들어가기 · 나가기')


async def ac_bots(it, cur):
    return [app_commands.Choice(name=char_label(roster.chars[k])[:100], value=k) for k in CHAR_BOTS
            if k in roster.chars and cur in char_label(roster.chars[k])][:25]


@vgrp.command(name='들어가기', description='지금 내가 있는 음성채팅에 캐릭터 들어오기 (누구나 · 전용 봇 · 대표봇이 있는 캐릭터만)')
@app_commands.rename(key='캐릭터', read='읽기')
@app_commands.describe(read='이 채널에서 캐릭터가 한 말을 목소리로 읽기 (기본 켬)')
@app_commands.autocomplete(key=ac_bots)
async def cmd_vjoin(it: discord.Interaction, key: str, read: bool = True):
    # 서버에 있는 누구나 (친구도) 쓸 수 있음
    cb, c = CHAR_BOTS.get(key), roster.chars.get(key)
    if not cb or not c or not cb.is_ready():
        return await it.response.send_message('이 캐릭터는 자기 봇이 없어요 (웹훅으로 말하는 캐릭터는 음성채팅에 못 들어가요). '
                                              '전용 봇을 만들거나 /캐릭터 대표봇 으로 정해 주세요.', ephemeral=True)
    v = getattr(it.user, 'voice', None)
    if not v or not v.channel:
        return await it.response.send_message('먼저 음성채팅에 들어간 다음 써 주세요.', ephemeral=True)
    await it.response.defer(ephemeral=True)
    g = cb.get_guild(it.guild_id)
    vch = g.get_channel(v.channel.id) if g else None
    if not vch:
        return await it.followup.send('이 캐릭터 봇이 그 채널을 못 봐요 (서버에 초대됐는지 · 채널 권한을 확인해 주세요).', ephemeral=True)
    me = g.me
    perm = vch.permissions_for(me) if me else None
    if perm is not None and not (perm.view_channel and perm.connect):
        return await it.followup.send(f'{dname(c)} 봇에게 이 음성채팅의 **채널 보기 · 연결** 권한이 없어요. 채널 설정 → 권한 에서 이 봇(또는 봇 역할)에 허용해 주세요.', ephemeral=True)
    if perm is not None and not perm.speak:
        return await it.followup.send(f'{dname(c)} 봇에게 이 음성채팅의 **말하기** 권한이 없어요. 채널 설정 → 권한 에서 허용해 주세요.', ephemeral=True)
    if vch.user_limit and len(vch.members) >= vch.user_limit and not (perm and perm.move_members):
        return await it.followup.send('이 음성채팅이 인원 제한으로 꽉 찼어요.', ephemeral=True)
    VTRACE.lines = []
    try:
        vc = g.voice_client
        if vc and not vc.is_connected():                # 지난번에 반쯤 붙다 만 연결이면 정리하고 새로
            with contextlib.suppress(Exception):
                await vc.disconnect(force=True)
            vc = None
        if vc:
            await vc.move_to(vch)
        else:
            await vch.connect(self_deaf=True, timeout=60)          # 못 들으니까 헤드셋 끔 상태로
    except Exception as e:
        trace = [x for x in VTRACE.lines if 'voice' in x.lower() or 'close' in x.lower() or 'dave' in x.lower()][-4:]
        log.warning('[음성채팅 못 들어감] %s · 단계: %s', type(e).__name__, ' / '.join(trace)[:400] or '기록 없음')
        vstat(c, '들어가기실패')
        vstat(c, '들어가기오류', type(e).__name__ + (' · 서버주소 받음' if any('Endpoint found' in x for x in VTRACE.lines) else ' · 서버주소 못 받음'))
        stage = ' / '.join(trace)[-600:]
        if not any('Endpoint found' in x for x in VTRACE.lines):
            hint = '디스코드가 음성 서버를 안 알려 줌 (보통 권한 문제나 디스코드 쪽 일시 장애)'
        else:
            hint = '음성 서버에는 닿았는데 연결(소리 통로 · 암호화)에서 멈춤'
        with contextlib.suppress(Exception):
            if g.voice_client:
                await g.voice_client.disconnect(force=True)
        return await it.followup.send(f'못 들어갔어요 ({type(e).__name__}). {hint}.\n단계: {stage or "기록 없음"}', ephemeral=True)
    vstat(c, '들어가기성공')
    if read:
        VOICE_SRC[(key, it.guild_id)] = {it.channel_id, vch.id}
    else:
        VOICE_SRC.pop((key, it.guild_id), None)
    store.d.setdefault('vjoin', {})[f'{key}|{it.guild_id}'] = {'ch': vch.id, 'src': sorted(VOICE_SRC.get((key, it.guild_id)) or [])}
    store.save()
    note = (f' 이 채널 · 음성채팅 채팅창에서 한 말을 목소리 ({voice_name(c)}) 로 읽어요.' if read else ' (목소리로 읽기는 꺼 둠)')
    if read and not opus_ready():
        note += ' 그런데 지금 VM 에 소리 부품(libopus)이 없어서 못 읽어요. VM 에서 update.sh 를 한 번 돌려 주세요.'
    await it.followup.send(f'{dname(c)} 들어왔어요.{note} 사람이 다 나가면 알아서 나가요.', ephemeral=True)


@vgrp.command(name='시험', description='음성채팅에 있는 캐릭터가 시험 문장을 소리 내 읽고, 어느 단계까지 됐는지 보여 줌')
@app_commands.rename(key='캐릭터')
@app_commands.autocomplete(key=ac_bots)
async def cmd_vtest(it: discord.Interaction, key: str):
    cb, c = CHAR_BOTS.get(key), roster.chars.get(key)
    if not cb or not c:
        return await it.response.send_message('그런 캐릭터 봇이 없어요.', ephemeral=True)
    await it.response.defer(ephemeral=True)
    out = []
    g = cb.get_guild(it.guild_id) if cb.is_ready() else None
    vc = g.voice_client if g else None
    if not vc or not vc.is_connected():
        ghost = g and g.me and g.me.voice and g.me.voice.channel
        return await it.followup.send(f'{dname(c)} 이(가) 지금 소리 연결이 없어요.' +
                                      (' 화면에는 음성채팅에 있는 것처럼 보이지만, 봇이 다시 켜지면서 연결이 끊긴 거예요. /음성 들어가기 를 한 번 더 써 주세요.'
                                       if ghost else ' /음성 들어가기 먼저.'), ephemeral=True)
    st_ = vc._connection
    src = VOICE_SRC.get((key, it.guild_id)) or set()
    out.append(f'· 연결: 됨 ({vc.channel.name}) · 지연 {vc.latency * 1000:.0f}ms')
    out.append('· 읽는 채널: ' + ('이 채널 포함' if it.channel_id in src else ('다른 채널만' if src else '없음 (읽기 꺼짐)')))
    r_ = getattr(st_, '_runner', None)
    if r_ is None:
        out.append('· 음성 연결 일꾼: 없음')
    elif r_.done():
        ex = r_.exception() if not r_.cancelled() else None
        out.append('· 음성 연결 일꾼: 멈춤' + (f' ({type(ex).__name__}: {str(ex)[:100]})' if ex else ''))
    else:
        out.append('· 음성 연결 일꾼: 도는 중')
    if VERR:
        out.append('· 연결 안 오류: ' + ' / '.join(VERR[-3:]))
    dv = getattr(st_, 'dave_protocol_version', 0)
    try:
        import importlib.metadata as _md
        dvv = _md.version('davey')
    except Exception:
        dvv = '?'
    out.append(f"· 암호화(DAVE · davey {dvv}): 버전 {dv} · " + ('준비됨' if getattr(st_, 'can_encrypt', False) else ('준비 안 됨 → 소리가 안 들릴 수 있음' if dv else '안 씀')))
    if not opus_ready():
        out.append('· libopus: 없음 → 소리 못 냄')
        return await it.followup.send('\n'.join(out), ephemeral=True)
    pcm, err = await asyncio.to_thread(tts, c.app.name, await asyncio.to_thread(voice_name, c), '시험이에요. 이 목소리 들리세요?')
    if not pcm:
        out.append(f'· 목소리 만들기: 실패 ({err})')
        return await it.followup.send('\n'.join(out), ephemeral=True)
    out.append(f'· 목소리 만들기: 성공 ({len(pcm) / 192000:.1f}초)')
    loop, done, res = asyncio.get_running_loop(), asyncio.Event(), {}

    def after(e):
        res['e'] = e
        loop.call_soon_threadsafe(done.set)
    while vc.is_playing():
        await asyncio.sleep(0.3)
    seq0 = getattr(vc, 'sequence', 0)
    try:
        vc.play(discord.PCMAudio(io.BytesIO(pcm)), after=after)
    except Exception as e:
        out.append(f'· 재생: 시작 못 함 ({type(e).__name__}: {str(e)[:80]})')
        return await it.followup.send('\n'.join(out), ephemeral=True)
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(done.wait(), timeout=len(pcm) / 192000 + 10)
    n = (getattr(vc, 'sequence', 0) - seq0) % 65536
    e = res.get('e')
    out.append(f'· 재생: ' + (f'오류 ({type(e).__name__}: {str(e)[:80]})' if e else f'끝남 · 소리 조각 {n}개 보냄'))
    out.append('들렸으면 정상이에요. 안 들렸으면 이 화면을 캡처해 주세요.')
    await it.followup.send('\n'.join(out), ephemeral=True)


@vgrp.command(name='나가기', description='캐릭터를 음성채팅에서 내보내기 (비우면 전부)')
@app_commands.rename(key='캐릭터')
@app_commands.autocomplete(key=ac_bots)
async def cmd_vleave(it: discord.Interaction, key: str = ''):
    # 서버에 있는 누구나 (친구도) 쓸 수 있음
    await it.response.defer(ephemeral=True)
    n = 0
    for k, cb in list(CHAR_BOTS.items()):
        if key and k != key:
            continue
        g = cb.get_guild(it.guild_id) if cb.is_ready() else None
        VOICE_SRC.pop((k, it.guild_id), None)
        if (store.d.get('vjoin') or {}).pop(f'{k}|{it.guild_id}', None):
            store.save()
        if g and g.voice_client:
            with contextlib.suppress(Exception):
                await g.voice_client.disconnect(force=True)
                n += 1
    await it.followup.send(f'{n}명 나갔어요.' if n else '음성채팅에 있는 캐릭터가 없어요.', ephemeral=True)


def say_text(v):
    """소리 내 읽을 글: 이모지 · 링크 · 꾸밈 기호 빼고 앞부분만"""
    v = re.sub(r'^\s*-#\s*', '', v)                                  # -# 작은 글씨 표시는 안 읽음
    v = re.sub(r'<a?:\w+:\d+>|<[@#][!&]?\d+>|https?://\S+|[*_~`|>#]', ' ', v)
    v = re.sub(r'[ㅋㅎ]{3,}', lambda m: m.group(0)[:2], v)          # ㅋㅋㅋㅋㅋ 를 길게 읽지 않게
    v = re.sub(r'\s+', ' ', v).strip()
    return v[:TTS_MAX]


VSTAT = {}       # 앱 → 음성 숫자 (상태 파일에. 대화 내용 없음)
VERR = []        # 음성 연결 안에서 난 오류 (종류 · 짧은 내용, 최근 5개)


def _guard_voice_ws():
    """음성 웹소켓이 받은 메시지 하나를 처리하다 오류가 나면 연결 전체가 멈춰서 (하트비트 응답 · 암호화 준비가 안 됨)
    오류만 기록하고 계속 받게 함"""
    from discord.gateway import DiscordVoiceWebSocket as W
    if getattr(W, '_guarded', False):
        return
    for name in ('received_message', 'received_binary_message'):
        orig = getattr(W, name)

        async def safe(self, msg, _o=orig, _n=name):
            try:
                return await _o(self, msg)
            except (asyncio.CancelledError, discord.ConnectionClosed):
                raise
            except Exception as e:
                VERR.append(f"{datetime.now(KST).strftime('%H:%M:%S')} {'이진' if 'binary' in _n else '일반'} {type(e).__name__}: {str(e)[:100]}")
                del VERR[:-5]
                log.warning('[음성 연결 안 오류] %s: %s', type(e).__name__, str(e)[:100])
        setattr(W, name, safe)
    W._guarded = True


_guard_voice_ws()


def vstat(c, k, v=1):
    d = VSTAT.setdefault(c.app.name, {})
    if isinstance(v, int):
        d[k] = d.get(k, 0) + v
    else:
        d[k] = v


def read_aloud(ch, c, v):
    """캐릭터가 음성채팅에 있고 이 채널 글을 읽기로 했으면 대기열에 넣음 (보내는 건 안 기다림)"""
    g = getattr(ch, 'guild', None)
    src = VOICE_SRC.get((c.key, g.id)) if g else None
    if not src:
        return
    if not ({ch.id, getattr(ch, 'parent_id', None)} & src):
        vstat(c, '다른채널이라_안읽음')
        return
    text = say_text(v)
    if not re.search(r'[\w가-힣]', text):
        return
    q = VOICE_Q.get(c.key)
    if q is None:
        q = VOICE_Q[c.key] = asyncio.Queue(maxsize=20)
        asyncio.create_task(voice_worker(c.key, q))
    with contextlib.suppress(asyncio.QueueFull):
        q.put_nowait((g.id, text))
        vstat(c, '읽을것')


def voice_name(c):
    """/음성 목소리 로 정한 것 → 없으면 앱의 통화 목소리 (10분마다 다시 읽음)"""
    v = (store.d.get('voices') or {}).get(c.key)
    if v:
        return v
    t, v = VOICE_OF.get(c.key, (0, ''))
    if not v or time.time() - t > 600:
        try:
            v = locked(c.app.voice_of, c.cid)
        except (SystemExit, Exception) as e:
            warn('앱 목소리 못 읽음', e)
            v = v or 'Charon'
        VOICE_OF[c.key] = (time.time(), v)
    return v


def opus_ready():
    if discord.opus.is_loaded():
        return True
    with contextlib.suppress(Exception):
        discord.opus._load_default()
    if not discord.opus.is_loaded() and 'opus' not in NOTED:
        NOTED.add('opus')
        log.warning('[목소리] libopus 가 없어서 소리를 못 냄 (VM 에서 update.sh 를 한 번 돌려 주세요)')
    return discord.opus.is_loaded()


async def voice_worker(key, q):
    """캐릭터마다 하나: 대기열 글을 차례로 소리 내 읽음 (한 번에 하나씩)"""
    loop = asyncio.get_running_loop()
    while True:
        gid, text = await q.get()
        try:
            cb, c = CHAR_BOTS.get(key), roster.chars.get(key)
            g = cb.get_guild(gid) if cb and cb.is_ready() else None
            vc = g.voice_client if g else None
            if not c or not vc or not vc.is_connected() or not opus_ready():
                if c:
                    vstat(c, '음성연결없음' if not (vc and vc.is_connected()) else 'libopus없음')
                continue
            voice = await asyncio.to_thread(voice_name, c)
            pcm, err = await asyncio.to_thread(tts, c.app.name, voice, text)
            if not pcm:
                vstat(c, '목소리실패')
                vstat(c, '목소리오류', str(err)[:60])
                log.warning('[%s 목소리 실패] %s', c.app.name, err)
                LAST_FAIL[f'{c.app.name} 목소리'] = (datetime.now(KST).strftime('%m-%d %H:%M'), err)
                continue
            u = store.d['usage'].setdefault(today(), {'n': 0, 'in': 0, 'out': 0, 'think': 0, 'fail': 0})
            u['tts'] = u.get('tts', 0) + len(text)
            store.save()
            if not vc.is_connected():
                continue
            done = asyncio.Event()
            while vc.is_playing():                   # 혹시 다른 소리가 나오는 중이면 끝날 때까지
                await asyncio.sleep(0.3)
            def after(e, c=c):
                if e:
                    vstat(c, '재생중오류', type(e).__name__)
                loop.call_soon_threadsafe(done.set)
            vc.play(discord.PCMAudio(io.BytesIO(pcm)), after=after)
            vstat(c, '재생')
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(done.wait(), timeout=len(pcm) / 192000 + 10)
        except Exception as e:
            warn('목소리 못 냄', e)
            if roster.chars.get(key):
                vstat(roster.chars[key], '재생오류', type(e).__name__)


SAFETY_KO = {'off': '꺼짐', 'high': '아주 심한 것만 막음', 'medium': '중간 이상 막음'}


async def nsfw_diag(it, c):
    """/진단 수위 부분: 이 채널 수위 옵션 · 앱 설정의 수위 지침 줄 수 · 안전 필터 · 모델 (Claude 면 수위 지침을 잘 안 따름)"""
    conf = (conf_for(it.channel) if it.channel else None) or {}
    mode = await nsfw_of(it.channel, conf, c) if it.channel else 'off'
    own = (store.d.get('nsfw_char') or {}).get(c.key)
    try:
        d = await asyncio.to_thread(locked, c.app.nsfw_info, c.cid, dc_models(c))
    except (SystemExit, Exception) as e:
        return [f'· 수위: 못 읽음 ({type(e).__name__})']
    n = d['lines']
    kept = ('앱 설정의 수위 지침 ' + (f'{n}줄 → 이 채널에선 그대로 씀' if mode == 'on' else f'{n}줄 → 이 채널에선 뺌')) if n > 0 else \
        ('앱 설정에 수위 지침 줄이 없음 (앱 설정에 넣거나 /수위지침 으로 넣어야 함)' if n == 0 else '앱 설정 못 읽음')
    warn_ = []
    if any(x.lower().startswith('claude') for x in d['models']):
        warn_.append('Claude 모델은 수위 지침을 잘 안 따름 → /캐릭터 모델 로 gemini 모델을 정하면 됨')
    if d['safety'] != 'off':
        warn_.append('앱의 안전 필터가 켜져 있어서 수위 높은 답이 막힐 수 있음 (앱 설정에서 끄기)')
    room = '없음' if not (conf.get('nsfw_text') or '').strip() else ('있지만 이 캐릭터는 안 씀 (캐릭터 수위 끔)' if own == 'off' else '있음 (씀)')
    return [f"· 수위: '{mode}'" + (' (캐릭터 설정)' if own else ' (채널 설정)') + f" · {kept} · /수위지침 {room}",
            f"· 모델 {', '.join(d['models']) or '?'} · 안전 필터 {SAFETY_KO.get(d['safety'], d['safety'])}"] + [f'· [!] {w}' for w in warn_]


async def voice_diag(it, c):
    """/진단 목소리 부분: 음성채팅에 있는지 · 어느 채널 글을 읽는지 · 소리 부품 · 구글 목소리 시험 (2글자)"""
    cb = CHAR_BOTS.get(c.key)
    if not cb:
        return ['· 목소리: 자기 봇이 없어서 음성채팅 못 감 (웹훅 캐릭터)']
    g = cb.get_guild(it.guild_id) if cb.is_ready() and it.guild_id else None
    vc = g.voice_client if g else None
    where = f'음성채팅 {vc.channel.name} 에 있음' if vc and vc.is_connected() else '음성채팅에 없음'
    src = VOICE_SRC.get((c.key, it.guild_id))
    reads = ('읽는 채널: ' + ', '.join(f'<#{x}>' for x in src)) if src else '읽는 채널 없음 (/음성 들어가기 를 다시 쓰면 정해짐)'
    voice = await asyncio.to_thread(voice_name, c)
    pcm, err = await asyncio.to_thread(tts, c.app.name, voice, '안녕')
    return [f'· 목소리 {voice}: {where} · {reads}',
            f"· 소리 부품(libopus): {'있음' if opus_ready() else '없음 → VM 에서 update.sh'} · 구글 목소리 시험: "
            + ('성공' if pcm else f'실패 {err}' + (' (Cloud Text-to-Speech API 를 켜야 함)' if '403' in err else ''))]


async def voice_rejoin(cl):
    """봇이 다시 켜지면 (업데이트 등) 전에 있던 음성채팅에 다시 들어감. 사람이 아무도 없으면 안 들어가고 잊음"""
    await asyncio.sleep(5)
    for jk, v in list((store.d.get('vjoin') or {}).items()):
        key, gid = jk.rsplit('|', 1)
        if CHAR_BOTS.get(key) is not cl:
            continue
        g = cl.get_guild(int(gid))
        vch = g.get_channel(v['ch']) if g else None
        bots = {x.user.id for x in CHAR_BOTS.values() if x.user} | set(BOT_OWNER)
        if not vch or not [u for u in vch.voice_states if u not in bots]:
            store.d['vjoin'].pop(jk, None)
            store.save()
            continue
        try:
            if g.voice_client:
                with contextlib.suppress(Exception):
                    await g.voice_client.disconnect(force=True)
            await vch.connect(self_deaf=True, timeout=60)
            if v.get('src'):
                VOICE_SRC[(key, g.id)] = set(v['src'])
            log.info('[음성채팅 다시 들어감] %s', key.split(':')[0])
            if roster.chars.get(key):
                vstat(roster.chars[key], '다시들어감')
        except Exception as e:
            warn('음성채팅 다시 못 들어감', e)


async def voice_loop():
    """음성채팅에 사람이 없으면 캐릭터 봇이 나감 (1분마다 봄)"""
    while True:
        await asyncio.sleep(60)
        bots = {cb.user.id for cb in CHAR_BOTS.values() if cb.user} | set(BOT_OWNER)
        for cb in {id(x): x for x in CHAR_BOTS.values()}.values():
            for vc in list(getattr(cb, 'voice_clients', [])):
                try:
                    if not [u for u in vc.channel.voice_states if u not in bots]:
                        k_ = next((k for k, x in CHAR_BOTS.items() if x is cb and f'{k}|{vc.guild.id}' in (store.d.get('vjoin') or {})), None)
                        if k_:
                            store.d['vjoin'].pop(f'{k_}|{vc.guild.id}', None)
                            VOICE_SRC.pop((k_, vc.guild.id), None)
                            store.save()
                        await vc.disconnect(force=True)
                except Exception as e:
                    warn('음성채팅 나가기 실패', e)


async def ac_voice(it, cur):
    return [app_commands.Choice(name=v, value=v) for v in VOICES if cur.lower() in v.lower()][:25]


@vgrp.command(name='목소리', description='캐릭터 목소리 바꾸기 (비우면 앱의 통화 목소리)')
@app_commands.rename(key='캐릭터', voice='목소리')
@app_commands.autocomplete(key=ac_all, voice=ac_voice)
async def cmd_voice(it: discord.Interaction, key: str, voice: str = ''):
    if not is_owner(it):
        return await deny(it)
    c = roster.chars.get(key)
    if not c:
        return await it.response.send_message('그런 캐릭터가 없어요.', ephemeral=True)
    vs = store.d.setdefault('voices', {})
    if voice:
        hit = [v for v in VOICES if v.lower() == voice.strip().lower()]
        if not hit:
            return await it.response.send_message('목록에 있는 목소리 이름으로 골라 주세요.', ephemeral=True)
        vs[key] = hit[0]
    else:
        vs.pop(key, None)
    store.save()
    await it.response.defer(ephemeral=True)
    now = await asyncio.to_thread(voice_name, c)
    await it.followup.send(f'{dname(c)} 목소리: {now}' + ('' if voice else ' (앱 통화 목소리)'), ephemeral=True)


tree.add_command(vgrp)
tree.add_command(ogrp)
tree.add_command(agrp)


@tree.command(name='사용량', description='오늘 AI 호출 횟수 (초기화: 오늘 횟수를 0으로)')
@app_commands.rename(reset='초기화')
async def cmd_use(it: discord.Interaction, reset: bool = False):
    if not is_owner(it):
        return await deny(it)
    await it.response.defer(ephemeral=True)          # 계정 정보 읽는 데 몇 초 걸릴 수 있음
    if reset:                                        # 오늘 횟수 · 토큰 0으로 (한도 다 썼을 때 다시 쓰기)
        store.d['usage'].pop(today(), None)
        NOTED.discard(today())
        store.save()
    u = store.d['usage'].get(today()) or {}
    ms = sorted((u.get('models') or {}).items(), key=lambda x: -x[1])
    mline = '\n'.join(f'· {m}: {n}번' for m, n in ms) or '· (아직 없음)'
    try:
        creds = await asyncio.to_thread(lambda: '\n'.join([f'· {n}: {cred_info(n)}' for n in roster.apps if n != 'dc'] +
                                                            [f'· {dname(c)}: {cred_info(c.app.name, f"{c.app.name}-{c.cid}")}' for c in roster.chars.values()
                                                             if app_creds(c.app.name, f"{c.app.name}-{c.cid}").get('who') == 'char']))
    except Exception as e:
        creds = f'· (못 읽음: {type(e).__name__})'
    setl = '\n'.join(f"· {dname(roster.chars[k])}: {', '.join(v)}" for k, v in (store.d.get('dc_models') or {}).items() if k in roster.chars)
    await it.followup.send(('오늘 횟수를 0으로 돌렸어요.\n\n' if reset else '') + f"오늘 {u.get('n', 0)} / {DAILY_MAX}번 · 입력 {u.get('in', 0):,} · 출력 {u.get('out', 0):,} · "
                                   f"생각 {u.get('think', 0):,} 토큰 · 실패 {u.get('fail', 0)} · 목소리 {u.get('tts', 0):,}자\n\n모델별 (성공한 호출)\n{mline}"
                                   + (f"\n\n디스코드 전용 모델\n{setl}" if setl else '\n\n디스코드 전용 모델: 없음 (앱 설정 그대로)')
                                   + f"\n\n구글 AI 계정 (앱마다)\n{creds}"
                                   + ('\n\n최근 답 실패\n' + '\n'.join(f'· {a} ({t}): {w}'[:300] for a, (t, w) in LAST_FAIL.items()) if LAST_FAIL else ''), ephemeral=True)


@tree.error
async def on_cmd_error(it, err):
    log.warning('[명령 오류] %s', type(err).__name__)


# ---------------------------------------------------------------- 주기 작업
async def refresh_loop():
    while True:
        await asyncio.sleep(REFRESH_EVERY)
        try:
            await asyncio.to_thread(roster.refresh)
            await start_char_bots()
            for key in list(CHAR_BOTS):                  # 프사 · 별명이 바뀌었거나 지난번에 못 바꿨으면 다시
                await fit_bot(key)
        except (SystemExit, Exception) as e:
            warn('캐릭터 새로 못 불러옴', e)


def gh(token, method, url, body=None):
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body else None,
                                 headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json',
                                          'User-Agent': 'discord-bot', 'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def export_once(token):
    """디스코드 기억 → discord 저장소 data/discord/<앱>-<캐릭터>.json (그 앱의 VAULT_KEY 로 암호화, 앱이 풀 수 있게)"""
    sent = store.d.setdefault('export_sent', {})
    n = 0
    for key in set(store.d['export']) | set(store.d.get('recent') or {}):
        c = roster.chars.get(key)
        if c and c.app.name == 'dc':                     # 사이트 캐릭터는 카톡 앱이 없음
            continue
        items, recent = store.d['export'].get(key) or [], recent_for(key)
        h = hashlib.sha1(json.dumps([items, recent], ensure_ascii=False).encode()).hexdigest()
        if not c or not (items or recent) or sent.get(key) == h:
            continue
        with LOCK:
            body = c.app.seal({'list': items, 'recent': recent, 'updated_at': datetime.now(KST).isoformat(timespec='seconds')})
        p = f'data/discord/{c.app.name}-{c.cid}.json'
        url = f'https://api.github.com/repos/{EXPORT_REPO}/contents/{p}'
        try:
            sha = gh(token, 'GET', url + '?ref=main').get('sha')
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            sha = None
        gh(token, 'PUT', url, dict({'message': 'discord memory', 'branch': 'main', 'content': base64.b64encode(body.encode()).decode()},
                                   **({'sha': sha} if sha else {})))
        sent[key] = h
        n += 1
    if n:
        store.save()
        log.info('디스코드 기억 %d개 올림', n)


async def export_loop():
    token = secrets_src.get('github-token', required=False)
    if not token:
        log.info('github-token 이 없어서 디스코드 기억은 VM 안에만 둠')
        return
    while True:
        await asyncio.sleep(EXPORT_EVERY)
        try:
            await asyncio.to_thread(export_once, token)
        except Exception as e:
            warn('디스코드 기억 못 올림', e)
        try:
            await asyncio.to_thread(status_once, token)
        except Exception as e:
            warn('상태 파일 못 올림', e)


TALK_PUT_N = [0, 0]      # talk 서버에 디스코드 기억 넣기 [성공, 실패]


def status_once(token):
    """봇 상태 (연결 됐는지만, 대화 내용 · 키 없음) → 이 저장소 data/status.json. 바뀌었을 때만"""
    st_ = {'apps': {n: (SYNC_NOTE.get(n) or ('ok' if n in SYNC_OK else '아직')) for n in roster.apps},
           'code': SYNC_OK.get('code', '?'), 'chars': len(roster.chars), 'voice': VSTAT,
           'opus': opus_ready(),
           'talk_put': 'ok' if TALK_PUT_N[0] and not TALK_PUT_N[1] else (f'실패 {TALK_PUT_N[1]}' if TALK_PUT_N[1] else '아직'),
           'fail': {k: f'{v[0]} {v[1]}'[:120] for k, v in LAST_FAIL.items()},
           'bots': dict(BOT_STATE),
           'alive': datetime.now(KST).strftime('%m-%d %H시'),
           'lag': f"2초 넘게 멈춤 {LAG['n']}번 · 최대 {LAG['max']}초" if LAG['n'] else '없음',       # 한 시간에 한 번은 새로 써서 봇이 살아 있는지 보이게
           'version': os.popen('git -C /opt/cotalk-discord rev-parse --short HEAD 2>/dev/null').read().strip()}
    h = hashlib.sha1(json.dumps(st_, sort_keys=True).encode()).hexdigest()
    if store.d.get('status_sent') == h:
        return
    url = f'https://api.github.com/repos/{EXPORT_REPO}/contents/data/status.json'
    try:
        sha = gh(token, 'GET', url + '?ref=main').get('sha')
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        sha = None
    body = json.dumps(dict(st_, at=datetime.now(KST).strftime('%m-%d %H:%M')), ensure_ascii=False, indent=1)
    gh(token, 'PUT', url, dict({'message': 'bot status', 'branch': 'main', 'content': base64.b64encode(body.encode()).decode()},
                               **({'sha': sha} if sha else {})))
    store.d['status_sent'] = h
    store.save()


# ---------------------------------------------------------------- 캐릭터 전용 봇 (있으면 웹훅 대신)
#   Secret Manager 에 discord-token-<앱> (예: discord-token-t, discord-token-cotalk) 이 있으면 그 캐릭터가 자기 봇으로 말함.
#   한 앱에서 캐릭터를 여러 개 쓸 땐 discord-token-<앱>-<캐릭터id>. 이 봇들은 메시지를 안 읽어서 권한 있는 인텐트 필요 없음
BOT_STATE = {}       # 캐릭터 → 전용 봇 상태 (상태 파일 · /진단 용, 토큰 값은 절대 안 넣음)


def bot_token(c):
    one = sum(1 for x in roster.chars.values() if x.app.name == c.app.name) == 1
    why = {}
    for n in [f'discord-token-{c.app.name}-{c.cid}'] + ([f'discord-token-{c.app.name}'] if one else []):
        v = secrets_src.get(n, required=False, why=why)
        if v:
            BOT_STATE[c.key] = '토큰 찾음, 켜는 중'
            return v
    codes = set(why.values())
    if c.app.name == 'dc' or 403 in codes:
        BOT_STATE[c.key] = '토큰 읽을 권한 없음 (Secret Manager 권한 단계)' if 403 in codes else \
                           ('토큰 비밀 없음' if codes <= {404} else f"토큰 못 읽음 ({', '.join(map(str, codes))})")
    return ''


async def fit_bot(key):
    """전용 봇의 프사 = 앱 프사, 서버 별명 = 디스코드 이름"""
    cb, c = CHAR_BOTS.get(key), roster.chars.get(key)
    if not cb or not c or not cb.is_ready():
        return
    av = store.d.setdefault('bot_av', {})
    img, h = avatar(c)
    if img and av.get(str(cb.user.id)) != h:
        try:
            await cb.user.edit(avatar=img)
            av[str(cb.user.id)] = h
            store.save()
        except discord.HTTPException as e:
            warn('전용 봇 프사 못 바꿈', e)
    for g in cb.guilds:
        if g.me and g.me.nick != dname(c):
            try:
                await g.me.edit(nick=dname(c)[:32])
            except discord.HTTPException as e:
                warn('전용 봇 별명 못 바꿈', e)


async def run_char_bot(key, token):
    cb = discord.Client(intents=discord.Intents(guilds=True, voice_states=True), allowed_mentions=discord.AllowedMentions.none())

    @cb.event
    async def on_ready():
        BOT_OWNER[cb.user.id] = key
        bots = store.d.setdefault('bots', {})
        if bots.get(str(cb.user.id)) != key:
            bots[str(cb.user.id)] = key
            store.save()
        BOT_STATE[key] = f'연결됨 · 서버 {len(cb.guilds)}개'
        await fit_bot(key)
        log.info('캐릭터 전용 봇 연결됨 · 서버 %d개', len(cb.guilds))
        asyncio.create_task(voice_rejoin(cb))

    @cb.event
    async def on_guild_join(g):
        await fit_bot(key)

    CHAR_BOTS[key] = cb
    try:
        await cb.start(token)
    except Exception as e:
        warn('캐릭터 전용 봇 못 켬', e)
        BOT_STATE[key] = f'못 켬 ({type(e).__name__})'
    finally:
        if CHAR_BOTS.get(key) is cb:
            CHAR_BOTS.pop(key, None)
            use_main_bot()
        with contextlib.suppress(Exception):
            await cb.close()


def use_main_bot():
    """/캐릭터 대표봇 으로 정한 캐릭터는 대표 봇(명령 받는 봇)이 직접 그 캐릭터로 말함 (그 캐릭터 전용 봇이 따로 있으면 그걸 씀)"""
    key = store.d.get('main_char') or ''
    for k, cb in list(CHAR_BOTS.items()):
        if cb is client and k != key:
            CHAR_BOTS.pop(k)
    if client.user:
        BOT_OWNER.pop(client.user.id, None)
    if key and key in roster.chars and CHAR_BOTS.get(key, client) is client and client.user:
        CHAR_BOTS[key] = client
        BOT_OWNER[client.user.id] = key
        bots = store.d.setdefault('bots', {})
        if bots.get(str(client.user.id)) != key:
            bots[str(client.user.id)] = key
            store.save()


async def start_char_bots():
    """아직 전용 봇이 없는 캐릭터의 토큰을 찾아서 켬 (같은 캐릭터는 10분에 한 번만 찾아봄)"""
    now = asyncio.get_running_loop().time()
    for key, c in list(roster.chars.items()):
        if (key in CHAR_BOTS and CHAR_BOTS[key] is not client) or now - BOT_TRIED.get(key, -1e9) < 600:
            continue
        BOT_TRIED[key] = now
        tok = await asyncio.to_thread(bot_token, c)
        if tok:
            asyncio.create_task(run_char_bot(key, tok))


@client.event
async def on_guild_join(g):
    try:
        tree.copy_global_to(guild=g)
        await tree.sync(guild=g)
    except discord.HTTPException as e:
        warn('명령 등록 못 함', e)


@client.event
async def on_ready():
    for g in client.guilds:
        try:
            tree.copy_global_to(guild=g)
            await tree.sync(guild=g)
        except discord.HTTPException as e:
            warn('명령 등록 못 함', e)
    for ch_id, hooks in store.d['hooks'].items():
        for key, info in hooks.items():
            HOOK_OWNER[int(info['id'])] = key
    asyncio.create_task(voice_rejoin(client))
    if not getattr(client, '_loops', False):
        client._loops = True
        asyncio.create_task(refresh_loop())
        asyncio.create_task(export_loop())
        asyncio.create_task(talk_export_loop())
        asyncio.create_task(lag_watch())
        asyncio.create_task(app_watch_loop())
        asyncio.create_task(start_char_bots())
        asyncio.create_task(voice_loop())
    use_main_bot()
    if store.d.get('main_char'):
        asyncio.create_task(fit_bot(store.d['main_char']))
    log.info('디스코드 연결됨 · 서버 %d개', len(client.guilds))


def main():
    global roster, store
    os.makedirs(STATE_DIR, exist_ok=True)
    if not OWNER:
        log.warning('OWNER_DISCORD_ID 가 없어요. 슬래시 명령을 아무도 못 씀')
    roster = Roster(STATE_DIR)
    roster.refresh()
    store = Store(STATE_DIR, roster.apps['t'].ensure_key())
    for hooks in store.d['hooks'].values():
        for key, info in hooks.items():
            HOOK_OWNER[int(info['id'])] = key
    for uid, key in (store.d.get('bots') or {}).items():          # 예전에 쓴 전용 봇 (다시 켜지기 전 대화 기록도 알아보게)
        BOT_OWNER[int(uid)] = key
    client.run(secrets_src.get('discord-token'), log_handler=None)


if __name__ == '__main__':
    main()
