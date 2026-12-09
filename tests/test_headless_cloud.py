"""Comprehensive unit tests for OK-EF (ok-end-field) headless cloud plugin."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from plugins.headless_cloud.win32_compat import install_win32_compat

install_win32_compat()

from plugins.headless_cloud import EXIT_OK, ServerMaintenanceError
from plugins.headless_cloud.browser_interaction import EfBrowserInteraction
from plugins.headless_cloud.config_overlay import (
    DEFAULT_CLOUD_URL,
    PluginSettingsStore,
    build_headless_ok_config,
)
from plugins.headless_cloud.hooks import install_hooks, uninstall_hooks
from plugins.headless_cloud.hypergryph_cloud import HypergryphCloudManager, _extract_queue_info
from plugins.headless_cloud.runtime import HeadlessRuntime
from plugins.headless_cloud.server import HeadlessApiService, build_openapi_spec


class _FakeCapture:
    def __init__(self) -> None:
        self._connected = True
        self.width = 1920
        self.height = 1080
        self.url = DEFAULT_CLOUD_URL
        self.text = "《云·终末地》 开始游戏 免费时长 600分钟 退出登录"
        self.has_stream = False
        self.auth = {"has_token": True, "has_sdk_token": False, "cuid": "", "cookie_keys": ["hg_token"], "storage_keys": []}
        self.clicks: list[tuple[float, float, str]] = []
        self.deltas: list[tuple[int, int]] = []
        self.drags: list[tuple[float, float, float, float]] = []
        self.keys: list[tuple[str, str]] = []
        self._last_http_error: dict[str, Any] | None = None
        self.qr_present = False
        self.captcha_present = False

    def connected(self) -> bool:
        return self._connected

    def close(self) -> None:
        self._connected = False

    def get_current_url(self) -> str:
        return self.url

    def get_visible_text(self) -> str:
        return self.text

    def has_live_game_stream(self) -> bool:
        return self.has_stream

    def get_auth_signals(self) -> dict[str, Any]:
        return dict(self.auth)

    def focus_game_surface(self) -> bool:
        return True

    def capture_jpeg(self, quality: int = 70, width: int | None = None) -> bytes:
        return b"\xff\xd8\xff\xe0FAKEJPEG"

    def capture_png(self) -> bytes:
        import io
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (16, 16), (10, 20, 30)).save(buf, format="PNG")
        return buf.getvalue()

    def capture_clip_png(self, x: float, y: float, width: float, height: float) -> bytes:
        return self.capture_png()

    def remote_click(self, x: float, y: float, button: str = "left", delay_ms: int = 30) -> bool:
        self.clicks.append((x, y, button))
        return True

    def remote_pointer(self, action: str, x: float, y: float, button: str = "left") -> bool:
        self.clicks.append((x, y, f"{action}:{button}"))
        return True

    def remote_drag(self, x1: float, y1: float, x2: float, y2: float, duration_ms: int = 350, steps: int = 16, button: str = "left") -> bool:
        self.drags.append((x1, y1, x2, y2))
        return True

    def remote_mouse_delta(self, dx: int, dy: int, steps: int = 5, delay: float = 0.005) -> bool:
        self.deltas.append((dx, dy))
        return True

    def remote_key(self, key: str, action: str = "press", delay_ms: int = 30) -> bool:
        self.keys.append((key, action))
        return True

    def remote_type_text(self, text: str, delay_ms: int = 20) -> bool:
        return True

    def reload_page(self) -> bool:
        return True

    def goto_url(self, url: str) -> bool:
        self.url = url
        return True

    def export_storage_state(self) -> dict[str, Any]:
        return {"cookies": [{"name": "hg_token", "value": "demo"}], "origins": []}

    def evaluate_all_frames(self, script: str, arg: Any = None) -> list[dict[str, Any]]:
        if "innerText" in script:
            return [{"url": self.url, "is_main": True, "offset": [0, 0], "result": self.text}]
        if "qrHints" in script:
            if self.qr_present:
                return [{"url": self.url, "is_main": True, "offset": [0, 0], "result": {"tag": "CANVAS", "x": 100, "y": 100, "width": 200, "height": 200, "data_url": ""}}]
            return [{"url": self.url, "is_main": True, "offset": [0, 0], "result": None}]
        if "getBoundingClientRect" in script and isinstance(arg, list):
            if self.captcha_present:
                return [{"url": self.url, "is_main": True, "offset": [0, 0], "result": {"selector": ".geetest_box", "x": 200, "y": 150, "width": 300, "height": 220}}]
            return [{"url": self.url, "is_main": True, "offset": [0, 0], "result": None}]
        return [{"url": self.url, "is_main": True, "offset": [0, 0], "result": {"clicked": True, "label": "开始游戏"}}]

    def has_visible_selector_in_frames(self, selectors: Any, **kwargs: Any) -> dict[str, Any]:
        return {"found": False, "selector": "", "frame_url": ""}

    def find_frame_and_fill(self, selectors: Any, value: str, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "selector": "input", "frame_url": self.url}

    def find_frame_and_click(self, selectors: Any, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "clicked": True, "already_checked": False, "selector": "checkbox", "frame_url": self.url}


def test_settings_overlay_and_env_overrides(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OKEF_PORT", "5099")
    monkeypatch.setenv("OKEF_CDP_URL", "http://127.0.0.1:9222")
    monkeypatch.setenv("OKEF_PROFILE_ROOT", str(tmp_path / "profiles"))
    monkeypatch.setenv("OKEF_ISOLATE_TASK_WORKER", "false")

    store = PluginSettingsStore(path=tmp_path / "headless_cloud.json")
    cfg = store.get()
    assert cfg["server"]["port"] == 5099
    assert cfg["cloud"]["cdp_url"] == "http://127.0.0.1:9222"
    assert cfg["cloud"]["profile_root"] == str(tmp_path / "profiles")
    assert cfg["cloud"]["isolate_task_worker"] is False

    base_ok_cfg = {
        "use_gui": True,
        "windows": {"exe": ["Endfield.exe"]},
        "custom_tabs": [["src.gui.GlobalConfigTab", "GlobalConfigTab"]],
        "ocr": {"lib": "onnxocr", "params": {"use_openvino": True, "use_npu": True}},
    }
    headless_cfg = build_headless_ok_config(base_ok_cfg, cfg)
    assert headless_cfg["use_gui"] is False
    assert "windows" not in headless_cfg
    assert "custom_tabs" not in headless_cfg
    assert headless_cfg["browser"]["url"] == DEFAULT_CLOUD_URL
    assert headless_cfg["browser"]["resolution"] == (1920, 1080)
    assert headless_cfg["browser"]["cdp_url"] == "http://127.0.0.1:9222"
    assert headless_cfg["ocr"]["params"]["use_npu"] is False


def test_hypergryph_cloud_state_machine_and_qr(tmp_path: Path):
    cap = _FakeCapture()
    store = PluginSettingsStore(path=tmp_path / "headless_cloud.json")
    mgr = HypergryphCloudManager(
        capture_getter=lambda: cap,
        settings_getter=store.get,
        logs_dir=tmp_path / "logs",
        sessions_dir=tmp_path / "sessions",
    )

    # 1. Logged-in lobby
    st = mgr.inspect_state()
    assert st["state"] == "logged_in_lobby"

    # 2. Queue detection
    cap.text = "排队中，预计 3分钟，前面还有 12 人"
    st_q = mgr.inspect_state()
    assert st_q["state"] == "in_queue"
    assert st_q["queue"]["position"] == 12
    assert _extract_queue_info("排队完成，点击进入游戏")["ready_to_enter"] is True

    # 3. Maintenance detection
    cap.text = "云·终末地服务器维护中，预计开放时间 18:00"
    st_m = mgr.inspect_state()
    assert st_m["state"] == "maintenance"
    assert mgr.maintenance_info is not None

    # 4. Live game stream takes precedence
    mgr.reset_maintenance()
    cap.text = ""
    cap.has_stream = True
    st_g = mgr.inspect_state()
    assert st_g["state"] == "in_game"

    # 5. Need login + QR code extraction
    cap.has_stream = False
    cap.auth["has_token"] = False
    cap.text = "您的通行证账号登录已失效，请重新登录 扫码登录"
    cap.qr_present = True
    st_l = mgr.inspect_state()
    assert st_l["state"] == "need_login"
    qr_res = mgr.login_get_qrcode()
    assert qr_res["ok"] is True
    assert qr_res["available"] is True
    qr_png = mgr.login_get_qrcode_image()
    assert qr_png and qr_png.startswith(b"\x89PNG")


def test_mouse_and_screenshot_hooks_route_to_browser():
    cap = _FakeCapture()
    try:
        res = install_hooks(capture_getter=lambda: cap)
        assert res["ef_mouse"] is True
        assert res["ef_login_screenshot"] is True
        assert res["ef_game_window"] is True

        import src.core.game_window as gw
        import src.image.login_screenshot as ls
        import src.interaction.Mouse as ef_mouse

        assert gw.find_game_hwnd({"exe": ["Endfield.exe"]}) == 1
        assert ef_mouse.active_and_send_mouse_delta(1, dx=120, dy=-40) is True
        assert cap.deltas == [(120, -40)]

        ef_mouse.smooth_drag(1, (100, 200), (300, 250), duration=0.1)
        assert cap.drags == [(100.0, 200.0, 300.0, 250.0)]

        ef_mouse.click_down(1, 120, 240, key="left")
        ef_mouse.click_up(1, key="left")
        assert cap.clicks[-2] == (120.0, 240.0, "down:left")
        assert cap.clicks[-1] == (-1.0, -1.0, "up:left")

        img = ls.capture_window_by_screen(1)
        assert img.size == (16, 16)
    finally:
        uninstall_hooks()


def test_http_api_service_endpoints(tmp_path: Path):
    rt = HeadlessRuntime(
        settings_path=tmp_path / "headless_cloud.json",
        configs_dir=tmp_path / "configs",
        logs_dir=tmp_path / "logs",
    )
    cap = _FakeCapture()
    rt._browser_capture = cap  # type: ignore[assignment]

    svc = HeadlessApiService(rt, access_token="test-secret")

    # Health & OpenAPI are unauthenticated
    code, body = svc.handle_json("GET", "/api/health")
    assert code == 200 and body["data"]["game"] == "okef"

    code, spec = svc.handle_json("GET", "/openapi.json")
    assert code == 200 and "/api/cloudgame/login/qrcode" in spec["paths"]

    # Unauthorized rejected
    code, _ = svc.handle_json("GET", "/api/tasks")
    assert code == 401

    hdr = "Bearer test-secret"
    code, tasks_resp = svc.handle_json("GET", "/api/tasks", auth_header=hdr)
    assert code == 200
    assert any(t["class_name"] == "DailyTask" for t in tasks_resp["data"])

    code, cfg_resp = svc.handle_json("GET", "/api/tasks/DailyTask/config", auth_header=hdr)
    assert code == 200 and cfg_resp["data"]["class_name"] == "DailyTask"

    code, ops_resp = svc.handle_json("GET", "/api/operator/list", auth_header=hdr)
    assert code == 200 and "mouse_delta" in ops_resp["data"]

    code, delta_resp = svc.handle_json(
        "POST",
        "/api/operator/call",
        body={"method": "mouse_delta", "params": {"dx": 50, "dy": -10}},
        auth_header=hdr,
    )
    assert code == 200 and delta_resp["success"] is True
    assert cap.deltas == [(50, -10)]

    st, shot_bytes, media = svc.get_screenshot_bytes()
    assert st == 200 and media == "image/jpeg" and shot_bytes.startswith(b"\xff\xd8")

    # QR code image endpoint
    cap.qr_present = True
    st_qr, qr_bytes, qr_media = svc.get_qrcode_image_bytes()
    assert st_qr == 200 and qr_media == "image/png" and qr_bytes.startswith(b"\x89PNG")
