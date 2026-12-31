#!/usr/bin/env python3
"""젯슨 1번에서 끝난 조리(솥 사진, 로봇 값)를 작업 PC로 가져옴. 작업 PC에서 실행.

- 젯슨의 done 폴더에서 아직 없는 조리만 오래된 것부터 rsync 로 받아 <dest>/.incoming 에 모음
- 사진 수와 파일 크기가 목록(manifest.jsonl)과 맞을 때만 <dest>/<session_id> 로 옮김
- 도중에 끊기면 다음 실행 때 받던 데서 이어 감. 젯슨의 파일은 읽기만 하고 지우지 않음
- 정해진 시간(window) 밖이면 아무것도 하지 않고, 시간이 끝나면 멈춤. 바로 받으려면 --now

설정 (~/.config/pot-pull.json, 주소가 들어가므로 저장소에 올리지 않음):
    {"host": "사용자@주소", "key": "~/.ssh/키파일", "remote_dir": "AI_Data/PotData/done",
     "dest": "~/받을 폴더", "window": ["22:00", "06:00"]}
"""

import argparse
import csv
import fcntl
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

SESSION_NAME = re.compile(r"session_[A-Za-z0-9_.-]+")
MIN_FREE_GB = 50   # 이 PC의 빈 공간이 이보다 적으면 받지 않음


def window_end(window, now: datetime):
    """지금이 허용 시간이면 끝나는 시각, 아니면 None. 자정을 넘는 시간대도 됨."""
    begin, end = (datetime.strptime(t, "%H:%M").time() for t in window)
    for day in (now.date() - timedelta(days=1), now.date()):
        first = datetime.combine(day, begin)
        last = datetime.combine(day if end > begin else day + timedelta(days=1), end)
        if first <= now < last:
            return last
    return None


def problem_in(folder: Path):
    """받은 조리가 온전하면 None, 아니면 이유."""
    try:
        info = json.loads((folder / "session.json").read_text(encoding="utf-8"))
        with open(folder / "manifest.jsonl", encoding="utf-8") as f:
            photos = [json.loads(line) for line in f]
        with open(folder / "robot.csv", encoding="utf-8", newline="") as f:
            rows = sum(1 for _ in csv.reader(f)) - 1
        if not info["stopped_at"]:
            return "끝나지 않은 기록"
        if len(photos) != info["photo_count"] or rows != info["robot_rows"]:
            return f"개수가 다름 (사진 {len(photos)}/{info['photo_count']}, 로봇 값 {rows}/{info['robot_rows']})"
        for item in photos:
            if (folder / item["path"]).stat().st_size != item["bytes"]:
                return f"{item['path']} 크기가 다름"
    except (OSError, ValueError, KeyError) as e:
        return f"{type(e).__name__}: {e}"
    return None


class Puller:
    def __init__(self, config: dict):
        self.host = config["host"]
        self.remote_dir = config.get("remote_dir", "AI_Data/PotData/done").rstrip("/")
        self.dest = Path(config["dest"]).expanduser()
        self.incoming = self.dest / ".incoming"
        self.ssh = [config.get("ssh", "ssh"), "-o", "BatchMode=yes", "-o", "ConnectTimeout=25",
                    "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4"]
        if config.get("key"):
            self.ssh += ["-i", os.path.expanduser(config["key"]), "-o", "IdentitiesOnly=yes"]

    def remote_sessions(self) -> list:
        out = subprocess.run(self.ssh + [self.host, f"ls -1 {shlex.quote(self.remote_dir)}"],
                             capture_output=True, text=True, timeout=90)
        if out.returncode:
            raise RuntimeError(out.stderr.strip().splitlines()[-1] if out.stderr.strip() else "접속 실패")
        return sorted(name for name in out.stdout.split() if SESSION_NAME.fullmatch(name))

    def waiting(self) -> list:
        return [name for name in self.remote_sessions() if not (self.dest / name).exists()]

    def fetch(self, name: str, timeout: float):
        """한 조리를 받음. 잘 받았으면 None, 그 조리의 문제면 이유. 연결이 끊긴 것이면 ConnectionError."""
        folder = self.incoming / name
        folder.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        try:
            out = subprocess.run(["rsync", "-a", "--no-owner", "--no-group", "--timeout=60", "--stats", "-e", shlex.join(self.ssh),
                                  f"{self.host}:{self.remote_dir}/{name}/", f"{folder}/"],
                                 capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise ConnectionError("받는 시간이 끝남")
        if out.returncode:
            reason = (out.stderr.strip().splitlines() or [f"rsync 오류 {out.returncode}"])[0]
            if out.returncode in (23, 24):   # 일부 파일을 읽지 못함
                return reason
            raise ConnectionError(reason)
        problem = problem_in(folder)
        if problem:
            return problem
        seconds = time.monotonic() - started
        size = sum(p.stat().st_size for p in folder.rglob("*") if p.is_file())
        received = re.search(r"Total bytes received: ([\d,.]+)", out.stdout)
        received = int(re.sub(r"\D", "", received.group(1))) if received else size
        os.rename(folder, self.dest / name)
        with open(self.dest / "pull-log.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"session_id": name, "pulled_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                "bytes": size, "received": received, "seconds": round(seconds, 1)}) + "\n")
        print(f"받음 {name}: {size / 1e6:.0f}MB, {seconds:.0f}초, {received * 8 / 1e6 / max(seconds, 0.1):.1f}Mbps", flush=True)
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="젯슨 1번의 솥 사진과 로봇 값을 가져옴")
    parser.add_argument("--config", default="~/.config/pot-pull.json")
    parser.add_argument("--now", action="store_true", help="시간과 관계없이 지금 받음")
    parser.add_argument("--list", action="store_true", help="받을 조리만 보여 주고 끝냄")
    args = parser.parse_args()
    config = json.loads(Path(args.config).expanduser().read_text(encoding="utf-8"))
    puller = Puller(config)

    end = None
    if not (args.now or args.list):
        end = window_end(config.get("window", ["22:00", "06:00"]), datetime.now())
        if end is None:
            print("받는 시간이 아님")
            return 0

    puller.incoming.mkdir(parents=True, exist_ok=True)
    lock = open(puller.dest / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("이미 받는 중")
        return 0

    try:
        todo = puller.waiting()
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        print(f"젯슨 1번의 조리 목록을 읽지 못함: {e}", file=sys.stderr)
        return 1
    print(f"받을 조리 {len(todo)}건", flush=True)
    if args.list:
        print("\n".join(todo))
        return 0

    failed = 0
    for name in todo:
        left = (end - datetime.now()).total_seconds() if end else 6 * 3600
        if left < 60:
            print("받는 시간이 끝남, 나머지는 다음에 이어 받음")
            break
        if shutil.disk_usage(puller.dest).free < MIN_FREE_GB * 1e9:
            print(f"이 PC의 빈 공간이 {MIN_FREE_GB}GB보다 적어 멈춤", file=sys.stderr)
            return 1
        try:
            problem = puller.fetch(name, left)
        except ConnectionError as e:
            print(f"멈춤 {name}: {e}, 다음에 이어 받음", file=sys.stderr)
            return 1
        if problem:
            failed += 1
            print(f"못 받음 {name}: {problem}", file=sys.stderr, flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
