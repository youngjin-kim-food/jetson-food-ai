"""솥 사진과 로봇 값 수집 (볶음 왼쪽 = pot1, 볶음 오른쪽 = pot2).

로봇 값(HR/Status)으로 조리의 시작과 끝을 판단해 조리 한 번을 폴더 하나로 남긴다.

    <저장 폴더>/recording/<session_id>/   기록 중
    <저장 폴더>/done/<session_id>/        끝난 조리 (밤에 PC가 가져감, 그 뒤로는 고치지 않음)
        session.json          메뉴, 시작·끝 시각, 끝난 이유, 단계가 바뀐 시점
        manifest.jsonl        사진 목록 (한 줄에 한 장)
        camera_0/000001.jpg   솥 사진 (pot1은 camera_0, pot2는 camera_1)
        robot.csv             로봇이 보낸 값 (약 1초 간격)

시계가 도중에 맞춰져도 순서가 섞이지 않도록, 한 조리 안의 시각은 모두
"시작 시각 + 흐른 시간(monotonic)"으로 적는다.
"""

import csv
import io
import json
import os
import queue
import secrets
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

VERSION = "1.0"

IDLE_END_SEC = 120           # 가열도 자동 조리도 아닌 상태가 이만큼 이어지면 조리 끝
STAGE_IDLE_END_SEC = 600     # 자동 조리 중이어도 화력이 꺼진 채 아무 조작이 없으면 끝
ROBOT_SILENT_END_SEC = 180   # 로봇 값이 이만큼 끊기면 끝
STEADY_SLOW_SEC = 3600       # 가열 중 로봇 값이 이만큼 그대로면 (오래 끓이는 국) 사진 간격을 늘림
SLOW_PHOTO_SEC = 10.0
STEADY_END_SEC = 4 * 3600    # 이만큼 그대로면 로봇 화면에만 켜짐으로 남은 것으로 보고 끝
USER_END_SEC = 3 * 3600      # 대시보드에서 직접 시작한 녹화의 최대 길이

START_STAGES = ("투입", "조리", "물공급")
TOOL_RECIPES = ("세척", "틸팅")   # 음식이 아닌 자동 동작 (0세척모드, 0오토틸팅용)
CAMERA_DIR = {"pot1": "camera_0", "pot2": "camera_1"}
NTP_FLAG = "/run/systemd/timesync/synchronized"

ROBOT_FIELDS = (
    "recipe", "process_type", "pt_power", "pt_level", "pt_mode", "pt_temp", "pt_sensor",
    "rt_run", "rt_speed", "rt_dir", "rb_status", "rb_motion", "time_mode",
    "target_time", "running_time", "total_time",
)
CSV_FIELDS = ("elapsed_s", "host_recv_ts") + ROBOT_FIELDS + ("heating",)


def _utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _epoch(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def _positive(text: str) -> bool:
    try:
        return float(text) > 0
    except ValueError:
        return False


def _replace_file(path: Path, text: str) -> None:
    """도중에 전원이 끊겨도 원래 파일이 상하지 않게 새로 쓴 뒤 바꿔치기."""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _write_json(path: Path, data: dict) -> None:
    _replace_file(path, json.dumps(data, ensure_ascii=False, indent=1))


class RobotState:
    """HR/Status 메시지에서 솥 하나의 값."""

    def __init__(self, data: dict):
        pot = data.get("Potstatus") or {}

        def text(value) -> str:
            return "" if value is None else " ".join(str(value).split())

        recipe = text(data.get("NowRecipe"))
        stage = text(data.get("ProcessType"))
        self.recipe = "" if recipe == "None" else recipe
        self.stage = "" if stage == "None" else stage
        power, level = text(pot.get("PT_Power")), text(pot.get("PT_Level"))
        self.heating = power.lower() == "true" and _positive(level)
        self.tool = bool(self.stage) and any(word in self.recipe for word in TOOL_RECIPES)
        self.running = text(data.get("RunningTime"))
        self.row = (
            self.recipe, self.stage, power, level, text(pot.get("PT_Mode")), text(pot.get("PT_Temp")),
            text(pot.get("PT_Sensor")), text(pot.get("RT_Run")), text(pot.get("RT_Speed")), text(pot.get("RT_Dir")),
            text(data.get("RBstatus")), text(data.get("RBMotion")), text(data.get("Mode")),
            text(data.get("TargetTime")), self.running, text(data.get("TotalTime")),
        )
        # 사람이나 로봇이 무언가 했는지 (단계, 메뉴, 화력, 회전, 목표 시간)
        self.step = self.row[:5] + self.row[7:10] + self.row[13:14]
        # 값이 살아 움직이는지. 총 시간은 조리가 멈춰 있어도 흐르므로 뺌
        self.values = self.step + (self.row[6], self.running)


class Session:
    """기록 중인 조리 한 번 (폴더 하나)."""

    def __init__(self, root: Path, pot: str, reason: str, recipe: str, now: float, options: dict):
        import cv2
        self._cv2 = cv2
        self.options = options
        self.started = now
        self.wall = time.time() - (time.monotonic() - now)
        self.recipe = recipe
        self.photos = 0
        self.camera_dir = CAMERA_DIR[pot]
        # 시계가 과거로 돌아가 같은 시각이 다시 와도 겹치지 않게 뒤에 임의 값을 붙임
        self.id = f"session_{datetime.fromtimestamp(self.wall):%Y%m%d_%H%M%S}_{pot}_{secrets.token_hex(2)}"
        self.folder = root / "recording" / self.id
        (self.folder / self.camera_dir).mkdir(parents=True)
        _write_json(self.folder / "session.json", {
            "session_id": self.id,
            "device": options["device"],
            "pot": pot,
            "started_at": _utc(self.wall),
            "stopped_at": None,
            "start_reason": reason,
            "sensors": [
                {"sensor_id": self.camera_dir, "kind": "rgb_gmsl2", "width": options["width"],
                 "height": options["height"], "simulated": False},
                {"sensor_id": "robot", "kind": "mqtt_hr_status", "simulated": False},
            ],
            "config": {"photo_interval_s": options["interval"], "jpeg_quality": options["quality"]},
            "versions": {"collector": VERSION},
            "clock": {"ntp_synced_at_start": os.path.exists(NTP_FLAG)},
        })
        self._manifest = open(self.folder / "manifest.jsonl", "a", encoding="utf-8", buffering=1)
        self._csv_file = open(self.folder / "robot.csv", "a", encoding="utf-8", newline="", buffering=1)
        self._csv = csv.writer(self._csv_file)
        self._csv.writerow(CSV_FIELDS)

    def _at(self, now: float) -> tuple:
        elapsed = max(0.0, now - self.started)
        return round(elapsed, 3), _utc(self.wall + elapsed)

    def add_robot(self, state: RobotState, now: float) -> None:
        self._csv.writerow(self._at(now) + state.row + (int(state.heating),))

    def add_photo(self, frame, taken: float) -> None:
        size = (self.options["width"], self.options["height"])
        if (frame.shape[1], frame.shape[0]) != size:
            frame = self._cv2.resize(frame, size, interpolation=self._cv2.INTER_AREA)
        ok, jpg = self._cv2.imencode(".jpg", frame, [self._cv2.IMWRITE_JPEG_QUALITY, self.options["quality"]])
        if not ok:
            raise RuntimeError("JPEG 변환 실패")
        number = self.photos + 1
        path = f"{self.camera_dir}/{number:06d}.jpg"
        with open(self.folder / path, "wb") as f:
            f.write(jpg)
        elapsed, ts = self._at(taken)
        self._manifest.write(json.dumps({
            "session_id": self.id, "sensor_id": self.camera_dir, "frame_id": number, "host_recv_ts": ts,
            "device_ts": None, "path": path, "bytes": len(jpg), "width": size[0], "height": size[1],
            "elapsed_s": elapsed,
        }) + "\n")
        self.photos = number

    def close(self, reason: str, now: float) -> dict:
        self._manifest.close()
        self._csv_file.close()
        elapsed = now - self.started
        return seal(self.folder, reason, stopped_at=_utc(self.wall + elapsed), clock={
            "ntp_synced_at_stop": os.path.exists(NTP_FLAG),
            # 기록하는 동안 시계가 맞춰진 양. 실제 시각 = 적힌 시각 + 이 값
            "stepped_s": round(time.time() - self.wall - elapsed, 1),
        })


def _read_lines(path: Path) -> list:
    try:
        return path.read_text(encoding="utf-8", errors="replace").replace("\0", "").splitlines()
    except OSError:
        return []


def _photo_size(path: Path) -> int:
    """온전한 JPEG면 크기, 쓰다 만 파일이면 0."""
    with open(path, "rb") as f:
        size = f.seek(0, os.SEEK_END)
        if size < 1000:
            return 0
        f.seek(-2, os.SEEK_END)
        return size if f.read() == b"\xff\xd9" else 0


def _repair(folder: Path, info: dict, photos: list, rows: list) -> list:
    """끝맺지 못한 폴더: 쓰다 만 사진은 지우고, 목록에 못 적힌 온전한 사진은 파일 시각으로 다시 적음."""
    listed = {item["path"]: item for item in photos}
    size = next((x for x in info.get("sensors", []) if "width" in x), {})
    # 기록을 시작한 때: 목록에 적는 시각으로는 wall, 파일 시각으로는 zero (도중에 시계가 맞춰지면 서로 다름)
    wall = zero = _epoch(info["started_at"]) if info.get("started_at") else None
    photos = []
    for path in sorted(folder.glob("camera_*/*.jpg")):
        name, saved = path.relative_to(folder).as_posix(), _photo_size(path)
        item = listed.get(name)
        if not saved or (item and item["bytes"] != saved):
            path.unlink()
            continue
        written = path.stat().st_mtime
        if item:
            wall, zero = _epoch(item["host_recv_ts"]) - item["elapsed_s"], written - item["elapsed_s"]
        else:
            if zero is None:
                wall = zero = written
            elapsed = max(0.0, written - zero)
            item = {
                "session_id": folder.name, "sensor_id": path.parent.name, "frame_id": int(path.stem),
                "host_recv_ts": _utc(wall + elapsed), "device_ts": None, "path": name, "bytes": saved,
                "width": size.get("width"), "height": size.get("height"), "elapsed_s": round(elapsed, 3),
                "from_file_time": True,
            }
        photos.append(item)
    _replace_file(folder / "manifest.jsonl", "".join(json.dumps(item) + "\n" for item in photos))
    text = io.StringIO()
    csv.writer(text).writerows([CSV_FIELDS] + rows)
    _replace_file(folder / "robot.csv", text.getvalue())
    return photos


def seal(folder: Path, reason: str, stopped_at: str = None, clock: dict = None) -> dict:
    """session.json을 완성하고 done으로 옮김. stopped_at이 없으면 전원이 끊겨 끝맺지 못한 폴더로 봄."""
    try:
        info = json.loads((folder / "session.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        info = {"session_id": folder.name, "pot": folder.name.split("_")[3]}

    photos = []
    for line in _read_lines(folder / "manifest.jsonl"):
        try:
            item = json.loads(line)
            if item["path"] and item["bytes"] and item["host_recv_ts"] and item["elapsed_s"] >= 0:
                photos.append(item)
        except (ValueError, KeyError, TypeError):
            continue
    rows = [r for r in csv.reader(_read_lines(folder / "robot.csv"))
            if len(r) == len(CSV_FIELDS) and r[-1] in ("0", "1")]   # 제목 줄과 쓰다 만 줄은 뺌
    if stopped_at is None:
        photos = _repair(folder, info, photos, rows)

    if not photos and not rows:
        shutil.rmtree(folder)
        return {}

    times = [r[1] for r in (rows[:1] + rows[-1:])] + [p["host_recv_ts"] for p in (photos[:1] + photos[-1:])]
    recipes, timeline, heating_s, before = [], [], 0.0, None
    for r in rows:
        row = dict(zip(CSV_FIELDS, r))
        elapsed, heating = float(row["elapsed_s"]), row["heating"] == "1"
        if row["recipe"] and row["recipe"] not in recipes:
            recipes.append(row["recipe"])
        if before and before["heating"]:
            heating_s += min(elapsed - before["elapsed_s"], 5.0)
        entry = {"recipe": row["recipe"], "process_type": row["process_type"], "heating": heating}
        if before is None or any(before[k] != v for k, v in entry.items()):
            timeline.append({"elapsed_s": elapsed, **entry, "running_time": row["running_time"]})
        before = {"elapsed_s": elapsed, **entry}

    # 메뉴 이름: 자동 조리에서 쓴 이름이 먼저, 없으면 로봇 화면에 떠 있던 이름
    auto = [t["recipe"] for t in timeline if t["process_type"] and t["recipe"]]
    recipe = (auto or recipes or [None])[-1]
    notes = "로봇 자동 조리" if auto else "수동 가열: 메뉴 이름은 로봇 화면에 떠 있던 값이라 실제와 다를 수 있음"
    info.update({
        "name": recipe or "메뉴 이름 없음",
        "notes": notes,
        "started_at": info.get("started_at") or min(times),
        "stopped_at": stopped_at or max(times),
        "end_reason": reason,
        "recipe_id": recipe,
        "recipes": recipes,
        "auto": bool(auto),
        "photo_count": len(photos),
        "robot_rows": len(rows),
        "heating_s": round(heating_s),
        "clock": {**info.get("clock", {}), **(clock or {})},
        "timeline": timeline,
    })
    _write_json(folder / "session.json", info)
    os.sync()
    done = folder.parent.parent / "done"
    done.mkdir(exist_ok=True)
    os.rename(folder, done / folder.name)
    return info


class PotRecorder:
    """솥 하나의 시작·끝 판단과 사진 간격. 시각은 밖에서 넣어 주므로 과거 기록으로도 돌려 볼 수 있음."""

    def __init__(self, pot: str, open_session, take_photo, interval: float = 1.0, discharge_delay: float = 20.0):
        self.pot = pot
        self.open_session = open_session   # (pot, reason, recipe, now) -> Session 또는 None
        self.take_photo = take_photo       # () -> (frame, 찍힌 뒤 지난 초) 또는 None
        self.interval = interval
        self.discharge_delay = discharge_delay
        self.on_end = lambda pot, info: None
        self.session = None
        self.robot = None
        self.muted = None       # "steady": 값이 바뀔 때까지, "user": 지금 조리가 끝날 때까지 자동 시작 안 함
        self.by_user = False
        self.stop_at = None
        self.next_photo = 0.0
        self.last_msg = self.last_change = self.last_step = self.last_heat = self.last_busy = float("-inf")

    def on_robot(self, new: RobotState, now: float) -> None:
        old, self.robot = self.robot, new
        self.last_msg = now
        if old is None or new.values != old.values:
            self.last_change = now
            if self.muted == "steady":
                self.muted = None
        if old is None or new.step != old.step:
            self.last_step = now
        if new.heating:
            self.last_heat = now
        if new.heating or new.stage:
            self.last_busy = now
        elif self.muted == "user":
            self.muted = None

        if self.session:
            reason = self._why_end(new, now)
            if reason:
                self.end(reason, now)
        if not self.session:
            reason = self._why_start(old, new)
            if reason:
                self.start(reason, now)
        if self.session:
            if new.recipe:
                self.session.recipe = new.recipe
            self.session.add_robot(new, now)

    def _why_start(self, old, new):
        if self.muted or new.tool or new.stage == "배출":
            return None
        # 프로그램을 켰을 때 이미 떠 있던 단계는 남은 표시일 수 있어 바뀔 때만 시작
        if old is not None and new.stage != old.stage and new.stage in START_STAGES:
            return "stage"
        return "heating" if new.heating else None

    def _why_end(self, new, now):
        if self.by_user:
            return None
        if new.tool:
            return "tool"
        # 가열 중에 다음 메뉴를 고르기만 한 것은 같은 조리로 봄
        picked_only = new.heating and not new.stage
        if new.recipe and self.session.recipe and new.recipe != self.session.recipe and not picked_only:
            return "next_recipe"
        if new.stage == "배출" and self.stop_at is None:
            self.stop_at = now + self.discharge_delay
        if new.heating:
            if now - self.last_change >= STEADY_END_SEC:
                self.muted = "steady"
                return "steady"
        elif new.stage:
            if now - max(self.last_heat, self.last_step) >= STAGE_IDLE_END_SEC:
                return "stage_idle"
        elif now - self.last_busy >= IDLE_END_SEC:
            return "finished"
        return None

    def tick(self, now: float) -> None:
        if not self.session:
            return
        if self.stop_at is not None and now >= self.stop_at:
            return self.end("discharged" if not self.by_user else "user", now)
        if self.by_user:
            if now - self.session.started >= USER_END_SEC:
                return self.end("time_limit", now)
        elif now - self.last_msg >= ROBOT_SILENT_END_SEC:
            return self.end("robot_silent", now)
        if now < self.next_photo:
            return
        photo = self.take_photo()
        if photo is None:
            return
        frame, age = photo
        self.session.add_photo(frame, now - age)
        steady = not self.by_user and self.robot.heating and now - self.last_change >= STEADY_SLOW_SEC
        step = SLOW_PHOTO_SEC if steady else self.interval
        self.next_photo = self.next_photo + step if now - self.next_photo < step else now + step

    def start(self, reason: str, now: float, by_user: bool = False) -> None:
        self.session = self.open_session(self.pot, reason, self.robot.recipe if self.robot else "", now)
        self.by_user = by_user
        self.stop_at = None
        self.next_photo = now

    def end(self, reason: str, now: float) -> None:
        session, self.session = self.session, None
        self.by_user = False
        self.stop_at = None
        if session:
            self.on_end(self.pot, session.close(reason, now))

    def user_start(self, now: float) -> None:
        self.muted = None
        if self.session:
            self.by_user = True
        else:
            self.start("user", now, by_user=True)

    def user_stop(self, now: float, delay: float = 0.0) -> None:
        self.muted = "user"
        if self.session:
            if delay > 0:
                self.stop_at = now + delay
            else:
                self.end("user", now)


class PotCollector(threading.Thread):
    """두 솥의 기록을 맡는 스레드. 로봇 값과 버튼 요청은 큐로 받아 한 스레드에서만 처리."""

    def __init__(self, config: dict, cameras: dict, log_event, log_error):
        super().__init__(daemon=True, name="pot-collector")
        size = config.get("stirfry_save_resolution", {"width": 1920, "height": 1536})
        self.enabled = bool(config.get("stirfry_save_enabled", False))
        self.root = Path.home() / config.get("stirfry_save_dir", "AI_Data/PotData")
        self.min_free = float(config.get("stirfry_min_free_gb", 20)) * 1e9
        self.options = {
            "device": config.get("device_id", "jetson1"),
            "width": int(size["width"]),
            "height": int(size["height"]),
            "quality": int(config.get("stirfry_jpeg_quality", 90)),
            "interval": float(config.get("stirfry_photo_interval_sec", 1.0)),
        }
        self.log_event = log_event
        self.log_error = log_error
        self.inbox = queue.Queue(maxsize=2000)
        self.stopping = threading.Event()
        self.disk_low = False
        self.today = {"date": "", "sessions": 0, "photos": 0}
        self._next_disk_check = 0.0
        self._last_error = float("-inf")
        self._retry_at = dict.fromkeys(CAMERA_DIR, 0.0)
        self.pots = {
            pot: PotRecorder(pot, self._open, cameras[pot], self.options["interval"],
                             float(config.get("recording_delay_after_discharge", 20)))
            for pot in CAMERA_DIR
        }
        for recorder in self.pots.values():
            recorder.on_end = self._ended

    # ---- 다른 스레드에서 부르는 함수 ----
    def push_robot(self, pot: str, data: dict) -> None:
        self._put(("robot", pot, RobotState(data), time.monotonic()))

    def request_start(self, pot: str) -> None:
        self._put(("start", pot, None, time.monotonic()))

    def request_stop(self, pot: str, delay: float = 0.0) -> None:
        self._put(("stop", pot, delay, time.monotonic()))

    def _put(self, item) -> None:
        if not self.enabled or item[1] not in self.pots:
            return
        try:
            self.inbox.put_nowait(item)
        except queue.Full:
            pass

    def status(self) -> dict:
        """대시보드와 jetson1/status에 싣는 값."""
        open_photos = {pot: s.photos if (s := r.session) else None for pot, r in self.pots.items()}
        today = self.today if self.today["date"] == datetime.now().strftime("%Y%m%d") else {"sessions": 0, "photos": 0}
        running = [n for n in open_photos.values() if n is not None]
        return {
            "pot1": open_photos["pot1"] is not None,
            "pot2": open_photos["pot2"] is not None,
            "pot1_frames": open_photos["pot1"] or 0,
            "pot2_frames": open_photos["pot2"] or 0,
            "enabled": self.enabled,
            "disk_low": self.disk_low,
            "today_sessions": today["sessions"] + len(running),
            "today_photos": today["photos"] + sum(running),
        }

    # ---- 수집 스레드 ----
    def run(self) -> None:
        if not self.enabled:
            return
        try:
            self._recover()
        except Exception as e:
            self._report(f"남은 기록 정리 실패: {e}")
        while not self.stopping.is_set():
            try:
                item = self.inbox.get(timeout=0.1)
            except queue.Empty:
                item = None
            now = time.monotonic()
            if item:
                self._guard(self.pots[item[1]], self._handle, item)
            if now >= self._next_disk_check:
                self._next_disk_check = now + 10
                self._check_disk(now)
            for recorder in self.pots.values():
                self._guard(recorder, recorder.tick, time.monotonic())
        for recorder in self.pots.values():
            self._guard(recorder, recorder.end, "program_stop", time.monotonic())

    def stop(self, timeout: float = 20.0) -> None:
        self.stopping.set()
        if self.is_alive():
            self.join(timeout)

    def _handle(self, item) -> None:
        kind, pot, value, at = item
        recorder = self.pots[pot]
        if kind == "robot":
            recorder.on_robot(value, at)
        elif kind == "start":
            recorder.user_start(at)
        else:
            recorder.user_stop(at, value)

    def _guard(self, recorder: PotRecorder, call, *args) -> None:
        """저장 오류가 나도 스레드가 죽지 않게 함. 기록하던 폴더는 다음 시작 때 정리하고 1분 뒤 새로 시작."""
        try:
            call(*args)
        except Exception as e:
            recorder.session = None
            self._retry_at[recorder.pot] = time.monotonic() + 60
            self._report(f"{recorder.pot} 저장 오류: {type(e).__name__}: {e}")

    def _report(self, text: str) -> None:
        now = time.monotonic()
        if now - self._last_error >= 60:
            self._last_error = now
            self.log_error(f"[솥 수집] {text}")

    def _open(self, pot: str, reason: str, recipe: str, now: float):
        if self.disk_low or now < self._retry_at[pot]:
            return None
        session = Session(self.root, pot, reason, recipe, now, self.options)
        self.log_event("stirfry_recording_start", pot=pot, session_id=session.id, food_type=recipe, reason=reason)
        return session

    def _ended(self, pot: str, info: dict) -> None:
        if not info:
            return
        self._count(info)
        self.log_event("stirfry_recording_stop", pot=pot, session_id=info["session_id"], food_type=info["name"],
                       frame_count=info["photo_count"], reason=info["end_reason"])

    def _count(self, info: dict) -> None:
        date = info["session_id"].split("_")[1]
        if date != self.today["date"]:
            if date != datetime.now().strftime("%Y%m%d"):
                return
            self.today = {"date": date, "sessions": 0, "photos": 0}
        self.today = {"date": date, "sessions": self.today["sessions"] + 1,
                      "photos": self.today["photos"] + info["photo_count"]}

    def _check_disk(self, now: float) -> None:
        try:
            free = shutil.disk_usage(self.root).free
        except OSError as e:
            return self._report(f"저장 공간 확인 실패: {e}")
        if not self.disk_low and free < self.min_free:
            self.disk_low = True
            for recorder in self.pots.values():
                self._guard(recorder, recorder.end, "disk_low", now)
            self._report(f"저장 공간이 {free / 1e9:.0f}GB만 남아 수집을 멈춤")
        elif self.disk_low and free > self.min_free + 1e9:
            self.disk_low = False

    def _recover(self) -> None:
        """웹 재시작이나 전원 차단으로 끝맺지 못한 기록을 정리하고, 오늘 기록 수를 다시 셈."""
        (self.root / "recording").mkdir(parents=True, exist_ok=True)
        (self.root / "done").mkdir(exist_ok=True)
        for folder in sorted((self.root / "recording").glob("session_*_pot[12]_*")):   # 이 프로그램이 만든 폴더만
            try:
                info = seal(folder, "interrupted")
            except Exception as e:
                self._report(f"{folder.name} 정리 실패: {e}")
                continue
            if info:
                self.log_event("stirfry_recording_stop", pot=info.get("pot"), session_id=folder.name,
                               food_type=info["name"], frame_count=info["photo_count"], reason="interrupted")
        for path in (self.root / "done").glob(f"session_{datetime.now():%Y%m%d}_*/session.json"):
            try:
                self._count(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError, KeyError):
                continue
