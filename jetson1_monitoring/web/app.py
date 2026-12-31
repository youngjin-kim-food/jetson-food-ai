"""FastAPI app factory for Jetson1 web dashboard."""

import time
import zlib
from pathlib import Path
from typing import Dict

from fastapi import FastAPI, Body
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import camera_recovery
from .mjpeg import mjpeg_stream
from .network import read_network


class _NoCacheStaticFiles(StaticFiles):
    """배포 후 키오스크 브라우저가 옛 CSS/폰트를 캐시에서 그대로 쓰지 않도록 매번 재검증."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


def create_app(cameras: Dict[int, object], state: object, config: dict) -> FastAPI:
    app = FastAPI(title="Jetson1 Dashboard", version="1.0")

    base_dir = Path(__file__).resolve().parent
    template_path = base_dir / "templates" / "dashboard.html"
    static_dir = base_dir / "static"
    server_started = time.time()  # 대시보드가 웹 재시작을 감지해 카메라 스트림을 다시 연결하는 기준

    # 화면 파일이 바뀐 채로 웹이 재시작되면 열려 있는 대시보드가 스스로 새로고침하는 기준
    page_version = zlib.crc32(template_path.read_bytes() + (static_dir / "style.css").read_bytes())

    app.mount("/static", _NoCacheStaticFiles(directory=str(static_dir)), name="static")

    @app.get("/")
    async def index():
        return FileResponse(str(template_path), headers={"Cache-Control": "no-cache"})

    @app.get("/mjpeg/cam{cam_id}")
    async def mjpeg(cam_id: int):
        camera = cameras.get(cam_id)
        fps = int(config.get("web_preview_fps", 5))
        return StreamingResponse(
            mjpeg_stream(camera, fps=fps),
            media_type="multipart/x-mixed-replace; boundary=frame",
        )

    @app.get("/api/status")
    async def status():
        cameras_status = {
            f"cam{i}": cam.stats for i, cam in cameras.items() if cam is not None
        }
        base = state.build_status()
        try:
            base.setdefault("vibration", {})
            base["vibration"]["live"] = state.get_vibration_live_snapshot(window_sec=3.0)
        except Exception:
            pass
        return JSONResponse(
            {
                "api_timestamp": time.time(),
                "server_started": server_started,
                "page_version": page_version,
                "cameras": cameras_status,
                "network": read_network(),
                **base,
            }
        )

    @app.get("/api/config")
    async def get_config():
        return JSONResponse(config)

    # ---- 카메라 초기화 (install_deser_control.sh 로 설치한 root 서비스에 시작만 요청) ----
    recovery_cooldown = int(config.get("camera_recovery_cooldown_sec", 60))

    @app.get("/api/camera-recovery/status")
    async def camera_recovery_status():
        return JSONResponse(await run_in_threadpool(camera_recovery.get_status, recovery_cooldown))

    @app.post("/api/camera-recovery/{action}")
    async def camera_recovery_start(action: str):
        result = await run_in_threadpool(camera_recovery.start_action, action, recovery_cooldown)
        try:
            state._log_ops_event(
                "camera_recovery_request", action=action, ok=result.get("ok"), error=result.get("error")
            )
        except Exception:
            pass
        return JSONResponse(result)

    @app.get("/api/mqtt/log")
    async def mqtt_log():
        try:
            return JSONResponse(list(state.mqtt_message_log))
        except Exception:
            return JSONResponse([])

    @app.get("/api/ops/log")
    async def ops_log(limit: int = 100):
        try:
            return JSONResponse(state.get_recent_ops_events(limit=limit))
        except Exception:
            return JSONResponse([])

    @app.get("/api/events")
    async def recent_events():
        return JSONResponse(list(state.recent_events))

    @app.get("/api/app/log")
    async def app_log(limit: int = 100):
        try:
            return JSONResponse(state.get_recent_app_logs(limit=limit))
        except Exception:
            return JSONResponse([])

    @app.post("/api/control/relay")
    async def relay_control(payload: dict = Body(...)):
        action = str(payload.get("action", "")).lower()
        # 수동 조작은 항상 펄스 전송 (재시작 후 기억한 상태와 실제 릴레이가 다를 수 있음)
        if action == "on":
            state.relay_turn_on(reason="web", force=True)
        elif action == "off":
            state.relay_turn_off(reason="web", force=True)
        return {"ok": True, "action": action}

    @app.post("/api/control/vibration")
    async def vibration_control(payload: dict = Body(...)):
        action = str(payload.get("action", "")).lower()
        if action == "start":
            state.start_vibration_check()
        elif action == "stop":
            state.stop_vibration_check()
        return {"ok": True, "action": action}

    @app.post("/api/control/vibration/status")
    async def vibration_status(payload: dict = Body(...)):
        status = str(payload.get("status", "")).upper()
        if status:
            try:
                state._set_vibration_status(status, "MANUAL_STATUS_SET")
            except Exception:
                state.vibration_status = status
        return {"ok": True, "status": status}

    @app.post("/api/control/recording")
    async def recording_control(payload: dict = Body(...)):
        pot = str(payload.get("pot", "")).lower()
        action = str(payload.get("action", "")).lower()
        if pot == "pot1":
            if action == "start":
                state.start_stirfry_pot1_recording()
            elif action == "stop":
                state.stop_stirfry_pot1_recording()
        elif pot == "pot2":
            if action == "start":
                state.start_stirfry_pot2_recording()
            elif action == "stop":
                state.stop_stirfry_pot2_recording()
        return {"ok": True, "pot": pot, "action": action}

    @app.post("/api/control/mode")
    async def mode_control(payload: dict = Body(...)):
        mode = str(payload.get("mode", "")).lower()
        state.set_mode(mode)
        return {"ok": True, "mode": mode}

    @app.post("/api/control/publish")
    async def publish_now():
        try:
            state._publish_mqtt_status()
        except Exception:
            pass
        return {"ok": True}

    @app.post("/api/control/night-summary/publish")
    async def publish_night_summary_now():
        try:
            detected = state.force_publish_next_day_night_result()
            return {"ok": True, "person_detected": bool(detected)}
        except Exception:
            return {"ok": False}

    @app.post("/api/control/person-detected/publish")
    async def publish_person_detected(payload: dict = Body(...)):
        try:
            detected = bool(payload.get("value", False))
            hold = bool(payload.get("hold", True))
            if hold:
                state.set_forced_person_detected(detected)
                state._publish_mqtt_status()
            else:
                state._publish_mqtt_status(person_detected_override=detected)
            return {"ok": True, "person_detected": detected, "hold": hold}
        except Exception:
            return {"ok": False}

    @app.post("/api/control/person-detected/clear")
    async def clear_person_detected_override():
        try:
            state.set_forced_person_detected(None)
            state._publish_mqtt_status()
            return {"ok": True}
        except Exception:
            return {"ok": False}

    return app
