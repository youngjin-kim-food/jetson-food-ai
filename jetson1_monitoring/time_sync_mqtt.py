#!/usr/bin/env python3
"""젯슨1 시간 동기화 (MQTT, root 서비스).

젯슨1은 현장에서 인터넷(와이파이)이 없어 NTP 가 안 되고 RTC 배터리도 없어 재부팅하면 시계가
과거로 돌아감. 같은 브로커에 젯슨2가 2초마다 보내는 jetson2/status 의 timestamp 로 시계를 맞춤.

- 젯슨2가 "NTP 동기화됨"(time_synced)을 보낼 때만 맞춤. 값이 없으면(구버전) 뒤로 1시간 넘게는 안 돌림
- 처음 맞출 때까지 30초마다, 이후 10분마다 확인. 2초 이상 차이 날 때만 시계 변경
- 맞출 때마다 /var/lib/systemd/timesync/clock 갱신 → 재부팅해도 마지막으로 맞춘 시각부터 시작
- 기록: time_sync_logs/time_sync_날짜.log ("[시각] 시간 맞춤 (+1820초, 기준: 젯슨2)")
"""

import glob
import json
import os
import sys
import time
from datetime import datetime

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(SCRIPT_DIR, "config_jetson1_web.json")
LOG_DIR = os.path.join(SCRIPT_DIR, "time_sync_logs")
TIMESYNC_CLOCK = "/var/lib/systemd/timesync/clock"


def _add_owner_site_packages() -> None:
    # root 로 실행되지만 paho 는 사용자 계정에 설치돼 있음 (시스템 설치 안 함)
    try:
        import pwd
        home = pwd.getpwuid(os.stat(SCRIPT_DIR).st_uid).pw_dir
    except Exception:
        return
    ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    for path in glob.glob(os.path.join(home, ".local", "lib", ver, "site-packages")):
        if path not in sys.path:
            sys.path.append(path)


_add_owner_site_packages()
import paho.mqtt.client as mqtt  # noqa: E402

FIRST_INTERVAL_SEC = 30
INTERVAL_SEC = 600
MIN_OFFSET_SEC = 2.0
MAX_BACKWARD_UNSYNCED_SEC = 3600


def load_config() -> dict:
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[시간 동기화] 설정 읽기 실패: {e}")
        return {}


def write_log(line: str) -> None:
    print(line, flush=True)
    try:
        new_dir = not os.path.isdir(LOG_DIR)
        os.makedirs(LOG_DIR, exist_ok=True)
        path = os.path.join(LOG_DIR, f"time_sync_{datetime.now().strftime('%Y-%m-%d')}.log")
        new_file = not os.path.exists(path)
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {line}\n")
        # root 로 만든 파일도 사용자가 지울 수 있게 소유자를 맞춤
        st = os.stat(SCRIPT_DIR)
        for p, created in ((LOG_DIR, new_dir), (path, new_file)):
            if created:
                os.chown(p, st.st_uid, st.st_gid)
    except Exception as e:
        print(f"[시간 동기화] 기록 실패: {e}", flush=True)


def touch_timesync_clock() -> None:
    try:
        if not os.path.exists(TIMESYNC_CLOCK):
            os.makedirs(os.path.dirname(TIMESYNC_CLOCK), exist_ok=True)
            open(TIMESYNC_CLOCK, "a").close()
        os.utime(TIMESYNC_CLOCK, None)
    except Exception as e:
        print(f"[시간 동기화] 시계 기준 파일 갱신 실패: {e}", flush=True)


def decide(remote_ts: float, local_ts: float, remote_synced) -> tuple:
    """(적용할 offset 또는 None, 이유) 반환."""
    offset = remote_ts - local_ts
    if remote_synced is False:
        return None, "젯슨2 시계도 동기화 안 됨"
    if abs(offset) < MIN_OFFSET_SEC:
        return None, "차이 없음"
    if remote_synced is None and offset < -MAX_BACKWARD_UNSYNCED_SEC:
        return None, f"젯슨2 시계가 {-offset:.0f}초 과거 (동기화 여부 모름) → 무시"
    return offset, ""


class TimeSync:
    def __init__(self, config: dict):
        self.topic = config.get("time_sync_topic", config.get("mqtt_topic_jetson2_status", "jetson2/status"))
        self.next_check = 0.0
        self.synced_once = False
        self.last_skip_reason = None

    def on_message(self, client, userdata, msg) -> None:
        now_mono = time.monotonic()
        if now_mono < self.next_check:
            return
        try:
            payload = json.loads(msg.payload.decode("utf-8"))
            # timestamp 는 초 단위로 잘린 값 → 평균 0.5초 보정
            remote_ts = datetime.strptime(payload["timestamp"], "%Y-%m-%d %H:%M:%S").timestamp() + 0.5
        except Exception:
            return
        remote_synced = payload.get("time_synced")
        offset, reason = decide(remote_ts, time.time(), remote_synced)

        if offset is not None:
            try:
                time.clock_settime(time.CLOCK_REALTIME, time.time() + offset)
            except Exception as e:
                write_log(f"시간 맞춤 실패 ({e})")
                self.next_check = now_mono + FIRST_INTERVAL_SEC
                return
            write_log(f"시간 맞춤 ({offset:+.0f}초, 기준: 젯슨2)")
            reason = ""
        elif reason != "차이 없음" and reason != self.last_skip_reason:
            write_log(f"시간 맞춤 안 함: {reason}")
        self.last_skip_reason = reason

        if offset is not None or reason == "차이 없음":
            if not self.synced_once:
                self.synced_once = True
                if offset is None:
                    write_log("시간 확인: 젯슨2와 일치")
            touch_timesync_clock()
        self.next_check = now_mono + (INTERVAL_SEC if self.synced_once else FIRST_INTERVAL_SEC)


def main() -> None:
    config = load_config()
    broker = config.get("mqtt_broker", "localhost")
    port = int(config.get("mqtt_port", 1883))
    sync = TimeSync(config)

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="jetson1_time_sync")

    def on_connect(client, userdata, flags, reason_code, properties=None):
        # 재연결 때마다 다시 구독
        client.subscribe(sync.topic, qos=0)
        print(f"[시간 동기화] MQTT 연결 {broker}:{port}, 구독 {sync.topic}", flush=True)

    client.on_connect = on_connect
    client.on_message = sync.on_message
    client.reconnect_delay_set(min_delay=5, max_delay=60)
    write_log(f"시작 (브로커 {broker}:{port}, 토픽 {sync.topic})")
    while True:
        try:
            client.connect(broker, port, keepalive=30)
            break
        except Exception as e:
            print(f"[시간 동기화] 브로커 연결 실패, 30초 후 재시도: {e}", flush=True)
            time.sleep(30)
    client.loop_forever(retry_first_connection=False)


if __name__ == "__main__":
    main()
