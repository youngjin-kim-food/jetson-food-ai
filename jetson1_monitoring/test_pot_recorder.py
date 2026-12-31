#!/usr/bin/env python3
"""솥 사진 수집 시험: python3 test_pot_recorder.py (카메라·로봇 없이 돌아감)"""

import csv
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

import pot_recorder as pr


def robot(recipe="된장찌개", stage="None", level=0, run=0, running="", total="", target="10분", power=None):
    return {
        "NowRecipe": recipe, "ProcessType": stage, "RBstatus": "연결상태 \n(구동중)", "RBMotion": "", "Mode": "시간설정",
        "TargetTime": target, "RunningTime": running, "TotalTime": total,
        "Potstatus": {"PT_Power": str(level > 0 if power is None else power), "PT_Level": level, "PT_Mode": 1,
                      "PT_Temp": 0.0, "PT_Sensor": "True", "RT_Run": run, "RT_Speed": 10, "RT_Dir": 0},
    }


class FakeSession:
    def __init__(self, reason, recipe, now):
        self.reason, self.recipe, self.started, self.photos = reason, recipe, now, 0

    def add_robot(self, state, now):
        pass

    def add_photo(self, frame, taken):
        self.photos += 1

    def close(self, why, now):
        self.why, self.seconds = why, now - self.started
        return self


class Rules(unittest.TestCase):
    """1초에 한 번씩 로봇 값을 넣으며 시작·끝 판단만 확인."""

    def setUp(self):
        self.now, self.ended = 1000.0, []
        self.rec = pr.PotRecorder("pot1", lambda pot, reason, recipe, now: FakeSession(reason, recipe, now),
                                  lambda: (None, 0.0))
        self.rec.on_end = lambda pot, s: self.ended.append(s)

    def feed(self, seconds, **values):
        for i in range(int(seconds)):
            self.now += 1
            item = {k: v(i) if callable(v) else v for k, v in values.items()}
            self.rec.on_robot(pr.RobotState(robot(**item)), self.now)
            self.rec.tick(self.now)

    def silence(self, seconds):
        for _ in range(int(seconds * 5)):
            self.now += 0.2
            self.rec.tick(self.now)

    def test_automatic_cooking(self):
        self.feed(60)
        self.assertIsNone(self.rec.session)
        self.feed(600, stage="조리", level=3, run=1, running=lambda i: f"{i}초")
        self.feed(20, stage="호출")
        self.feed(200)
        (s,) = self.ended
        self.assertEqual((s.reason, s.why), ("stage", "finished"))
        self.assertAlmostEqual(s.seconds, 620 + pr.IDLE_END_SEC, delta=3)
        self.assertAlmostEqual(s.photos, s.seconds, delta=5)

    def test_manual_heating_then_program_is_one_cooking(self):
        self.feed(5, recipe="호박볶음")
        self.feed(60, recipe="호박볶음", level=3)
        self.feed(300, recipe="부대찌개", level=3)
        self.feed(300, recipe="부대찌개", stage="조리", level=3, running=lambda i: str(i))
        self.feed(200, recipe="부대찌개")
        self.assertEqual([(s.reason, s.why, s.recipe) for s in self.ended], [("heating", "finished", "부대찌개")])

    def test_next_recipe_starts_new_cooking(self):
        self.feed(5, recipe="A")
        self.feed(100, recipe="A", stage="조리", level=3)
        self.feed(100, recipe="B", stage="조리", level=3)
        self.assertEqual([s.why for s in self.ended], ["next_recipe"])
        self.assertEqual(self.rec.session.recipe, "B")

    def test_batches_are_split(self):
        for _ in range(3):
            self.feed(300, stage="조리", level=3, running=lambda i: str(i))
            self.feed(240)
        self.assertEqual(len(self.ended), 3)

    def test_wash_and_tilt_are_skipped(self):
        for name in ("0세척모드", "0오토틸팅용"):
            self.feed(5, recipe=name)
            self.feed(300, recipe=name, stage="조리", level=9, run=1)
        self.assertIsNone(self.rec.session)
        self.feed(200, recipe="된장찌개", level=3)
        self.feed(3, recipe="0세척모드", stage="물공급")
        self.assertEqual([s.why for s in self.ended], ["tool"])

    def test_leftover_stage_on_screen_is_not_cooking(self):
        self.feed(3600, stage="조리", power=True, level=0, running="1분 0초", total=lambda i: str(i))
        self.assertIsNone(self.rec.session)
        self.assertEqual(self.ended, [])

    def test_stage_with_heat_off_ends(self):
        self.feed(5)
        self.feed(300, stage="조리", level=3, running=lambda i: str(i))
        self.feed(1500, stage="조리", running=lambda i: str(i))
        (s,) = self.ended
        self.assertEqual(s.why, "stage_idle")
        self.assertAlmostEqual(s.seconds, 300 + pr.STAGE_IDLE_END_SEC, delta=3)

    def test_unchanging_heat_slows_down_then_ends(self):
        self.feed(22 * 3600, level=4)
        (s,) = self.ended
        self.assertEqual(s.why, "steady")
        self.assertAlmostEqual(s.photos, 3600 + 3 * 360, delta=10)
        self.assertIsNone(self.rec.session)
        self.feed(10, level=5)
        self.assertIsNotNone(self.rec.session)

    def test_robot_silent(self):
        self.feed(60, level=3)
        self.silence(170)
        self.assertIsNotNone(self.rec.session)
        self.silence(15)
        self.assertEqual([s.why for s in self.ended], ["robot_silent"])

    def test_discharge(self):
        self.feed(5)
        self.feed(60, stage="조리", level=3)
        self.feed(60, stage="배출", level=3)
        self.assertEqual([s.why for s in self.ended], ["discharged"])
        self.assertAlmostEqual(self.ended[0].seconds, 80, delta=3)

    def test_buttons(self):
        self.rec.user_start(self.now)
        self.feed(600)
        self.assertEqual(self.rec.session.photos, 600)
        self.rec.user_stop(self.now)
        self.assertEqual(self.ended[0].why, "user")
        # 조리 중에 정지를 누르면 그 조리가 끝날 때까지 다시 시작하지 않음
        self.feed(60, stage="조리", level=3)
        self.rec.user_stop(self.now)
        self.feed(300, stage="조리", level=3, running=lambda i: str(i))
        self.assertIsNone(self.rec.session)
        self.feed(30)
        self.feed(10, stage="조리", level=3)
        self.assertIsNotNone(self.rec.session)

    def test_button_start_has_a_limit(self):
        self.rec.user_start(self.now)
        self.silence(pr.USER_END_SEC + 5)
        self.assertEqual([s.why for s in self.ended], ["time_limit"])


class Files(unittest.TestCase):
    """실제 크기 사진으로 저장·정리 확인."""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="pot-test-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        patch = mock.patch.object(Path, "home", return_value=self.home)
        patch.start()
        self.addCleanup(patch.stop)
        self.events, self.errors, self.n = [], [], 0

    def frame(self):
        self.n += 1
        return np.full((1536, 1920, 3), self.n % 250, np.uint8), 0.0

    def collector(self, **config):
        config = {"stirfry_save_enabled": True, "stirfry_photo_interval_sec": 0.1, "stirfry_min_free_gb": 0.001, **config}
        return pr.PotCollector(config, {"pot1": self.frame, "pot2": lambda: None},
                               lambda event, **data: self.events.append((event, data)), self.errors.append)

    def cook(self, collector, seconds=1.5):
        end = time.time() + seconds
        while time.time() < end:
            for pot in ("pot1", "pot2"):
                collector.push_robot(pot, robot(stage="조리", level=3, running=str(time.time())))
            time.sleep(0.1)

    def done(self):
        return sorted((self.home / "AI_Data/PotData/done").iterdir(), key=lambda p: p.name.split("_")[3])

    def check(self, folder):
        info = json.loads((folder / "session.json").read_text(encoding="utf-8"))
        items = [json.loads(x) for x in (folder / "manifest.jsonl").read_text().splitlines()]
        with open(folder / "robot.csv", encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(info["photo_count"], len(items))
        self.assertEqual(info["robot_rows"], len(rows))
        self.assertEqual({i["path"] for i in items}, {p.relative_to(folder).as_posix() for p in folder.glob("camera_*/*")})
        self.assertTrue(all((folder / i["path"]).stat().st_size == i["bytes"] for i in items))
        for key in ("host_recv_ts", "elapsed_s"):
            values = [i[key] for i in items]
            self.assertEqual(values, sorted(set(values)))
        self.assertLess(max([i["elapsed_s"] for i in items] or [0]), 10)
        self.assertLessEqual(info["started_at"], info["stopped_at"])
        return info

    def test_save(self):
        c = self.collector()
        c.start()
        self.cook(c)
        self.assertTrue(c.status()["pot1"] and c.status()["pot2"])
        c.stop()
        left, right = self.done()
        info = self.check(left)
        self.assertGreater(info["photo_count"], 8)
        self.assertEqual((info["name"], info["auto"], info["end_reason"]), ("된장찌개", True, "program_stop"))
        self.assertEqual(self.check(right)["photo_count"], 0)   # 카메라가 없어도 로봇 값은 남음
        self.assertEqual(c.status()["today_sessions"], 2)
        self.assertEqual([e for e, _ in self.events].count("stirfry_recording_stop"), 2)
        self.assertEqual(self.errors, [])

    def test_power_cut(self):
        c = self.collector()
        c.start()
        self.cook(c)
        c.stopping.set()
        for r in c.pots.values():      # 끝맺지 못하고 꺼진 상황
            r.session = None
        c.join()
        root = self.home / "AI_Data/PotData"
        (left,) = (root / "recording").glob("*pot1*")
        photos = sorted(left.glob("camera_0/*.jpg"))
        photos[-1].write_bytes(photos[-1].read_bytes()[:1000])      # 쓰다 만 사진
        photos[-2].write_bytes(b"")
        with open(left / "manifest.jsonl", "ab") as f:
            f.write(b'{"session_id": "x", "pa\0\0\0')
        with open(left / "robot.csv", "ab") as f:
            f.write(b"3.1,2026-\0\0")
        (left / "session.json").write_bytes(b"")
        (right,) = (root / "recording").glob("*pot2*")               # 시계가 맞춰진 뒤에 목록 뒷부분이 사라진 경우
        shutil.copytree(left / "camera_0", right / "camera_1", dirs_exist_ok=True)
        lines = (left / "manifest.jsonl").read_text(errors="replace").replace("camera_0", "camera_1").splitlines(True)
        (right / "manifest.jsonl").write_text("".join(lines[:3]))
        for photo in right.glob("camera_1/*.jpg"):
            os.utime(photo, (photo.stat().st_mtime + 5000,) * 2)
        other = root / "recording/메모"                               # 사람이 넣어 둔 폴더는 건드리지 않음
        other.mkdir()
        (other / "a.txt").write_text("x")
        c = self.collector()
        c.start()
        time.sleep(1.5)
        self.assertEqual(c.status()["today_sessions"], 2)
        self.assertEqual({data["pot"] for event, data in self.events if event == "stirfry_recording_stop"}, {"pot1", "pot2"})
        c.stop()
        for folder in self.done():
            info = self.check(folder)
            self.assertEqual((info["photo_count"], info["end_reason"]), (len(photos) - 2, "interrupted"))
        self.assertEqual(list((root / "recording").rglob("*")), [other, other / "a.txt"])

    def test_disk_low_and_write_error(self):
        c = self.collector(stirfry_min_free_gb=10 ** 9)
        c.start()
        time.sleep(0.3)
        self.cook(c, 0.5)
        self.assertTrue(c.status()["disk_low"] and not c.status()["pot1"])
        c.stop()
        c = self.collector()
        c.start()
        self.cook(c, 0.5)
        shutil.rmtree(self.home / "AI_Data/PotData")      # 저장 폴더가 사라져도 스레드는 계속 돎
        starts = len(self.events)
        self.cook(c, 1.0)
        self.assertTrue(c.is_alive() and self.errors)
        self.assertEqual(len(self.events), starts)         # 오류가 나는 동안 초마다 새로 시작하지 않음
        c.stop()

    def test_disabled(self):
        c = self.collector(stirfry_save_enabled=False)
        c.start()
        self.cook(c, 0.3)
        c.stop()
        self.assertFalse((self.home / "AI_Data").exists())
        self.assertFalse(c.status()["enabled"])


if __name__ == "__main__":
    unittest.main(verbosity=2, warnings="ignore")
