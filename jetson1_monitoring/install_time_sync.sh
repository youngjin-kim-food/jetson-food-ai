#!/bin/bash
# 젯슨1 시간 동기화 서비스 설치 (젯슨2 jetson2/status 의 시각으로 맞춤)
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
UNIT="$DIR/systemd/jetson1-time-sync.service"

sudo install -m 644 "$UNIT" /etc/systemd/system/jetson1-time-sync.service
sudo systemctl daemon-reload
sudo systemctl enable --now jetson1-time-sync.service
sleep 3
systemctl --no-pager --lines=5 status jetson1-time-sync.service || true
echo "기록: $DIR/time_sync_logs/"
