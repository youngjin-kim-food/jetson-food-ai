# 솥 사진과 로봇 값 수집

Jetson #1(`jetson1_monitoring/JETSON1_web.py`)이 조리 한 번마다 솥 사진과 로봇 값을 폴더 하나에 모으고, 작업 PC가 밤에 가져온다. 국 상태 변화 예측과 조리 완료 판정 AI 학습에 쓴다.

| 항목 | 값 |
|---|---|
| 사진 | 1초에 한 장, 1920x1536, JPEG 품질 90 (한 장 약 0.4~0.6MB) |
| 로봇 값 | MQTT `HR/Status`의 메뉴, 단계, 화력, 회전, 온도, 시간 (약 1초에 한 번) |
| 솥과 카메라 | `pot1` = 볶음 왼쪽 = `camera_0`, `pot2` = 볶음 오른쪽 = `camera_1` |
| 하루 양 | 보통 3GB, 많은 날 11GB (과거 로봇 기록으로 계산) |

## 시작과 끝

시작은 단계가 투입·조리·물공급으로 바뀔 때, 솥이 가열될 때(수동 조리 포함), 대시보드의 녹화 버튼을 눌렀을 때다. 세척과 틸팅은 저장하지 않는다.

| 끝나는 때 | `end_reason` |
|---|---|
| 가열도 단계도 없이 2분 | `finished` |
| 단계 표시만 남고 가열과 조작이 10분 없음 | `stage_idle` |
| 다음 메뉴 시작 | `next_recipe` |
| 세척·틸팅 시작 | `tool` |
| 배출 뒤 20초 | `discharged` |
| 로봇 메시지가 3분 끊김 | `robot_silent` |
| 가열 표시인데 값이 4시간 그대로 (1시간부터는 10초에 한 장) | `steady` |
| 녹화 버튼 (버튼으로 시작한 것은 최대 3시간) | `user`, `time_limit` |
| 프로그램 종료, 전원 차단 | `program_stop`, `interrupted` |
| 빈 공간 20GB 미만 | `disk_low` |

전원이 갑자기 꺼지면 다음에 켜질 때 온전한 사진만 남겨 정리한다. 자동으로 지우는 기능은 없다.

## 폴더 모양

```
~/AI_Data/PotData/
├── recording/      # 기록 중
└── done/           # 끝난 조리. 작업 PC가 가져가는 곳
    └── session_YYYYMMDD_HHMMSS_pot1_ab12/
        ├── session.json      # 메뉴, 시작·끝 시각, 끝난 이유, 단계 변화(timeline)
        ├── manifest.jsonl    # 사진마다 시각, 경로, 크기
        ├── robot.csv         # 로봇 값
        └── camera_0/000001.jpg ...
```

- 사진과 로봇 값은 `elapsed_s`(기록 시작부터 지난 초)로 맞춘다.
- `host_recv_ts`는 UTC다. 젯슨 시계가 틀린 채 시작했으면 `session.json`의 `clock.stepped_s`를 더한 값이 실제 시각이다.
- `auto`가 `false`면 사람이 직접 가열한 것이고, 메뉴 이름은 로봇 화면에 떠 있던 값이라 실제와 다를 수 있다.

## 설정 (`jetson1_monitoring/config_jetson1_web.json`)

| 키 | 뜻 |
|---|---|
| `stirfry_save_enabled` | 수집 켜기 |
| `stirfry_save_dir` | 저장 위치 (홈 폴더 기준) |
| `stirfry_photo_interval_sec` | 사진 간격(초) |
| `stirfry_jpeg_quality` | JPEG 품질 |
| `stirfry_min_free_gb` | 빈 공간이 이보다 적으면 멈춤 |
| `recording_delay_after_discharge` | 배출 뒤 더 찍는 시간(초) |

판단 기준 시간은 `jetson1_monitoring/pot_recorder.py` 맨 위에 있다. 고친 뒤에는 `cd jetson1_monitoring && python3 test_pot_recorder.py`로 확인한다 (약 8초).

## 작업 PC로 가져오기

`scripts/pull_pot_data.py`가 `done`에서 아직 없는 조리만 받는다. 사진 수와 크기가 목록과 맞을 때만 받을 폴더에 넣고, 끊기면 다음에 이어 받는다. 젯슨의 파일은 지우지 않는다.

1. `~/.config/pot-pull.json`을 만든다. 주소가 들어가므로 저장소에 올리지 않는다.

   ```json
   {
     "host": "사용자@젯슨주소",
     "key": "~/.ssh/키파일",
     "dest": "~/받을폴더",
     "window": ["22:00", "06:00"]
   }
   ```

2. 받을 목록을 보거나 지금 바로 받는다.

   ```bash
   python3 scripts/pull_pot_data.py --list
   python3 scripts/pull_pot_data.py --now
   ```

3. 매일 밤 자동으로 받게 한다. 저장소가 `~/jetson_backup/jetson-food-ai`가 아니면 `pot-pull.service`의 경로를 고친다.

   ```bash
   mkdir -p ~/.config/systemd/user
   cp systemd/pot-pull.service systemd/pot-pull.timer ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now pot-pull.timer
   loginctl enable-linger
   ```

받은 시각, 크기, 걸린 시간은 받을 폴더의 `pull-log.jsonl`에 남고, 실행 기록은 `journalctl --user -u pot-pull`로 본다.
