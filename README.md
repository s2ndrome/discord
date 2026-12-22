# t · cotalk 캐릭터 디스코드 봇

t 의 캐릭터와 cotalk 의 **코드(이동하)** 가 디스코드 채널에서 앱의 단체 디엠방 규칙 그대로 대화하는 봇.
Google Cloud 의 작은 VM(e2-micro, 항상 무료 등급)에서 24시간 돌림. GitHub Actions 는 안 씀.

## ■ 어떻게 돌아가나

- 봇이 talk 저장소(비공개)에서 `t/`, `cotalk/` 의 `.github/scripts/ai.py` 를, talk 서버(Cloud Run) 파일 API 에서 암호화된 `data/*.json` · `data/chars/<캐릭터>/*.json` 을 받아 와 (5분마다, 바뀐 것만), 그 `ai.py` 를 그대로 불러서 씀
  - 단체방 함수 `sb_grp_write` 그대로: `GRP_RULE` · `sfw` (설정의 NSFW 지침 빼기. 채널마다 `/수위` 로 바꿈) · `grp_dup` (비슷한 말 버리기) · 메시지 1~8개 랜덤 (적은 개수가 더 자주) · 이모티콘 · 사진
  - 바꾸는 건 `GRP_RULE` 첫 줄 "인스타그램 단체 디엠방" → "디스코드 서버의 채널" 하나뿐 (실행 중에만, 앱 코드는 안 건드림)
  - 앱마다 `VAULT_KEY` 가 달라도 됨 (모듈마다 열쇠를 따로 끼움)
- 사람이 말하면 6초쯤 기다렸다가 (연달아 쓰는 것 기다림) 답함. 이름이 불린 캐릭터는 꼭, 나머지는 확률로
- 캐릭터끼리도 받아침. 사람 말 없이 캐릭터 메시지가 8개(`GRP_BOT_MAX`) 쌓이면 쉼
- 캐릭터마다 **전용 봇**이 있으면 그 봇으로 말함 (각자 '입력 중' 표시 · @멘션 · 멤버 목록). 없으면 웹훅으로 (이름 · 프사는 보이지만 '입력 중' 은 대표 봇 이름) → 아래 "캐릭터 전용 봇"
- 디스코드에선 앱 이모티콘을 안 씀. 사람이 보낸 디스코드 스티커는 "그림 이모티콘, 실제 사진 아님"으로 읽음
- 사람이 올린 사진 · 디스코드 스티커 · 서버 이모지는 AI 가 직접 봄 (그 캐릭터가 마지막으로 말한 뒤 것 최근 4개, 저장 안 함). 스티커 · 이모지는 이름도 같이 넘기고 "실제 사진 아님"으로 표시
- 이름을 부르거나, @전용봇 멘션, 캐릭터 말에 답장하면 그 캐릭터가 꼭 답함
- 캐릭터도 이 서버의 이모지(`{이름}` → 진짜 이모지로 바꿔 보냄)와 스티커(`[서버스티커=이름]`, 한 차례 1개)를 씀. 스티커는 전용 봇 · 대표봇으로 말하는 캐릭터만 (웹훅은 스티커를 못 보냄)
- 사진은 앱에서 카톡 사진(`chat_img`)을 켠 캐릭터만, 한 차례에 1장
- AI 는 각 캐릭터 설정의 `light` 모델 (앱 단체방과 같음). 키는 앱마다: `gemini-key-<앱>` · `vertex-json-<앱>` 비밀이 있으면 그 앱은 그것만 씀 (VM 계정 안 씀). 없으면 VM 서비스 계정으로 버텍스 접속
- 봇의 `@everyone` · 멘션은 전부 꺼 둠

## ■ 기억

| | 내용 |
|---|---|
| 앱 기억 → 디스코드 | 채널마다 `/기억` 으로 고름. **요약만**(기본, 장기 기억만) · 전부(장기 + 최근 일) · 안 씀. 디스코드는 다른 사람도 보니까 기본은 "요약만" |
| 디스코드 안 기억 | 최근 대화는 매번 디스코드에서 다시 읽음. 정리 안 된 대화가 60개 넘으면 앞부분을 요약해 채널 기억으로 (VM 디스크에 암호화) |
| 디스코드 → 앱 기억 | 캐릭터마다 그 앱의 `VAULT_KEY` 로 암호화해서 이 저장소 `data/discord/<앱>-<캐릭터>.json` 에 올림 (`github-token` 비밀이 있을 때, 10분마다 · 바뀐 게 있을 때만). 요약 + **요약 전 최근 대화 40줄(3일 안)**. t · cotalk 의 `ai.py` 가 최근 대화는 카톡 프롬프트에 "최근 디스코드 대화"로 바로 넣고, 요약은 기억 정리 때 장기 기억에 합침 |
| 앱 → 디스코드 (바로) | `/기억` 을 **전부** 로 한 채널에서만: 앱 카톡의 최근 하루 대화 12줄도 캐릭터에게 보여 줌 (단체방 사람들은 모르는 얘기로) |

`data/discord/*.json` 모양 (복호화하면): `{"list": [{"from", "upto", "ch", "summary", "at"}], "updated_at"}` — 앱의 단기 기억 한 칸과 같은 모양.

## ■ 처음 설정 (한 번만)

### 1. 디스코드 봇 만들기

1. https://discord.com/developers/applications → **New Application** (이름 아무거나)
2. 왼쪽 **Bot** → **Reset Token** → 나온 토큰을 복사해서 **바로 3번의 Secret Manager 값 칸에만** 붙여 넣기 (채팅 · 메모장 · 코드에 두지 말 것)
3. 같은 화면 아래 **Privileged Gateway Intents** 에서 **MESSAGE CONTENT INTENT** 켜기 → Save
4. 왼쪽 **OAuth2 → URL Generator**
   - Scopes: `bot`, `applications.commands`
   - Bot Permissions: View Channels · Send Messages · Send Messages in Threads · Read Message History · Manage Webhooks · Attach Files
   - 맨 아래 나온 주소로 들어가서 내 서버에 초대
5. 내 디스코드 ID: 디스코드 설정 → 고급 → **개발자 모드** 켜기 → 내 프로필 오른쪽 클릭 → **ID 복사** (비밀 아님, 4번에서 씀)

### 2. Google Cloud VM 만들기 (Vertex 쓰는 그 프로젝트에서)

1. **IAM 및 관리자 → 서비스 계정 → 서비스 계정 만들기**: 이름 `cotalk-discord-bot`, 역할 두 개
   - `Vertex AI 사용자`
   - `Secret Manager 보안 비밀 접근자`
2. **Compute Engine → VM 인스턴스 → 인스턴스 만들기**
   - 리전: `us-west1` · `us-central1` · `us-east1` 중 하나 (이 세 곳만 항상 무료)
   - 머신: **e2-micro**
   - 부팅 디스크: **Ubuntu 24.04 LTS**, 표준 영구 디스크, 30GB 이하
   - 보안 → 서비스 계정: 1번에서 만든 `cotalk-discord-bot`, 액세스 범위: **모든 Cloud API에 대한 전체 액세스 허용**
   - 방화벽(HTTP · HTTPS 허용)은 안 켜도 됨 (봇은 밖으로만 접속)
3. **결제 → 예산 및 알림**에서 월 1~2달러 예산 알림을 걸어 두기 (무료 범위를 넘으면 메일이 옴)

### 3. 비밀 넣기 (Secret Manager)

**보안 → Secret Manager** (처음이면 API 사용 설정) → **보안 비밀 만들기** 를 이름별로. 값은 "보안 비밀 값" 칸에 붙여 넣기.

| 이름 (정확히) | 값 |
|---|---|
| `discord-token` | 1번에서 받은 봇 토큰 |
| `vault-key-t` | t 앱 설정 화면에서 만든 열쇠 (t 저장소 Secret `VAULT_KEY` 에 넣었던 것과 같은 값) |
| `vault-key-cotalk` | cotalk 앱 설정 화면에서 만든 열쇠 (cotalk 저장소 Secret `VAULT_KEY` 와 같은 값) |
| `discord-token-t` · `discord-token-cotalk` (선택) | 캐릭터 전용 봇 토큰 (아래 "캐릭터 전용 봇") |
| `gemini-key-t` · `gemini-key-cotalk` (선택) | 그 앱만 따로 쓸 AI Studio 키 (여러 개면 쉼표로, 4개까지). 앱 저장소 Secret `GEMINI_API_KEY` 에 넣은 것과 같은 키를 써도 됨 |
| `vertex-json-t` · `vertex-json-cotalk` (선택) | 그 앱만 따로 쓸 버텍스 서비스 계정 JSON 파일 내용 전체 (다른 구글 계정 · 프로젝트의 크레딧을 쓸 때). 그 계정에 `Vertex AI 사용자` 역할 필요 |
| `github-token` | talk 저장소에서 앱 코드를 받고, 디스코드 기억을 이 저장소에 올릴 때. GitHub → Settings → Developer settings → Fine-grained tokens → Only select repositories: `s2ndrome/discord`, `s2ndrome/talk`, Permissions → Contents: Read and write |
| `APP_TOKEN_T` · `APP_TOKEN_COTALK` | talk 서버 비밀번호 (talk 의 setup.sh 가 같은 프로젝트에 이미 만든 것. VM 계정에 이 두 비밀의 접근 권한만 있으면 됨) |

GitHub Secrets 에 넣은 값은 다시 볼 수 없으니, 처음 만든 곳(앱 설정 화면)에서 다시 복사해야 함.

### 4. VM 에 설치

VM 목록에서 **SSH** 버튼 (브라우저 창이 열림) →

```bash
curl -fsSL https://raw.githubusercontent.com/s2ndrome/discord/main/deploy/setup.sh -o setup.sh
sudo bash setup.sh
sudo nano /etc/cotalk-discord.env      # OWNER_DISCORD_ID= 뒤에 1-5 의 내 ID (Ctrl+O 저장, Ctrl+X 나가기)
sudo systemctl restart cotalk-discord
sudo systemctl status cotalk-discord   # active (running) 이면 됨
```

로그 보기: `sudo journalctl -u cotalk-discord -n 50` (오류 종류 · 개수만 찍힘)

코드는 10분마다 이 저장소 main 에서 새로 받아서, 봇 코드가 바뀌었으면 알아서 다시 시작함 (기억 파일만 바뀐 건 무시).

### 5. 디스코드에서 쓰기 (나만 쓸 수 있음)

| 명령 | 하는 일 |
|---|---|
| `/캐릭터 목록` | 불러온 캐릭터와 이 채널에 있는 캐릭터 |
| `/캐릭터 넣기` | 이 채널에 캐릭터 넣기 (t · cotalk 캐릭터를 같이 넣어도 됨) |
| `/캐릭터 빼기` | 빼기 |
| `/캐릭터 주인` | 이 캐릭터가 주인으로 대할 사람 |
| `/캐릭터 이름` | 디스코드에서만 쓸 이름 (전용 봇은 서버 별명도 바뀜) |
| `/캐릭터 프사` | 디스코드에서만 쓸 프사 (사진 첨부. 비우면 앱 프사로) |
| `/캐릭터 모델` | 디스코드에서만 쓸 모델 |
| `/캐릭터 말수` | 이름을 안 불렀을 때 끼어들 확률 (0~100, 기본 55) |
| `/캐릭터 대표봇` | 대표 봇이 직접 이 캐릭터로 말하기 |
| `/기억` | 이 채널에서 앱 기억을 얼마나 쓸지 |
| `/수위` | 이 채널의 수위 지침: 지침 없음(기본, 앱 수위 지침은 뺌) · 간접 서술(예전 방식) · 앱 수위 지침 그대로 |
| `/수위지침` | 이 방의 수위 지침을 직접 써 넣기 (입력창이 뜸, 3000자까지, 비우면 지움). 방의 캐릭터 전부에게 들어감 |
| `/기억보기` | 이 채널의 디스코드 기억 (요약들) 보기, 나만 보임 |
| `/진단` | 캐릭터마다 AI 접속 시험 (구글이 준 오류 문구까지 보임) |
| `/음성 들어가기` · `/음성 나가기` | 서버의 누구나 (친구도) 쓸 수 있음. 내가 있는 음성채팅에 캐릭터 봇이 들어옴 · 나감 (전용 봇 · 대표봇이 있는 캐릭터만, 사람 말은 못 들음. 사람이 다 나가면 1분 안에 알아서 나감). `읽기`(기본 켬)면 명령을 쓴 글 채널 · 그 음성채팅 채팅창에서 그 캐릭터가 한 말을 목소리로 읽음 (구글 Cloud Text-to-Speech Chirp 3 HD 한국어, 메시지마다 앞 300자, 이모지 · 링크는 뺌) |
| `/음성 목소리` | 캐릭터 목소리 바꾸기 (Charon · Puck · Kore … 30가지, 비우면 앱의 통화 목소리). 쓴 글자 수는 `/사용량` 에 |
| `/사용량` | 오늘 AI 호출 횟수 · 토큰 · 모델별 횟수 · 앱마다 쓰는 구글 AI 계정 |

스레드는 따로 정하지 않으면 부모 채널 설정을 따름.

### 6. 캐릭터 전용 봇 (선택)

대표 봇(명령 · 읽기 담당)은 그대로 두고, 캐릭터마다 말만 하는 봇을 하나씩 더 만듦.

- **대표 봇을 캐릭터 하나로 쓰기**: `/캐릭터 대표봇` 에서 캐릭터를 고르면 대표 봇이 직접 그 캐릭터로 말함 (프사 · 서버 별명도 그 캐릭터로). 그러면 전용 봇은 나머지 캐릭터 것만 만들면 됨. 별명을 바꾸려면 서버 설정 → 역할 → 대표 봇 역할 → **별명 변경** 권한이 켜져 있어야 함

1. https://discord.com/developers/applications → **New Application** → 이름을 캐릭터 이름으로 (예: `오빠`)
2. **Bot** → Public Bot 끄기 → **Reset Token** → 토큰을 Secret Manager 에 바로 붙여 넣기 (이름: t 캐릭터는 `discord-token-t`, cotalk 코드는 `discord-token-cotalk`). 인텐트는 아무것도 안 켜도 됨
3. **General Information** 의 **Application ID** 를 복사 → 아래 주소의 `앱ID` 자리에 넣고 열어서 서버에 초대
   `https://discord.com/oauth2/authorize?client_id=앱ID&scope=bot&permissions=274945116160`
   (채널 보기 · 메시지 보내기 · 스레드에 보내기 · 파일 첨부 · 기록 보기 · 별명 바꾸기)
4. VM SSH 에서 `sudo systemctl restart cotalk-discord` (안 해도 1시간 안에 알아서 켜짐)

프사는 앱 프사(또는 `/캐릭터 프사`)로, 서버 별명은 디스코드 이름으로 봇이 알아서 맞춤.

## ■ 비용

| 항목 | 비용 |
|---|---|
| VM (e2-micro, 위 세 리전, 30GB 표준 디스크) | 항상 무료 등급 안이면 0원. 외부 IP 요금이 붙을 수 있으니 첫 주에 결제 보고서 확인 |
| Secret Manager | 비밀 버전 6개까지 무료, 넘으면 1개에 한 달 0.06달러 (약 80원) · 읽기는 무료 범위 |
| GitHub Actions | 0분 (안 씀) |
| Vertex AI | 답 한 번 = 앱 단체방에서 한 번 말하는 것과 같음. Flash 급 모델이면 대략 1번에 5~15원. 하루 최대 `DAILY_MAX`(기본 150)번에서 멈춤 |

## ■ 지키는 것

- 비밀은 Secret Manager 에만. 코드 · 로그 · 파일에 안 남김
- 로그에는 오류 종류 · 개수만 (대화 · 채널 이름 · 토큰 없음)
- 저장소에 올리는 건 암호화된 것만 (`ENC1.` 형식). 받아 온 앱 데이터는 VM 의 `/var/lib/cotalk-discord` 에만 (주인만 읽기)

## 목소리로 읽기 준비 (한 번)

- 구글 클라우드에서 **Cloud Text-to-Speech API** 를 켜야 함: 앱 전용 `vertex-json-<앱>` 이 있으면 그 JSON 의 프로젝트, 없으면 VM 프로젝트.
- VM 에 소리 부품 `libopus0` 이 필요함: `update.sh` 가 없으면 알아서 설치함.
- 비용: Chirp 3 HD 는 글자 수로 매김 (구글 가격표 기준 100만 자당 약 30달러, 무료 한도는 구글 가격표 확인). 읽는 건 메시지마다 앞 300자까지.

## 카톡(앱) ↔ 디스코드 바로 연동

| 어디서 | 이렇게 말하면 | 일어나는 일 |
|---|---|---|
| 디스코드 | "카톡 봐 / 카톡 확인해 / 카톡 봤어?" | 그 캐릭터의 앱 카톡 파일을 talk 서버에서 바로 받아 최근 카톡(3일, 25줄)을 보고 답함 |
| 디스코드 | "카톡 보내 / 카톡 해 줘" | 디스코드에선 짧게 대답하고, talk 서버에 `dcnudge` 실행 요청 → 앱에서 캐릭터가 먼저 카톡을 보냄 (알림도 옴) |
| 앱 카톡 | "디코 봤어? / 디스코드 확인해" | 봇이 30초마다 디스코드 기억을 talk 서버의 `data/discord.json` (`data/chars/<id>/discord.json`) 에 넣어 둬서 앱이 바로 앎 |
| 앱 카톡 | "디코에 말해 / 디스코드 가서 인사해" | 봇이 40초마다 카톡 파일을 보고, 그 캐릭터가 마지막으로 말한 디스코드 채널에 와서 말함 |

캐릭터 이름을 부르거나(멘션 · 답장 포함) 방에 캐릭터가 하나뿐일 때만 반응함.
