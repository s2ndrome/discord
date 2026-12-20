#!/bin/bash
# discord 저장소 main 최신본 받기 → bot/ · deploy/ · requirements.txt 가 바뀌었을 때만 설치 · 다시 시작
set -euo pipefail
APP=/opt/cotalk-discord
cd "$APP"
# 음성채팅에서 소리 내기에 필요한 libopus (없을 때만 설치)
dpkg -s libopus0 >/dev/null 2>&1 || { apt-get update -qq && apt-get install -y -qq libopus0 >/dev/null && systemctl restart cotalk-discord; }
old=$(git rev-parse HEAD)
git fetch -q --depth 1 origin main
git reset -q --hard FETCH_HEAD
new=$(git rev-parse HEAD)
[ "$old" = "$new" ] && exit 0
changed=$(git diff --name-only "$old" "$new" 2>/dev/null || echo bot/)
if echo "$changed" | grep -qE '^(bot/|deploy/|requirements\.txt)'; then
  "$APP/.venv/bin/pip" install -q -r requirements.txt
  install -m 644 deploy/cotalk-discord.service deploy/cotalk-discord-update.service deploy/cotalk-discord-update.timer /etc/systemd/system/
  systemctl daemon-reload
  systemctl restart cotalk-discord-update.timer
  systemctl restart cotalk-discord
  echo "새 코드로 다시 시작함"
fi
