"""대시보드용 네트워크 상태 (와이파이 신호 세기 / 유선 연결). 관리자 권한 없이 /sys, /proc 만 읽음."""

from pathlib import Path

NET_DIR = Path("/sys/class/net")
WIRELESS_FILE = Path("/proc/net/wireless")
WIRED_PREFIXES = ("en", "eth")


def _is_up(name: str) -> bool:
    try:
        return (NET_DIR / name / "operstate").read_text().strip() == "up"
    except OSError:
        return False


def read_network() -> dict:
    """{"type": "wifi", "dbm": -58} / {"type": "wired"} / {"type": "none"}"""
    try:
        for line in WIRELESS_FILE.read_text().splitlines()[2:]:
            name, _, values = line.partition(":")
            if _is_up(name.strip()):
                # 값 순서: 상태, 링크 품질, 신호 세기(dBm)
                return {"type": "wifi", "dbm": int(float(values.split()[2]))}
    except (OSError, ValueError, IndexError):
        pass
    try:
        if any(p.name.startswith(WIRED_PREFIXES) and _is_up(p.name) for p in NET_DIR.iterdir()):
            return {"type": "wired"}
    except OSError:
        pass
    return {"type": "none"}
