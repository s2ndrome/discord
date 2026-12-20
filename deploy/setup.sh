#!/bin/bash
# Google Cloud VM (Ubuntu 24.04, e2-micro) 에서 한 번: sudo bash setup.sh
# 비밀은 여기 없음 — Secret Manager 에서 봇이 시작할 때 읽음
set -euo pipefail
REPO=https://github.com/s2ndrome/discord
APP=/opt/cotalk-discord
STATE=/var/lib/cotalk-discord

apt-get update -qq
apt-get install -y -qq git python3-venv libopus0 >/dev/null

if [ ! -f /swapfile ]; then                      # e2-micro 는 메모리 1GB → 설치 중 모자라지 않게 스왑 1GB
  fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap -q /swapfile && swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

id cotalkbot >/dev/null 2>&1 || useradd --system --home-dir "$STATE" --shell /usr/sbin/nologin cotalkbot
mkdir -p "$STATE" && chown cotalkbot:cotalkbot "$STATE" && chmod 700 "$STATE"

[ -d "$APP/.git" ] || git clone -q --depth 1 "$REPO" "$APP"
python3 -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install -q --upgrade pip
"$APP/.venv/bin/pip" install -q -r "$APP/requirements.txt"

if [ ! -f /etc/cotalk-discord.env ]; then        # 비밀 아닌 설정만
  cat > /etc/cotalk-discord.env <<'ENV'
# 내 디스코드 계정 ID (디스코드 설정 → 고급 → 개발자 모드 켜기 → 내 프로필 오른쪽 클릭 → ID 복사)
OWNER_DISCORD_ID=
# cotalk 에서 가져올 캐릭터 (이름 · 본명, 쉼표로)
COTALK_ONLY=코드,이동하
# 하루 최대 AI 호출 횟수 (답 + 기억 정리)
DAILY_MAX=150
STATE_DIR=/var/lib/cotalk-discord
ENV
  chmod 644 /etc/cotalk-discord.env
fi

install -m 644 "$APP"/deploy/cotalk-discord.service "$APP"/deploy/cotalk-discord-update.service "$APP"/deploy/cotalk-discord-update.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now cotalk-discord-update.timer >/dev/null
systemctl enable cotalk-discord >/dev/null

if grep -qE '^OWNER_DISCORD_ID=[0-9]+' /etc/cotalk-discord.env; then
  systemctl restart cotalk-discord
  echo "봇 시작함. 상태 보기: sudo systemctl status cotalk-discord"
else
  echo "설치 끝. 이제 sudo nano /etc/cotalk-discord.env 에서 OWNER_DISCORD_ID 를 채우고"
  echo "sudo systemctl restart cotalk-discord 로 시작하세요."
fi
