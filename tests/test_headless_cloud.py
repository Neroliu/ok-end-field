"""Comprehensive unit tests for OK-EF (ok-end-field) headless cloud plugin."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from plugins.headless_cloud.win32_compat import install_win32_compat

install_win32_compat()

from plugins.headless_cloud import (
    CloudLoginRequiredError,
    EXIT_CANCELLED,
    EXIT_ERROR,
    EXIT_LOGIN_REQUIRED,
    EXIT_OK,
    ServerMaintenanceError,
)
from plugins.headless_cloud.browser_interaction import EfBrowserInteraction
from plugins.headless_cloud.config_overlay import (
    DEFAULT_CLOUD_URL,
    PluginSettingsStore,
    build_headless_ok_config,
)
from plugins.headless_cloud.headless_browser import sanitize_account_tag
from plugins.headless_cloud.hooks import install_hooks, uninstall_hooks
from plugins.headless_cloud.hypergryph_cloud import HypergryphCloudManager, _extract_queue_info
from plugins.headless_cloud.llm_vision import LlmVisionResult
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
        self._last_http_error: Any = None
        self.qr_present = False
        self.captcha_present = False
        self.account_tag = "default"
        self.cdp_url = ""
        self.frame_source = "Playwright screenshot"
        self.closed_count = 0

    def connected(self) -> bool:
        return self._connected

    def close(self) -> None:
        self._connected = False
        self.closed_count += 1

    def get_current_url(self) -> str:
        return self.url

    def get_visible_text(self) -> str:
        return self.text

    def has_live_webrtc_video(self) -> bool:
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

    # X-Access-Token accepted & POST /api/auth validates explicit body token strictly
    code, _ = svc.handle_json("GET", "/api/tasks", x_access_token="test-secret")
    assert code == 200
    code, _ = svc.handle_json("POST", "/api/auth", body={"token": "wrong-token"}, auth_header=hdr)
    assert code == 401
    code, _ = svc.handle_json("POST", "/api/auth", body={"token": "test-secret"}, auth_header="")
    assert code == 200

    # Invalid numeric params return 400 instead of 500
    code, _ = svc.handle_json("GET", "/api/backend/logs", query={"limit": "not-an-int"}, auth_header=hdr)
    assert code == 400
    code, _ = svc.handle_json("POST", "/api/cloudgame/enter", body={"timeout": "abc"}, auth_header=hdr)
    assert code == 400


def test_sanitize_account_tag_unified_ascii():
    assert sanitize_account_tag("default") == "default"
    assert sanitize_account_tag("user@example.com") == "user_example_com"
    assert sanitize_account_tag("  acc.1 / 中文  ") == "acc_1"
    assert sanitize_account_tag("___") == "default"
    assert sanitize_account_tag("") == "default"
    assert sanitize_account_tag("My-Tag_01") == "My-Tag_01"


def test_env_overrides_not_persisted_and_empty_cdp_disables(tmp_path: Path, monkeypatch):
    cfg_path = tmp_path / "headless_cloud.json"
    cfg_path.write_text(
        json.dumps({"cloud": {"cdp_url": "http://127.0.0.1:9222", "isolate_task_worker": True}}),
        encoding="utf-8",
    )

    # Active CDP env overrides in memory, but save() must NOT persist them to disk
    monkeypatch.setenv("OKEF_CDP_URL", "http://127.0.0.1:9333")
    monkeypatch.setenv("OKEF_ISOLATE_TASK_WORKER", "false")
    monkeypatch.setenv("OKEF_PORT", "15076")

    store = PluginSettingsStore(path=cfg_path)
    eff = store.get()
    assert eff["cloud"]["cdp_url"] == "http://127.0.0.1:9333"
    assert eff["cloud"]["isolate_task_worker"] is False
    assert eff["server"]["port"] == 15076

    # Echoing full GET /api/settings back into PUT /api/settings must NOT persist env overrides
    echoed = store.get_public()
    echoed["notify"]["cooldown_seconds"] = 120
    store.update(echoed)
    persisted = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert persisted["cloud"]["cdp_url"] == "http://127.0.0.1:9222"
    assert persisted["cloud"]["isolate_task_worker"] is True
    assert persisted["server"]["port"] == 5076
    assert persisted["notify"]["cooldown_seconds"] == 120

    # Explicit empty OKEF_CDP_URL="" must actively disable stale disk cdp_url AND propagate into build_headless_ok_config
    monkeypatch.setenv("OKEF_CDP_URL", "")
    assert store.get()["cloud"]["cdp_url"] == ""
    built = build_headless_ok_config({"use_gui": True}, store.get())
    assert "cdp_url" in built["browser"] and built["browser"]["cdp_url"] == ""


def test_runtime_paths_default_outside_repo_dir(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("OKEF_LOGS_DIR", raising=False)
    monkeypatch.delenv("OKEF_RUNTIME_DIR", raising=False)
    configs_dir = tmp_path / "configs"
    logs_dir = tmp_path / "logs"
    rt = HeadlessRuntime(configs_dir=configs_dir, logs_dir=logs_dir)
    assert rt.settings_store.path == configs_dir / "headless_cloud.json"
    assert rt.settings_store.key_path == configs_dir / ".headless_cloud.key"
    assert rt.llm_vision.debug_dir == logs_dir / "llm_vision"

    from plugins.headless_cloud.win32_compat import _resolve_compat_base_dir

    assert _resolve_compat_base_dir() == logs_dir.resolve() / ".runtime"


def test_http_error_tuple_maintenance_and_status_fields(tmp_path: Path):
    import time

    cap = _FakeCapture()
    cap.text = "normal lobby text"
    cap._last_http_error = (503, "https://endfield.hypergryph.com/cloud", time.monotonic())
    store = PluginSettingsStore(path=tmp_path / "headless_cloud.json")
    mgr = HypergryphCloudManager(
        capture_getter=lambda: cap,
        settings_getter=store.get,
        logs_dir=tmp_path / "logs",
        sessions_dir=tmp_path / "sessions",
    )
    detail = mgr.check_web_maintenance(confirm=False)
    assert detail and "503" in detail

    mgr.reset_maintenance()
    cap._last_http_error = None
    cap.text = "开始游戏 退出登录"
    st = mgr.inspect_state()
    assert st["state"] == "logged_in_lobby"
    assert st["logged_in"] is True
    assert st["frame_source"] == "Playwright screenshot"


def test_task_catalog_schema_fields_for_webui(tmp_path: Path):
    rt = HeadlessRuntime(configs_dir=tmp_path / "configs", logs_dir=tmp_path / "logs")
    tasks = rt.list_tasks()
    daily = next(t for t in tasks if t["class_name"] == "DailyTask")
    assert "has_config" in daily and isinstance(daily["has_config"], bool)
    assert daily["visible"] is True

    detail = rt.get_task_config("DailyTask")
    assert detail["fields"]
    valid_kinds = {"boolean", "select", "multi_selection", "integer", "number", "list", "multiline", "text"}
    for f in detail["fields"]:
        assert f["kind"] in valid_kinds


def test_runtime_task_lifecycle_login_cleanup_abort_and_error(tmp_path: Path):
    rt = HeadlessRuntime(configs_dir=tmp_path / "configs", logs_dir=tmp_path / "logs")
    cap = _FakeCapture()
    rt._browser_capture = cap  # type: ignore[assignment]

    # 1. EXIT_LOGIN_REQUIRED must still close browser when exit_browser_after=True
    rt.ensure_browser_started = lambda *a, **kw: {"state": "need_login"}  # type: ignore[method-assign]
    rt.cloud.enter_game = lambda **kw: (_ for _ in ()).throw(CloudLoginRequiredError("expired"))  # type: ignore[method-assign]
    rc = rt.run_tasks_blocking(["DailyTask"], exit_browser_after=True, notify=False)
    assert rc == EXIT_LOGIN_REQUIRED
    assert cap.closed_count == 1
    assert rt._browser_capture is None
    assert rt.task_status["running"] is False
    assert rt.task_status["last_exit_code"] == EXIT_LOGIN_REQUIRED

    # 2. Aborted run must report cancelled (non-zero), NOT success
    rt._browser_capture = _FakeCapture()  # type: ignore[assignment]
    rt.cloud.enter_game = lambda **kw: {"ok": True, "state": "in_game"}  # type: ignore[method-assign]
    rt.ensure_ok_initialized = lambda: object()  # type: ignore[method-assign]

    def _abort_during_task(_ok_inst, _sel):
        rt._task_stop_event.set()

    rt._execute_single_ok_task = _abort_during_task  # type: ignore[method-assign]
    rc2 = rt.run_tasks_blocking(["DailyTask"], exit_browser_after=True, notify=False)
    assert rc2 == EXIT_CANCELLED
    assert rt.task_status["last_result"] == "cancelled"
    assert rt.task_status["last_exit_code"] == EXIT_CANCELLED
    assert rt.task_status["running"] is False

    # 3. _execute_single_ok_task must surface exceptions thrown inside task_obj.run()
    rt2 = HeadlessRuntime(configs_dir=tmp_path / "configs2", logs_dir=tmp_path / "logs2")

    class _FakeTask:
        name = "FakeTask"
        enabled = False

        def run(self):
            raise RuntimeError("boom inside ok task")

    class _FakeStartController:
        def do_start(self, task_obj, exit_after=False):
            try:
                task_obj.run()
            except RuntimeError:
                pass
            return True

    class _FakeOk:
        class headless_app:
            start_controller = _FakeStartController()

        class task_executor:
            current_task = None

        def get_task(self, _sel):
            return _FakeTask(), False

    try:
        rt2._execute_single_ok_task(_FakeOk(), "FakeTask")
        raise AssertionError("Expected RuntimeError to propagate")
    except RuntimeError as exc:
        assert "boom inside ok task" in str(exc)


def test_llm_fallback_uses_pixel_box_and_budget():
    cap = _FakeCapture()

    class _FakeVision:
        enabled = True
        fallback_enabled = True
        min_confidence = 0.7
        calls = 0

        def try_consume_fallback_budget(self) -> bool:
            self.calls += 1
            return self.calls == 1

        def locate_by_prompt(self, prompt: str, shot: bytes, label: str = "") -> LlmVisionResult:
            return LlmVisionResult(found=True, box=(0.1, 0.2, 0.3, 0.4), confidence=0.92, reason="ok")

    vision = _FakeVision()
    try:
        from ok.task.task import FindFeature

        orig_wf = FindFeature.wait_feature
        FindFeature.wait_feature = lambda self, *a, **kw: None  # type: ignore[method-assign]
        try:
            res_hooks = install_hooks(capture_getter=lambda: cap, llm_vision_getter=lambda: vision)
            assert res_hooks.get("llm_wait_feature") is True
            ff = FindFeature.__new__(FindFeature)
            box = ff.wait_feature("start_btn", time_out=2.0, raise_if_not_found=True)
            assert box is not None
            assert box.x == round(0.1 * 1920)
            assert box.y == round(0.2 * 1080)
            assert box.width == round(0.3 * 1920) - round(0.1 * 1920)
            assert box.height == round(0.4 * 1080) - round(0.2 * 1080)
            assert vision.calls == 1
        finally:
            uninstall_hooks()
            FindFeature.wait_feature = orig_wf  # type: ignore[method-assign]
    except ImportError:
        pass


def test_account_tag_switch_closes_old_capture(tmp_path: Path, monkeypatch):
    rt = HeadlessRuntime(configs_dir=tmp_path / "configs", logs_dir=tmp_path / "logs")
    old_cap = _FakeCapture()
    old_cap.account_tag = "acc_a"
    rt._browser_capture = old_cap  # type: ignore[assignment]

    created: list[dict[str, Any]] = []

    class _DummyCapture(_FakeCapture):
        def __init__(self, cfg: dict[str, Any], exit_event: Any, global_config: Any = None):
            super().__init__()
            self.account_tag = cfg["account_tag"]
            self.cdp_url = cfg.get("cdp_url", "")
            created.append(cfg)

        def start_browser(self) -> None:
            self._connected = True

    import plugins.headless_cloud.runtime as rt_mod

    monkeypatch.setattr(rt_mod, "HeadlessBrowserCaptureMethod", _DummyCapture)
    rt.ensure_browser_started(account_tag="acc.b", persist_tag=False)
    assert old_cap.closed_count == 1
    assert len(created) == 1
    assert created[0]["account_tag"] == "acc_b"


def test_ocr_maintenance_hook_triggers_callback_and_raises():
    try:
        from ok.ocr.OCR import OCR
    except ImportError:
        return

    orig_ocr = OCR.ocr
    seen: list[ServerMaintenanceError] = []

    class _FakeBox:
        def __init__(self, name: str):
            self.name = name

    OCR.ocr = lambda self, *a, **kw: [_FakeBox("服务器正在维护")]  # type: ignore[method-assign]
    try:
        res = install_hooks(
            maintenance_checker=lambda boxes, _ocr: "服务器正在维护" if boxes else None,
            on_maintenance=lambda err: seen.append(err),
        )
        assert res.get("ocr_maintenance") is True
        ocr_inst = OCR.__new__(OCR)
        try:
            ocr_inst.ocr()
            raise AssertionError("Expected ServerMaintenanceError")
        except ServerMaintenanceError as err:
            assert "服务器正在维护" in err.detail
            assert len(seen) == 1
    finally:
        uninstall_hooks()
        OCR.ocr = orig_ocr  # type: ignore[method-assign]


def test_ok_logger_path_redirect_and_log_buffer_reattach(tmp_path: Path):
    import logging

    logs_dir = tmp_path / "custom_logs"
    rt = HeadlessRuntime(configs_dir=tmp_path / "configs", logs_dir=logs_dir)
    try:
        import ok.util.logger as ok_logger

        res = install_hooks(logs_dir=logs_dir)
        assert res.get("ok_logger_path") is True
        resolved_dir = ok_logger.get_relative_path("logs")
        resolved_file = ok_logger.get_relative_path("logs/ok-script.log")
        assert Path(resolved_dir) == logs_dir.resolve()
        assert Path(resolved_file) == logs_dir.resolve() / "ok-script.log"

        # Simulate ok-script config_logger() wiping root handlers, then verify _attach_log_buffer() restores SSE capture
        root_lg = logging.getLogger()
        orig_handlers = list(root_lg.handlers)
        try:
            root_lg.handlers = []
            assert rt.log_buffer not in root_lg.handlers
            rt._attach_log_buffer()
            assert rt.log_buffer in root_lg.handlers
            assert rt.log_buffer in logging.getLogger("ok").handlers
        finally:
            root_lg.handlers = orig_handlers
    except ImportError:
        pass
    finally:
        uninstall_hooks()


def test_login_cdp_url_env_overlay_memory_only(tmp_path: Path, monkeypatch):
    cfg_path = tmp_path / "headless_cloud.json"
    cfg_path.write_text(
        json.dumps({"cloud": {"cdp_url": "http://127.0.0.1:9222", "login_cdp_url": "http://127.0.0.1:9299"}}),
        encoding="utf-8",
    )

    monkeypatch.delenv("OKEF_LOGIN_CDP_URL", raising=False)
    monkeypatch.setenv("CGM_LOGIN_BROWSER_CDP_URL", "http://127.0.0.1:9223")
    store = PluginSettingsStore(path=cfg_path)
    assert store.get()["cloud"]["login_cdp_url"] == "http://127.0.0.1:9223"

    # OKEF_LOGIN_CDP_URL takes precedence over CGM_LOGIN_BROWSER_CDP_URL
    monkeypatch.setenv("OKEF_LOGIN_CDP_URL", "http://127.0.0.1:9224")
    assert store.get()["cloud"]["login_cdp_url"] == "http://127.0.0.1:9224"

    # Echoing GET -> PUT must NOT persist env-controlled login_cdp_url to disk
    echoed = store.get_public()
    echoed["notify"]["cooldown_seconds"] = 90
    store.update(echoed)
    persisted = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert persisted["cloud"]["login_cdp_url"] == "http://127.0.0.1:9299"
    assert persisted["notify"]["cooldown_seconds"] == 90

    # Explicit empty OKEF_LOGIN_CDP_URL="" disables login_cdp_url without falling through
    monkeypatch.setenv("OKEF_LOGIN_CDP_URL", "")
    assert store.get()["cloud"]["login_cdp_url"] == ""


def test_dual_browser_login_vs_task_sessions_and_scoped_stop(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OKEF_CDP_URL", "http://127.0.0.1:9222")
    monkeypatch.setenv("OKEF_LOGIN_CDP_URL", "http://127.0.0.1:9223")

    rt = HeadlessRuntime(configs_dir=tmp_path / "configs", logs_dir=tmp_path / "logs")
    svc = HeadlessApiService(rt, access_token="dual-secret")
    hdr = "Bearer dual-secret"

    created: list[tuple[str, str, _FakeCapture]] = []

    class _TrackedCapture(_FakeCapture):
        def __init__(self, cfg: dict[str, Any], exit_event: Any, global_config: Any = None):
            super().__init__()
            self.account_tag = cfg["account_tag"]
            self.cdp_url = cfg.get("cdp_url", "")
            self.tag_marker = self.cdp_url
            created.append((self.account_tag, self.cdp_url, self))

        def start_browser(self) -> None:
            self._connected = True

        def capture_jpeg(self, quality: int = 70, width: int | None = None) -> bytes:
            return b"\xff\xd8\xff\xe0" + self.cdp_url.encode("ascii")

    import plugins.headless_cloud.runtime as rt_mod

    monkeypatch.setattr(rt_mod, "HeadlessBrowserCaptureMethod", _TrackedCapture)

    # 1. Start task browser (:9222) and login browser (:9223) independently
    code, res_task = svc.handle_json(
        "POST", "/api/cloudgame/start", body={"account_tag": "acc_task", "purpose": "task"}, auth_header=hdr
    )
    assert code == 200 and res_task["success"] is True

    code, res_login = svc.handle_json(
        "POST", "/api/cloudgame/start", body={"account_tag": "acc_login", "purpose": "login"}, auth_header=hdr
    )
    assert code == 200 and res_login["success"] is True

    assert rt._browser_capture is not None
    assert rt._login_browser_capture is not None
    assert rt._browser_capture is not rt._login_browser_capture
    assert rt._browser_capture.cdp_url == "http://127.0.0.1:9222"
    assert rt._login_browser_capture.cdp_url == "http://127.0.0.1:9223"

    # 2. Configure distinct states on task (in_game) vs login (need_login + QR code)
    rt._browser_capture.has_stream = True
    rt._browser_capture.text = ""
    rt._login_browser_capture.has_stream = False
    rt._login_browser_capture.auth["has_token"] = False
    rt._login_browser_capture.text = "您的通行证账号登录已失效，请重新登录 扫码登录"
    rt._login_browser_capture.qr_present = True

    code, st_task = svc.handle_json("GET", "/api/cloudgame/status", query={"inspect": "true"}, auth_header=hdr)
    assert code == 200 and st_task["data"]["state"] == "in_game"

    code, st_login = svc.handle_json(
        "GET", "/api/cloudgame/status", query={"inspect": "true", "purpose": "login"}, auth_header=hdr
    )
    assert code == 200 and st_login["data"]["state"] == "need_login"

    # Login endpoints route to dedicated login session (:9223), not task session (:9222)
    code, login_st = svc.handle_json("GET", "/api/cloudgame/login/status", auth_header=hdr)
    assert code == 200 and login_st["data"]["logged_in"] is False and login_st["data"]["qrcode_available"] is True

    code, qr_res = svc.handle_json("GET", "/api/cloudgame/login/qrcode", auth_header=hdr)
    assert code == 200 and qr_res["data"]["available"] is True

    code, qr_alias = svc.handle_json("GET", "/api/cloudgame/qrcode", auth_header=hdr)
    assert code == 200 and qr_alias["data"]["available"] is True

    st_qr, qr_bytes, qr_media = svc.get_qrcode_image_bytes()
    assert st_qr == 200 and qr_media == "image/png" and qr_bytes.startswith(b"\x89PNG")

    # Screenshot respects purpose=login vs default task
    st_s_task, bytes_task, _ = svc.get_screenshot_bytes(purpose="task")
    st_s_login, bytes_login, _ = svc.get_screenshot_bytes(purpose="login")
    assert st_s_task == 200 and b":9222" in bytes_task
    assert st_s_login == 200 and b":9223" in bytes_login

    # 3. POST /api/cloudgame/stop {"purpose": "login"} ONLY closes login browser; task browser stays alive!
    task_cap = rt._browser_capture
    login_cap = rt._login_browser_capture
    code, stop_login_res = svc.handle_json("POST", "/api/cloudgame/stop", body={"purpose": "login"}, auth_header=hdr)
    assert code == 200 and stop_login_res["success"] is True
    assert login_cap.closed_count == 1
    assert rt._login_browser_capture is None
    assert task_cap.closed_count == 0
    assert rt._browser_capture is task_cap and task_cap.connected() is True

    # 4. Re-open login browser, then stop(purpose="task") ONLY closes task browser; login stays alive!
    code, _ = svc.handle_json("POST", "/api/cloudgame/start", body={"purpose": "login"}, auth_header=hdr)
    assert code == 200 and rt._login_browser_capture is not None
    login_cap2 = rt._login_browser_capture

    code, _ = svc.handle_json("POST", "/api/cloudgame/stop", body={"purpose": "task"}, auth_header=hdr)
    assert code == 200
    assert task_cap.closed_count == 1
    assert rt._browser_capture is None
    assert login_cap2.closed_count == 0 and login_cap2.connected() is True

    # 5. Default POST /api/cloudgame/stop (purpose="all") closes remaining browser(s)
    code, _ = svc.handle_json("POST", "/api/cloudgame/start", body={"purpose": "task"}, auth_header=hdr)
    assert code == 200 and rt._browser_capture is not None
    task_cap2 = rt._browser_capture

    code, _ = svc.handle_json("POST", "/api/cloudgame/stop", body={}, auth_header=hdr)
    assert code == 200
    assert task_cap2.closed_count == 1 and login_cap2.closed_count == 1
    assert rt._browser_capture is None and rt._login_browser_capture is None


def test_single_browser_fallback_when_login_cdp_empty(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OKEF_CDP_URL", "http://127.0.0.1:9222")
    monkeypatch.setenv("OKEF_LOGIN_CDP_URL", "")

    rt = HeadlessRuntime(configs_dir=tmp_path / "configs", logs_dir=tmp_path / "logs")
    assert rt.has_dedicated_login_browser() is False
    assert rt.get_login_cloud() is rt.cloud

    cap = _FakeCapture()
    cap.cdp_url = "http://127.0.0.1:9222"
    rt._browser_capture = cap  # type: ignore[assignment]

    # When a task is running in single-browser mode, stop(purpose="login") must NOT kill the running task browser
    rt.task_status["running"] = True
    rt.stop_browser(purpose="login")
    assert cap.closed_count == 0 and rt._browser_capture is cap

    # When idle, stop(purpose="login") closes the single browser cleanly
    rt.task_status["running"] = False
    rt.stop_browser(purpose="login")
    assert cap.closed_count == 1 and rt._browser_capture is None


def test_hook_signatures_topmost_no_proxy_and_cdp_diagnostics(tmp_path: Path, monkeypatch):
    import asyncio
    from plugins.headless_cloud.headless_browser import (
        CaptureException,
        HeadlessBrowserCaptureMethod,
        ensure_loopback_no_proxy,
    )
    from plugins.headless_cloud.win32_compat import posix_check_mutex, release_posix_mutex

    # 1. posix_check_mutex matches ok.util.process.check_mutex(wait_time=5, kill_wait_time=3, gui=False)
    lock_file = tmp_path / "mutex.lock"
    release_posix_mutex()
    try:
        assert posix_check_mutex(wait_time=2, kill_wait_time=1, gui=True, lock_path=lock_file) is True
        assert posix_check_mutex(5, 3, False, lock_file) is True
    finally:
        release_posix_mutex()

    # 2. ensure_loopback_no_proxy injects loopback hosts whenever HTTP/HTTPS/ALL_PROXY is present
    env_no_proxy: dict[str, str] = {}
    ensure_loopback_no_proxy(env_no_proxy)
    assert "NO_PROXY" not in env_no_proxy

    env_with_all_proxy = {"ALL_PROXY": "socks5://10.0.0.1:1080", "NO_PROXY": "corp.local"}
    ensure_loopback_no_proxy(env_with_all_proxy)
    for host in ("corp.local", "127.0.0.1", "localhost", "::1"):
        assert host in env_with_all_proxy["NO_PROXY"].split(",")
        assert host in env_with_all_proxy["no_proxy"].split(",")

    # 3. TopmostMixin real methods are patched cleanly by install_hooks()
    try:
        res = install_hooks(capture_getter=lambda: _FakeCapture())
        assert res["ef_topmost"] is True
        from src.core.base_mixin.topmost_mixin import TopmostMixin

        tm = TopmostMixin.__new__(TopmostMixin)
        assert tm._is_topmost_enabled() is False
        assert tm.start_topmost_monitor() is None
    finally:
        uninstall_hooks()

    # 4. HeadlessBrowserCaptureMethod: dead loop raises & CDP error preserves cdp_url + both attempts
    cap = HeadlessBrowserCaptureMethod({"cdp_url": "http://127.0.0.1:9222"}, exit_event=None)
    try:
        calls = 0

        async def _fail_launch():
            nonlocal calls
            calls += 1
            raise RuntimeError(f"ws refused #{calls}")

        cap._launch_browser_async = _fail_launch  # type: ignore[method-assign]
        try:
            cap.run_in_loop(cap._launch_with_recovery_async(), timeout=5.0)
            raise AssertionError("Expected CaptureException")
        except CaptureException as exc:
            msg = str(exc)
            assert "http://127.0.0.1:9222" in msg
            assert "ws refused #1" in msg
            assert "ws refused #2" in msg
    finally:
        cap.close()

    # After close(), loop is stopped -> start_browser() must raise CaptureException (not silently return None)
    try:
        cap.start_browser()
        raise AssertionError("Expected CaptureException on stopped loop")
    except CaptureException as exc:
        assert "event loop is not running" in str(exc)

    # 5. StartController device error detail is surfaced by _execute_single_ok_task when do_start() returns False
    rt = HeadlessRuntime(configs_dir=tmp_path / "cfg_err", logs_dir=tmp_path / "log_err")

    class _FailStartController:
        _last_headless_device_error = ""

        def do_start(self, _task_obj, exit_after=False):
            self._last_headless_device_error = "Headless browser start failed: ECONNREFUSED 127.0.0.1:9222"
            return False

    class _FailOk:
        class headless_app:
            start_controller = _FailStartController()

        class task_executor:
            current_task = None

        def get_task(self, _sel):
            return type("T", (), {"name": "DailyTask", "enabled": False})(), False

    try:
        rt._execute_single_ok_task(_FailOk(), "DailyTask")
        raise AssertionError("Expected RuntimeError with device error detail")
    except RuntimeError as exc:
        assert "ECONNREFUSED 127.0.0.1:9222" in str(exc)

    # 6. Empty/closed/internal pages over CDP trigger new_page() instead of attaching to a closed/devtools tab
    class _FakePage:
        def __init__(self, url: str, closed: bool = False):
            self.url = url
            self._closed = closed
            self.goto_urls: list[str] = []

        def is_closed(self) -> bool:
            return self._closed

        def on(self, _evt: str, _fn: Any) -> None:
            pass

        async def set_viewport_size(self, _vp: dict[str, int]) -> None:
            pass

        async def goto(self, url: str, **_kw: Any) -> None:
            self.goto_urls.append(url)
            self.url = url

        async def evaluate(self, _script: str) -> bool:
            return True

        async def close(self) -> None:
            self._closed = True

    class _FakeCdpSession:
        async def send(self, method: str, _params: Any = None) -> dict[str, Any]:
            if method == "Page.addScriptToEvaluateOnNewDocument":
                return {"identifier": "1"}
            return {}

        async def detach(self) -> None:
            pass

    fresh_page = _FakePage("about:blank", closed=False)

    class _FakeContext:
        def __init__(self):
            self.pages = [
                _FakePage("https://old.example", closed=True),
                _FakePage("devtools://devtools/bundled/inspector.html", closed=False),
            ]
            self.new_page_calls = 0

        async def new_page(self):
            self.new_page_calls += 1
            self.pages.append(fresh_page)
            return fresh_page

        async def new_cdp_session(self, _page):
            return _FakeCdpSession()

    fake_ctx = _FakeContext()

    class _FakeChromium:
        async def connect_over_cdp(self, _url: str):
            return type("B", (), {"contexts": [fake_ctx]})()

    class _FakePlaywright:
        chromium = _FakeChromium()

        async def stop(self) -> None:
            pass

    class _FakePlaywrightStarter:
        async def start(self):
            return _FakePlaywright()

    import sys
    import types

    fake_pw_mod = types.ModuleType("playwright.async_api")
    fake_pw_mod.async_playwright = lambda: _FakePlaywrightStarter()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_pw_mod)

    cap2 = HeadlessBrowserCaptureMethod(
        {"cdp_url": "http://127.0.0.1:9222", "capture": "screenshot"},
        exit_event=None,
    )
    try:
        cap2.start_browser()
        assert fake_ctx.new_page_calls == 1
        assert cap2.page is fresh_page
        assert fresh_page.goto_urls == ["https://endfield.hypergryph.com/cloud"]
    finally:
        cap2.close()


def test_pickle_lock_safe_catalog_nonblocking_status_and_stop_cleanup(tmp_path: Path):
    """Regression tests for live production bugs:
    1. cannot pickle '_thread.lock' object when live tasks have bound methods or Lock-backed Configs
    2. Non-blocking GET /api/health & GET /api/task/status under slow browser I/O
    3. stop_tasks() escalating cooperative -> force browser/OK teardown & guaranteed post-task cleanup
    """
    import asyncio
    import copy
    import threading
    import time
    import types
    from plugins.headless_cloud.config_overlay import build_headless_ok_config
    from plugins.headless_cloud.server import _is_fast_api_route, create_starlette_app

    class _LockedConfigDict(dict):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._lock = threading.Lock()

    class _FakeDailyTask:
        name = "Daily Task"
        description = "Daily"
        group_name = "Daily"

        def __init__(self):
            self._lock = threading.Lock()
            self.default_config = _LockedConfigDict({"Enable": True, "Nested": _LockedConfigDict({"A": 1})})
            self.config = _LockedConfigDict({"Enable": True})
            self.config_description = {"Enable": "desc"}
            self.config_type = {
                "Action": {"type": "button", "callback": self.on_click},
            }

        def on_click(self):
            return None

    _FakeDailyTask.__name__ = "DailyTask"
    live_daily = _FakeDailyTask()

    # Raw copy.deepcopy reproduces "cannot pickle '_thread.lock' object"
    try:
        copy.deepcopy(live_daily.config_type)
        assert False, "Expected TypeError from raw deepcopy of bound method on lock-holding task"
    except TypeError as err:
        assert "_thread.lock" in str(err)

    fake_ok = types.SimpleNamespace(
        task_executor=types.SimpleNamespace(onetime_tasks=[live_daily], trigger_tasks=[]),
    )

    rt = HeadlessRuntime(
        settings_path=tmp_path / "headless_cloud.json",
        configs_dir=tmp_path / "configs",
        logs_dir=tmp_path / "logs",
    )
    rt._ok_instance = fake_ok
    svc = HeadlessApiService(rt, access_token="")

    st, tasks_resp = svc.handle_json("GET", "/api/tasks")
    assert st == 200 and tasks_resp["success"] is True

    st, put_resp = svc.handle_json("PUT", "/api/tasks/DailyTask/config", body={"Enable": False})
    assert st == 200 and put_resp["data"]["config"]["Enable"] is False

    started: list[Any] = []
    rt._run_tasks_worker = lambda *a, **kw: (started.append(a) or 0)  # type: ignore[method-assign]
    st, run_resp = svc.handle_json(
        "POST",
        "/api/task/run",
        body={"tasks": ["DailyTask"], "isolate_worker": False, "notify": False},
    )
    assert st == 200 and run_resp["success"] is True
    if rt._task_thread is not None:
        rt._task_thread.join(timeout=3.0)
    assert len(started) == 1

    base_cfg = {"browser": {"url": "https://example.com"}, "unpicklable": threading.Lock()}
    built = build_headless_ok_config(base_cfg, rt.settings_store.get())
    assert built["unpicklable"] is base_cfg["unpicklable"]
    assert built["browser"] is not base_cfg["browser"]

    # Non-blocking status/health endpoints
    assert _is_fast_api_route("GET", "/api/health", {}) is True
    assert _is_fast_api_route("GET", "/api/task/status", {}) is True
    assert _is_fast_api_route("PUT", "/api/tasks/DailyTask/config", {}) is True
    assert _is_fast_api_route("GET", "/api/cloudgame/status", {"inspect": "false"}) is True
    assert _is_fast_api_route("GET", "/api/cloudgame/status", {"inspect": "true"}) is False
    assert _is_fast_api_route("POST", "/api/cloudgame/enter", {}) is False

    try:
        import httpx
        import starlette  # noqa: F401
    except ImportError:
        httpx = None

    if httpx is not None:
        blocker = threading.Event()
        orig_enter = rt.cloud.enter_game
        rt.cloud.enter_game = lambda **kw: (blocker.wait(timeout=5.0), {"ok": True, "message": "done"})[1]  # type: ignore[method-assign]
        app = create_starlette_app(rt, access_token="tok")

        async def _probe():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                slow_task = asyncio.create_task(
                    client.post("/api/cloudgame/enter", json={}, headers={"X-Access-Token": "tok"})
                )
                await asyncio.sleep(0.05)
                t0 = time.monotonic()
                r_health = await client.get("/api/health")
                r_status = await client.get("/api/task/status", headers={"X-Access-Token": "tok"})
                elapsed = time.monotonic() - t0
                blocker.set()
                await slow_task
                return r_health.status_code, r_status.status_code, elapsed

        try:
            h_code, s_code, elapsed = asyncio.run(_probe())
            assert h_code == 200
            assert s_code == 200
            assert elapsed < 1.0
        finally:
            blocker.set()
            rt.cloud.enter_game = orig_enter  # type: ignore[method-assign]

    # stop_tasks() forces executor stop + browser close + shutdown_ok on stuck in-process worker
    rt2 = HeadlessRuntime(
        settings_path=tmp_path / "rt2.json",
        configs_dir=tmp_path / "configs2",
        logs_dir=tmp_path / "logs2",
    )
    stuck_gate = threading.Event()
    events: list[str] = []

    class _FakeExec:
        current_task = None
        onetime_tasks: list[Any] = []
        exit_event = threading.Event()

        def pause(self):
            events.append("pause")

        def stop(self):
            events.append("exec_stop")

    fake_ok2 = types.SimpleNamespace(
        exit_event=threading.Event(),
        task_executor=_FakeExec(),
        quit=lambda: events.append("ok_quit"),
    )

    class _FakeCap:
        def connected(self):
            return True

        def close(self):
            events.append("browser_close")
            stuck_gate.set()

    rt2._ok_instance = fake_ok2
    rt2._browser_capture = _FakeCap()  # type: ignore[assignment]
    rt2.task_status["running"] = True
    rt2.task_status["last_result"] = None
    t_stuck = threading.Thread(target=lambda: stuck_gate.wait(timeout=5.0), daemon=True)
    rt2._task_thread = t_stuck
    t_stuck.start()

    st_after = rt2.stop_tasks(join_timeout=0.3)
    assert st_after["running"] is False
    assert "pause" in events
    assert "exec_stop" in events
    assert fake_ok2.exit_event.is_set()
    assert "browser_close" in events
    assert "ok_quit" in events
    assert rt2._browser_capture is None
    assert rt2._ok_instance is None

    # Post-task cleanup runs shutdown_ok BEFORE stop_browser (preventing NoneType.height teardown race)
    # and runs stop_browser + resets running=False even if shutdown_ok raises on failure
    rt3 = HeadlessRuntime(
        settings_path=tmp_path / "rt3.json",
        configs_dir=tmp_path / "configs3",
        logs_dir=tmp_path / "logs3",
    )
    cleanup_events: list[str] = []
    rt3.ensure_browser_started = lambda **kw: (_ for _ in ()).throw(RuntimeError("boom"))  # type: ignore[method-assign]
    rt3.shutdown_ok = lambda: (cleanup_events.append("shutdown_ok"), (_ for _ in ()).throw(RuntimeError("ok quit failed")))[1]  # type: ignore[method-assign]
    rt3.stop_browser = lambda **kw: cleanup_events.append("stop_browser")  # type: ignore[method-assign]
    rc = rt3.run_tasks_blocking(["DailyTask"], exit_browser_after=True, notify=False)
    assert rc != 0
    assert cleanup_events == ["shutdown_ok", "stop_browser"]
    assert rt3.get_task_status()["running"] is False


def test_auth_signals_rejects_grayscale_uid_and_parses_cloud_web_is_login():
    """Regression: hg_sdk_entry.js writes HG_WEB_SDK_GRAYSCALE_UID & HG_ACCOUNT_SDK_GRAYSCALE_UID
    on every brand-new unauthenticated browser profile; get_auth_signals() must NOT treat them as tokens,
    and MUST detect cloud-game-web:user {"isLogin":"true"} as has_sdk_token=True.
    """
    from plugins.headless_cloud.headless_browser import HeadlessBrowserCaptureMethod

    for non_auth in (
        "HG_WEB_SDK_GRAYSCALE_UID",
        "HG_ACCOUNT_SDK_GRAYSCALE_UID",
        "HG_WEB_SDK_GRAYSCALE_CONFIG",
        "HG_ACCOUNT_SDK_GRAYSCALE_CONFIG",
        "cloud-game-web:download-red-dot-dismissed-at-by-hgid",
        "cloud-game-web:user",
        "GA4_CLIENT_ID",
        "#eventLogDeviceId",
        "welink_cloud_game_uuid",
        "fp",
    ):
        assert HeadlessBrowserCaptureMethod._is_auth_signal_key(non_auth) is False, non_auth

    for auth_key in ("ACCOUNT", "hg_token", "u8_token", "oauth_token", "user_session"):
        assert HeadlessBrowserCaptureMethod._is_auth_signal_key(auth_key) is True, auth_key

    # Full get_auth_signals() async path with mocked Playwright browser/page
    class _MockBrowser:
        def __init__(self, cookies: list[dict[str, str]]):
            self._cookies = cookies

        async def cookies(self):
            return list(self._cookies)

    class _MockPage:
        def __init__(self, store_info: dict[str, Any]):
            self._store_info = store_info

        def is_closed(self) -> bool:
            return False

        async def evaluate(self, _script: str):
            return dict(self._store_info)

    cap = HeadlessBrowserCaptureMethod({}, exit_event=None)
    try:
        # 1. Fresh unauthenticated profile (only grayscale UIDs + empty cloud-game-web:user)
        cap.browser = _MockBrowser([{"name": "_ga", "value": "GA1.1.123"}])
        cap.page = _MockPage({
            "keys": ["HG_WEB_SDK_GRAYSCALE_UID", "HG_ACCOUNT_SDK_GRAYSCALE_UID", "cloud-game-web:user"],
            "has_sdk_token": False,
            "cuid": "",
        })
        sig_unauth = cap.get_auth_signals()
        assert sig_unauth["has_token"] is False
        assert sig_unauth["has_sdk_token"] is False
        assert sig_unauth["storage_keys"] == []
        assert sig_unauth["cookie_keys"] == []

        # 2. Authenticated via cloud-game-web:user {"isLogin":"true"}
        cap.page = _MockPage({
            "keys": ["HG_WEB_SDK_GRAYSCALE_UID", "cloud-game-web:user"],
            "has_sdk_token": True,
            "cuid": "",
        })
        sig_sdk = cap.get_auth_signals()
        assert sig_sdk["has_token"] is True
        assert sig_sdk["has_sdk_token"] is True
        assert "cloud-game-web:user:isLogin" in sig_sdk["storage_keys"]

        # 3. Authenticated via Hypergryph ACCOUNT cookie
        cap.browser = _MockBrowser([{"name": "ACCOUNT", "value": "secret-cookie"}])
        cap.page = _MockPage({"keys": ["HG_WEB_SDK_GRAYSCALE_UID"], "has_sdk_token": False, "cuid": ""})
        sig_cookie = cap.get_auth_signals()
        assert sig_cookie["has_token"] is True
        assert sig_cookie["cookie_keys"] == ["ACCOUNT"]
    finally:
        cap.close()


def test_hypergryph_unauth_landing_and_modal_never_report_logged_in(tmp_path: Path):
    """Regression: unauthenticated landing page (which renders '下载游戏' + '开始游戏') and open login modals
    must ALWAYS report state='need_login' / logged_in=False, and enter_game() must raise CloudLoginRequiredError.
    """
    cap = _FakeCapture()
    store = PluginSettingsStore(path=tmp_path / "headless_cloud.json")
    mgr = HypergryphCloudManager(
        capture_getter=lambda: cap,
        settings_getter=store.get,
        logs_dir=tmp_path / "logs",
        sessions_dir=tmp_path / "sessions",
    )

    # 1. Brand-new unauthenticated desktop landing page
    cap.auth = {"has_token": False, "has_sdk_token": False, "cuid": "", "cookie_keys": [], "storage_keys": []}
    cap.text = "首页 更多 下载 公告 问题反馈 分享 用户中心 下载游戏 开始游戏"
    cap.qr_present = False
    st1 = mgr.inspect_state()
    assert st1["state"] == "need_login"
    assert st1["logged_in"] is False
    ls1 = mgr.login_status()
    assert ls1["logged_in"] is False
    assert ls1["state"] == "need_login"

    # enter_game() must fail fast with CloudLoginRequiredError instead of clicking 开始游戏 forever
    try:
        mgr.enter_game(timeout=5.0)
        raise AssertionError("Expected CloudLoginRequiredError on unauthenticated landing page")
    except CloudLoginRequiredError:
        pass

    # 2. Stale cookie present (has_token=True, has_sdk_token=False) on unauthenticated landing page ('下载游戏'+'开始游戏')
    cap.auth = {"has_token": True, "has_sdk_token": False, "cuid": "", "cookie_keys": ["ACCOUNT"], "storage_keys": []}
    cap.text = "首页 更多 下载游戏 开始游戏 用户中心"
    st2 = mgr.inspect_state()
    assert st2["state"] == "need_login"
    assert st2["logged_in"] is False

    # 3. Login modal open OVER the landing page (where '开始游戏' still appears in background body.innerText)
    cap.text = "首页 下载游戏 开始游戏 请输入手机号 发送验证码 密码登录 扫码登录更方便"
    st3 = mgr.inspect_state()
    assert st3["state"] == "need_login"
    assert st3["logged_in"] is False

    # 4. Login modal detected via DOM selector even if text hasn't matched
    cap.text = "首页 开始游戏"
    cap.has_visible_selector_in_frames = lambda sels, **kw: {  # type: ignore[method-assign]
        "found": any("normalLogin" in s for s in (sels if isinstance(sels, list) else [sels])),
        "selector": "[class*='normalLogin']",
        "frame_url": cap.url,
    }
    st4 = mgr.inspect_state()
    assert st4["state"] == "need_login"
    assert st4["logged_in"] is False

    # 5. Genuinely logged-in lobby (no modal, w3 authenticated markers + isLogin token)
    cap.has_visible_selector_in_frames = lambda sels, **kw: {"found": False, "selector": "", "frame_url": ""}  # type: ignore[method-assign]
    cap.auth = {"has_token": True, "has_sdk_token": True, "cuid": "", "cookie_keys": ["ACCOUNT"], "storage_keys": ["cloud-game-web:user:isLogin"]}
    cap.text = "首页 更多 通行证UID：10001234 未开通畅玩卡 免费时长 600分钟 付费时长 0分钟 开始游戏"
    st5 = mgr.inspect_state()
    assert st5["state"] == "logged_in_lobby"
    assert st5["logged_in"] is True
    ls5 = mgr.login_status()
    assert ls5["logged_in"] is True
    assert ls5["stage"] == "logged_in"


def test_hypergryph_desktop_qr_switch_placeholder_rejection_and_post_routes(tmp_path: Path):
    """Regression:
    1. POST /api/cloudgame/login/qrcode/start and /refresh return 200 (never 404) with logged_in=False.
    2. Desktop QR flow opens login modal ('开始游戏'), then clicks '[class*=qrcodeBtn]' to enter scanLogin.
    3. 1x1 transparent PNG placeholder (hg-account-web-sdk's le.gK) is rejected by login_get_qrcode_image().
    4. Captcha interact supports CloudGameUID ratio-based drag and multi-point clicks.
    """
    import base64

    class _InteractiveQrCapture(_FakeCapture):
        def __init__(self) -> None:
            super().__init__()
            self.auth = {"has_token": False, "has_sdk_token": False, "cuid": "", "cookie_keys": [], "storage_keys": []}
            self.text = "首页 下载游戏 开始游戏 用户中心"
            self.modal_open = False
            self.scan_view = False
            self.qr_ready = False
            self.qr_data_url = ""
            self.clicked_selectors: list[str] = []
            self.clicked_text_labels: list[str] = []

        def evaluate_all_frames(self, script: str, arg: Any = None) -> list[dict[str, Any]]:
            if "document.body.innerText" in script:
                return [{"url": self.url, "is_main": True, "offset": [0, 0], "result": self.text}]
            if "qrHints" in script:
                if self.qr_ready:
                    return [{
                        "url": self.url,
                        "is_main": True,
                        "offset": [0, 0],
                        "result": {
                            "tag": "IMG",
                            "x": 800,
                            "y": 400,
                            "width": 228,
                            "height": 228,
                            "data_url": self.qr_data_url,
                            "expired": "二维码已过期" in self.text,
                            "scanned": "扫码成功" in self.text,
                        },
                    }]
                return [{"url": self.url, "is_main": True, "offset": [0, 0], "result": None}]
            if "getBoundingClientRect" in script and isinstance(arg, list) and any("geetest" in str(x) for x in arg):
                if self.captcha_present:
                    return [{
                        "url": self.url,
                        "is_main": True,
                        "offset": [0, 0],
                        "result": {"selector": ".geetest_box", "x": 200, "y": 100, "width": 400, "height": 200},
                    }]
                return [{"url": self.url, "is_main": True, "offset": [0, 0], "result": None}]
            # _click_text_button
            if isinstance(arg, list):
                if "开始游戏" in arg and not self.modal_open:
                    self.modal_open = True
                    self.text = "首页 下载游戏 开始游戏 请输入手机号 发送验证码 密码登录 扫码登录更方便"
                    self.clicked_text_labels.append("开始游戏")
                    return [{"url": self.url, "is_main": True, "offset": [0, 0], "result": {"clicked": True, "label": "开始游戏"}}]
                if "点击刷新" in arg or "刷新" in arg:
                    self.text = "首页 下载游戏 开始游戏 支持 App： 扫描二维码"
                    self.qr_ready = True
                    self.clicked_text_labels.append("刷新")
                    return [{"url": self.url, "is_main": True, "offset": [0, 0], "result": {"clicked": True, "label": "刷新"}}]
            return [{"url": self.url, "is_main": True, "offset": [0, 0], "result": {"clicked": False, "label": ""}}]

        def has_visible_selector_in_frames(self, selectors: Any, **kwargs: Any) -> dict[str, Any]:
            sels = selectors if isinstance(selectors, list) else [selectors]
            if self.scan_view and any("scanLogin" in str(s) for s in sels):
                return {"found": True, "selector": "[class*='scanLogin']", "frame_url": self.url}
            if self.modal_open and any("normalLogin" in str(s) for s in sels):
                return {"found": True, "selector": "[class*='normalLogin']", "frame_url": self.url}
            return {"found": False, "selector": "", "frame_url": ""}

        def find_frame_and_click(self, selectors: Any, **kwargs: Any) -> dict[str, Any]:
            sels = selectors if isinstance(selectors, list) else [selectors]
            if self.modal_open and any("qrcodeBtn" in str(s) for s in sels):
                self.scan_view = True
                self.qr_ready = True
                self.text = "首页 下载游戏 开始游戏 请使用以下 App 扫描二维码 支持 App："
                self.clicked_selectors.append("[class*='qrcodeBtn']")
                return {"ok": True, "clicked": True, "already_checked": False, "selector": "[class*='qrcodeBtn']", "frame_url": self.url}
            if self.scan_view and any("back" in str(s) for s in sels):
                self.scan_view = False
                self.qr_ready = False
                self.clicked_selectors.append("back")
                return {"ok": True, "clicked": True, "already_checked": False, "selector": "[class*='back']", "frame_url": self.url}
            if self.scan_view and any("statusWrapper" in str(s) for s in sels) and "二维码已过期" in self.text:
                self.text = "首页 下载游戏 开始游戏 请使用以下 App 扫描二维码 支持 App："
                self.qr_ready = True
                self.clicked_selectors.append("statusWrapper")
                return {"ok": True, "clicked": True, "already_checked": False, "selector": "[class*='statusWrapper']", "frame_url": self.url}
            return {"ok": False, "clicked": False, "already_checked": False, "selector": "", "frame_url": ""}

    rt = HeadlessRuntime(
        settings_path=tmp_path / "headless_cloud.json",
        configs_dir=tmp_path / "configs",
        logs_dir=tmp_path / "logs",
    )
    cap = _InteractiveQrCapture()
    cap.account_tag = "acc_qr"
    rt._browser_capture = cap  # type: ignore[assignment]
    svc = HeadlessApiService(rt, access_token="qr-secret")
    hdr = "Bearer qr-secret"

    # OpenAPI includes new POST QR endpoints
    code, spec = svc.handle_json("GET", "/openapi.json")
    assert code == 200
    assert "/api/cloudgame/login/qrcode/start" in spec["paths"]
    assert "/api/cloudgame/login/qrcode/refresh" in spec["paths"]

    # 1. POST /api/cloudgame/login/qrcode/start opens modal -> clicks desktop qrcodeBtn -> returns QR ready + logged_in=False
    code, res = svc.handle_json(
        "POST",
        "/api/cloudgame/login/qrcode/start",
        body={"account_tag": "acc_qr", "timeout": 3.0},
        auth_header=hdr,
    )
    assert code == 200
    assert res["success"] is True
    assert res["data"]["available"] is True
    assert res["data"]["logged_in"] is False
    assert res["data"]["stage"] == "qrcode_ready"
    assert "开始游戏" in cap.clicked_text_labels
    assert "[class*='qrcodeBtn']" in cap.clicked_selectors

    # 2. Tiny 1x1 transparent PNG data_url (hg-account-web-sdk le.gK) must be rejected in favor of clip capture
    tiny_1x1_png = (
        "data:image/png;base64,"
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
    )
    cap.qr_data_url = tiny_1x1_png
    clip_calls = 0
    orig_clip = cap.capture_clip_png

    def _counting_clip(*a, **kw):
        nonlocal clip_calls
        clip_calls += 1
        return orig_clip(*a, **kw)

    cap.capture_clip_png = _counting_clip  # type: ignore[method-assign]
    st_img, img_bytes, media = svc.get_qrcode_image_bytes()
    assert st_img == 200 and media == "image/png" and img_bytes.startswith(b"\x89PNG")
    assert clip_calls == 1

    # Valid large PNG data_url (>=200 bytes) is decoded directly without clip screenshot
    real_png = b"\x89PNG\r\n\x1a\n" + (b"\x00" * 300)
    cap.qr_data_url = "data:image/png;base64," + base64.b64encode(real_png).decode("ascii")
    st_img2, img_bytes2, _ = svc.get_qrcode_image_bytes()
    assert st_img2 == 200 and img_bytes2 == real_png
    assert clip_calls == 1

    # 3. POST /api/cloudgame/login/qrcode/refresh regenerates QR and returns 200 + logged_in=False
    code_ref, res_ref = svc.handle_json(
        "POST",
        "/api/cloudgame/login/qrcode/refresh",
        body={"account_tag": "acc_qr", "timeout": 3.0},
        auth_header=hdr,
    )
    assert code_ref == 200
    assert res_ref["success"] is True
    assert res_ref["data"]["available"] is True
    assert res_ref["data"]["logged_in"] is False
    assert "back" in cap.clicked_selectors

    # 4. Captcha interact supports CloudGameUID ratio-based drag & multi-point clicks
    cap.captcha_present = True
    code_drag, drag_res = svc.handle_json(
        "POST",
        "/api/cloudgame/login/captcha/interact",
        body={
            "action": "drag",
            "params": {"from_x_ratio": 0.1, "from_y_ratio": 0.5, "to_x_ratio": 0.6, "to_y_ratio": 0.5},
            "wait_after": 0.0,
        },
        auth_header=hdr,
    )
    assert code_drag == 200 and drag_res["success"] is True
    # box is x=200, y=100, w=400, h=200 -> (240, 200) -> (440, 200)
    assert cap.drags[-1] == (240.0, 200.0, 440.0, 200.0)

    code_clicks, clicks_res = svc.handle_json(
        "POST",
        "/api/cloudgame/login/captcha/interact",
        body={
            "action": "clicks",
            "params": {"points": [{"x_ratio": 0.25, "y_ratio": 0.5}, {"x_ratio": 0.75, "y_ratio": 0.25}]},
            "wait_after": 0.0,
        },
        auth_header=hdr,
    )
    assert code_clicks == 200 and clicks_res["success"] is True
    assert (300.0, 200.0, "left") in cap.clicks
    assert (500.0, 150.0, "left") in cap.clicks


def test_memory_leak_lifecycle_locks_playwright_teardown_and_trim(tmp_path: Path, monkeypatch):
    """Regression tests for Phase 2 memory/process/thread leak fixes:
    (a) Concurrent ensure_login_browser_started + stop_browser lock safety & failed start_browser cleanup
    (b) _close_async always calls playwright.stop() even when CDP/page hang + fresh-tab replacement + _owns_context + future cancel
    (c) _launch_browser_async closes prior playwright before restarting
    (d) stop_browser / stop_login_browser invokes _trim_process_memory() and clears dm.interaction.capture
    """
    import asyncio
    import sys
    import threading
    import time
    import types
    import pytest
    from plugins.headless_cloud.headless_browser import HeadlessBrowserCaptureMethod

    # (a) Concurrent ensure_login_browser_started + stop_browser lock safety & failed start_browser cleanup
    rt = HeadlessRuntime(configs_dir=tmp_path / "cfg", logs_dir=tmp_path / "logs")
    rt.update_settings({"cloud": {"cdp_url": "http://127.0.0.1:9222", "login_cdp_url": "http://127.0.0.1:9223"}})
    rt.login_cloud.inspect_state = lambda: {"state": "need_login"}  # type: ignore[method-assign]
    rt.cloud.inspect_state = lambda: {"state": "need_login"}  # type: ignore[method-assign]

    created: list[Any] = []
    create_lock = threading.Lock()

    class _SlowFakeCap:
        def __init__(self, cfg, exit_event):
            self.account_tag = sanitize_account_tag(cfg.get("account_tag", "default"))
            self.cdp_url = str(cfg.get("cdp_url") or "")
            self._connected = False
            self.close_calls = 0
            with create_lock:
                created.append(self)

        def connected(self) -> bool:
            return self._connected

        def start_browser(self) -> None:
            time.sleep(0.03)
            self._connected = True

        def close(self) -> None:
            self._connected = False
            self.close_calls += 1

    monkeypatch.setattr("plugins.headless_cloud.runtime.HeadlessBrowserCaptureMethod", _SlowFakeCap)
    errors: list[BaseException] = []

    def _worker_start() -> None:
        try:
            rt.ensure_login_browser_started(account_tag="acc1")
        except BaseException as exc:
            errors.append(exc)

    def _worker_stop() -> None:
        try:
            time.sleep(0.01)
            rt.stop_browser(purpose="login")
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=_worker_start),
        threading.Thread(target=_worker_start),
        threading.Thread(target=_worker_stop),
        threading.Thread(target=_worker_start),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
    assert errors == []

    active = rt._login_browser_capture
    for inst in created:
        if inst is not active:
            assert inst.close_calls >= 1

    rt.stop_browser(purpose="all")
    for inst in created:
        assert inst.close_calls >= 1

    # Failed start_browser must ALWAYS call cap.close() and leave capture unset
    failed_caps: list[Any] = []

    class _FailStartCap(_SlowFakeCap):
        def start_browser(self) -> None:
            failed_caps.append(self)
            raise TimeoutError("cdp start timeout")

    monkeypatch.setattr("plugins.headless_cloud.runtime.HeadlessBrowserCaptureMethod", _FailStartCap)
    with pytest.raises(TimeoutError):
        rt.ensure_login_browser_started(account_tag="acc_fail")
    assert rt._login_browser_capture is None
    assert len(failed_caps) == 1 and failed_caps[0].close_calls == 1

    with pytest.raises(TimeoutError):
        rt.ensure_browser_started(account_tag="acc_fail", persist_tag=False)
    assert rt._browser_capture is None
    assert len(failed_caps) == 2 and failed_caps[1].close_calls == 1

    # (d) stop_browser / stop_login_browser invokes _trim_process_memory() and clears dm.interaction.capture
    trim_calls = 0
    orig_trim = rt._trim_process_memory

    def _counting_trim() -> None:
        nonlocal trim_calls
        trim_calls += 1
        orig_trim()

    rt._trim_process_memory = _counting_trim  # type: ignore[method-assign]
    fake_interaction = types.SimpleNamespace(capture=object())
    fake_dm = types.SimpleNamespace(
        capture_method=types.SimpleNamespace(close=lambda: None),
        interaction=fake_interaction,
    )
    rt._ok_instance = types.SimpleNamespace(device_manager=fake_dm)
    rt.stop_browser(purpose="task")
    assert trim_calls == 1
    assert fake_dm.capture_method is None
    assert fake_interaction.capture is None
    rt.stop_login_browser()
    assert trim_calls == 2

    # (b) _close_async ALWAYS calls playwright.stop() even when CDP/page steps hang + fresh-tab replacement + future cancel
    cap = HeadlessBrowserCaptureMethod({"cdp_url": "http://127.0.0.1:9223", "capture": "screenshot"}, threading.Event())
    try:
        hang_events: list[str] = []

        class _HangingCdp:
            async def send(self, method: str, params=None):
                hang_events.append(f"cdp:{method}")
                await asyncio.sleep(10.0)

            async def detach(self):
                hang_events.append("cdp:detach")
                await asyncio.sleep(10.0)

        class _HangingPage:
            def is_closed(self) -> bool:
                return False

            async def evaluate(self, _js: str):
                hang_events.append("page:eval")
                await asyncio.sleep(10.0)

            async def goto(self, _url: str, timeout: int = 2000):
                hang_events.append("page:goto")
                await asyncio.sleep(10.0)

            async def close(self):
                hang_events.append("page:close")
                await asyncio.sleep(10.0)

        class _HangingBrowser:
            def __init__(self, pg):
                self.pages = [pg]

            async def new_page(self):
                hang_events.append("browser:new_page")
                await asyncio.sleep(10.0)

        class _TrackingPw:
            def __init__(self):
                self.stopped = False

            async def stop(self):
                self.stopped = True
                hang_events.append("pw:stop")

        pg = _HangingPage()
        pw = _TrackingPw()
        cap.page = pg
        cap._cdp = _HangingCdp()
        cap._cdp_script_ids = ["scr-1"]
        cap._cdp_emulation_applied = True
        cap.browser = _HangingBrowser(pg)
        cap.playwright = pw
        cap._owns_browser = False
        cap._owns_context = False

        real_wait_for = asyncio.wait_for

        async def _fast_wait_for(aw, timeout=None):
            return await real_wait_for(aw, timeout=min(timeout, 0.03) if timeout is not None else None)

        monkeypatch.setattr("plugins.headless_cloud.headless_browser.asyncio.wait_for", _fast_wait_for)
        cap.run_in_loop(cap._close_async(), timeout=5.0)
        assert pw.stopped is True
        assert cap.playwright is None
        assert "pw:stop" in hang_events
        monkeypatch.setattr("plugins.headless_cloud.headless_browser.asyncio.wait_for", real_wait_for)

        # Fresh-tab replacement on shared CDP close destroys old WebContents while keeping blank tab alive
        swap_events: list[str] = []

        class _SwapPage:
            def __init__(self, name: str):
                self.name = name
                self._closed = False

            def is_closed(self) -> bool:
                return self._closed

            async def evaluate(self, _js: str):
                swap_events.append(f"eval:{self.name}")

            async def close(self):
                self._closed = True
                swap_events.append(f"close:{self.name}")

        old_tab = _SwapPage("old")
        new_tab = _SwapPage("blank")

        class _SwapCtx:
            def __init__(self):
                self.pages = [old_tab]
                self.closed = False

            async def new_page(self):
                swap_events.append("new_page")
                self.pages.append(new_tab)
                return new_tab

            async def close(self):
                self.closed = True

        ctx = _SwapCtx()
        cap.page = old_tab
        cap.browser = ctx
        cap._owns_browser = False
        cap._owns_context = False
        cap.playwright = _TrackingPw()
        cap.run_in_loop(cap._close_async(), timeout=5.0)
        assert old_tab.is_closed() is True
        assert new_tab.is_closed() is False
        assert ctx.closed is False
        assert swap_events == ["eval:old", "new_page", "close:old"]

        # _owns_context=True closes created context on empty CDP
        ctx2 = _SwapCtx()
        cap.browser = ctx2
        cap._owns_browser = False
        cap._owns_context = True
        cap.run_in_loop(cap._close_async(), timeout=5.0)
        assert ctx2.closed is True
        assert cap._owns_context is False

        # run_in_loop / _run_quietly cancel timed-out coroutines
        cancelled_flags: list[bool] = []

        async def _slow_coro():
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                cancelled_flags.append(True)
                raise

        with pytest.raises(TimeoutError):
            cap.run_in_loop(_slow_coro(), timeout=0.03)
        assert cap._run_quietly(_slow_coro(), timeout=0.03) is None
        time.sleep(0.05)
        assert len(cancelled_flags) == 2
    finally:
        cap.close()
    assert cap.loop.is_closed()

    # (c) _launch_browser_async closes prior playwright before restarting
    cap2 = HeadlessBrowserCaptureMethod({"cdp_url": "http://127.0.0.1:9223", "capture": "screenshot"}, threading.Event())
    try:
        prior_pw_stopped = False

        class _PriorPw:
            async def stop(self):
                nonlocal prior_pw_stopped
                prior_pw_stopped = True

        class _LaunchPage:
            def __init__(self):
                self.url = "about:blank"
                self._closed = False

            def is_closed(self) -> bool:
                return self._closed

            def on(self, _evt: str, _cb: Any) -> None:
                pass

            async def set_viewport_size(self, _vp: dict[str, int]) -> None:
                pass

            async def goto(self, url: str, **_kw: Any) -> None:
                self.url = url

            async def evaluate(self, _js: str) -> None:
                pass

            async def close(self) -> None:
                self._closed = True

        class _LaunchCdp:
            async def send(self, method: str, params=None):
                if method == "Page.addScriptToEvaluateOnNewDocument":
                    return {"identifier": "ef-script-1"}
                return {}

            async def detach(self):
                pass

        page_obj = _LaunchPage()

        class _LaunchCtx:
            pages = [page_obj]

            async def new_cdp_session(self, _page):
                return _LaunchCdp()

        class _LaunchBrowser:
            contexts = [_LaunchCtx()]

            async def close(self):
                pass

        class _NewPw:
            def __init__(self):
                self.chromium = types.SimpleNamespace(connect_over_cdp=self._connect)

            async def _connect(self, _url: str):
                return _LaunchBrowser()

            async def stop(self):
                pass

        class _Starter:
            async def start(self):
                return _NewPw()

        fake_pw_mod = types.ModuleType("playwright.async_api")
        fake_pw_mod.async_playwright = lambda: _Starter()  # type: ignore[attr-defined]
        fake_pw_pkg = types.ModuleType("playwright")
        fake_pw_pkg.async_api = fake_pw_mod  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "playwright", fake_pw_pkg)
        monkeypatch.setitem(sys.modules, "playwright.async_api", fake_pw_mod)

        cap2.playwright = _PriorPw()
        cap2.run_in_loop(cap2._launch_browser_async(), timeout=5.0)
        assert prior_pw_stopped is True

        # Last-resort driver process termination if playwright.stop() raises/hangs during close()
        term_events: list[str] = []

        class _StubProc:
            returncode = None

            def terminate(self):
                term_events.append("proc_terminate")

        class _StubTransport:
            def __init__(self):
                self._proc = _StubProc()

            def request_stop(self):
                term_events.append("request_stop")

        class _HungPw:
            def __init__(self):
                self._client = types.SimpleNamespace(_transport=_StubTransport())

            async def stop(self):
                raise TimeoutError("pw stop hung")

        cap2.playwright = _HungPw()
    finally:
        cap2.close()
    assert cap2.playwright is None
    assert "request_stop" in term_events
    assert "proc_terminate" in term_events


def test_parse_cloud_quota_from_text_all_cases():
    from datetime import date, timedelta
    from plugins.headless_cloud.hypergryph_cloud import parse_cloud_quota_from_text

    # 1. Active pass with days left + free/paid minutes
    q1 = parse_cloud_quota_from_text("畅玩卡 剩余18天\n免费时长 120分钟\n付费时长 5分钟")
    assert q1["supported"] is True
    assert q1["checked"] is True
    assert q1["has_pass"] is True
    assert q1["pass_name"] == "畅玩卡"
    assert q1["pass_days_left"] == 18
    assert q1["pass_expire_text"] == "剩余18天"
    assert q1["free_minutes"] == 120
    assert q1["paid_minutes"] == 5
    assert q1["remaining_minutes"] == 125
    assert q1["remaining_text"] == "2小时5分钟"
    assert q1["can_play"] is True
    assert q1["exhausted"] is False

    # 2. Hypergryph active card marker ("正在使用畅玩卡") + future date
    future_day = (date.today() + timedelta(days=7)).isoformat()
    q_hg = parse_cloud_quota_from_text("正在使用畅玩卡\n剩余时长 01:30:00")
    assert q_hg["has_pass"] is True
    assert q_hg["remaining_minutes"] == 90
    assert q_hg["exhausted"] is False

    q_date = parse_cloud_quota_from_text(f"畅玩卡 有效期至 {future_day}")
    assert q_date["has_pass"] is True
    assert q_date["pass_days_left"] == 7

    # 3. No pass + free/paid minutes
    q2 = parse_cloud_quota_from_text("未开通畅玩卡\n免费时长 30分钟\n付费时长 15分钟")
    assert q2["checked"] is True
    assert q2["has_pass"] is False
    assert q2["remaining_minutes"] == 45
    assert q2["remaining_text"] == "45分钟"
    assert q2["can_play"] is True
    assert q2["exhausted"] is False

    # 4. No pass + 0 minutes -> exhausted=True
    q3 = parse_cloud_quota_from_text("未开通畅玩卡\n免费时长 0分钟\n付费时长 0分钟")
    assert q3["checked"] is True
    assert q3["has_pass"] is False
    assert q3["remaining_minutes"] == 0
    assert q3["can_play"] is False
    assert q3["exhausted"] is True

    # 5. Zero-false-positive: unknown pass + 0 minutes must NOT set exhausted=True
    q_unk = parse_cloud_quota_from_text("免费时长 0分钟")
    assert q_unk["checked"] is True
    assert q_unk["has_pass"] is None
    assert q_unk["remaining_minutes"] == 0
    assert q_unk["exhausted"] is False

    # 6. Explicit zero-duration prompt -> exhausted=True
    q4 = parse_cloud_quota_from_text("当前可用时长不足，请购买时长后再试")
    assert q4["checked"] is True
    assert q4["exhausted"] is True
    assert q4["can_play"] is False

    # 7. Active pass + "免费时长已用完" -> NOT exhausted
    q_pass_free = parse_cloud_quota_from_text("畅玩卡生效中 免费时长已用完")
    assert q_pass_free["has_pass"] is True
    assert q_pass_free["exhausted"] is False

    # 8. Empty / unparseable -> checked=False, exhausted=False
    for raw in ("", "   ", "云·终末地 加载中... 开始游戏"):
        q_empty = parse_cloud_quota_from_text(raw)
        assert q_empty["supported"] is True
        assert q_empty["checked"] is False
        assert q_empty["has_pass"] is None
        assert q_empty["remaining_minutes"] is None
        assert q_empty["exhausted"] is False


def test_okef_login_status_task_status_and_no_playtime_early_abort(tmp_path: Path):
    import time
    import types
    from plugins.headless_cloud import EXIT_NO_PLAYTIME

    # 1. Login status, cloud status, and task status expose cloud_quota
    rt = HeadlessRuntime(
        settings_path=tmp_path / "headless_cloud.json",
        configs_dir=tmp_path / "configs",
        logs_dir=tmp_path / "logs",
    )
    cap = _FakeCapture()
    cap.text = "通行证UID: 889900\n畅玩卡 剩余12天\n免费时长 90分钟\n付费时长 10分钟\n开始游戏"
    rt._browser_capture = cap  # type: ignore[assignment]
    rt._login_browser_capture = cap  # type: ignore[assignment]
    svc = HeadlessApiService(rt, access_token="")

    code, login_res = svc.handle_json("GET", "/api/cloudgame/login/status")
    assert code == 200
    ql = login_res["data"]["cloud_quota"]
    assert ql["checked"] is True
    assert ql["has_pass"] is True
    assert ql["pass_days_left"] == 12
    assert ql["remaining_minutes"] == 100
    assert ql["exhausted"] is False

    code2, cloud_res = svc.handle_json("GET", "/api/cloudgame/status")
    assert code2 == 200
    assert cloud_res["data"]["cloud_quota"]["pass_days_left"] == 12

    seen_quota_before_game: list[dict[str, Any]] = []
    orig_eval_frames = cap.evaluate_all_frames

    def _enter_transition(script: str, arg: Any = None):
        if isinstance(arg, list) and "开始游戏" in arg:
            st_c, t_res = svc.handle_json("GET", "/api/task/status")
            assert st_c == 200
            if t_res["data"].get("cloud_quota"):
                seen_quota_before_game.append(t_res["data"]["cloud_quota"])
            cap.has_stream = True
            return [{"url": cap.url, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "label": "开始游戏"}}]
        return orig_eval_frames(script, arg)

    cap.evaluate_all_frames = _enter_transition  # type: ignore[method-assign]
    rt.ensure_browser_started = lambda **kw: rt.cloud.get_status()  # type: ignore[method-assign]
    orig_enter = rt.cloud.enter_game
    rt.cloud.enter_game = lambda **kw: orig_enter(poll_interval=0.05, **kw)  # type: ignore[method-assign]
    rt.ensure_ok_initialized = lambda: types.SimpleNamespace(get_task=lambda s: (types.SimpleNamespace(), False))  # type: ignore[method-assign]
    rt._execute_single_ok_task = lambda ok_inst, sel: None  # type: ignore[method-assign]

    rc = rt.run_tasks_blocking(["DailyTask"], account_tag="ef_u1", exit_browser_after=False, notify=False)
    assert rc == EXIT_OK
    assert seen_quota_before_game and seen_quota_before_game[0]["pass_days_left"] == 12
    _, task_st = svc.handle_json("GET", "/api/task/status")
    assert task_st["data"]["cloud_quota"]["remaining_minutes"] == 100

    # 2. Early no_playtime abort BEFORE clicking Start Game closes browser cleanly
    rt2 = HeadlessRuntime(
        settings_path=tmp_path / "headless_cloud2.json",
        configs_dir=tmp_path / "configs2",
        logs_dir=tmp_path / "logs2",
    )
    cap2 = _FakeCapture()
    cap2.text = "通行证UID: 776655\n未开通畅玩卡\n免费时长 0分钟\n付费时长 0分钟\n开始游戏"
    rt2._browser_capture = cap2  # type: ignore[assignment]
    start_clicks: list[Any] = []
    orig_eval2 = cap2.evaluate_all_frames

    def _track_start(script: str, arg: Any = None):
        if isinstance(arg, list) and "开始游戏" in arg:
            start_clicks.append(arg)
        return orig_eval2(script, arg)

    cap2.evaluate_all_frames = _track_start  # type: ignore[method-assign]
    rt2.ensure_browser_started = lambda **kw: rt2.cloud.get_status()  # type: ignore[method-assign]
    stop_calls: list[str] = []
    orig_stop = rt2.stop_browser

    def _rec_stop(purpose: str = "all") -> None:
        stop_calls.append(purpose)
        orig_stop(purpose=purpose)

    rt2.stop_browser = _rec_stop  # type: ignore[method-assign]
    t0 = time.monotonic()
    rc2 = rt2.run_tasks_blocking(["DailyTask"], account_tag="ef_zero", exit_browser_after=True, notify=False)
    assert rc2 == EXIT_NO_PLAYTIME
    assert (time.monotonic() - t0) < 2.0
    assert start_clicks == []
    assert "task" in stop_calls
    assert rt2._browser_capture is None
    st2 = rt2.get_task_status()
    assert st2["last_result"] == "no_playtime"
    assert st2["last_error"] == "云游戏无畅玩卡且可用游戏时长为 0，已自动停止任务"
    assert st2["cloud_quota"]["exhausted"] is True
    assert st2["running"] is False

    # 3. Post-click zero-duration modal aborts immediately
    rt3 = HeadlessRuntime(
        settings_path=tmp_path / "headless_cloud3.json",
        configs_dir=tmp_path / "configs3",
        logs_dir=tmp_path / "logs3",
    )
    cap3 = _FakeCapture()
    cap3.text = "通行证UID: 554433\n开始游戏"
    rt3._browser_capture = cap3  # type: ignore[assignment]
    orig_eval3 = cap3.evaluate_all_frames

    def _modal_on_click(script: str, arg: Any = None):
        if isinstance(arg, list) and "开始游戏" in arg:
            cap3.text = "通行证UID: 554433\n您的云游戏时长已耗尽，请购买时长"
            return [{"url": cap3.url, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "label": "开始游戏"}}]
        return orig_eval3(script, arg)

    cap3.evaluate_all_frames = _modal_on_click  # type: ignore[method-assign]
    rt3.ensure_browser_started = lambda **kw: rt3.cloud.get_status()  # type: ignore[method-assign]
    orig_enter3 = rt3.cloud.enter_game
    rt3.cloud.enter_game = lambda **kw: orig_enter3(poll_interval=0.05, **kw)  # type: ignore[method-assign]
    rc3 = rt3.run_tasks_blocking(["DailyTask"], account_tag="ef_modal", exit_browser_after=True, notify=False)
    assert rc3 == EXIT_NO_PLAYTIME
    assert rt3._browser_capture is None
    assert rt3.get_task_status()["last_result"] == "no_playtime"
    assert rt3.get_task_status()["cloud_quota"]["exhausted"] is True


def test_enter_game_spa_hydration_grace_and_immediate_hard_unauth(tmp_path: Path):
    """Regression: right after domcontentloaded on :9222 task startup, endfield.hypergryph.com/cloud
    may render its landing shell ('下载游戏' + '开始游戏') while hg-account-web-sdk is still hydrating
    cloud-game-web:user and lobby DOM. enter_game() must tolerate transient SPA hydration without
    falsely raising CloudLoginRequiredError, yet still fail fast on explicit expiry/open login modal
    and raise CloudLoginRequiredError if auth never hydrates past the grace window.
    """
    import time

    store = PluginSettingsStore(path=tmp_path / "headless_cloud.json")

    # 1. Transient landing shell with Hypergryph cookie -> hydrates on 3rd poll -> enters game cleanly
    cap = _FakeCapture()
    cap.auth = {"has_token": True, "has_sdk_token": False, "cuid": "", "cookie_keys": ["ACCOUNT"], "storage_keys": []}
    cap.text = "首页 更多 下载游戏 开始游戏 用户中心"
    polls = 0
    promote_calls = 0

    def _promote() -> int:
        nonlocal promote_calls
        promote_calls += 1
        return 1

    cap.promote_session_cookies = _promote  # type: ignore[attr-defined]
    orig_eval = cap.evaluate_all_frames

    def _hydrating_eval(script: str, arg: Any = None):
        nonlocal polls
        if isinstance(arg, list) and "开始游戏" in arg:
            cap.has_stream = True
            return [{"url": cap.url, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "label": "开始游戏"}}]
        if "document.body.innerText" in script:
            polls += 1
            if polls >= 3:
                cap.auth = {
                    "has_token": True,
                    "has_sdk_token": True,
                    "cuid": "",
                    "cookie_keys": ["ACCOUNT"],
                    "storage_keys": ["cloud-game-web:user:isLogin"],
                }
                cap.text = "首页 通行证UID：10001234 免费时长 120分钟 退出登录 开始游戏"
        return orig_eval(script, arg)

    cap.evaluate_all_frames = _hydrating_eval  # type: ignore[method-assign]
    mgr = HypergryphCloudManager(
        capture_getter=lambda: cap,
        settings_getter=store.get,
        logs_dir=tmp_path / "logs",
        sessions_dir=tmp_path / "sessions",
    )
    res = mgr.enter_game(timeout=5.0, poll_interval=0.05, login_hydration_grace=1.5)
    assert res["ok"] is True
    assert res["state"] == "in_game"
    assert polls >= 3
    assert promote_calls >= 1

    # 2. Stale cookie that NEVER hydrates past login_hydration_grace raises CloudLoginRequiredError
    cap2 = _FakeCapture()
    cap2.auth = {"has_token": True, "has_sdk_token": False, "cuid": "", "cookie_keys": ["ACCOUNT"], "storage_keys": []}
    cap2.text = "首页 更多 下载游戏 开始游戏 用户中心"
    mgr2 = HypergryphCloudManager(
        capture_getter=lambda: cap2,
        settings_getter=store.get,
        logs_dir=tmp_path / "logs2",
        sessions_dir=tmp_path / "sessions2",
    )
    t0 = time.monotonic()
    try:
        mgr2.enter_game(timeout=5.0, poll_interval=0.05, login_hydration_grace=0.2)
        raise AssertionError("Expected CloudLoginRequiredError after hydration grace elapsed")
    except CloudLoginRequiredError:
        assert (time.monotonic() - t0) >= 0.18

    # 3. Explicit session_expired or visible login modal fails IMMEDIATELY without waiting for grace
    cap3 = _FakeCapture()
    cap3.auth = {"has_token": True, "has_sdk_token": False, "cuid": "", "cookie_keys": ["ACCOUNT"], "storage_keys": []}
    cap3.text = "您的通行证账号登录已失效，请重新登录"
    mgr3 = HypergryphCloudManager(
        capture_getter=lambda: cap3,
        settings_getter=store.get,
        logs_dir=tmp_path / "logs3",
        sessions_dir=tmp_path / "sessions3",
    )
    t1 = time.monotonic()
    try:
        mgr3.enter_game(timeout=10.0, poll_interval=0.05, login_hydration_grace=5.0)
        raise AssertionError("Expected immediate CloudLoginRequiredError on session_expired")
    except CloudLoginRequiredError:
        assert (time.monotonic() - t1) < 1.0


def test_promote_session_cookies_and_qr_login_persistence(tmp_path: Path):
    """Regression: Hypergryph session cookies (expires <= 0) must be promoted to persistent cookies
    so they survive :9223 -> :9222 Chromium restarts; login_status() (QR login completion path) and
    stop_browser(purpose='login') must both trigger promotion and snapshot persistence.
    """
    import time
    from plugins.headless_cloud.headless_browser import HeadlessBrowserCaptureMethod

    now = time.time()

    class _CookieBrowser:
        def __init__(self, initial: list[dict[str, Any]]):
            self._cookies: list[dict[str, Any]] = [dict(c) for c in initial]
            self.added_batches: list[list[dict[str, Any]]] = []

        async def cookies(self):
            return [dict(c) for c in self._cookies]

        async def add_cookies(self, items: list[dict[str, Any]]):
            self.added_batches.append([dict(x) for x in items])
            for upd in items:
                replaced = False
                for idx, cur in enumerate(self._cookies):
                    if cur.get("name") == upd.get("name"):
                        merged = dict(cur)
                        merged.update(upd)
                        self._cookies[idx] = merged
                        replaced = True
                        break
                if not replaced:
                    self._cookies.append(dict(upd))

    class _CookiePage:
        url = "https://endfield.hypergryph.com/cloud"

        def is_closed(self) -> bool:
            return False

        async def evaluate(self, _script: str, _arg: Any = None):
            return None

        async def reload(self, **_kw: Any):
            return None

    cap = HeadlessBrowserCaptureMethod({"capture": "screenshot"}, exit_event=None)
    try:
        mock_browser = _CookieBrowser([
            # Hypergryph session cookies (must be promoted)
            {"name": "ACCOUNT", "value": "tok1", "domain": ".hypergryph.com", "path": "/", "expires": -1, "httpOnly": True, "secure": True, "sameSite": "None"},
            {"name": "HG_SID", "value": "sid2", "domain": "endfield.hypergryph.com", "path": "/", "expires": 0, "httpOnly": True, "secure": True},
            {"name": "__Host-hg", "value": "h3", "domain": "as.hypergryph.com", "path": "/", "expires": -1, "secure": True},
            {"name": "GRYPH_SESS", "value": "g4", "domain": ".gryphline.com", "path": "/", "expires": -1, "secure": False},
            # Already-persistent Hypergryph cookie (must NOT be rewritten)
            {"name": "PERSIST_OK", "value": "p5", "domain": ".hypergryph.com", "path": "/", "expires": now + 86400},
            # Third-party session cookie (must NOT be touched)
            {"name": "OTHER_SESS", "value": "o6", "domain": ".example.com", "path": "/", "expires": -1},
        ])
        cap.browser = mock_browser
        cap.page = _CookiePage()

        promoted = cap.promote_session_cookies(ttl_seconds=7 * 86400)
        assert promoted == 4
        by_name = {c["name"]: c for c in mock_browser._cookies}
        assert by_name["ACCOUNT"]["expires"] > now + 6 * 86400
        assert by_name["ACCOUNT"]["httpOnly"] is True
        assert by_name["ACCOUNT"]["secure"] is True
        assert by_name["HG_SID"]["expires"] > now + 6 * 86400
        assert by_name["GRYPH_SESS"]["expires"] > now + 6 * 86400
        assert by_name["OTHER_SESS"]["expires"] == -1
        # __Host- cookie uses https url instead of domain/path in add_cookies payload
        host_payload = next(x for x in mock_browser.added_batches[0] if x["name"] == "__Host-hg")
        assert host_payload["url"] == "https://as.hypergryph.com/"
        assert "domain" not in host_payload
        assert host_payload["secure"] is True

        # Second call is a no-op since Hypergryph session cookies are now persistent
        assert cap.promote_session_cookies() == 0

        # inject_storage_session also promotes Hypergryph session cookies
        inj = cap.inject_storage_session(
            cookies=[{"name": "INJ_SESS", "value": "v", "domain": ".hypergryph.com", "path": "/", "expires": -1}],
            reload=False,
        )
        assert inj["ok"] is True
        by_name2 = {c["name"]: c for c in mock_browser._cookies}
        assert by_name2["INJ_SESS"]["expires"] > now + 20 * 86400
    finally:
        cap.close()

    # QR login completion path: GET /api/cloudgame/login/status promotes cookies & saves snapshot
    rt = HeadlessRuntime(configs_dir=tmp_path / "configs", logs_dir=tmp_path / "logs")
    rt.update_settings({"cloud": {"cdp_url": "http://127.0.0.1:9222", "login_cdp_url": "http://127.0.0.1:9223"}})
    login_cap = _FakeCapture()
    login_cap.account_tag = "acc_qr_persist"
    login_cap.auth = {
        "has_token": True,
        "has_sdk_token": True,
        "cuid": "",
        "cookie_keys": ["ACCOUNT"],
        "storage_keys": ["cloud-game-web:user:isLogin"],
    }
    login_cap.text = "首页 通行证UID：998877 免费时长 600分钟 退出登录 开始游戏"
    promote_hits = 0

    def _rec_promote() -> int:
        nonlocal promote_hits
        promote_hits += 1
        return 1

    login_cap.promote_session_cookies = _rec_promote  # type: ignore[attr-defined]
    rt._login_browser_capture = login_cap  # type: ignore[assignment]

    st = rt.get_login_cloud().login_status()
    assert st["logged_in"] is True
    assert promote_hits == 1
    assert (tmp_path / "configs" / "cloud_sessions" / "acc_qr_persist.json").is_file()

    # Stopping login browser defensively promotes session cookies before closing
    rt.stop_browser(purpose="login")
    assert promote_hits == 2
    assert login_cap.closed_count == 1


def test_no_false_positive_logged_in_before_auth_commits(tmp_path: Path):
    """Regression: partial/stale cookies during blank/loading redirect, blank page with sdk token,
    unauthenticated promo text without tokens, or visible captcha/QR/login UI must NEVER report logged_in=True.
    """
    store = PluginSettingsStore(path=tmp_path / "headless_cloud.json")
    cap = _FakeCapture()
    mgr = HypergryphCloudManager(
        capture_getter=lambda: cap,
        settings_getter=store.get,
        logs_dir=tmp_path / "logs",
        sessions_dir=tmp_path / "sessions",
    )

    # 1. Partial/intermediate cookie on blank or loading transition page (no lobby DOM, no cloud-game-web:user)
    cap.auth = {"has_token": True, "has_sdk_token": False, "cuid": "", "cookie_keys": ["ACCOUNT"], "storage_keys": []}
    for transitional_text in ("", "加载中..."):
        cap.text = transitional_text
        st = mgr.inspect_state()
        assert st["state"] == "loading"
        assert st["logged_in"] is False
        ls = mgr.login_status()
        assert ls["logged_in"] is False

    # 2. cloud-game-web:user isLogin=true on blank page mid-reload stays 'loading' until page renders
    cap.auth = {
        "has_token": True,
        "has_sdk_token": True,
        "cuid": "",
        "cookie_keys": ["ACCOUNT"],
        "storage_keys": ["cloud-game-web:user:isLogin"],
    }
    cap.text = ""
    st_blank = mgr.inspect_state()
    assert st_blank["state"] == "loading"
    assert st_blank["logged_in"] is False

    # 3. Unauthenticated landing page with promo copy ('畅玩卡') and zero tokens -> need_login
    cap.auth = {"has_token": False, "has_sdk_token": False, "cuid": "", "cookie_keys": [], "storage_keys": []}
    cap.text = "首页 下载游戏 开始游戏 开通畅玩卡立享加速"
    st_promo = mgr.inspect_state()
    assert st_promo["state"] == "need_login"
    assert st_promo["logged_in"] is False

    # 4. Active captcha visible during login_status() forces logged_in=False
    cap.auth = {
        "has_token": True,
        "has_sdk_token": True,
        "cuid": "",
        "cookie_keys": ["ACCOUNT"],
        "storage_keys": ["cloud-game-web:user:isLogin"],
    }
    cap.text = "首页 通行证UID：10001234 免费时长 600分钟 退出登录 开始游戏"
    cap.captcha_present = True
    ls_cap = mgr.login_status()
    assert ls_cap["captcha_required"] is True
    assert ls_cap["logged_in"] is False
    assert ls_cap["state"] == "need_login"


def test_task_catalog_i18n_options_and_ast_schema_regression(tmp_path: Path):
    """Regression: idle AST introspection & i18n for DailyTask, ActivityRewardTask, and all okef tasks.

    Ensures:
    1. DailyTask & ActivityRewardTask expose multi_selection + options + option_labels even when ok_inst=None.
    2. Exit After Task, _enabled, DiagnosisTask, and warehouse options (valley4/wuling) translate to Chinese.
    3. Zero dict/list-of-dict values across all tasks; raw config keys & values round-trip cleanly on update.
    4. No empty select/multi_selection fields when dynamic runtime options cannot be statically resolved.
    """
    from plugins.headless_cloud.task_catalog import TaskCatalog

    repo_root = Path(__file__).resolve().parent.parent
    cat = TaskCatalog(repo_root, tmp_path / "configs")

    # 1. DailyTask AST schema
    daily = cat.get_task_config_detail("DailyTask")
    assert daily["name"] == "日常任务"
    daily_fields = {f["key"]: f for f in daily["fields"]}
    expected_groups = [
        "帝江号任务",
        "其他任务",
        "战斗任务",
        "奖励任务",
        "农牧任务",
        "自动送货任务",
        "收尾任务",
    ]
    assert [f["key"] for f in daily["fields"][:7]] == expected_groups
    for gkey in expected_groups:
        fld = daily_fields[gkey]
        assert fld["type"] == "multi_selection"
        assert fld["kind"] == "multi_selection"
        assert fld["options"] and isinstance(fld["option_labels"], dict)
        assert all(isinstance(o, dict) and "value" in o and "label" in o for o in fld["options"])
        assert set(fld["option_labels"].keys()) == {str(o["value"]) for o in fld["options"]}

    # DailyTask 其他任务 default excludes 清理基质 & 环境监测, while options still include them
    other_f = daily_fields["其他任务"]
    assert "清理基质" not in other_f["default"] and "环境监测" not in other_f["default"]
    assert "清理基质" in other_f["option_labels"] and "环境监测" in other_f["option_labels"]

    # DailyTask Exit After Task & EndCommandMixin
    assert "Exit After Task" in daily_fields
    exit_f = daily_fields["Exit After Task"]
    assert exit_f["kind"] == "boolean"
    assert exit_f["label"] == "任务后退出"
    assert "退出" in exit_f["description"] and not exit_f["description"].isascii()
    assert "重复测试的次数" not in daily_fields  # debug-only key excluded

    timing_f = daily_fields["外部命令执行时机"]
    assert timing_f["kind"] == "select"
    assert timing_f["option_labels"] == {"任务最开始": "任务最开始", "任务最后": "任务最后"}

    # Round-trip save keeps raw runtime keys & values
    saved = cat.update_task_config("DailyTask", {"Exit After Task": True, "帝江号任务": ["送礼"]})
    assert saved["config"]["Exit After Task"] is True
    assert saved["config"]["帝江号任务"] == ["送礼"]

    # 2. ActivityRewardTask AST schema
    act = cat.get_task_config_detail("ActivityRewardTask")
    assert act["name"] == "活动奖励"
    act_f = next(f for f in act["fields"] if f["key"] == "⭐活动奖励")
    assert act_f["type"] == "multi_selection"
    assert act_f["kind"] == "multi_selection"
    assert act_f["default"] == ["周常奖励", "理智补给", "刮刮乐"]
    assert act_f["option_labels"] == {"周常奖励": "周常奖励", "理智补给": "理智补给", "刮刮乐": "刮刮乐"}

    # 3. WarehouseTransferTask, AutoInteractionTask, DiagnosisTask Chinese labels & option_labels
    wh = cat.get_task_config_detail("WarehouseTransferTask")
    wh_fields = {f["key"]: f for f in wh["fields"]}
    assert wh_fields["发货仓库"]["kind"] == "select"
    assert wh_fields["发货仓库"]["option_labels"] == {"valley4": "四号谷地", "wuling": "武陵"}
    assert wh_fields["物品"]["kind"] == "text"  # dynamic runtime options not statically resolved -> no empty select

    auto_int = cat.get_task_config_detail("AutoInteractionTask")
    en_f = next(f for f in auto_int["fields"] if f["key"] == "_enabled")
    assert en_f["label"] == "启用"

    diag = cat.get_task_config_detail("DiagnosisTask")
    assert diag["name"] == "诊断任务"

    # 4. Global sweep across all tasks: no ASCII-only task names or field labels, no dict values, no empty selects
    for task in cat.list_tasks():
        assert not task["name"].isascii(), f"Task {task['class_name']} has raw ASCII name: {task['name']!r}"
        detail = cat.get_task_config_detail(task["class_name"])
        for f in detail["fields"]:
            assert not f["label"].isascii(), f"{task['class_name']}.{f['key']} has ASCII label: {f['label']!r}"
            assert not isinstance(f["value"], dict)
            if isinstance(f["value"], list):
                assert not any(isinstance(x, dict) for x in f["value"])
            if f["kind"] in ("select", "multi_selection"):
                assert f["options"], f"{task['class_name']}.{f['key']} has empty options for kind={f['kind']}"
            if f["options"]:
                assert isinstance(f.get("option_labels"), dict) and len(f["option_labels"]) == len(f["options"])

    # 5. Defensive handling if raw_type["options"] already contains dict items
    built = cat._build_fields(
        {"发货仓库": "valley4"},
        {"发货仓库": "valley4"},
        {},
        {"发货仓库": {"type": "drop_down", "options": [{"value": "valley4", "label": "valley4"}]}},
    )
    assert built[0]["options"] == [{"value": "valley4", "label": "四号谷地"}]
    assert built[0]["option_labels"] == {"valley4": "四号谷地"}


def test_ensure_ok_initialized_resets_exit_event_and_cleans_communicate_across_cycles(tmp_path: Path) -> None:
    import sys
    import threading
    import types
    from unittest import mock

    class _FakeSignal:
        def __init__(self) -> None:
            self._subscribers: list[Any] = []

        def connect(self, cb: Any) -> None:
            if cb not in self._subscribers:
                self._subscribers.append(cb)

        def disconnect(self, cb: Any = None) -> None:
            if cb is None:
                self._subscribers.clear()
            elif cb in self._subscribers:
                self._subscribers.remove(cb)

    class _FakeCommunicate:
        def __init__(self) -> None:
            for name in ("quit", "notification", "draw_box", "clear_box", "screenshot", "window"):
                setattr(self, name, _FakeSignal())

    class _FakeExitEvent(threading.Event):
        def __init__(self) -> None:
            super().__init__()
            self.to_stops: list[Any] = []

        def bind_stop(self, obj: Any) -> None:
            if self.is_set():
                obj.stop()
            else:
                self.to_stops.append(obj)

        def set(self) -> None:
            super().set()
            for obj in list(self.to_stops):
                obj.stop()

    communicate = _FakeCommunicate()
    og = types.SimpleNamespace(
        ok=None,
        executor=None,
        task_manager=None,
        device_manager=None,
        app=None,
        global_config=None,
        exit_event=None,
        handler=None,
        my_app=None,
    )

    class _FakeOverlay:
        def __init__(self, ev: _FakeExitEvent) -> None:
            self.stopped = False
            ev.bind_stop(self)

        def stop(self) -> None:
            self.stopped = True

    class _FakeHeadlessApp:
        def __init__(self, ev: _FakeExitEvent) -> None:
            self.exit_event = ev
            self.overlay = _FakeOverlay(ev)
            communicate.quit.connect(self.quit)
            communicate.notification.connect(self.show_notification)

        def show_notification(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def quit(self) -> None:
            # Mirrors ok-script 3.x: disconnects notification but leaks communicate.quit
            communicate.notification.disconnect(self.show_notification)
            self.exit_event.set()

    class _FakeScreenshot:
        def __init__(self) -> None:
            communicate.draw_box.connect(self.draw_box)
            communicate.clear_box.connect(self.clear_box)
            communicate.screenshot.connect(self.screenshot)

        def draw_box(self, *_a: Any, **_kw: Any) -> None:
            pass

        def clear_box(self, *_a: Any, **_kw: Any) -> None:
            pass

        def screenshot(self, *_a: Any, **_kw: Any) -> None:
            pass

    class _FakeBlurProcessor:
        def set_visible(self, *_a: Any, **_kw: Any) -> None:
            pass

    class _FakeOK:
        # Class attribute — mirrors ok.OK.exit_event = ExitEvent()
        exit_event = _FakeExitEvent()

        def __init__(self, cfg: dict[str, Any]) -> None:
            self.config = cfg
            self.exit_event = type(self).exit_event
            self.screenshot = _FakeScreenshot()
            self._blur = _FakeBlurProcessor()
            communicate.window.connect(self._blur.set_visible)
            self.task_executor = types.SimpleNamespace(
                onetime_tasks=[],
                blur_overlay_processor=self._blur,
            )
            self.device_manager = types.SimpleNamespace(
                config={},
                device_dict={"browser": {"connected": False}},
                capture_method=None,
                interaction=None,
                update_browser_device=lambda: None,
            )
            self._headless_app = _FakeHeadlessApp(self.exit_event)
            og.ok = self
            og.executor = self.task_executor
            og.device_manager = self.device_manager
            og.app = self._headless_app
            og.exit_event = self.exit_event
            og.handler = object()
            og.my_app = object()

        def quit(self) -> None:
            self.exit_event.set()
            if self._headless_app is not None:
                self._headless_app.quit()

    fake_ok_mod = types.ModuleType("ok")
    fake_ok_mod.OK = _FakeOK  # type: ignore[attr-defined]
    fake_ok_mod.ExitEvent = _FakeExitEvent  # type: ignore[attr-defined]
    fake_ok_mod.og = og  # type: ignore[attr-defined]

    fake_ok_core = types.ModuleType("ok.core")
    fake_ok_events = types.ModuleType("ok.core.events")
    fake_ok_events.communicate = communicate  # type: ignore[attr-defined]
    fake_ok_util = types.ModuleType("ok.util")
    fake_ok_handler = types.ModuleType("ok.util.handler")
    fake_ok_handler.ExitEvent = _FakeExitEvent  # type: ignore[attr-defined]
    fake_src_mod = types.ModuleType("src")
    fake_src_config = types.ModuleType("src.config")
    fake_src_config.config = {"onetime_tasks": [], "trigger_tasks": []}  # type: ignore[attr-defined]

    stub_mods = {
        "ok": fake_ok_mod,
        "ok.core": fake_ok_core,
        "ok.core.events": fake_ok_events,
        "ok.util": fake_ok_util,
        "ok.util.handler": fake_ok_handler,
        "src": fake_src_mod,
        "src.config": fake_src_config,
    }

    with mock.patch.dict(sys.modules, stub_mods):
        rt = HeadlessRuntime(
            settings_path=tmp_path / "headless_cloud.json",
            configs_dir=tmp_path / "configs",
            logs_dir=tmp_path / "logs",
        )
        rt.bootstrap = lambda: {}  # type: ignore[method-assign]

        # Cycle 1
        ok1 = rt.ensure_ok_initialized()
        ev1 = ok1.exit_event
        assert not ev1.is_set()
        assert not ok1._headless_app.overlay.stopped
        assert len(communicate.quit._subscribers) == 1
        assert len(communicate.draw_box._subscribers) == 1
        assert len(communicate.window._subscribers) == 1

        rt.shutdown_ok()
        assert ev1.is_set()
        assert ok1._headless_app.overlay.stopped
        assert _FakeOK.exit_event is not ev1
        assert not _FakeOK.exit_event.is_set()
        assert og.exit_event is None
        assert og.handler is None
        assert og.my_app is None
        assert communicate.quit._subscribers == []
        assert communicate.notification._subscribers == []
        assert communicate.draw_box._subscribers == []
        assert communicate.clear_box._subscribers == []
        assert communicate.screenshot._subscribers == []
        assert communicate.window._subscribers == []

        # Even if OK.exit_event was externally poisoned before Run #2, ensure_ok_initialized resets it
        poisoned_ev = _FakeOK.exit_event
        poisoned_ev.set()

        # Cycle 2
        ok2 = rt.ensure_ok_initialized()
        ev2 = ok2.exit_event
        assert ev2 is not ev1
        assert ev2 is not poisoned_ev
        assert not ev2.is_set()
        assert not ok2._headless_app.overlay.stopped
        assert communicate.quit._subscribers == [ok2._headless_app.quit]
        assert len(communicate.draw_box._subscribers) == 1
        assert len(communicate.window._subscribers) == 1

        rt.shutdown_ok()
        assert ev2.is_set()
        assert communicate.quit._subscribers == []
        assert communicate.draw_box._subscribers == []
        assert communicate.window._subscribers == []


def test_post_qr_agreement_modal_accepted_and_persists_login(tmp_path: Path):
    """Regression: after scanning QR code, a Hypergryph agreement/privacy modal must be
    automatically accepted inside login_status() so login transitions to logged_in=True
    and persists session cookies instead of stalling indefinitely.
    """
    store = PluginSettingsStore(path=tmp_path / "headless_cloud.json")
    cap = _FakeCapture()
    cap.account_tag = "acc_qr_agree"
    cap.auth = {"has_token": True, "has_sdk_token": False, "cuid": "", "cookie_keys": ["ACCOUNT"], "storage_keys": []}
    cap.text = "鹰角网络用户协议与隐私政策更新 请阅读并同意协议 同意并继续 不同意"
    agreement_open = True
    agreement_disabled = True
    promote_hits = 0

    def _promote() -> int:
        nonlocal promote_hits
        promote_hits += 1
        return 2

    cap.promote_session_cookies = _promote  # type: ignore[attr-defined]
    orig_eval = cap.evaluate_all_frames

    def _eval(script: str, arg: Any = None):
        nonlocal agreement_open
        if isinstance(arg, dict) and "accept_labels" in arg:
            if agreement_open and agreement_disabled:
                return [{
                    "url": cap.url,
                    "is_main": True,
                    "offset": [0.0, 0.0],
                    "result": {
                        "found": True,
                        "accepted": False,
                        "disabled": True,
                        "button": "同意并继续(3s)",
                        "label": "同意并继续",
                        "scrolled": True,
                        "checked": True,
                        "excerpt": "鹰角网络用户协议与隐私政策更新",
                    },
                }]
            if agreement_open:
                agreement_open = False
                cap.auth = {
                    "has_token": True,
                    "has_sdk_token": True,
                    "cuid": "",
                    "cookie_keys": ["ACCOUNT"],
                    "storage_keys": ["cloud-game-web:user:isLogin"],
                }
                cap.text = "首页 通行证UID：778899 免费时长 300分钟 退出登录 开始游戏"
                return [{
                    "url": cap.url,
                    "is_main": True,
                    "offset": [0.0, 0.0],
                    "result": {
                        "found": True,
                        "accepted": True,
                        "disabled": False,
                        "button": "同意并继续",
                        "label": "同意并继续",
                        "scrolled": True,
                        "checked": True,
                        "excerpt": "鹰角网络用户协议与隐私政策更新",
                    },
                }]
            return [{
                "url": cap.url,
                "is_main": True,
                "offset": [0.0, 0.0],
                "result": {"found": False, "accepted": False, "disabled": False, "button": "", "excerpt": ""},
            }]
        return orig_eval(script, arg)

    cap.evaluate_all_frames = _eval  # type: ignore[method-assign]
    mgr = HypergryphCloudManager(
        capture_getter=lambda: cap,
        settings_getter=store.get,
        logs_dir=tmp_path / "logs",
        sessions_dir=tmp_path / "sessions",
    )

    # Poll 1: countdown still disabling confirm button -> pending, not logged in yet
    st_pending = mgr.login_status()
    assert st_pending["logged_in"] is False
    assert st_pending["agreement_pending"] is True
    assert st_pending["agreement_accepted"] is False
    assert promote_hits == 0

    # Poll 2: confirm button enabled -> accepted, re-inspected -> logged_in=True & persisted
    agreement_disabled = False
    st_done = mgr.login_status()
    assert st_done["logged_in"] is True
    assert st_done["state"] == "logged_in_lobby"
    assert st_done["agreement_accepted"] is True
    assert promote_hits == 1
    assert (tmp_path / "sessions" / "acc_qr_agree.json").is_file()


def test_agreement_modal_js_scroll_checkbox_and_non_interference():
    """Execute the real _ACCEPT_AGREEMENT_MODAL_JS in Node against a DOM harness to verify:
    1. Scroll-to-bottom + checkbox ticking unlocks disabled '同意并继续' while ignoring '不同意'.
    2. Normal unscanned QR login card & phone login form are NEVER clicked or misclassified.
    3. Normal lobby text containing '协议点' is NEVER treated as an agreement modal.
    4. Agreement modal overlaying a mounted QR container still selects & accepts the modal.
    5. Disabled countdown button ('同意(3s)') reports disabled=True without clicking.
    """
    import shutil
    import subprocess
    from plugins.headless_cloud.hypergryph_cloud import (
        AGREEMENT_ACCEPT_BUTTON_LABELS,
        AGREEMENT_MODAL_KEYWORDS,
        AGREEMENT_REJECT_BUTTON_LABELS,
        _ACCEPT_AGREEMENT_MODAL_JS,
    )

    node_bin = shutil.which("node")
    assert node_bin is not None, "node is required to validate _ACCEPT_AGREEMENT_MODAL_JS"

    harness = r"""
const fs = require('fs');
const scriptSrc = process.env.AGREE_JS;
const cfg = JSON.parse(process.env.AGREE_CFG);
const runFn = eval('(' + scriptSrc + ')');

class MockElement {
    constructor(tag, opts = {}) {
        this.tagName = tag.toUpperCase();
        this.id = opts.id || '';
        this.className = opts.className || '';
        this.type = opts.type || '';
        this.placeholder = opts.placeholder || '';
        this.alt = opts.alt || '';
        this.value = opts.value || '';
        this.attrs = Object.assign({}, opts.attrs || {});
        this.style = Object.assign({ display: 'block', visibility: 'visible', opacity: '1', position: 'static', zIndex: 'auto' }, opts.style || {});
        this.rect = Object.assign({ left: 0, top: 0, width: 100, height: 40 }, opts.rect || {});
        this.scrollHeight = opts.scrollHeight || this.rect.height;
        this.clientHeight = opts.clientHeight || this.rect.height;
        this.scrollTop = opts.scrollTop || 0;
        this.disabled = Boolean(opts.disabled);
        this.checked = Boolean(opts.checked);
        this.complete = opts.complete !== undefined ? opts.complete : true;
        this.naturalWidth = opts.naturalWidth || 0;
        this.naturalHeight = opts.naturalHeight || 0;
        this._ownText = opts.text || '';
        this.children = [];
        this.parentElement = null;
        this.clicked = 0;
        this.scrolledEvents = 0;
        this.onClick = opts.onClick || null;
        this.onScroll = opts.onScroll || null;
    }
    appendChild(child) {
        child.parentElement = this;
        this.children.push(child);
        return child;
    }
    get innerText() {
        if (this.style.display === 'none' || this.style.visibility === 'hidden') return '';
        const parts = [];
        if (this._ownText) parts.push(this._ownText);
        for (const c of this.children) {
            const t = c.innerText;
            if (t) parts.push(t);
        }
        return parts.join(' ');
    }
    get textContent() { return this.innerText; }
    getAttribute(name) { return this.attrs[name] !== undefined ? this.attrs[name] : null; }
    hasAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attrs, name); }
    getBoundingClientRect() { return this.rect; }
    contains(other) {
        let cur = other;
        while (cur) {
            if (cur === this) return true;
            cur = cur.parentElement;
        }
        return false;
    }
    closest(sel) {
        let cur = this;
        const parts = String(sel || '').split(',').map((s) => s.trim().toLowerCase());
        while (cur) {
            for (const p of parts) {
                if (p === 'a' && cur.tagName === 'A') return cur;
                if (p === 'button' && cur.tagName === 'BUTTON') return cur;
                if (p === 'label' && cur.tagName === 'LABEL') return cur;
                if (p === '[role="checkbox"]' && String(cur.attrs.role || '').toLowerCase() === 'checkbox') return cur;
                if (p === '[class*="checkbox"]' && String(cur.className || '').toLowerCase().includes('checkbox')) return cur;
            }
            cur = cur.parentElement;
        }
        return null;
    }
    querySelectorAll(sel) {
        const out = [];
        const walk = (n) => {
            for (const c of n.children) {
                if (sel === '*') out.push(c);
                walk(c);
            }
        };
        walk(this);
        return out;
    }
    click() {
        this.clicked += 1;
        if (this.tagName === 'INPUT' && this.type === 'checkbox') {
            this.checked = !this.checked;
        }
        if (this.onClick) this.onClick(this);
    }
    dispatchEvent(ev) {
        if (ev && ev.type === 'scroll') {
            this.scrolledEvents += 1;
            if (this.onScroll) this.onScroll(this);
        }
    }
}

async function runScenario(buildDom) {
    const body = new MockElement('body', { rect: { width: 1920, height: 1080 } });
    const ctx = buildDom(body);
    global.window = {
        self: {},
        getComputedStyle: (el) => el.style,
    };
    global.window.top = global.window.self;
    global.Event = class Event { constructor(type) { this.type = type; } };
    global.document = {
        body,
        documentElement: new MockElement('html'),
        querySelectorAll: (sel) => body.querySelectorAll(sel),
    };
    const res = await runFn(cfg);
    return { res, ctx };
}

(async () => {
// Case 1: Scroll + checkbox enables '同意并继续'; '不同意' must NOT be clicked
const c1 = await runScenario((body) => {
    const modal = body.appendChild(new MockElement('div', {
        className: 'hg-agreement-modal',
        attrs: { role: 'dialog', 'aria-modal': 'true' },
        style: { position: 'fixed', zIndex: '1000' },
        rect: { left: 600, top: 200, width: 520, height: 480 },
        text: '协议更新提示 请阅读《鹰角网络用户协议》和《鹰角网络隐私政策》',
    }));
    let scrolledDone = false;
    let checkedDone = false;
    const agreeBtn = new MockElement('button', {
        text: '同意并继续',
        disabled: true,
        rect: { left: 900, top: 610, width: 140, height: 40 },
    });
    const updateBtn = () => { agreeBtn.disabled = !(scrolledDone && checkedDone); };
    const scrollBox = modal.appendChild(new MockElement('div', {
        className: 'terms-scroll',
        rect: { left: 620, top: 260, width: 480, height: 220 },
        clientHeight: 220,
        scrollHeight: 900,
        text: '完整用户协议正文内容...',
        onScroll: (el) => { if (el.scrollTop >= 900) { scrolledDone = true; updateBtn(); } },
    }));
    const cb = modal.appendChild(new MockElement('input', {
        type: 'checkbox',
        rect: { left: 620, top: 520, width: 16, height: 16 },
        onClick: (el) => { checkedDone = el.checked; updateBtn(); },
    }));
    const link = modal.appendChild(new MockElement('a', {
        text: '《用户协议》',
        attrs: { href: 'https://user.hypergryph.com/protocol' },
        rect: { left: 645, top: 520, width: 90, height: 20 },
    }));
    const disagreeBtn = modal.appendChild(new MockElement('button', {
        text: '不同意',
        rect: { left: 720, top: 610, width: 120, height: 40 },
    }));
    modal.appendChild(agreeBtn);
    return { scrollBox, cb, link, disagreeBtn, agreeBtn };
});

// Case 2: Unscanned QR login modal -> MUST NOT click anything
const c2 = await runScenario((body) => {
    const qrModal = body.appendChild(new MockElement('div', {
        className: 'scanLogin__abc modal',
        style: { position: 'fixed', zIndex: '100' },
        rect: { left: 700, top: 250, width: 420, height: 460 },
        text: '扫码登录 支持 App：森空岛 鹰角网络用户协议 隐私政策',
    }));
    qrModal.appendChild(new MockElement('img', {
        className: 'qrcodeImage__123',
        rect: { left: 800, top: 340, width: 200, height: 200 },
        naturalWidth: 200,
        naturalHeight: 200,
    }));
    const linkBtn = qrModal.appendChild(new MockElement('a', {
        text: '用户协议',
        attrs: { href: 'https://user.hypergryph.com/protocol' },
        rect: { left: 760, top: 650, width: 80, height: 20 },
    }));
    return { linkBtn };
});

// Case 3: Normal phone login modal -> MUST NOT click anything
const c3 = await runScenario((body) => {
    const phoneModal = body.appendChild(new MockElement('div', {
        className: 'normalLogin__abc modal',
        style: { position: 'fixed', zIndex: '100' },
        rect: { left: 700, top: 250, width: 420, height: 460 },
        text: '手机号登录 我已阅读并同意《鹰角网络用户协议》和《隐私政策》',
    }));
    phoneModal.appendChild(new MockElement('input', {
        type: 'tel',
        placeholder: '请输入手机号',
        rect: { left: 740, top: 330, width: 320, height: 40 },
    }));
    const loginBtn = phoneModal.appendChild(new MockElement('button', {
        text: '登录',
        rect: { left: 740, top: 520, width: 320, height: 44 },
    }));
    return { loginBtn };
});

// Case 4: Normal lobby containing '协议点' -> MUST NOT trigger
const c4 = await runScenario((body) => {
    const panel = body.appendChild(new MockElement('div', {
        className: 'lobby-overlay',
        style: { position: 'fixed', zIndex: '20' },
        rect: { left: 100, top: 100, width: 600, height: 400 },
        text: '通行证UID 10001 免费时长 600分钟 协议点 0 开始游戏',
    }));
    const startBtn = panel.appendChild(new MockElement('button', {
        text: '开始游戏',
        rect: { left: 200, top: 300, width: 160, height: 48 },
    }));
    return { startBtn };
});

// Case 5: Agreement modal overlaying a mounted QR container -> selects inner agreement dialog & clicks '同意'
const c5 = await runScenario((body) => {
    const wrapper = body.appendChild(new MockElement('div', {
        className: 'layer-root',
        style: { position: 'fixed', zIndex: '100' },
        rect: { left: 0, top: 0, width: 1920, height: 1080 },
    }));
    const qrBack = wrapper.appendChild(new MockElement('div', {
        className: 'scanLogin__bg',
        rect: { left: 700, top: 250, width: 420, height: 460 },
    }));
    qrBack.appendChild(new MockElement('img', {
        className: 'qrcodeImage__bg',
        rect: { left: 800, top: 340, width: 200, height: 200 },
        naturalWidth: 200,
        naturalHeight: 200,
    }));
    const innerModal = wrapper.appendChild(new MockElement('div', {
        className: 'agreement-popup',
        attrs: { role: 'dialog' },
        style: { position: 'fixed', zIndex: '999' },
        rect: { left: 660, top: 300, width: 480, height: 320 },
        text: '《云·终末地》云游戏服务协议 请同意后继续使用',
    }));
    const noBtn = innerModal.appendChild(new MockElement('button', { text: '不同意', rect: { left: 700, top: 550, width: 120, height: 40 } }));
    const yesBtn = innerModal.appendChild(new MockElement('button', { text: '同意', rect: { left: 900, top: 550, width: 120, height: 40 } }));
    return { noBtn, yesBtn };
});

// Case 6: Disabled countdown button ('同意(3s)') -> reports disabled=True without clicking
const c6 = await runScenario((body) => {
    const modal = body.appendChild(new MockElement('div', {
        className: 'policy-dialog',
        attrs: { role: 'dialog' },
        style: { position: 'fixed', zIndex: '500' },
        rect: { left: 660, top: 300, width: 480, height: 320 },
        text: '隐私政策更新 请仔细阅读条款',
    }));
    const btn = modal.appendChild(new MockElement('button', {
        text: '同意(3s)',
        attrs: { 'aria-disabled': 'true' },
        rect: { left: 860, top: 550, width: 140, height: 40 },
    }));
    return { btn };
});

// Case 7: EXACT production DOM from endfield.hypergryph.com/cloud ('游戏条款与政策' mode='first')
// Hashed CSS-module classes (no 'modal'/'dialog' class, no role='dialog'), sr-only 1x1 checkbox inside
// <label> with <span class="w5IEfQ">我已阅读并同意</span> + <button> policy links, async React 18 commit,
// and <button data-checked="false">同意</button> overlying a blurred mounted QR login modal.
const c7 = await runScenario((body) => {
    const root = body.appendChild(new MockElement('div', {
        id: 'root',
        rect: { left: 0, top: 0, width: 1920, height: 1080 },
    }));
    const bgLogin = root.appendChild(new MockElement('div', {
        className: 'scanLogin__bg',
        style: { position: 'fixed', zIndex: '100' },
        rect: { left: 700, top: 250, width: 420, height: 460 },
        text: '扫码登录',
    }));
    bgLogin.appendChild(new MockElement('img', {
        className: 'qrcodeImage__bg',
        rect: { left: 800, top: 340, width: 200, height: 200 },
        naturalWidth: 200,
        naturalHeight: 200,
    }));

    const portal = root.appendChild(new MockElement('div', {
        className: 'QcquUk',
        style: { position: 'fixed', zIndex: '1010' },
        rect: { left: 0, top: 0, width: 1920, height: 1080 },
    }));
    portal.appendChild(new MockElement('div', {
        className: 'GLvvAi',
        style: { position: 'absolute', zIndex: '0' },
        rect: { left: 0, top: 0, width: 1920, height: 1080 },
    }));
    const contentWrap = portal.appendChild(new MockElement('div', {
        className: 'Ee_gn7',
        style: { position: 'absolute', zIndex: '1' },
        rect: { left: 560, top: 340, width: 800, height: 360 },
    }));
    const dialog = contentWrap.appendChild(new MockElement('div', {
        className: 'lp1q5O',
        rect: { left: 560, top: 340, width: 800, height: 360 },
    }));
    const hdr = dialog.appendChild(new MockElement('header', { className: 'zDkEg8', rect: { left: 560, top: 340, width: 800, height: 80 } }));
    hdr.appendChild(new MockElement('h2', { className: 'PyOT5J', text: '游戏条款与政策', rect: { left: 860, top: 360, width: 200, height: 36 } }));
    const sec = dialog.appendChild(new MockElement('section', { className: 'LEVabP', rect: { left: 560, top: 420, width: 800, height: 280 } }));
    const dbody = sec.appendChild(new MockElement('div', { className: 'bO4gky', rect: { left: 580, top: 440, width: 760, height: 240 } }));
    const dsec = dbody.appendChild(new MockElement('div', { className: 'lKLWnV', rect: { left: 580, top: 440, width: 760, height: 140 } }));
    dsec.appendChild(new MockElement('p', {
        className: 'iAE7o1',
        text: '为了保障您的个人权益，请您仔细阅读并同意以下协议',
        rect: { left: 580, top: 440, width: 760, height: 32 },
    }));

    let reactChecked = false;
    let reactAccepted = false;
    let toastErrors = 0;

    const labelRow = dsec.appendChild(new MockElement('label', {
        className: 'CPWAid',
        attrs: { 'data-checked': 'false' },
        rect: { left: 580, top: 490, width: 760, height: 64 },
    }));
    const agreeBtn = new MockElement('button', {
        className: 'agreeBtnHash',
        text: '同意',
        attrs: { 'data-variant': 'dark', 'data-size': 's44', 'data-checked': 'false' },
        rect: { left: 970, top: 610, width: 350, height: 60 },
        onClick: () => {
            if (!reactChecked) {
                toastErrors += 1;
                return;
            }
            reactAccepted = true;
        },
    });
    const srCheckbox = labelRow.appendChild(new MockElement('input', {
        type: 'checkbox',
        className: 'Zxn8v3',
        style: { position: 'absolute', display: 'inline-block' },
        rect: { left: 580, top: 490, width: 1, height: 1 },
        onClick: (el) => {
            // Simulate async React 18 commit updating data-checked & onClick state
            const next = Boolean(el.checked);
            setTimeout(() => {
                reactChecked = next;
                labelRow.attrs['data-checked'] = next ? 'true' : 'false';
                agreeBtn.attrs['data-checked'] = next ? 'true' : 'false';
            }, 15);
        },
    }));
    labelRow.appendChild(new MockElement('span', {
        className: 'nsyxHE',
        attrs: { 'aria-hidden': 'true' },
        rect: { left: 592, top: 500, width: 32, height: 32 },
    }));
    const cbTextWrap = labelRow.appendChild(new MockElement('span', {
        className: 'lmFSyY',
        rect: { left: 628, top: 500, width: 700, height: 48 },
    }));
    const prefixSpan = cbTextWrap.appendChild(new MockElement('span', {
        className: 'w5IEfQ',
        text: '我已阅读并同意',
        rect: { left: 628, top: 500, width: 120, height: 24 },
        onClick: () => {
            // Clicking inside <label> would toggle the native checkbox back OFF!
            srCheckbox.click();
        },
    }));
    const policyLinks = [
        '《云游戏使用许可》',
        '《儿童个人信息保护政策》',
        '《个人信息保护政策》',
        '《第三方信息共享清单》',
    ].map((lbl, idx) => cbTextWrap.appendChild(new MockElement('button', {
        type: 'button',
        className: 'pnHPnz',
        text: lbl,
        rect: { left: 750 + idx * 120, top: 500, width: 110, height: 24 },
    })));

    const footer = dbody.appendChild(new MockElement('footer', { className: 'OJSf84', rect: { left: 580, top: 610, width: 760, height: 60 } }));
    const cancelBtn = footer.appendChild(new MockElement('button', {
        className: 'cancelBtnHash',
        text: '取消',
        attrs: { 'data-variant': 'secondary', 'data-size': 's44' },
        rect: { left: 580, top: 610, width: 350, height: 60 },
    }));
    footer.appendChild(agreeBtn);
    return {
        srCheckbox,
        prefixSpan,
        policyLinks,
        cancelBtn,
        agreeBtn,
        getState: () => ({ reactChecked, reactAccepted, toastErrors }),
    };
});

// Case 8: EXACT production DOM for mode='update' when only '《云游戏使用许可》' updated (no checkbox)
const c8 = await runScenario((body) => {
    const portal = body.appendChild(new MockElement('div', {
        className: 'QcquUk',
        style: { position: 'fixed', zIndex: '1010' },
        rect: { left: 0, top: 0, width: 1920, height: 1080 },
    }));
    const wrap = portal.appendChild(new MockElement('div', {
        className: 'Ee_gn7',
        style: { position: 'absolute', zIndex: '1' },
        rect: { left: 560, top: 320, width: 800, height: 380 },
    }));
    const dialog = wrap.appendChild(new MockElement('div', {
        className: 'lp1q5O',
        rect: { left: 560, top: 320, width: 800, height: 380 },
    }));
    dialog.appendChild(new MockElement('h2', { className: 'PyOT5J', text: '游戏条款与政策', rect: { left: 860, top: 340, width: 200, height: 36 } }));
    const p = dialog.appendChild(new MockElement('p', {
        className: '_Ee5BR',
        text: '部分协议内容有更新，您可通过了解本次更新内容。为保障您的个人权益，请您仔细阅读并同意以下协议。',
        rect: { left: 580, top: 410, width: 760, height: 60 },
    }));
    const overviewBtn = p.appendChild(new MockElement('button', {
        type: 'button',
        className: 'uuaErg',
        text: '《更新概要》',
        rect: { left: 720, top: 410, width: 100, height: 24 },
    }));
    const itemBtn = dialog.appendChild(new MockElement('button', {
        type: 'button',
        className: 'B4DQ0C',
        text: '《云游戏使用许可》',
        rect: { left: 580, top: 490, width: 160, height: 24 },
    }));
    const cancelBtn = dialog.appendChild(new MockElement('button', {
        text: '取消',
        rect: { left: 580, top: 610, width: 350, height: 60 },
    }));
    const agreeBtn = dialog.appendChild(new MockElement('button', {
        text: '同意',
        rect: { left: 970, top: 610, width: 350, height: 60 },
    }));
    return { overviewBtn, itemBtn, cancelBtn, agreeBtn };
});

// Case 9: Checkbox click fails to flip data-checked="false" on 同意 button -> reports disabled=true without clicking
const c9 = await runScenario((body) => {
    const portal = body.appendChild(new MockElement('div', {
        className: 'QcquUk',
        style: { position: 'fixed', zIndex: '1010' },
        rect: { left: 0, top: 0, width: 1920, height: 1080 },
    }));
    const dialog = portal.appendChild(new MockElement('div', {
        className: 'Ee_gn7',
        style: { position: 'absolute', zIndex: '1' },
        rect: { left: 560, top: 340, width: 800, height: 360 },
        text: '游戏条款与政策 为了保障您的个人权益，请您仔细阅读并同意以下协议',
    }));
    const btn = dialog.appendChild(new MockElement('button', {
        text: '同意',
        attrs: { 'data-variant': 'dark', 'data-checked': 'false' },
        rect: { left: 970, top: 610, width: 350, height: 60 },
    }));
    return { btn };
});

console.log(JSON.stringify({
    c1: { res: c1.res, scrolled: c1.ctx.scrollBox.scrollTop, checked: c1.ctx.cb.checked, linkClicks: c1.ctx.link.clicked, disagreeClicks: c1.ctx.disagreeBtn.clicked, agreeClicks: c1.ctx.agreeBtn.clicked },
    c2: { res: c2.res, linkClicks: c2.ctx.linkBtn.clicked },
    c3: { res: c3.res, loginClicks: c3.ctx.loginBtn.clicked },
    c4: { res: c4.res, startClicks: c4.ctx.startBtn.clicked },
    c5: { res: c5.res, noClicks: c5.ctx.noBtn.clicked, yesClicks: c5.ctx.yesBtn.clicked },
    c6: { res: c6.res, btnClicks: c6.ctx.btn.clicked },
    c7: {
        res: c7.res,
        cbChecked: c7.ctx.srCheckbox.checked,
        prefixClicks: c7.ctx.prefixSpan.clicked,
        linkClicks: c7.ctx.policyLinks.reduce((s, el) => s + el.clicked, 0),
        cancelClicks: c7.ctx.cancelBtn.clicked,
        agreeClicks: c7.ctx.agreeBtn.clicked,
        reactState: c7.ctx.getState(),
    },
    c8: {
        res: c8.res,
        overviewClicks: c8.ctx.overviewBtn.clicked,
        itemClicks: c8.ctx.itemBtn.clicked,
        cancelClicks: c8.ctx.cancelBtn.clicked,
        agreeClicks: c8.ctx.agreeBtn.clicked,
    },
    c9: { res: c9.res, btnClicks: c9.ctx.btn.clicked },
}));
})();
"""
    proc = subprocess.run(
        [node_bin, "-e", harness],
        env={
            "AGREE_JS": _ACCEPT_AGREEMENT_MODAL_JS,
            "AGREE_CFG": json.dumps({
                "keywords": list(AGREEMENT_MODAL_KEYWORDS),
                "accept_labels": list(AGREEMENT_ACCEPT_BUTTON_LABELS),
                "reject_labels": list(AGREEMENT_REJECT_BUTTON_LABELS),
            }),
        },
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    out = json.loads(proc.stdout)

    assert out["c1"]["res"]["accepted"] is True
    assert out["c1"]["res"]["button"] == "同意并继续"
    assert out["c1"]["res"]["scrolled"] is True
    assert out["c1"]["res"]["checked"] is True
    assert out["c1"]["scrolled"] == 900
    assert out["c1"]["checked"] is True
    assert out["c1"]["linkClicks"] == 0
    assert out["c1"]["disagreeClicks"] == 0
    assert out["c1"]["agreeClicks"] == 1

    assert out["c2"]["res"]["found"] is False and out["c2"]["res"]["accepted"] is False
    assert out["c2"]["linkClicks"] == 0

    assert out["c3"]["res"]["found"] is False and out["c3"]["res"]["accepted"] is False
    assert out["c3"]["loginClicks"] == 0

    assert out["c4"]["res"]["found"] is False and out["c4"]["res"]["accepted"] is False
    assert out["c4"]["startClicks"] == 0

    assert out["c5"]["res"]["accepted"] is True
    assert out["c5"]["res"]["button"] == "同意"
    assert out["c5"]["noClicks"] == 0
    assert out["c5"]["yesClicks"] == 1

    assert out["c6"]["res"]["found"] is True
    assert out["c6"]["res"]["accepted"] is False
    assert out["c6"]["res"]["disabled"] is True
    assert out["c6"]["btnClicks"] == 0

    # Case 7: Real Hypergryph '游戏条款与政策' first-time modal
    assert out["c7"]["res"]["accepted"] is True
    assert out["c7"]["res"]["button"] == "同意"
    assert out["c7"]["res"]["checked"] is True
    assert out["c7"]["cbChecked"] is True
    assert out["c7"]["prefixClicks"] == 0
    assert out["c7"]["linkClicks"] == 0
    assert out["c7"]["cancelClicks"] == 0
    assert out["c7"]["agreeClicks"] == 1
    assert out["c7"]["reactState"]["reactChecked"] is True
    assert out["c7"]["reactState"]["reactAccepted"] is True
    assert out["c7"]["reactState"]["toastErrors"] == 0

    # Case 8: Real Hypergryph '游戏条款与政策' update modal (only 《云游戏使用许可》 updated)
    assert out["c8"]["res"]["accepted"] is True
    assert out["c8"]["res"]["button"] == "同意"
    assert out["c8"]["overviewClicks"] == 0
    assert out["c8"]["itemClicks"] == 0
    assert out["c8"]["cancelClicks"] == 0
    assert out["c8"]["agreeClicks"] == 1

    # Case 9: data-checked="false" on 同意 button remains disabled without clicking
    assert out["c9"]["res"]["found"] is True
    assert out["c9"]["res"]["accepted"] is False
    assert out["c9"]["res"]["disabled"] is True
    assert out["c9"]["btnClicks"] == 0


def test_enter_game_handles_pre_lobby_and_lobby_overlay_agreement_modals(tmp_path: Path):
    """Regression: enter_game() must accept agreement popups both BEFORE the need_login
    error gate (e.g. policy update on existing session) and when overlaying the lobby
    (preventing infinite click-through on '开始游戏').
    """
    store = PluginSettingsStore(path=tmp_path / "headless_cloud.json")

    # Scenario A: Pre-lobby agreement popup causing initial need_login -> accepted -> enters game
    cap1 = _FakeCapture()
    cap1.auth = {"has_token": True, "has_sdk_token": False, "cuid": "", "cookie_keys": ["ACCOUNT"], "storage_keys": []}
    cap1.text = "首页 下载游戏 开始游戏 用户协议更新提示 请阅读并同意 同意并继续"
    pre_modal_open = True
    orig_eval1 = cap1.evaluate_all_frames

    def _eval1(script: str, arg: Any = None):
        nonlocal pre_modal_open
        if isinstance(arg, dict) and "accept_labels" in arg:
            if pre_modal_open:
                pre_modal_open = False
                cap1.auth = {
                    "has_token": True,
                    "has_sdk_token": True,
                    "cuid": "",
                    "cookie_keys": ["ACCOUNT"],
                    "storage_keys": ["cloud-game-web:user:isLogin"],
                }
                cap1.text = "首页 通行证UID：556677 免费时长 200分钟 退出登录 开始游戏"
                return [{
                    "url": cap1.url,
                    "is_main": True,
                    "offset": [0.0, 0.0],
                    "result": {"found": True, "accepted": True, "disabled": False, "button": "同意并继续", "excerpt": "用户协议更新提示"},
                }]
            return [{"url": cap1.url, "is_main": True, "offset": [0.0, 0.0], "result": {"found": False, "accepted": False, "disabled": False}}]
        if isinstance(arg, list) and "开始游戏" in arg:
            cap1.has_stream = True
            return [{"url": cap1.url, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "label": "开始游戏"}}]
        return orig_eval1(script, arg)

    cap1.evaluate_all_frames = _eval1  # type: ignore[method-assign]
    mgr1 = HypergryphCloudManager(
        capture_getter=lambda: cap1,
        settings_getter=store.get,
        logs_dir=tmp_path / "logs1",
        sessions_dir=tmp_path / "sessions1",
    )
    res1 = mgr1.enter_game(timeout=5.0, poll_interval=0.05, login_hydration_grace=0.0)
    assert res1["ok"] is True
    assert res1["state"] == "in_game"
    assert pre_modal_open is False

    # Scenario B: Lobby-overlay agreement modal -> dismissed BEFORE clicking '开始游戏'
    cap2 = _FakeCapture()
    cap2.auth = {
        "has_token": True,
        "has_sdk_token": True,
        "cuid": "",
        "cookie_keys": ["ACCOUNT"],
        "storage_keys": ["cloud-game-web:user:isLogin"],
    }
    cap2.text = "首页 通行证UID：556677 免费时长 200分钟 退出登录 开始游戏 云游戏服务协议 同意"
    lobby_modal_open = True
    events: list[str] = []
    orig_eval2 = cap2.evaluate_all_frames

    def _eval2(script: str, arg: Any = None):
        nonlocal lobby_modal_open
        if isinstance(arg, dict) and "accept_labels" in arg:
            if lobby_modal_open:
                lobby_modal_open = False
                events.append("accept_agreement")
                cap2.text = "首页 通行证UID：556677 免费时长 200分钟 退出登录 开始游戏"
                return [{
                    "url": cap2.url,
                    "is_main": True,
                    "offset": [0.0, 0.0],
                    "result": {"found": True, "accepted": True, "disabled": False, "button": "同意", "excerpt": "云游戏服务协议"},
                }]
            return [{"url": cap2.url, "is_main": True, "offset": [0.0, 0.0], "result": {"found": False, "accepted": False, "disabled": False}}]
        if isinstance(arg, list) and "开始游戏" in arg:
            events.append("click_start")
            cap2.has_stream = True
            return [{"url": cap2.url, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "label": "开始游戏"}}]
        return orig_eval2(script, arg)

    cap2.evaluate_all_frames = _eval2  # type: ignore[method-assign]
    mgr2 = HypergryphCloudManager(
        capture_getter=lambda: cap2,
        settings_getter=store.get,
        logs_dir=tmp_path / "logs2",
        sessions_dir=tmp_path / "sessions2",
    )
    res2 = mgr2.enter_game(timeout=5.0, poll_interval=0.05)
    assert res2["ok"] is True
    assert res2["state"] == "in_game"
    assert events == ["accept_agreement", "click_start"]


def test_login_get_qrcode_accepts_blocking_agreement_modal(tmp_path: Path):
    """Regression: if user clicks QR start/refresh while blocked on '游戏条款与政策',
    login_get_qrcode() accepts the agreement modal and reports logged_in=True.
    """
    store = PluginSettingsStore(path=tmp_path / "headless_cloud.json")
    cap = _FakeCapture()
    cap.auth = {"has_token": True, "has_sdk_token": False, "cuid": "", "cookie_keys": ["ACCOUNT"], "storage_keys": []}
    cap.text = "游戏条款与政策 为了保障您的个人权益，请您仔细阅读并同意以下协议 我已阅读并同意 《云游戏使用许可》 取消 同意"
    modal_open = True
    orig_eval = cap.evaluate_all_frames

    def _eval(script: str, arg: Any = None):
        nonlocal modal_open
        if isinstance(arg, dict) and "accept_labels" in arg:
            if modal_open:
                modal_open = False
                cap.auth = {
                    "has_token": True,
                    "has_sdk_token": True,
                    "cuid": "",
                    "cookie_keys": ["ACCOUNT"],
                    "storage_keys": ["cloud-game-web:user:isLogin"],
                }
                cap.text = "首页 通行证UID：998877 免费时长 600分钟 退出登录 开始游戏"
                return [{
                    "url": cap.url,
                    "is_main": True,
                    "offset": [0.0, 0.0],
                    "result": {
                        "found": True,
                        "accepted": True,
                        "disabled": False,
                        "button": "同意",
                        "label": "同意",
                        "checked": True,
                        "excerpt": "游戏条款与政策",
                    },
                }]
            return [{"url": cap.url, "is_main": True, "offset": [0.0, 0.0], "result": {"found": False, "accepted": False}}]
        return orig_eval(script, arg)

    cap.evaluate_all_frames = _eval  # type: ignore[method-assign]
    mgr = HypergryphCloudManager(
        capture_getter=lambda: cap,
        settings_getter=store.get,
        logs_dir=tmp_path / "logs",
        sessions_dir=tmp_path / "sessions",
    )
    res = mgr.login_get_qrcode(timeout=2.0)
    assert res["logged_in"] is True
    assert res["stage"] == "logged_in"
    assert modal_open is False


def test_persisted_sdk_token_on_unhydrated_landing_waits_before_clicking_start(tmp_path: Path):
    """Regression: after QR login on :9223, localStorage['cloud-game-web:user']={'isLogin':'true'}
    (`has_sdk_token=True`) is already persisted on disk when :9222 reloads endfield.hypergryph.com/cloud,
    BEFORE React finishes async checkLogin() hydration (`f.XM` is still null and DOM renders
    '下载游戏' + '开始游戏').

    1. inspect_state() must return 'need_login' (NOT 'logged_in_lobby') and login_status() must return
       logged_in=False while unhydrated (and transitional non-landing text must stay 'loading').
    2. enter_game() must NOT click '开始游戏' prematurely (which would invoke User.UI.login() and
       trigger false CloudLoginRequiredError), must wait through hydration grace until '通行证UID'
       renders (committed_lobby_auth=True), and then click '开始游戏' and enter game cleanly.
    3. If has_sdk_token=True is stale and the page subsequently shows '登录信息已失效，请重新登录' or
       opens a login dialog, enter_game() must still fail fast with CloudLoginRequiredError.
    """
    import time

    store = PluginSettingsStore(path=tmp_path / "headless_cloud.json")

    # 1 & 2. Persisted has_sdk_token=True on unhydrated landing page -> waits -> hydrates -> enters game
    cap = _FakeCapture()
    cap.auth = {
        "has_token": True,
        "has_sdk_token": True,
        "cuid": "",
        "cookie_keys": ["ACCOUNT"],
        "storage_keys": ["cloud-game-web:user:isLogin"],
    }
    cap.text = "首页 更多 下载游戏 开始游戏 用户中心"
    mgr = HypergryphCloudManager(
        capture_getter=lambda: cap,
        settings_getter=store.get,
        logs_dir=tmp_path / "logs",
        sessions_dir=tmp_path / "sessions",
    )

    st_unhydrated = mgr.inspect_state()
    assert st_unhydrated["state"] == "need_login"
    assert st_unhydrated["logged_in"] is False
    ls_unhydrated = mgr.login_status()
    assert ls_unhydrated["logged_in"] is False
    assert ls_unhydrated["state"] == "need_login"

    # Transitional non-landing shell with persisted has_sdk_token=True must stay 'loading', never 'logged_in_lobby'
    cap.text = "《云·终末地》 加载中..."
    st_loading = mgr.inspect_state()
    assert st_loading["state"] == "loading"
    assert st_loading["logged_in"] is False

    # Restore unhydrated landing page and simulate async checkLogin() completing on poll 3
    cap.text = "首页 更多 下载游戏 开始游戏 用户中心"
    polls = 0
    start_clicks: list[tuple[int, str]] = []
    orig_eval = cap.evaluate_all_frames

    def _eval_hydrating(script: str, arg: Any = None):
        nonlocal polls
        if isinstance(arg, list) and "开始游戏" in arg:
            start_clicks.append((polls, cap.text))
            # Mirror real index.js yi.P: clicking '开始游戏' before '通行证UID' renders pops login modal!
            if "通行证UID" not in cap.text:
                cap.qr_present = True
                cap.text = "首页 下载游戏 开始游戏 扫码登录 请使用鹰角通行证扫码"
                return [{"url": cap.url, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "label": "开始游戏"}}]
            cap.has_stream = True
            return [{"url": cap.url, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "label": "开始游戏"}}]
        if "document.body.innerText" in script:
            polls += 1
            if polls >= 3:
                cap.text = "首页 通行证UID：10008888 未开通畅玩卡 免费时长 600分钟 协议点 0个 开始游戏"
        return orig_eval(script, arg)

    cap.evaluate_all_frames = _eval_hydrating  # type: ignore[method-assign]
    res = mgr.enter_game(timeout=5.0, poll_interval=0.05, login_hydration_grace=2.0)
    assert res["ok"] is True
    assert res["state"] == "in_game"
    assert polls >= 3
    assert len(start_clicks) == 1
    assert "通行证UID" in start_clicks[0][1]

    # 3a. Stale has_sdk_token=True where checkLogin() pops '登录信息已失效，请重新登录' fails fast
    cap_exp = _FakeCapture()
    cap_exp.auth = {
        "has_token": True,
        "has_sdk_token": True,
        "cuid": "",
        "cookie_keys": ["ACCOUNT"],
        "storage_keys": ["cloud-game-web:user:isLogin"],
    }
    cap_exp.text = "首页 下载游戏 开始游戏 登录信息已失效，请重新登录"
    mgr_exp = HypergryphCloudManager(
        capture_getter=lambda: cap_exp,
        settings_getter=store.get,
        logs_dir=tmp_path / "logs_exp",
        sessions_dir=tmp_path / "sessions_exp",
    )
    t0 = time.monotonic()
    try:
        mgr_exp.enter_game(timeout=10.0, poll_interval=0.05, login_hydration_grace=5.0)
        raise AssertionError("Expected immediate CloudLoginRequiredError on session_expired with stale has_sdk_token")
    except CloudLoginRequiredError:
        assert (time.monotonic() - t0) < 1.0

    # 3b. Stale has_sdk_token=True where checkLogin() opens login modal fails fast
    cap_dlg = _FakeCapture()
    cap_dlg.auth = {
        "has_token": True,
        "has_sdk_token": True,
        "cuid": "",
        "cookie_keys": ["ACCOUNT"],
        "storage_keys": ["cloud-game-web:user:isLogin"],
    }
    cap_dlg.text = "首页 下载游戏 开始游戏"
    cap_dlg.qr_present = True
    mgr_dlg = HypergryphCloudManager(
        capture_getter=lambda: cap_dlg,
        settings_getter=store.get,
        logs_dir=tmp_path / "logs_dlg",
        sessions_dir=tmp_path / "sessions_dlg",
    )
    t1 = time.monotonic()
    try:
        mgr_dlg.enter_game(timeout=10.0, poll_interval=0.05, login_hydration_grace=5.0)
        raise AssertionError("Expected immediate CloudLoginRequiredError on login_dialog_visible with stale has_sdk_token")
    except CloudLoginRequiredError:
        assert (time.monotonic() - t1) < 1.0


def test_enter_game_dismisses_21002_data_processing_modal_backs_off_and_recovers(tmp_path: Path):
    """Regression for code 21002 ('您上次游戏的数据正在火速处理中，请稍后再试'):
    1. _dismiss_transient_modals() recognizes the modal, clicks '知道了' (which invokes
       Hypergryph's gameManager.exitGame()), and reports default 10.0s backoff.
    2. enter_game() does NOT click-through onto obscured '开始游戏', enforces the backoff
       before retrying '开始游戏', and enters in_game once backend processing finishes.
    """
    import time
    from plugins.headless_cloud.hypergryph_cloud import DEFAULT_DATA_PROCESSING_BACKOFF

    store = PluginSettingsStore(path=tmp_path / "headless_cloud.json")
    cap = _FakeCapture()
    cap.auth = {
        "has_token": True,
        "has_sdk_token": True,
        "cuid": "",
        "cookie_keys": ["ACCOUNT"],
        "storage_keys": ["cloud-game-web:user:isLogin"],
    }
    lobby_text = "首页 通行证UID：10009999 未开通畅玩卡 免费时长 600分钟 协议点 0个 开始游戏"
    modal_21002_text = (
        lobby_text + " 提示 您上次游戏的数据正在火速处理中，请稍后再试 知道了"
    )
    cap.text = lobby_text

    events: list[tuple[str, float]] = []
    start_attempts = 0
    orig_eval = cap.evaluate_all_frames

    def _eval(script: str, arg: Any = None):
        nonlocal start_attempts
        if isinstance(arg, dict) and "accept_labels" in arg:
            return [{"url": cap.url, "is_main": True, "offset": [0.0, 0.0], "result": {"found": False, "accepted": False}}]
        if isinstance(arg, list):
            if "知道了" in arg and "您上次游戏的数据正在火速处理中" in cap.text:
                events.append(("dismiss_21002", time.monotonic()))
                cap.text = lobby_text
                return [{"url": cap.url, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "label": "知道了"}}]
            if "开始游戏" in arg:
                assert "您上次游戏的数据正在火速处理中" not in cap.text, "Must never click 开始游戏 while 21002 modal is open"
                start_attempts += 1
                events.append((f"start_{start_attempts}", time.monotonic()))
                if start_attempts == 1:
                    cap.text = modal_21002_text
                else:
                    cap.has_stream = True
                return [{"url": cap.url, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "label": "开始游戏"}}]
        return orig_eval(script, arg)

    cap.evaluate_all_frames = _eval  # type: ignore[method-assign]
    mgr = HypergryphCloudManager(
        capture_getter=lambda: cap,
        settings_getter=store.get,
        logs_dir=tmp_path / "logs",
        sessions_dir=tmp_path / "sessions",
    )

    # First verify direct _dismiss_transient_modals() reports exact default 10s backoff
    cap.text = modal_21002_text
    direct_res = mgr._dismiss_transient_modals()
    assert direct_res["dismissed"] is True
    assert direct_res["kind"] == "session_retry"
    assert direct_res["button"] == "知道了"
    assert direct_res["backoff_sec"] == DEFAULT_DATA_PROCESSING_BACKOFF
    assert "您上次游戏的数据正在火速处理中" in direct_res["marker"]

    # Now verify full enter_game() lifecycle with measurable backoff (0.3s in unit test)
    events.clear()
    start_attempts = 0
    cap.text = lobby_text
    cap.has_stream = False
    res = mgr.enter_game(
        timeout=5.0,
        poll_interval=0.05,
        start_click_cooldown=0.1,
        retry_backoff_sec=0.3,
    )
    assert res["ok"] is True
    assert res["state"] == "in_game"
    names = [name for name, _ in events]
    assert names == ["start_1", "dismiss_21002", "start_2"]
    t_dismiss = events[1][1]
    t_retry = events[2][1]
    assert (t_retry - t_dismiss) >= 0.25, f"Expected backoff >= 0.25s, got {t_retry - t_dismiss:.3f}s"


def test_enter_game_suppresses_duplicate_start_clicks_during_inflight_startup_mask(tmp_path: Path):
    """Regression: clicking '开始游戏' shows '正在检测网络环境' while Welink speed-test
    and /api/v1/session/dispatch run. enter_game() must NOT click '开始游戏' a second time
    while the in-flight mask is visible, and default start_click_cooldown must be 12.0s.
    """
    import inspect
    from plugins.headless_cloud.hypergryph_cloud import DEFAULT_START_CLICK_COOLDOWN

    sig = inspect.signature(HypergryphCloudManager.enter_game)
    assert sig.parameters["start_click_cooldown"].default == 12.0
    assert DEFAULT_START_CLICK_COOLDOWN == 12.0

    store = PluginSettingsStore(path=tmp_path / "headless_cloud.json")
    cap = _FakeCapture()
    cap.auth = {
        "has_token": True,
        "has_sdk_token": True,
        "cuid": "",
        "cookie_keys": ["ACCOUNT"],
        "storage_keys": ["cloud-game-web:user:isLogin"],
    }
    lobby_text = "首页 通行证UID：20008888 未开通畅玩卡 免费时长 600分钟 协议点 0个 开始游戏"
    cap.text = lobby_text

    start_clicks = 0
    inflight_polls = 0
    orig_eval = cap.evaluate_all_frames

    def _eval(script: str, arg: Any = None):
        nonlocal start_clicks, inflight_polls
        if isinstance(arg, dict) and "accept_labels" in arg:
            return [{"url": cap.url, "is_main": True, "offset": [0.0, 0.0], "result": {"found": False, "accepted": False}}]
        if isinstance(arg, list) and "开始游戏" in arg:
            start_clicks += 1
            # Simulate full-screen loading mask "正在检测网络环境" appearing over the lobby
            cap.text = lobby_text + " 正在检测网络环境"
            return [{"url": cap.url, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "label": "开始游戏"}}]
        if "document.body.innerText" in script and "正在检测网络环境" in cap.text:
            inflight_polls += 1
            # Stay in-flight for 8 snapshot polls (well past small start_click_cooldown=0.05s)
            if inflight_polls >= 8:
                cap.has_stream = True
        return orig_eval(script, arg)

    cap.evaluate_all_frames = _eval  # type: ignore[method-assign]
    mgr = HypergryphCloudManager(
        capture_getter=lambda: cap,
        settings_getter=store.get,
        logs_dir=tmp_path / "logs",
        sessions_dir=tmp_path / "sessions",
    )
    res = mgr.enter_game(timeout=5.0, poll_interval=0.05, start_click_cooldown=0.05)
    assert res["ok"] is True
    assert res["state"] == "in_game"
    assert inflight_polls >= 8
    assert start_clicks == 1, f"Expected exactly 1 start click during in-flight mask, got {start_clicks}"


def test_click_text_button_js_require_unobscured_blocks_occluded_start_button():
    """Execute real _build_click_text_button_js in Node with document.elementFromPoint()
    to verify require_unobscured=True blocks clicking an occluded '开始游戏' behind a modal
    backdrop while still clicking visible modal buttons ('知道了') and unobscured buttons.
    """
    import os
    import shutil
    import subprocess
    from plugins.headless_cloud.hypergryph_cloud import _build_click_text_button_js

    node_bin = shutil.which("node")
    assert node_bin is not None, "node is required to validate _CLICK_TEXT_BUTTON_JS_TEMPLATE"

    harness = r"""
const strictFn = eval('(' + process.env.CLICK_JS_STRICT + ')');
const looseFn = eval('(' + process.env.CLICK_JS_LOOSE + ')');

class El {
    constructor(tag, opts = {}) {
        this.tagName = tag.toUpperCase();
        this.className = opts.className || '';
        this.attrs = Object.assign({}, opts.attrs || {});
        this.style = Object.assign({ display: 'block', visibility: 'visible', opacity: '1' }, opts.style || {});
        this.rect = Object.assign({ left: 100, top: 100, width: 140, height: 48 }, opts.rect || {});
        this.disabled = Boolean(opts.disabled);
        this._text = opts.text || '';
        this.children = [];
        this.parentElement = null;
        this.clicked = 0;
    }
    appendChild(c) { c.parentElement = this; this.children.push(c); return c; }
    get innerText() {
        const parts = [];
        if (this._text) parts.push(this._text);
        for (const c of this.children) { if (c.innerText) parts.push(c.innerText); }
        return parts.join(' ');
    }
    get textContent() { return this.innerText; }
    getAttribute(k) { return this.attrs[k] !== undefined ? this.attrs[k] : null; }
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k); }
    getBoundingClientRect() { return this.rect; }
    contains(other) {
        let cur = other;
        while (cur) { if (cur === this) return true; cur = cur.parentElement; }
        return false;
    }
    closest(sel) {
        let cur = this;
        const parts = String(sel || '').split(',').map((s) => s.trim().toLowerCase());
        while (cur) {
            for (const p of parts) {
                if (p === 'button' && cur.tagName === 'BUTTON') return cur;
                if (p === 'a' && cur.tagName === 'A') return cur;
                if (p === '[role="button"]' && String(cur.attrs.role || '').toLowerCase() === 'button') return cur;
            }
            cur = cur.parentElement;
        }
        return null;
    }
    click() { this.clicked += 1; }
}

function setupScene(hitProvider) {
    const body = new El('body');
    const root = new El('div');
    const startBtn = new El('button', { rect: { left: 800, top: 600, width: 200, height: 50 } });
    const startDeco = new El('span', { rect: { left: 800, top: 600, width: 200, height: 50 } });
    const startLabel = new El('span', { text: '开始游戏', rect: { left: 800, top: 600, width: 200, height: 50 } });
    startBtn.appendChild(startDeco);
    startBtn.appendChild(startLabel);
    root.appendChild(startBtn);
    body.appendChild(root);

    const backdrop = new El('div', { className: 'modal-backdrop', rect: { left: 0, top: 0, width: 1920, height: 1080 } });
    const modalBody = new El('div', { text: '提示 您上次游戏的数据正在火速处理中，请稍后再试', rect: { left: 760, top: 440, width: 400, height: 80 } });
    const okBtn = new El('button', { text: '知道了', rect: { left: 860, top: 520, width: 200, height: 40 } });
    backdrop.appendChild(modalBody);
    backdrop.appendChild(okBtn);
    body.appendChild(backdrop);

    const allNodes = [startBtn, startDeco, startLabel, backdrop, modalBody, okBtn];
    global.window = { getComputedStyle: (el) => el.style };
    global.document = {
        body,
        documentElement: new El('html'),
        querySelectorAll: () => allNodes,
        elementFromPoint: (x, y) => hitProvider(x, y, { body, startBtn, startDeco, startLabel, backdrop, modalBody, okBtn }),
    };
    return { body, startBtn, startDeco, startLabel, backdrop, modalBody, okBtn };
}

// Case 1: Modal backdrop occludes 开始游戏 -> strict mode refuses click; loose mode clicks; modal button '知道了' still clickable
const s1 = setupScene((x, y, els) => (y >= 580 ? els.backdrop : els.okBtn));
const r1_strict_start = strictFn(['开始游戏']);
const r1_strict_ok = strictFn(['知道了']);
const r1_loose_start = looseFn(['开始游戏']);

// Case 2: Unobscured 开始游戏 where elementFromPoint returns sibling decorative span inside same <button>
const s2 = setupScene((x, y, els) => els.startDeco);
const r2_strict_start = strictFn(['开始游戏']);

// Case 3: Unobscured 开始游戏 where elementFromPoint returns label span directly
const s3 = setupScene((x, y, els) => els.startLabel);
const r3_strict_start = strictFn(['开始游戏']);

// Case 4: pointer-events:none falls through to document.body -> strict mode refuses click
const s4 = setupScene((x, y, els) => els.body);
const r4_strict_start = strictFn(['开始游戏']);

console.log(JSON.stringify({
    c1: { r1_strict_start, r1_strict_ok, r1_loose_start, startClicks: s1.startBtn.clicked + s1.startLabel.clicked, okClicks: s1.okBtn.clicked },
    c2: { r2_strict_start, startClicks: s2.startBtn.clicked + s2.startLabel.clicked },
    c3: { r3_strict_start, startClicks: s3.startBtn.clicked + s3.startLabel.clicked },
    c4: { r4_strict_start, startClicks: s4.startBtn.clicked + s4.startLabel.clicked },
}));
"""
    env = dict(os.environ)
    env["CLICK_JS_STRICT"] = _build_click_text_button_js(require_unobscured=True)
    env["CLICK_JS_LOOSE"] = _build_click_text_button_js(require_unobscured=False)
    proc = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, env=env, timeout=15)
    assert proc.returncode == 0, f"Node harness failed: {proc.stderr}"
    out = json.loads(proc.stdout.strip())

    assert out["c1"]["r1_strict_start"]["clicked"] is False
    assert out["c1"]["r1_strict_ok"]["clicked"] is True
    assert out["c1"]["okClicks"] == 1
    assert out["c1"]["r1_loose_start"]["clicked"] is True
    assert out["c1"]["startClicks"] == 1
    assert out["c2"]["r2_strict_start"]["clicked"] is True
    assert out["c2"]["startClicks"] == 1
    assert out["c3"]["r3_strict_start"]["clicked"] is True
    assert out["c3"]["startClicks"] == 1
    assert out["c4"]["r4_strict_start"]["clicked"] is False
    assert out["c4"]["startClicks"] == 0


def test_dismiss_transient_modals_rate_limit_and_other_retryable_codes(tmp_path: Path):
    """Verify rate-limit toast (12105), retryable modals (21003, 6076, 22001, 22002,
    22003, 6017), and new-version modal (12107) are cleanly handled with proper backoff.
    """
    import time
    from plugins.headless_cloud.hypergryph_cloud import (
        DEFAULT_NEW_VERSION_BACKOFF,
        DEFAULT_RATE_LIMIT_BACKOFF,
        DEFAULT_SESSION_RETRY_BACKOFF,
    )

    store = PluginSettingsStore(path=tmp_path / "headless_cloud.json")
    cap = _FakeCapture()
    cap.auth = {
        "has_token": True,
        "has_sdk_token": True,
        "cuid": "",
        "cookie_keys": ["ACCOUNT"],
        "storage_keys": ["cloud-game-web:user:isLogin"],
    }
    lobby_text = "首页 通行证UID：30007777 免费时长 600分钟 退出登录 开始游戏"
    clicked_labels: list[str] = []
    available_buttons: set[str] | None = None
    reloaded = 0
    orig_eval = cap.evaluate_all_frames

    def _eval(script: str, arg: Any = None):
        if isinstance(arg, dict) and "accept_labels" in arg:
            return [{"url": cap.url, "is_main": True, "offset": [0.0, 0.0], "result": {"found": False, "accepted": False}}]
        if isinstance(arg, list):
            for want in arg:
                has_btn = (want in available_buttons) if available_buttons is not None else (want in cap.text)
                if has_btn:
                    clicked_labels.append(want)
                    return [{"url": cap.url, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "label": want}}]
            return [{"url": cap.url, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": False, "label": ""}}]
        return orig_eval(script, arg)

    def _eval_js(script: str, arg: Any = None):
        nonlocal reloaded
        if "location.reload" in script:
            reloaded += 1
            return True
        return {}

    cap.evaluate_all_frames = _eval  # type: ignore[method-assign]
    cap.evaluate_js = _eval_js  # type: ignore[method-assign]
    mgr = HypergryphCloudManager(
        capture_getter=lambda: cap,
        settings_getter=store.get,
        logs_dir=tmp_path / "logs",
        sessions_dir=tmp_path / "sessions",
    )

    # 1. Retryable modals: 21003, 6076, 22001, 22002, 22003, 6017
    for msg in (
        "提示 当前节点排队人数过多，请更换节点或稍后再试 知道了 更换节点",
        "提示 游戏运行异常，请稍后重试(6076) 知道了",
        "提示 排队超时，请保证排队过程网络畅通 知道了",
        "提示 账号在其他设备开始排队，当前设备退出排队 知道了",
        "提示 排队已过号，请勿在排队过程中离开过久 知道了",
        "网络连接异常 当前网络异常，请检查网络连接后重试 知道了",
    ):
        clicked_labels.clear()
        cap.text = f"{lobby_text} {msg}"
        r = mgr._dismiss_transient_modals()
        assert r["dismissed"] is True, msg
        assert r["kind"] == "session_retry", msg
        assert r["button"] == "知道了", msg
        assert r["backoff_sec"] == DEFAULT_SESSION_RETRY_BACKOFF, msg
        assert clicked_labels == ["知道了"], msg

    # 2. New-version modal (12107): button click + reload fallback
    clicked_labels.clear()
    cap.text = f"{lobby_text} 云·终末地有新版本，请刷新页面以更新 刷新页面"
    r_ver = mgr._dismiss_transient_modals()
    assert r_ver["dismissed"] is True
    assert r_ver["kind"] == "new_version"
    assert r_ver["button"] == "刷新页面"
    assert r_ver["backoff_sec"] == DEFAULT_NEW_VERSION_BACKOFF
    assert clicked_labels == ["刷新页面"]

    clicked_labels.clear()
    available_buttons = set()
    cap.text = f"{lobby_text} 云·终末地有新版本，请刷新页面以更新"
    r_ver_fb = mgr._dismiss_transient_modals()
    available_buttons = None
    assert r_ver_fb["dismissed"] is True
    assert r_ver_fb["kind"] == "new_version"
    assert r_ver_fb["button"] == "window.location.reload"
    assert reloaded == 1

    # 3. Rate-limit toast (12105): no button click, 10s default backoff, and enter_game enforces backoff
    clicked_labels.clear()
    cap.text = f"{lobby_text} 操作太快了，请稍后再试"
    r_rl = mgr._dismiss_transient_modals()
    assert r_rl["dismissed"] is True
    assert r_rl["kind"] == "rate_limit"
    assert r_rl["backoff_sec"] == DEFAULT_RATE_LIMIT_BACKOFF
    assert clicked_labels == []

    # Verify enter_game() does not click '开始游戏' during 12105 toast and backs off after it clears
    toast_polls = 0
    start_ts: list[float] = []
    toast_cleared_at: float = 0.0

    def _eval_rl(script: str, arg: Any = None):
        nonlocal toast_polls, toast_cleared_at
        if isinstance(arg, dict) and "accept_labels" in arg:
            return [{"url": cap.url, "is_main": True, "offset": [0.0, 0.0], "result": {"found": False, "accepted": False}}]
        if isinstance(arg, list) and "开始游戏" in arg:
            assert "操作太快了" not in cap.text
            start_ts.append(time.monotonic())
            cap.has_stream = True
            return [{"url": cap.url, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "label": "开始游戏"}}]
        if "document.body.innerText" in script and "操作太快了" in cap.text:
            toast_polls += 1
            if toast_polls >= 4:
                cap.text = lobby_text
                toast_cleared_at = time.monotonic()
        return orig_eval(script, arg)

    cap.evaluate_all_frames = _eval_rl  # type: ignore[method-assign]
    cap.text = f"{lobby_text} 操作太快了，请稍后再试"
    cap.has_stream = False
    res = mgr.enter_game(timeout=5.0, poll_interval=0.05, retry_backoff_sec=0.25)
    assert res["ok"] is True
    assert len(start_ts) == 1
    assert (start_ts[0] - toast_cleared_at) >= 0.18


def test_exit_game_graceful_and_non_blocking_on_teardown(tmp_path: Path):
    """Verify HypergryphCloudManager.exit_game() triggers graceful UI exit when in_game/in_queue,
    is a no-op in lobby/stopped, and never blocks or breaks runtime.stop_browser(purpose='task').
    """
    from plugins.headless_cloud.runtime import HeadlessRuntime

    # A. In-game graceful exit called before task_cap.close() in runtime.stop_browser(purpose='task')
    rt = HeadlessRuntime(configs_dir=tmp_path / "configs", logs_dir=tmp_path / "logs")
    events: list[str] = []

    class _ExitFakeCap(_FakeCapture):
        def evaluate_js(self, script: str, arg: Any = None):
            return False

        def evaluate_all_frames(self, script: str, arg: Any = None):
            if isinstance(arg, list):
                if "取消排队" in arg:
                    events.append("click_cancel_queue")
                    return [{"url": self.url, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "label": "取消排队"}}]
                if "确认取消" in arg:
                    events.append("click_confirm_cancel")
                    return [{"url": self.url, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "label": "确认取消"}}]
                if "退出游戏" in arg:
                    events.append("click_exit_game")
                    return [{"url": self.url, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "label": "退出游戏"}}]
                if "确认退出" in arg:
                    events.append("click_confirm_exit")
                    return [{"url": self.url, "is_main": True, "offset": [0.0, 0.0], "result": {"clicked": True, "label": "确认退出"}}]
            return super().evaluate_all_frames(script, arg)

        def close(self) -> None:
            events.append("close_browser")
            self._connected = False

    cap_game = _ExitFakeCap()
    rt._browser_capture = cap_game
    rt.cloud.state = "in_game"
    rt.stop_browser(purpose="task")
    assert events == ["click_exit_game", "click_confirm_exit", "close_browser"]
    assert rt._browser_capture is None

    # B. In-queue graceful exit
    events.clear()
    cap_queue = _ExitFakeCap()
    rt._browser_capture = cap_queue
    rt.cloud.state = "in_queue"
    assert rt.cloud.exit_game(timeout=0.3) is True
    assert events == ["click_cancel_queue", "click_confirm_cancel"]

    # C. Logged-in lobby: no-op (does NOT try to exit)
    events.clear()
    rt.cloud.state = "logged_in_lobby"
    assert rt.cloud.exit_game(timeout=0.3) is False
    assert events == []

    # D. Broken browser / exception inside exit_game() NEVER breaks or blocks teardown
    events.clear()

    class _ExplodingExitCap(_ExitFakeCap):
        def evaluate_js(self, script: str, arg: Any = None):
            raise RuntimeError("cdp socket dead")

        def evaluate_all_frames(self, script: str, arg: Any = None):
            raise RuntimeError("cdp socket dead")

    cap_err = _ExplodingExitCap()
    rt._browser_capture = cap_err
    rt.cloud.state = "in_game"
    rt.stop_browser(purpose="task")
    assert events == ["close_browser"]
    assert rt._browser_capture is None


def test_hooks_rebind_preimported_upstream_symbols_and_bootstrap_order(tmp_path: Path, monkeypatch):
    """Regression test: pre-imported src.* modules must NOT retain stale Win32 bindings
    for find_game_hwnd / active_and_send_mouse_delta / smooth_drag / run_at_window_pos /
    click_down / click_up / capture_window_by_screen, and bootstrap() installs hooks
    before install_non_gui_upstream_patches().
    """
    import importlib.util
    import json
    import sys
    import time

    if importlib.util.find_spec("json5") is None and "json5" not in sys.modules:
        monkeypatch.setitem(sys.modules, "json5", json)

    # Start from a clean unhooked baseline even if an earlier test called runtime.bootstrap().
    uninstall_hooks()

    # Pre-import upstream modules BEFORE install_hooks() to reproduce the exact production bug.
    import src.core.base_mixin.game_flow_mixin as ef_gf
    import src.core.base_mixin.runtime_mixin as ef_rt
    import src.core.BaseEfTask as ef_base
    import src.core.game_window as ef_gw
    import src.image.login_screenshot as ef_ls
    import src.interaction.EfInteraction as ef_inter
    import src.interaction.Mouse as ef_mouse
    import src.tasks.mixin.login_mixin as ef_login
    import src.tasks.mixin.mouse_scan_mixin as ef_scan
    from plugins.headless_cloud import runtime as rt_mod
    from plugins.headless_cloud.runtime import HeadlessRuntime
    from src.tasks.navigation.mixin.navigation_mixin import NavigationMixin
    from src.tasks.onetime.WarehouseTransferTask import WarehouseTransferTask

    orig_find_hwnd = ef_gw.find_game_hwnd
    orig_delta = ef_mouse.active_and_send_mouse_delta
    orig_drag = ef_mouse.smooth_drag
    orig_down = ef_mouse.click_down
    orig_up = ef_mouse.click_up
    orig_run_pos = ef_mouse.run_at_window_pos
    orig_cap_scr = ef_ls.capture_window_by_screen

    assert ef_base.find_game_hwnd is orig_find_hwnd
    assert ef_rt.send_mouse_delta is orig_delta
    assert ef_rt.smooth_drag is orig_drag
    assert ef_rt.run_at_window_pos is orig_run_pos
    assert ef_gf.capture_window_by_screen is orig_cap_scr
    assert ef_gf.run_at_window_pos is orig_run_pos
    assert ef_inter.find_game_hwnd is orig_find_hwnd
    assert ef_inter.active_and_send_mouse_delta is orig_delta
    assert ef_login.run_at_window_pos is orig_run_pos
    assert ef_scan.click_down is orig_down
    assert ef_scan.click_up is orig_up

    class _HookCap(_FakeCapture):
        def __init__(self):
            super().__init__()
            self.focused = 0
            self.wheels: list[tuple[float, float, float, float]] = []

        def focus_game_surface(self) -> bool:
            self.focused += 1
            return True

        def remote_wheel(self, x: float, y: float, delta_y: float = 0, delta_x: float = 0) -> bool:
            self.wheels.append((x, y, delta_y, delta_x))
            return True

    cap = _HookCap()
    try:
        res = install_hooks(capture_getter=lambda: cap)
        assert res["ef_mouse"] is True
        assert res["ef_game_window"] is True
        assert res["ef_login_screenshot"] is True
        assert res["ef_do_scroll"] is True
        assert res["ef_warehouse_ctrl_click"] is True

        # 1. Pre-imported BaseEfTask.get_game_hwnd() must return 1 immediately (no 10s Win32 poll)
        task_stub = ef_base.BaseEfTask.__new__(ef_base.BaseEfTask)
        t0 = time.monotonic()
        assert task_stub.get_game_hwnd() == 1
        assert (time.monotonic() - t0) < 0.5

        # 2. Pre-imported RuntimeMixin.active_and_send_mouse_delta() routes to browser, never prints invalid hwnd 0
        assert task_stub.active_and_send_mouse_delta(0, 0, activate=True, only_activate=True) is True
        assert cap.focused == 1
        assert task_stub.active_and_send_mouse_delta(dx=85, dy=-25, steps=4, delay=0.0) is True
        assert cap.deltas == [(85, -25)]

        # 3. Pre-imported smooth_drag / run_at_window_pos / click_down / click_up / login_screenshot
        class _DummyTask(ef_base.BaseEfTask):
            width = 1920
            height = 1080

        drag_stub = _DummyTask.__new__(_DummyTask)
        drag_stub.smooth_drag((0.1, 0.2), (0.5, 0.6), duration=0.1)
        assert cap.drags == [(192.0, 216.0, 960.0, 648.0)]

        called: list[str] = []
        ef_rt.run_at_window_pos(1, lambda: called.append("rt"), 320, 180, 0.0)
        ef_gf.run_at_window_pos(1, lambda: called.append("gf"), 400, 200, 0.0)
        ef_login.run_at_window_pos(1, lambda: called.append("login"), 500, 250, 0.0)
        assert called == ["rt", "gf", "login"]
        assert (320.0, 180.0, "move:left") in cap.clicks
        assert (400.0, 200.0, "move:left") in cap.clicks
        assert (500.0, 250.0, "move:left") in cap.clicks

        ef_scan.click_down(1, 111, 222, "right")
        ef_scan.click_up(1, "right")
        assert cap.clicks[-2] == (111.0, 222.0, "down:right")
        assert cap.clicks[-1] == (-1.0, -1.0, "up:right")

        assert ef_inter.find_game_hwnd({"exe": ["Endfield.exe"]}) == 1
        assert ef_inter.active_and_send_mouse_delta(1, dx=12, dy=3, delay=0.0) is True
        assert cap.deltas[-1] == (12, 3)

        shot = ef_gf.capture_window_by_screen(1)
        assert shot.size == (16, 16)

        # 4. NavigationMixin.do_scroll() routes to cap.remote_wheel with correct sign
        nav_stub = NavigationMixin.__new__(NavigationMixin)
        nav_stub.resolution_scale = lambda: 1.0  # type: ignore[attr-defined]
        nav_stub.do_scroll(1, 400)
        assert len(cap.wheels) == 3
        assert all(w[2] == -120.0 for w in cap.wheels)
        cap.wheels.clear()
        nav_stub.do_scroll(1, -240)
        assert len(cap.wheels) == 2
        assert all(w[2] == 120.0 for w in cap.wheels)

        # 5. WarehouseTransferTask._ctrl_click() sends ControlLeft down/up around click
        wt_stub = WarehouseTransferTask.__new__(WarehouseTransferTask)
        wt_clicked: list[Any] = []
        wt_stub.sleep = lambda _s: None  # type: ignore[assignment]
        wt_stub.click = lambda box, **kw: wt_clicked.append((box, kw))  # type: ignore[assignment]
        wt_stub._ctrl_click("item_box")
        assert wt_clicked and wt_clicked[0][0] == "item_box"
        assert ("ControlLeft", "down") in cap.keys
        assert ("ControlLeft", "up") in cap.keys
        assert cap.keys.index(("ControlLeft", "down")) < cap.keys.index(("ControlLeft", "up"))
    finally:
        uninstall_hooks()

    # 6. uninstall_hooks() cleanly restores every rebound symbol
    assert ef_gw.find_game_hwnd is orig_find_hwnd
    assert ef_base.find_game_hwnd is orig_find_hwnd
    assert ef_rt.send_mouse_delta is orig_delta
    assert ef_rt.smooth_drag is orig_drag
    assert ef_rt.run_at_window_pos is orig_run_pos
    assert ef_gf.capture_window_by_screen is orig_cap_scr
    assert ef_gf.run_at_window_pos is orig_run_pos
    assert ef_inter.find_game_hwnd is orig_find_hwnd
    assert ef_inter.active_and_send_mouse_delta is orig_delta
    assert ef_login.run_at_window_pos is orig_run_pos
    assert ef_scan.click_down is orig_down
    assert ef_scan.click_up is orig_up

    # 7. HeadlessRuntime.bootstrap() installs headless hooks BEFORE upstream patches
    order: list[str] = []
    monkeypatch.setattr(rt_mod, "install_win32_compat", lambda: order.append("win32_compat"))
    monkeypatch.setattr(rt_mod, "install_hooks", lambda **_kw: (order.append("hooks"), {"ef_mouse": True})[1])
    monkeypatch.setattr(rt_mod, "install_non_gui_upstream_patches", lambda: (order.append("upstream_patches"), [])[1])
    rt = HeadlessRuntime(configs_dir=tmp_path / "cfg_order", logs_dir=tmp_path / "log_order")
    rt.bootstrap()
    assert order == ["win32_compat", "hooks", "upstream_patches"]


def test_ef_browser_interaction_welink_click_scroll_and_key_timing(monkeypatch):
    """Verify EfBrowserInteraction enforces Welink movementX/Y pre-move guard,
    hover/hold timings, incremental +-120px scroll ticks, and key hold mapping.
    """
    import asyncio

    from plugins.headless_cloud import browser_interaction as bi_mod
    from plugins.headless_cloud.browser_interaction import (
        CLICK_HOVER_SETTLE_SEC,
        MIN_CLICK_HOLD_SEC,
        MIN_KEY_HOLD_SEC,
        SCROLL_MAX_TICKS,
        SCROLL_TICK_DELTA_PX,
    )

    events: list[tuple[Any, ...]] = []

    async def _fast_sleep(sec: float) -> None:
        events.append(("sleep", sec))

    monkeypatch.setattr(bi_mod.asyncio, "sleep", _fast_sleep)
    monkeypatch.setattr(bi_mod.time, "sleep", lambda _s: None)

    class _FakeMouse:
        async def move(self, x: float, y: float) -> None:
            events.append(("move", x, y))

        async def down(self, button: str = "left") -> None:
            events.append(("down", button))

        async def up(self, button: str = "left") -> None:
            events.append(("up", button))

        async def wheel(self, dx: float, dy: float) -> None:
            events.append(("wheel", dx, dy))

    class _FakeKeyboard:
        async def press(self, key: str, delay: float = 0.0) -> None:
            events.append(("key_press", key, delay))

        async def down(self, key: str) -> None:
            events.append(("key_down", key))

        async def up(self, key: str) -> None:
            events.append(("key_up", key))

    class _FakePage:
        mouse = _FakeMouse()
        keyboard = _FakeKeyboard()

    class _LoopCap:
        width = 1920
        height = 1080
        page = _FakePage()

        def run_in_loop(self, coro: Any) -> Any:
            return asyncio.run(coro)

    inter = EfBrowserInteraction(_LoopCap())

    # 1. First click at (500, 400): pre-move + target move + hover settle + down + hold >= 50ms + up
    inter.click(500, 400, down_time=0.01)
    assert events[0] == ("move", 499.0, 399.0)
    assert events[1] == ("move", 500.0, 400.0)
    assert events[2] == ("sleep", CLICK_HOVER_SETTLE_SEC)
    assert events[3] == ("down", "left")
    assert events[4][0] == "sleep" and events[4][1] >= MIN_CLICK_HOLD_SEC
    assert events[5] == ("up", "left")

    # 2. Repeated click at exact same (500, 400): MUST pre-move again for Welink movementX/Y guard
    events.clear()
    inter.click(500, 400, down_time=0.01)
    assert events[0] == ("move", 499.0, 399.0)
    assert events[1] == ("move", 500.0, 400.0)

    # 3. Click at a different coordinate (700, 600): single direct move suffices (non-zero delta from 500,400)
    events.clear()
    inter.click(700, 600, down_time=0.01)
    assert events[0] == ("move", 700.0, 600.0)
    assert events[1] == ("sleep", CLICK_HOVER_SETTLE_SEC)

    # 4. Scroll down (-3) -> 3 positive +120 deltaY ticks; scroll up (+2) -> 2 negative -120 ticks
    events.clear()
    inter.scroll(640, 360, -3)
    wheels = [e for e in events if e[0] == "wheel"]
    assert wheels == [("wheel", 0, SCROLL_TICK_DELTA_PX)] * 3

    events.clear()
    inter.scroll(640, 360, 2)
    wheels = [e for e in events if e[0] == "wheel"]
    assert wheels == [("wheel", 0, -SCROLL_TICK_DELTA_PX)] * 2
    # Same coord scroll must also pre-move
    assert events[0] == ("move", 639.0, 359.0)
    assert events[1] == ("move", 640.0, 360.0)

    # 5. Zero scroll is a no-op; huge scroll capped at SCROLL_MAX_TICKS
    events.clear()
    inter.scroll(640, 360, 0)
    assert events == []

    events.clear()
    inter.scroll(640, 360, -250)
    wheels = [e for e in events if e[0] == "wheel"]
    assert len(wheels) == SCROLL_MAX_TICKS

    # 6. send_key enforces minimum hold duration and maps aliases
    events.clear()
    inter.send_key("esc", down_time=0.01)
    assert events == [("key_press", "Escape", MIN_KEY_HOLD_SEC * 1000.0)]


def test_enter_game_post_queue_cooldown_and_connecting_webrtc_prevent_duplicate_start(tmp_path: Path):
    """Regression for Dec 21 Run 1 & Run 2 duplicate '开始游戏' self-kick:
    1. Staying in 'in_queue' continuously refreshes next_start_click_at so when the queue
       clears before #WelinkGameVideo reaches readyState>=2, enter_game() does NOT click
       '开始游戏' a second time.
    2. Even after cooldown elapses, if has_connecting_or_live_webrtc() is True, enter_game()
       defers clicking '开始游戏' instead of self-kicking the negotiating session.
    3. Pre-task leftover '您已在其他设备登录云游戏，本次游戏结束' modal is dismissed cleanly.
    """
    from plugins.headless_cloud.hypergryph_cloud import HypergryphCloudManager

    # Part A: Lobby -> click #1 -> in_queue (longer than start_click_cooldown) -> transitional lobby -> in_game
    cap = _FakeCapture()
    cap.auth["has_token"] = True
    cap.text = "UID 123456 剩余时长 5小时 开始游戏"
    cap.has_stream = False
    cap.connecting = False
    cap.has_connecting_or_live_webrtc = lambda: bool(cap.connecting or cap.has_stream)  # type: ignore[attr-defined]

    start_clicks: list[str] = []
    phase = {"step": 0}

    mgr = HypergryphCloudManager(
        capture_getter=lambda: cap,
        settings_getter=lambda: {"cloud": {"queue_timeout": 30}},
        logs_dir=tmp_path / "logs_a",
        sessions_dir=tmp_path / "sess_a",
    )

    orig_inspect = mgr.inspect_state

    def _stepped_inspect():
        phase["step"] += 1
        s = phase["step"]
        if s == 1:
            cap.text = "退出登录 剩余可用时长 5小时 开始游戏"
            cap.has_stream = False
        elif s in (2, 3, 4):
            # Queue lasts longer than start_click_cooldown (0.15s)
            cap.text = "排队中 前方还有 3 人 预计等待 1 分钟"
            cap.has_stream = False
        elif s in (5, 6):
            # Queue just ended, Welink WebRTC still negotiating -> inspect_state falls back to lobby
            cap.text = "退出登录 剩余可用时长 5小时 开始游戏"
            cap.has_stream = False
        else:
            cap.text = ""
            cap.has_stream = True
        return orig_inspect()

    def _fake_click(labels, *, require_unobscured=False):
        if "开始游戏" in labels:
            start_clicks.append("开始游戏")
            return {"clicked": True, "label": "开始游戏"}
        return {"clicked": False, "label": ""}

    mgr.inspect_state = _stepped_inspect  # type: ignore[method-assign]
    mgr._click_text_button = _fake_click  # type: ignore[method-assign]

    res = mgr.enter_game(
        timeout=10.0,
        poll_interval=0.06,
        start_click_cooldown=0.15,
        post_queue_cooldown=2.0,
    )
    assert res["ok"] is True
    assert res["state"] == "in_game"
    assert len(start_clicks) == 1, f"Expected exactly 1 start click, got {start_clicks}"

    # Part B: Connecting WebRTC guard blocks start click even when cooldown=0
    cap2 = _FakeCapture()
    cap2.auth["has_token"] = True
    cap2.text = "退出登录 剩余可用时长 5小时 开始游戏"
    cap2.has_stream = False
    cap2.connecting = True
    cap2.has_connecting_or_live_webrtc = lambda: bool(cap2.connecting or cap2.has_stream)  # type: ignore[attr-defined]

    mgr2 = HypergryphCloudManager(
        capture_getter=lambda: cap2,
        settings_getter=lambda: {"cloud": {"queue_timeout": 30}},
        logs_dir=tmp_path / "logs_b",
        sessions_dir=tmp_path / "sess_b",
    )
    clicks2: list[str] = []
    ticks2 = {"n": 0}
    orig_inspect2 = mgr2.inspect_state

    def _stepped_inspect2():
        ticks2["n"] += 1
        if ticks2["n"] >= 3:
            cap2.has_stream = True
            cap2.text = ""
        return orig_inspect2()

    mgr2.inspect_state = _stepped_inspect2  # type: ignore[method-assign]
    mgr2._click_text_button = lambda labels, **_kw: (clicks2.append(str(labels)), {"clicked": True, "label": labels[0]})[1]  # type: ignore[method-assign]

    res2 = mgr2.enter_game(timeout=10.0, poll_interval=0.05, start_click_cooldown=0.0)
    assert res2["ok"] is True
    assert clicks2 == []

    # Part C: _dismiss_transient_modals dismisses pre-task session-ended modal cleanly
    cap3 = _FakeCapture()
    cap3.text = "提示 您已在其他设备登录云游戏，本次游戏结束 知道了"
    mgr3 = HypergryphCloudManager(
        capture_getter=lambda: cap3,
        settings_getter=lambda: {},
        logs_dir=tmp_path / "logs_c",
        sessions_dir=tmp_path / "sess_c",
    )
    dismissed_btns: list[list[str]] = []
    mgr3._accept_agreement_modal = lambda: {"found": False, "accepted": False, "disabled": False}  # type: ignore[method-assign]
    mgr3._click_text_button = lambda labels, **_kw: (dismissed_btns.append(list(labels)), {"clicked": True, "label": "知道了"})[1]  # type: ignore[method-assign]
    mres = mgr3._dismiss_transient_modals()
    assert mres["dismissed"] is True
    assert mres["kind"] == "session_ended"
    assert mres["button"] == "知道了"
    assert mres["backoff_sec"] > 0
    assert dismissed_btns and "知道了" in dismissed_btns[0]


def test_in_task_cloud_session_health_watchdog_aborts_executor_on_disconnect(tmp_path: Path):
    """Regression for Dec 21 Run 2 600s hang under '您已在其他设备登录云游戏，本次游戏结束' modal:
    1. check_runtime_session_health() detects session-ended / inactivity / connection-error /
       browser-closed / sustained lobby drop without screenshots.
    2. _execute_single_ok_task() aborts TaskExecutor immediately and raises
       CloudSessionDisconnectedError instead of hanging 600s.
    3. _run_tasks_worker() records EXIT_ERROR and the exact disconnect reason.
    """
    import threading
    import time
    import types
    from plugins.headless_cloud import CloudSessionDisconnectedError

    cap = _FakeCapture()
    cap.has_stream = True
    cap.text = ""
    rt = HeadlessRuntime(
        settings_path=tmp_path / "hc.json",
        configs_dir=tmp_path / "configs",
        logs_dir=tmp_path / "logs",
    )
    rt._browser_capture = cap  # type: ignore[assignment]

    # 1. Healthy live stream
    h_ok = rt.cloud.check_runtime_session_health()
    assert h_ok["healthy"] is True

    # 2. Kick modal overlaid on video -> immediate unhealthy
    cap.text = "提示 您已在其他设备登录云游戏，本次游戏结束 知道了"
    h_kicked = rt.cloud.check_runtime_session_health()
    assert h_kicked["healthy"] is False
    assert h_kicked["kind"] == "session_ended"
    assert "其他设备登录云游戏" in h_kicked["reason"]

    # 3. Inactivity auto-exit modal -> immediate unhealthy
    cap.text = "由于您长时间未操作，本次游戏已自动结束 知道了"
    h_idle = rt.cloud.check_runtime_session_health()
    assert h_idle["healthy"] is False
    assert h_idle["kind"] == "session_ended"

    # 4. Connection error modal -> immediate unhealthy
    cap.text = "网络异常，已断开连接 重试连接"
    h_conn = rt.cloud.check_runtime_session_health()
    assert h_conn["healthy"] is False
    assert h_conn["kind"] == "connection_error"

    # 5. Sustained lobby drop requires 3 consecutive checks; live stream resets counter
    cap.has_stream = False
    cap.text = "退出登录 剩余可用时长 5小时 开始游戏"
    assert rt.cloud.check_runtime_session_health(stream_loss_threshold=3)["healthy"] is True
    assert rt.cloud.check_runtime_session_health(stream_loss_threshold=3)["healthy"] is True
    cap.has_stream = True
    assert rt.cloud.check_runtime_session_health(stream_loss_threshold=3)["healthy"] is True
    cap.has_stream = False
    assert rt.cloud.check_runtime_session_health(stream_loss_threshold=3)["healthy"] is True
    assert rt.cloud.check_runtime_session_health(stream_loss_threshold=3)["healthy"] is True
    h_lost = rt.cloud.check_runtime_session_health(stream_loss_threshold=3)
    assert h_lost["healthy"] is False
    assert h_lost["kind"] == "stream_lost"

    # 6. Browser closed -> immediate unhealthy
    cap._connected = False
    h_closed = rt.cloud.check_runtime_session_health()
    assert h_closed["healthy"] is False
    assert h_closed["kind"] == "browser_closed"

    # 7. _execute_single_ok_task aborts a stuck task quickly when session disconnects mid-task
    cap._connected = True
    cap.has_stream = True
    cap.text = ""
    rt.TASK_HEALTH_CHECK_INTERVAL = 0.05
    exec_events: list[str] = []

    class _StuckTask:
        name = "DailyTask"
        enabled = True

        def disable(self):
            self.enabled = False
            exec_events.append("task_disable")

    stuck_task = _StuckTask()

    class _FakeExecutor:
        current_task = stuck_task
        onetime_tasks = [stuck_task]
        exit_event = threading.Event()

        def pause(self):
            exec_events.append("pause")

        def stop(self):
            exec_events.append("stop")
            self.current_task = None

    class _FakeStartController:
        _last_headless_device_error = ""

        def do_start(self, _task_obj, exit_after=False):
            return True

    fake_ok = types.SimpleNamespace(
        exit_event=threading.Event(),
        headless_app=types.SimpleNamespace(start_controller=_FakeStartController()),
        task_executor=_FakeExecutor(),
        get_task=lambda _sel: (stuck_task, False),
    )
    rt._ok_instance = fake_ok

    def _inject_kick():
        time.sleep(0.08)
        cap.text = "提示 您已在其他设备登录云游戏，本次游戏结束 知道了"

    t_kick = threading.Thread(target=_inject_kick, daemon=True)
    t_kick.start()
    t0 = time.monotonic()
    try:
        rt._execute_single_ok_task(fake_ok, "DailyTask")
        raise AssertionError("Expected CloudSessionDisconnectedError")
    except CloudSessionDisconnectedError as exc:
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0
        assert "其他设备登录云游戏" in str(exc)
    finally:
        t_kick.join(timeout=1.0)
    assert "pause" in exec_events and "stop" in exec_events
    assert fake_ok.exit_event.is_set()

    # 8. _run_tasks_worker handles CloudSessionDisconnectedError cleanly with EXIT_ERROR
    rt2 = HeadlessRuntime(
        settings_path=tmp_path / "hc2.json",
        configs_dir=tmp_path / "configs2",
        logs_dir=tmp_path / "logs2",
    )
    rt2.ensure_browser_started = lambda **kw: {}  # type: ignore[method-assign]
    rt2.cloud.enter_game = lambda **kw: {"ok": True, "state": "in_game"}  # type: ignore[method-assign]
    rt2.ensure_ok_initialized = lambda: object()  # type: ignore[method-assign]
    rt2._execute_single_ok_task = lambda _ok, _sel: (_ for _ in ()).throw(  # type: ignore[method-assign]
        CloudSessionDisconnectedError("云游戏会话已结束（您已在其他设备登录云游戏）", detail="您已在其他设备登录云游戏")
    )
    rt2.shutdown_ok = lambda: None  # type: ignore[method-assign]
    rt2.stop_browser = lambda **kw: None  # type: ignore[method-assign]
    rc = rt2.run_tasks_blocking(["DailyTask"], exit_browser_after=True, notify=False)
    assert rc == EXIT_ERROR
    st2 = rt2.get_task_status()
    assert st2["last_result"] == "error"
    assert "其他设备登录云游戏" in st2["last_error"]


def test_shutdown_ok_stops_executor_before_browser_close_and_console_log_persists(tmp_path: Path):
    """Regression for Dec 21 teardown NoneType.height race and Run 2+ missing process.log lines."""
    import logging
    import threading
    import types

    rt = HeadlessRuntime(
        settings_path=tmp_path / "hc.json",
        configs_dir=tmp_path / "configs",
        logs_dir=tmp_path / "logs",
    )

    # 1. shutdown_ok stops & joins task_executor BEFORE ok_inst.quit()
    events: list[str] = []
    stop_sig = threading.Event()
    exec_thread = threading.Thread(target=lambda: stop_sig.wait(timeout=2.0), daemon=True)
    exec_thread.start()

    class _FakeExec:
        current_task = None
        onetime_tasks: list[Any] = []
        exit_event = threading.Event()
        thread = exec_thread

        def pause(self):
            events.append("pause")

        def stop(self):
            events.append("exec_stop")
            stop_sig.set()

    fake_ok = types.SimpleNamespace(
        exit_event=threading.Event(),
        task_executor=_FakeExec(),
        quit=lambda: events.append(f"ok_quit(thread_alive={exec_thread.is_alive()})"),
    )
    rt._ok_instance = fake_ok
    rt.shutdown_ok()
    assert events == ["pause", "exec_stop", "ok_quit(thread_alive=False)"]
    assert rt._ok_instance is None

    # 2. _attach_log_buffer preserves a single tagged console StreamHandler on headless_cloud
    #    after OK() clears root logger handlers, and avoids duplicates when root has one.
    root_lg = logging.getLogger()
    hc_lg = logging.getLogger("headless_cloud")
    orig_root = list(root_lg.handlers)
    orig_hc = list(hc_lg.handlers)
    try:
        # Simulate OK() config_logger() wiping root handlers
        root_lg.handlers = []
        hc_lg.handlers = []
        rt._attach_log_buffer()
        tagged = [h for h in hc_lg.handlers if getattr(h, "_headless_cloud_console", False)]
        assert len(tagged) == 1
        assert isinstance(tagged[0], logging.StreamHandler)
        # Idempotent on repeat calls
        rt._attach_log_buffer()
        tagged_again = [h for h in hc_lg.handlers if getattr(h, "_headless_cloud_console", False)]
        assert len(tagged_again) == 1

        # When root already has a StreamHandler, remove tagged handler to avoid duplicate output
        root_lg.addHandler(logging.StreamHandler())
        rt._attach_log_buffer()
        tagged_after = [h for h in hc_lg.handlers if getattr(h, "_headless_cloud_console", False)]
        assert len(tagged_after) == 0
    finally:
        root_lg.handlers = orig_root
        hc_lg.handlers = orig_hc


def test_webrtc_color_aware_tap_bt709_fps_cap_fastpath_and_input_priority(monkeypatch):
    """Verify ok-nte 3db969a WebRTC hardening ported to ok-end-field:
    1. BT.709 limited-range I420 and NV12 decode accurately via parse_webrtc_message().
    2. _resolve_max_capture_fps honors default 12fps, OKEF_MAX_CAPTURE_FPS env, config, and 0=uncapped.
    3. _webrtc_frame() skips periodic _install_tap_async while socket+tap are live, and resets on
       STATUS_ENDED, socket drop, or WEBRTC_MAX_CONSECUTIVE_NO_FRAME consecutive no-frames.
    4. begin_input_action()/end_input_action() gate capture and reset _last_frame_ts=0.0,
       and EfBrowserInteraction._run_action() wraps input actions with them.
    """
    import asyncio
    import struct
    import numpy as np

    from plugins.headless_cloud.headless_browser import (
        CS_MATRIX_BT709,
        DEFAULT_MAX_CAPTURE_FPS,
        HeadlessBrowserCaptureMethod,
        WEBRTC_COLOR_AWARE_TAP_JS,
        WEBRTC_FORMAT_I420,
        WEBRTC_FORMAT_NV12,
        WEBRTC_HEADER_SIZE,
        WEBRTC_MAGIC,
        WEBRTC_MAX_CONSECUTIVE_NO_FRAME,
        WEBRTC_STATUS_ENDED,
        WEBRTC_STATUS_FRAME,
        WEBRTC_STATUS_NO_FRAME,
        _resolve_max_capture_fps,
        parse_webrtc_message,
    )

    # 1. Tap JS includes pooledBuf, 2s rect cache, WeakRef unwrap, and colorSpace header
    assert "pooledBuf" in WEBRTC_COLOR_AWARE_TAP_JS
    assert "cachedRectAt" in WEBRTC_COLOR_AWARE_TAP_JS
    assert "header[11] = encodeColorSpace" in WEBRTC_COLOR_AWARE_TAP_JS
    assert "raw.deref" in WEBRTC_COLOR_AWARE_TAP_JS

    # 2. BT.709 limited-range I420 & NV12 decode test: pure BT.709 green (R=0, G=255, B=0)
    #    Y_lim = round(16 + 219 * 0.7152) = 173
    #    Cb_lim = round(128 + 224 * (-0.7152 / 1.8556)) = 42
    #    Cr_lim = round(128 + 224 * (-0.7152 / 1.5748)) = 26
    w, h = 4, 4
    y_plane = np.full((h, w), 173, dtype=np.uint8)
    u_plane = np.full((h // 2, w // 2), 42, dtype=np.uint8)
    v_plane = np.full((h // 2, w // 2), 26, dtype=np.uint8)

    def _pack_msg(fmt: int, planes: list[bytes], offsets: list[int], strides: list[int], cs_flags: int) -> bytes:
        hdr = struct.pack(
            "<12I8f",
            WEBRTC_MAGIC,
            WEBRTC_STATUS_FRAME,
            w,
            h,
            fmt,
            offsets[0],
            strides[0],
            offsets[1],
            strides[1],
            offsets[2],
            strides[2],
            cs_flags,
            0.0,
            0.0,
            float(w),
            float(h),
            0.0,
            0.0,
            float(w),
            float(h),
        )
        assert len(hdr) == WEBRTC_HEADER_SIZE
        return hdr + b"".join(planes)

    i420_msg = _pack_msg(
        WEBRTC_FORMAT_I420,
        [y_plane.tobytes(), u_plane.tobytes(), v_plane.tobytes()],
        [0, w * h, w * h + (w * h) // 4],
        [w, w // 2, w // 2],
        CS_MATRIX_BT709,
    )
    st, bgr_i420, _, _, flags = parse_webrtc_message(i420_msg)
    assert st == WEBRTC_STATUS_FRAME and flags == CS_MATRIX_BT709
    assert bgr_i420.shape == (h, w, 3)
    # BGR for pure green should be ~(0, 255, 0)
    assert int(bgr_i420[0, 0, 0]) <= 3 and int(bgr_i420[0, 0, 1]) >= 252 and int(bgr_i420[0, 0, 2]) <= 3

    uv_interleaved = np.stack([u_plane, v_plane], axis=-1).tobytes()
    nv12_msg = _pack_msg(
        WEBRTC_FORMAT_NV12,
        [y_plane.tobytes(), uv_interleaved],
        [0, w * h, 0],
        [w, w, 0],
        CS_MATRIX_BT709,
    )
    st2, bgr_nv12, _, _, _ = parse_webrtc_message(nv12_msg)
    assert st2 == WEBRTC_STATUS_FRAME
    assert int(bgr_nv12[0, 0, 0]) <= 3 and int(bgr_nv12[0, 0, 1]) >= 252 and int(bgr_nv12[0, 0, 2]) <= 3

    # 3. FPS cap resolution
    monkeypatch.delenv("OKEF_MAX_CAPTURE_FPS", raising=False)
    assert _resolve_max_capture_fps({}) == DEFAULT_MAX_CAPTURE_FPS == 12.0
    monkeypatch.setenv("OKEF_MAX_CAPTURE_FPS", "20")
    assert _resolve_max_capture_fps({}) == 20.0
    assert _resolve_max_capture_fps({"max_capture_fps": 0}) == 0.0
    assert _resolve_max_capture_fps({"max_capture_fps": 120}) == 60.0

    # 4. _webrtc_frame fast-path & reset triggers
    cap = HeadlessBrowserCaptureMethod({"max_capture_fps": 0}, exit_event=None)
    try:
        cap.page = type("P", (), {"is_closed": lambda self: False})()
        install_calls = 0

        async def _fake_install(_webrtc=None):
            nonlocal install_calls
            install_calls += 1
            return "ok", (0.0, 0.0)

        cap._install_tap_async = _fake_install  # type: ignore[method-assign]

        no_frame_msg = struct.pack("<12I8f", WEBRTC_MAGIC, WEBRTC_STATUS_NO_FRAME, *([0] * 10), *([0.0] * 8))
        ended_msg = struct.pack("<12I8f", WEBRTC_MAGIC, WEBRTC_STATUS_ENDED, *([0] * 10), *([0.0] * 8))

        class _FakeReceiver:
            url = "ws://127.0.0.1:9999"

            def __init__(self):
                self.sock = object()
                self.next_msg: bytes | None = i420_msg
                self.disconnects = 0

            def request(self):
                return self.next_msg

            def disconnect(self):
                self.disconnects += 1
                self.sock = None

            def close(self):
                self.sock = None

        recv = _FakeReceiver()
        cap._webrtc = recv

        # First call installs tap; second call uses fast-path without re-installing tap
        f1 = cap._webrtc_frame()
        f2 = cap._webrtc_frame()
        assert f1 is not None and f2 is not None
        assert install_calls == 1
        assert cap._tap_installed is True

        # STATUS_ENDED resets tap state
        recv.next_msg = ended_msg
        assert cap._webrtc_frame() is None
        assert cap._tap_installed is False and cap._next_tap_check == 0.0 and recv.disconnects == 1

        # Re-establish tap, then 15 consecutive STATUS_NO_FRAME resets tap
        recv.sock = object()
        recv.next_msg = i420_msg
        assert cap._webrtc_frame() is not None
        assert install_calls == 2 and cap._tap_installed is True

        recv.next_msg = no_frame_msg
        for _ in range(WEBRTC_MAX_CONSECUTIVE_NO_FRAME):
            assert cap._webrtc_frame() is None
        assert cap._tap_installed is False and recv.disconnects == 2

        # Input priority gate & throttle invalidation
        cap._last_frame_ts = 12345.0
        cap.begin_input_action()
        assert not cap._input_idle_event.is_set()
        cap.end_input_action()
        assert cap._input_idle_event.is_set()
        assert cap._last_frame_ts == 0.0
    finally:
        cap.close()

    # 5. EfBrowserInteraction._run_action wraps capture begin/end_input_action
    calls: list[str] = []

    class _TrackedCap:
        width = 1920
        height = 1080
        page = type(
            "P",
            (),
            {"keyboard": type("K", (), {"press": staticmethod(lambda *a, **kw: asyncio.sleep(0))})()},
        )()

        def begin_input_action(self):
            calls.append("begin")

        def end_input_action(self):
            calls.append("end")

        def run_in_loop(self, coro):
            calls.append("run")
            return asyncio.run(coro)

    inter = EfBrowserInteraction(_TrackedCap())
    inter.send_key("esc")
    assert calls == ["begin", "run", "end"]


def test_tiny_chroma_grayscale_fallback_hook_and_uninstall():
    """Verify FeatureSet.find_one_feature tiny-icon grayscale fallback recovers 4:2:0
    chroma-degraded <=24px templates (like 17x13 fL.give_gift), skips large templates,
    strict thresholds, and color-mismatched icons, and cleanly restores FeatureSet on
    uninstall_hooks().
    """
    import cv2
    import numpy as np
    from ok.feature.FeatureSet import FeatureSet

    orig_fn = FeatureSet.find_one_feature

    # Build a 17x13 bright-yellow-on-dark-gray template (mimicking fL.give_gift)
    tpl = np.full((13, 17, 3), (45, 45, 45), dtype=np.uint8)
    cv2.line(tpl, (3, 7), (7, 10), (20, 220, 235), 2)
    cv2.line(tpl, (7, 10), (14, 3), (20, 220, 235), 2)

    # Embed in a 120x120 dark frame with realistic 4:2:0 chroma blur + spatial chroma offset:
    # luma (Y) stays intact while Cr/Cb are blurred/shifted so BGR drops < 0.80, grayscale
    # stays >= 0.85, and mean Lab (a, b) stays close to the yellow template.
    frame = np.full((120, 120, 3), (45, 45, 45), dtype=np.uint8)
    ycrcb = cv2.cvtColor(tpl, cv2.COLOR_BGR2YCrCb)
    ycrcb[:, :, 1] = np.roll(cv2.GaussianBlur(ycrcb[:, :, 1], (7, 7), 3.0), 5, axis=1)
    ycrcb[:, :, 2] = np.roll(cv2.GaussianBlur(ycrcb[:, :, 2], (7, 7), 3.0), 5, axis=1)
    patch = cv2.cvtColor(ycrcb, cv2.COLOR_YCrCb2BGR)
    frame[40:53, 50:67] = patch

    bgr_score = float(cv2.matchTemplate(frame[30:65, 40:80], tpl, cv2.TM_CCOEFF_NORMED).max())
    gray_score = float(
        cv2.matchTemplate(
            cv2.cvtColor(frame[30:65, 40:80], cv2.COLOR_BGR2GRAY),
            cv2.cvtColor(tpl, cv2.COLOR_BGR2GRAY),
            cv2.TM_CCOEFF_NORMED,
        ).max()
    )
    tpl_ab = cv2.cvtColor(tpl, cv2.COLOR_BGR2LAB)[:, :, 1:].astype(np.float32).mean(axis=(0, 1))
    patch_ab = cv2.cvtColor(patch, cv2.COLOR_BGR2LAB)[:, :, 1:].astype(np.float32).mean(axis=(0, 1))
    assert bgr_score < 0.80, f"Expected degraded BGR < 0.80, got {bgr_score}"
    assert gray_score >= 0.85, f"Expected preserved gray >= 0.85, got {gray_score}"
    assert float(np.linalg.norm(tpl_ab - patch_ab)) < 10.0

    fs = FeatureSet.__new__(FeatureSet)
    fs.width = 120
    fs.height = 120
    fs.default_threshold = 0.80
    fs.default_horizontal_variance = 0.02
    fs.default_vertical_variance = 0.02
    fs.feature_dict = {}
    fs.check_size = lambda _mat: None  # type: ignore[method-assign]
    fs._draw_boxes_enabled = lambda: False  # type: ignore[method-assign]

    # Without hook -> BGR match fails
    assert fs.find_one_feature(frame, "tiny_icon", template=tpl, threshold=0.80) == []

    cap_state = {"connected": True}
    fake_cap = type("C", (), {"connected": lambda self: cap_state["connected"]})()
    installed = install_hooks(capture_getter=lambda: fake_cap)
    try:
        assert installed["tiny_chroma_gray_fallback"] is True
        assert FeatureSet.find_one_feature is not orig_fn

        # 1. With connected capture -> tiny 17x13 icon matches via grayscale fallback!
        matches = fs.find_one_feature(frame, "tiny_icon", template=tpl, threshold=0.80)
        assert len(matches) == 1
        assert matches[0].x == 50 and matches[0].y == 40
        assert matches[0].confidence >= 0.81

        # 2. Disconnected capture -> fallback inactive
        cap_state["connected"] = False
        assert fs.find_one_feature(frame, "tiny_icon", template=tpl, threshold=0.80) == []
        cap_state["connected"] = True

        # 3. Strict threshold (> 0.85) -> fallback skipped
        assert fs.find_one_feature(frame, "tiny_icon", template=tpl, threshold=0.90) == []

        # 4. Large template (32x32 > 24px) -> fallback skipped
        big_tpl = cv2.resize(tpl, (32, 32), interpolation=cv2.INTER_NEAREST)
        big_ycrcb = cv2.cvtColor(big_tpl, cv2.COLOR_BGR2YCrCb)
        big_ycrcb[:, :, 1] = np.roll(cv2.GaussianBlur(big_ycrcb[:, :, 1], (9, 9), 4.0), 10, axis=1)
        big_ycrcb[:, :, 2] = np.roll(cv2.GaussianBlur(big_ycrcb[:, :, 2], (9, 9), 4.0), 10, axis=1)
        big_frame = np.full((120, 120, 3), (45, 45, 45), dtype=np.uint8)
        big_frame[40:72, 50:82] = cv2.cvtColor(big_ycrcb, cv2.COLOR_YCrCb2BGR)
        assert fs.find_one_feature(big_frame, "big_icon", template=big_tpl, threshold=0.80) == []
    finally:
        uninstall_hooks()

    assert FeatureSet.find_one_feature is orig_fn


def test_tiny_chroma_fallback_skips_masked_and_cached_mask_features():
    """Regression: fL.battle_lv (15x11) uses mask_function=make_hsv_isolator(WHITE, invert=True)
    which caches a 3-channel BGR mask on Feature.mask. Grayscale fallback MUST skip both direct
    mask_function calls and subsequent calls with cached feature.mask to avoid OpenCV
    matchTemplateMask assertion crashes (_mask.channels() == _templ.channels() || _mask.channels() == 1).
    """
    import cv2
    import numpy as np
    from ok.feature.Box import Box
    from ok.feature.Feature import Feature
    from ok.feature.FeatureSet import FeatureSet

    # Build a 15x11 template mimicking fL.battle_lv
    lv_tpl = np.full((11, 15, 3), (40, 40, 40), dtype=np.uint8)
    cv2.putText(lv_tpl, "LV", (1, 9), cv2.FONT_HERSHEY_SIMPLEX, 0.32, (245, 245, 245), 1)

    # Blank combat frame where battle_lv is absent (BGR returns [])
    frame = np.full((120, 120, 3), (30, 35, 42), dtype=np.uint8)

    def _hsv_3ch_mask(img):
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        m = cv2.inRange(hsv, np.array((0, 0, 180), np.uint8), np.array((180, 50, 255), np.uint8))
        return cv2.cvtColor(cv2.bitwise_not(m), cv2.COLOR_GRAY2BGR)

    feat = Feature(lv_tpl, x=20, y=50)
    fs = FeatureSet.__new__(FeatureSet)
    fs.width = 120
    fs.height = 120
    fs.default_threshold = 0.80
    fs.default_horizontal_variance = 0.02
    fs.default_vertical_variance = 0.02
    fs.feature_dict = {"battle_lv": feat}
    fs.ensure_feature = lambda _name: None  # type: ignore[method-assign]
    fs.check_size = lambda _mat: None  # type: ignore[method-assign]
    fs._draw_boxes_enabled = lambda: False  # type: ignore[method-assign]

    fake_cap = type("C", (), {"connected": lambda self: True})()
    install_hooks(capture_getter=lambda: fake_cap)
    try:
        search_box = Box(0, 30, 120, 60, name="lv_box")
        # 1. Direct mask_function call -> populates 3-channel feat.mask, must NOT crash on grayscale retry
        res1 = fs.find_one_feature(
            frame,
            "battle_lv",
            threshold=0.70,
            box=search_box,
            mask_function=_hsv_3ch_mask,
            limit=1,
        )
        assert res1 == []
        assert feat.mask is not None and feat.mask.ndim == 3 and feat.mask.shape[2] == 3

        # 2. Subsequent call with mask_function=None -> cached 3-channel feat.mask still present,
        #    must STILL skip grayscale fallback and NOT crash!
        res2 = fs.find_one_feature(
            frame,
            "battle_lv",
            threshold=0.70,
            box=search_box,
            mask_function=None,
            limit=1,
        )
        assert res2 == []
    finally:
        uninstall_hooks()


def test_tiny_chroma_fallback_rejects_color_mismatched_false_positive():
    """Regression: color-distinguished tiny icons like 16x22 yellow fL.battle_space_ok can score
    >0.90 in grayscale against a same-silhouette neutral/orange battle-start emblem while failing
    BGR (<0.80). The Lab (a, b) chroma consistency guard must reject such false positives.
    """
    import cv2
    import numpy as np
    from ok.feature.FeatureSet import FeatureSet

    # Yellow 16x22 badge (mimicking fL.battle_space_ok: mean_BGR ~ [126, 206, 227])
    yellow_tpl = np.full((22, 16, 3), (45, 45, 45), dtype=np.uint8)
    cv2.rectangle(yellow_tpl, (3, 3), (12, 18), (20, 215, 240), -1)
    cv2.line(yellow_tpl, (4, 5), (11, 16), (25, 25, 25), 2)

    # Same-luminance neutral/blue-gray emblem (identical shape in grayscale, different Lab chroma)
    frame = np.full((120, 120, 3), (45, 45, 45), dtype=np.uint8)
    wrong_color = yellow_tpl.copy()
    fg = yellow_tpl[:, :, 1] > 150
    wrong_color[fg] = (210, 195, 180)  # neutral/cool white with similar luminance (~196)
    frame[40:62, 50:66] = wrong_color

    bgr_score = float(cv2.matchTemplate(frame[30:72, 40:76], yellow_tpl, cv2.TM_CCOEFF_NORMED).max())
    gray_score = float(
        cv2.matchTemplate(
            cv2.cvtColor(frame[30:72, 40:76], cv2.COLOR_BGR2GRAY),
            cv2.cvtColor(yellow_tpl, cv2.COLOR_BGR2GRAY),
            cv2.TM_CCOEFF_NORMED,
        ).max()
    )
    assert bgr_score < 0.80, f"Expected BGR rejection (<0.80), got {bgr_score}"
    assert gray_score >= 0.90, f"Expected high grayscale similarity (>=0.90), got {gray_score}"

    fs = FeatureSet.__new__(FeatureSet)
    fs.width = 120
    fs.height = 120
    fs.default_threshold = 0.80
    fs.default_horizontal_variance = 0.02
    fs.default_vertical_variance = 0.02
    fs.feature_dict = {}
    fs.check_size = lambda _mat: None  # type: ignore[method-assign]
    fs._draw_boxes_enabled = lambda: False  # type: ignore[method-assign]

    fake_cap = type("C", (), {"connected": lambda self: True})()
    install_hooks(capture_getter=lambda: fake_cap)
    try:
        # Must reject color-mismatched false positive despite high grayscale score
        assert fs.find_one_feature(frame, "battle_space_ok", template=yellow_tpl, threshold=0.80) == []
    finally:
        uninstall_hooks()


def test_p1_map_filter_clear_ocr_fallback_hook_and_uninstall():
    """Verify P1 hook falls back to OCR '清空选中' when to_max_produce_num misses in map filter box."""
    from ok.feature.Box import Box
    from src.core.base_mixin.runtime_mixin import RuntimeMixin
    from src.data.FeatureList import FeatureList as fL

    orig_fn = RuntimeMixin.wait_click_feature
    fake_cap = type("C", (), {"connected": lambda self: True})()
    installed = install_hooks(capture_getter=lambda: fake_cap)
    assert installed.get("map_filter_clear_ocr_fallback") is True

    try:
        ocr_calls: list[dict[str, Any]] = []

        class _FakeTask(RuntimeMixin):
            def __init__(self):
                self.width = 1920
                self.height = 1080

            def box_of_screen(self, x1, y1, x2, y2):
                return Box(int(x1 * self.width), int(y1 * self.height), int((x2 - x1) * self.width), int((y2 - y1) * self.height))

            def wait_until(self, cond, *args, **kwargs):
                return None

            def wait_click_ocr(self, **kwargs):
                ocr_calls.append(kwargs)
                return Box(80, 980, 120, 32, name="清空选中")

        task = _FakeTask()
        # 1) Map filter clear box -> triggers OCR '清空选中' fallback
        res = task.wait_click_feature(
            feature=fL.to_max_produce_num,
            box=task.box_of_screen(0.117, 0.902, 0.141, 0.941),
            time_out=10,
            raise_if_not_found=False,
        )
        assert res is not None and res.name == "清空选中"
        assert len(ocr_calls) == 1
        assert ocr_calls[0]["match"].pattern == "清空选中"

        # 2) Non-map-filter box (e.g. challenge button bottom-right) -> does NOT trigger OCR fallback
        res_other = task.wait_click_feature(
            feature=fL.to_max_produce_num,
            box=task.box_of_screen(0.934, 0.881, 0.977, 0.965),
            time_out=0.05,
            raise_if_not_found=False,
        )
        assert not res_other
        assert len(ocr_calls) == 1
    finally:
        uninstall_hooks()

    assert RuntimeMixin.wait_click_feature is orig_fn


def test_p2_battle_reward_f_fallback_hook_and_uninstall():
    """Verify P2 hook sends 'f' key fallback if click_with_alt on '领取奖励' doesn't open claim page."""
    from ok.feature.Box import Box
    from src.core.base_mixin.runtime_mixin import RuntimeMixin

    orig_fn = RuntimeMixin.click_with_alt
    fake_cap = type("C", (), {"connected": lambda self: True})()
    installed = install_hooks(capture_getter=lambda: fake_cap)
    assert installed.get("battle_reward_f_fallback") is True

    try:
        class _FakeBattleTask(RuntimeMixin):
            def __init__(self, *, claim_opened: bool = False, extra_mode: bool = False):
                self.claim_opened = claim_opened
                self.battle_ctx = type("Ctx", (), {"is_extra_mode": extra_mode})()
                self.keys_pressed: list[str] = []

            def send_key_down(self, key):
                pass

            def send_key_up(self, key):
                pass

            def sleep(self, sec):
                pass

            def click(self, *args, **kwargs):
                pass

            def find_one(self, feature=None, **kwargs):
                return Box(1, 1, 10, 10) if self.claim_opened else None

            def press_key(self, key):
                self.keys_pressed.append(key)

        # Claim page did NOT open -> sends 'f'
        t_miss = _FakeBattleTask(claim_opened=False, extra_mode=False)
        t_miss.click_with_alt(Box(1300, 700, 120, 40, name="领取奖励"))
        assert t_miss.keys_pressed == ["f"]

        # Claim page already opened -> skips 'f'
        t_ok = _FakeBattleTask(claim_opened=True, extra_mode=False)
        t_ok.click_with_alt(Box(1300, 700, 120, 40, name="领取奖励"))
        assert t_ok.keys_pressed == []

        # Extra mode (abandon reward) -> skips 'f'
        t_extra = _FakeBattleTask(claim_opened=False, extra_mode=True)
        t_extra.click_with_alt(Box(1300, 700, 120, 40, name="放弃奖励"))
        assert t_extra.keys_pressed == []
    finally:
        uninstall_hooks()

    assert RuntimeMixin.click_with_alt is orig_fn


def test_p2_start_touch_challenge_f_retry_hook_and_uninstall():
    """Verify P2 hook verifies & retries 'f' up to 3x when '触碰' remains visible after start_touch_challenge."""
    from ok.feature.Box import Box
    from src.tasks.mixin.battle_mixin import BattleMixin

    orig_fn = BattleMixin.start_touch_challenge
    fake_cap = type("C", (), {"connected": lambda self: True})()
    installed = install_hooks(capture_getter=lambda: fake_cap)
    assert installed.get("touch_challenge_f_retry") is True

    try:
        class _FakeTouchTask(BattleMixin):
            def __init__(self, combat_after_f_count: int):
                self.combat_after_f_count = combat_after_f_count
                self.pressed: list[str] = []
                self.box = type("B", (), {"bottom_right": Box(960, 540, 960, 540)})()
                self.lang = type(
                    "L",
                    (),
                    {"daily_battle_mixin": type("D", (), {"k_4cc61900": "触碰"})()},
                )()

            def strafe_search(self, check_func, **kwargs):
                return [Box(1100, 700, 50, 30, name="触碰")]

            def in_combat(self):
                return len(self.pressed) >= self.combat_after_f_count

            def wait_ocr(self, **kwargs):
                if self.in_combat():
                    return []
                return [Box(1100, 700, 50, 30, name="触碰")]

            def press_key(self, key):
                self.pressed.append(key)

            def sleep(self, sec):
                pass

            def log_info(self, msg):
                pass

        # Combat starts after 3rd 'f' (1 original + 2 hook retries) -> stops early
        t1 = _FakeTouchTask(combat_after_f_count=3)
        assert t1.start_touch_challenge() is True
        assert t1.pressed == ["f", "f", "f"]

        # Never enters combat -> capped at 1 original + 3 retries = 4 total
        t2 = _FakeTouchTask(combat_after_f_count=99)
        assert t2.start_touch_challenge() is True
        assert t2.pressed == ["f", "f", "f", "f"]
    finally:
        uninstall_hooks()

    assert BattleMixin.start_touch_challenge is orig_fn


def test_p2_liaison_strafe_search_timeout_bump_hook_and_uninstall():
    """Verify P2 hook bumps LiaisonMixin walk-to-operator strafe_search timeout from 5s -> 14s."""
    from src.tasks.mixin.liaison_mixin import LiaisonMixin
    from src.tasks.mixin.search_mixin import SearchMixin

    orig_fn = SearchMixin.strafe_search
    observed_timeouts: list[float] = []

    def _spy_orig(self_task, check_func, passes=3, duration=0.2, keys=("w", "a", "s", "d"), time_out=-1, reset_position=False):
        observed_timeouts.append(float(time_out))
        return None

    SearchMixin.strafe_search = _spy_orig  # type: ignore[method-assign]
    fake_cap = type("C", (), {"connected": lambda self: True})()
    try:
        installed = install_hooks(capture_getter=lambda: fake_cap)
        assert installed.get("liaison_strafe_timeout_bump") is True

        class _FakeLiaison(LiaisonMixin, SearchMixin):
            def __init__(self):
                pass

        class _FakeOther(SearchMixin):
            def __init__(self):
                pass

        _FakeLiaison().strafe_search(lambda: None, duration=0.5, keys=("w",), passes=None, time_out=5)
        _FakeOther().strafe_search(lambda: None, duration=0.5, keys=("w",), passes=None, time_out=5)
        assert observed_timeouts == [14.0, 5.0]
    finally:
        uninstall_hooks()
        assert SearchMixin.strafe_search is _spy_orig
        SearchMixin.strafe_search = orig_fn  # type: ignore[method-assign]


def _make_synthetic_hovered_reward_modal_frame(width: int = 1920, height: int = 1080):
    """Build a synthetic 1080p frame matching the dark-backdrop + hovered bottom checkmark layout."""
    import numpy as np

    frame = np.full((height, width, 3), (28, 28, 28), dtype=np.uint8)
    # Hovered gray circle + bright white checkmark around (960, 947)
    cy, cx = int(height * 0.8768), int(width * 0.5005)
    frame[cy - 22 : cy + 22, cx - 22 : cx + 22] = (145, 145, 145)
    frame[cy - 8 : cy + 8, cx - 10 : cx + 10] = (250, 250, 250)
    return frame


def test_p0_reward_modal_pixel_prefilter():
    """Verify fast pixel pre-filter accepts hovered reward modal and rejects busy/blank frames."""
    import numpy as np
    from plugins.headless_cloud.hooks import _frame_looks_like_reward_modal

    modal_frame = _make_synthetic_hovered_reward_modal_frame()
    assert _frame_looks_like_reward_modal(modal_frame) is True

    # Pure dark loading screen without checkmark -> False
    blank_dark = np.full((1080, 1920, 3), (25, 25, 25), dtype=np.uint8)
    assert _frame_looks_like_reward_modal(blank_dark) is False

    # Bright / high-variance gameplay or shop backdrop -> False
    rng = np.random.default_rng(42)
    noisy_scene = rng.integers(0, 255, size=(1080, 1920, 3), dtype=np.uint8)
    assert _frame_looks_like_reward_modal(noisy_scene) is False


def test_p0_wait_pop_up_parks_cursor_retries_and_handles_hovered_modal():
    """Verify Hook #13 parks cursor off reward_ok, retries swallowed clicks, and catches hovered modals."""
    from ok.feature.Box import Box
    from src.core.base_mixin.game_flow_mixin import GameFlowMixin

    orig_fn = GameFlowMixin.wait_pop_up
    fake_cap = type("C", (), {"connected": lambda self: True})()
    installed = install_hooks(capture_getter=lambda: fake_cap)
    assert installed.get("reward_popup_dismiss_guard") is True

    try:
        modal_frame = _make_synthetic_hovered_reward_modal_frame()
        world_frame = modal_frame.copy()
        world_frame[:, :] = 120

        class _FakePopupTask(GameFlowMixin):
            def __init__(self, *, dismiss_on_click: int, start_hovered: bool = False):
                self.width = 1920
                self.height = 1080
                self.dismiss_on_click = dismiss_on_click
                self.start_hovered = start_hovered
                self.clicks: list[Any] = []
                self.moves: list[tuple[float, float]] = []
                self.sleeps: list[float] = []
                self.events: list[str] = []
                self.clock = 0.0
                self.frame = modal_frame
                self.box = type("B", (), {"bottom": Box(0, 540, 1920, 540)})()
                self.lang = type("L", (), {"game_flow_mixin": type("G", (), {"k_8b2ca27a": "点击空白处继续"})()})()

            def active_time(self):
                return self.clock

            def sleep(self, sec):
                self.sleeps.append(float(sec))
                self.events.append("sleep")
                self.clock += float(sec)

            def next_frame(self):
                if len(self.clicks) >= self.dismiss_on_click:
                    self.frame = world_frame
                return self.frame

            def box_of_screen(self, x1, y1, x2, y2):
                return Box(int(x1 * self.width), int(y1 * self.height), int((x2 - x1) * self.width), int((y2 - y1) * self.height))

            def find_one(self, feature=None, **kwargs):
                if self.start_hovered or len(self.clicks) >= self.dismiss_on_click:
                    return None
                return Box(945, 930, 31, 34, name="reward_ok")

            def ocr(self, box=None, match=None, **kwargs):
                if len(self.clicks) >= self.dismiss_on_click:
                    return []
                return [Box(860, 130, 200, 40, name="获得奖励")]

            def wait_ocr(self, **kwargs):
                return []

            def click(self, target, after_sleep=0, **kwargs):
                self.clicks.append(("box", getattr(target, "name", target)))
                self.events.append("click")

            def click_relative(self, x, y, after_sleep=0, **kwargs):
                self.clicks.append(("rel", round(x, 4), round(y, 4)))
                self.events.append("click")

            def move_relative(self, x, y):
                self.moves.append((round(x, 4), round(y, 4)))
                self.events.append("move")

        # 1) Normal reward_ok swallowed on 1st click (fade-in), closes on 2nd click;
        #    MUST sleep for async click release BEFORE moving cursor away!
        t1 = _FakePopupTask(dismiss_on_click=2, start_hovered=False)
        assert t1.wait_pop_up(time_out=10, after_sleep=0) is True
        assert len(t1.clicks) == 2
        assert t1.moves == [(0.02, 0.5), (0.02, 0.5)]
        # Every click must be followed by a release sleep before move_relative
        click_idx = [i for i, e in enumerate(t1.events) if e == "click"]
        for ci in click_idx:
            assert t1.events[ci + 1] == "sleep" and t1.events[ci + 2] == "move"

        # 2) Already-hovered reward modal (fL.reward_ok misses, OCR confirms "获得奖励") -> closes on 1st click
        t2 = _FakePopupTask(dismiss_on_click=1, start_hovered=True)
        assert t2.wait_pop_up(time_out=10, after_sleep=1.0) is True
        assert t2.clicks == [("rel", 0.5005, 0.8768)]
        assert t2.moves == [(0.02, 0.5)]
        # Total sleep should respect caller's after_sleep=1.0 without over-sleeping
        assert abs(sum(t2.sleeps) - 1.0) < 1e-6
    finally:
        uninstall_hooks()

    assert GameFlowMixin.wait_pop_up is orig_fn


def test_p0_is_main_hovered_reward_modal_recovery_and_no_double_click():
    """Verify Hook #14 recovers from hovered '获得奖励' modals in is_main() without double-clicking."""
    import plugins.headless_cloud.hooks as hooks_mod
    from ok.feature.Box import Box
    from src.core.base_mixin.game_flow_mixin import GameFlowMixin

    orig_fn = GameFlowMixin.is_main
    fake_clock = {"t": 100.0}
    orig_monotonic = hooks_mod.time.monotonic

    def _spy_orig_is_main(self_task, esc=False):
        return bool(getattr(self_task, "_in_world_flag", False))

    GameFlowMixin.is_main = _spy_orig_is_main  # type: ignore[method-assign]
    hooks_mod.time.monotonic = lambda: fake_clock["t"]  # type: ignore[assignment]
    fake_cap = type("C", (), {"connected": lambda self: True})()
    try:
        installed = install_hooks(capture_getter=lambda: fake_cap)
        assert installed.get("is_main_hovered_reward_modal_guard") is True

        modal_frame = _make_synthetic_hovered_reward_modal_frame()
        normal_frame = modal_frame.copy()
        normal_frame[:, :] = 120

        class _FakeMainTask(GameFlowMixin):
            def __init__(self):
                self.width = 1920
                self.height = 1080
                self.once_sleep_time = 2.0
                self._next_main_recovery_time = 0.0
                self._in_world_flag = False
                self.frame = modal_frame
                self.clicks: list[tuple[float, float]] = []
                self.moves: list[tuple[float, float]] = []
                self.ocr_calls = 0

            def active_time(self):
                return fake_clock["t"]

            def sleep(self, sec):
                fake_clock["t"] += float(sec)

            def box_of_screen(self, x1, y1, x2, y2):
                return Box(int(x1 * self.width), int(y1 * self.height), int((x2 - x1) * self.width), int((y2 - y1) * self.height))

            def ocr(self, box=None, match=None, **kwargs):
                self.ocr_calls += 1
                return [Box(860, 130, 200, 40, name="获得奖励")]

            def click_relative(self, x, y, after_sleep=0, **kwargs):
                self.clicks.append((round(x, 4), round(y, 4)))
                self.frame = normal_frame

            def move_relative(self, x, y):
                self.moves.append((round(x, 4), round(y, 4)))

        # Case 1: Persistent hovered modal -> Frame 1 parks cursor only (no double-click);
        # after >=0.8s persistence, OCR confirms & clicks checkmark + parks cursor away.
        task = _FakeMainTask()
        assert task.is_main(esc=True) is False
        assert task.clicks == []
        assert task.moves == [(0.02, 0.5)]
        assert task.ocr_calls == 0

        fake_clock["t"] += 0.9
        assert task.is_main(esc=True) is False
        assert task.clicks == [(0.5005, 0.8768)]
        assert task.moves == [(0.02, 0.5), (0.02, 0.5)]
        assert task.ocr_calls == 1
        assert task._next_main_recovery_time > 100.9

        # Case 2: Transient popup that disappears right after Frame 1 -> NEVER double-clicked!
        task2 = _FakeMainTask()
        assert task2.is_main(esc=True) is False
        assert task2.clicks == []
        task2.frame = normal_frame
        fake_clock["t"] += 1.0
        assert task2.is_main(esc=True) is False
        assert task2.clicks == []
        assert task2.ocr_calls == 0

        # Case 3: esc=False observe phase -> never clicks or runs OCR
        task3 = _FakeMainTask()
        assert task3.is_main(esc=False) is False
        fake_clock["t"] += 2.0
        assert task3.is_main(esc=False) is False
        assert task3.clicks == []
        assert task3.ocr_calls == 0
    finally:
        hooks_mod.time.monotonic = orig_monotonic  # type: ignore[assignment]
        uninstall_hooks()
        assert GameFlowMixin.is_main is _spy_orig_is_main
        GameFlowMixin.is_main = orig_fn  # type: ignore[method-assign]


def test_p1_war_echo_result_ocr_fallback_and_is_main_battle_settlement():
    """Verify Hook #15 exits WarEchoes victory screen via OCR and Hook #14 recovers if stuck in is_main."""
    import numpy as np
    import plugins.headless_cloud.hooks as hooks_mod
    from ok.feature.Box import Box
    from src.core.base_mixin.game_flow_mixin import GameFlowMixin
    from src.tasks.onetime.WarEchoTask import WarEchoTask

    orig_war_echo = WarEchoTask._handle_challenge_result
    orig_is_main = GameFlowMixin.is_main
    fake_clock = {"t": 500.0}
    orig_monotonic = hooks_mod.time.monotonic

    def _spy_is_main(self_task, esc=False):
        return False

    GameFlowMixin.is_main = _spy_is_main  # type: ignore[method-assign]
    hooks_mod.time.monotonic = lambda: fake_clock["t"]  # type: ignore[assignment]
    fake_cap = type("C", (), {"connected": lambda self: True})()
    try:
        installed = install_hooks(capture_getter=lambda: fake_cap)
        assert installed.get("war_echo_result_ocr_fallback") is True

        # 1) WarEchoTask._handle_challenge_result: select_confirm misses, OCR matches 再次挑战+完成 -> clicks 完成
        class _FakeWarEcho(WarEchoTask):
            width = 1920
            height = 1080

            def __init__(self):
                self.clicked_points: list[tuple[float, float]] = []
                self.on_victory = True

            def box_of_screen(self, x1, y1, x2, y2):
                return Box(int(x1 * self.width), int(y1 * self.height), int((x2 - x1) * self.width), int((y2 - y1) * self.height))

            def wait_feature(self, *args, **kwargs):
                return None  # simulate select_confirm template miss (0.45 NCC on cloud H.264)

            def ocr(self, box=None, **kwargs):
                if not self.on_victory:
                    return []
                return [Box(1400, 950, 120, 40, name="再次挑战"), Box(1700, 950, 100, 40, name="完成")]

            def click_relative(self, x, y, **kwargs):
                self.clicked_points.append((round(x, 3), round(y, 3)))
                self.on_victory = False

            def _stage_page(self):
                return None if self.on_victory else "detail"

            def wait_until(self, cond, **kwargs):
                return cond()

        we = _FakeWarEcho()
        assert we._handle_challenge_result(1) == "detail"
        assert we.clicked_points == [(0.906, 0.898)]

        # 2) GameFlowMixin.is_main(esc=True): stuck >=2s on 再次挑战+完成 -> clicks 完成
        busy_frame = np.full((1080, 1920, 3), 120, dtype=np.uint8)

        class _FakeStuckVictory(GameFlowMixin):
            def __init__(self):
                self.width = 1920
                self.height = 1080
                self.once_sleep_time = 2.0
                self._next_main_recovery_time = 0.0
                self.frame = busy_frame
                self.clicks: list[tuple[float, float]] = []
                self.moves: list[tuple[float, float]] = []

            def active_time(self):
                return fake_clock["t"]

            def sleep(self, sec):
                fake_clock["t"] += float(sec)

            def box_of_screen(self, x1, y1, x2, y2):
                return Box(int(x1 * self.width), int(y1 * self.height), int((x2 - x1) * self.width), int((y2 - y1) * self.height))

            def ocr(self, box=None, **kwargs):
                return [Box(1400, 950, 120, 40, name="再次挑战"), Box(1700, 950, 100, 40, name="完成")]

            def click_relative(self, x, y, **kwargs):
                self.clicks.append((round(x, 3), round(y, 3)))

            def move_relative(self, x, y):
                self.moves.append((round(x, 2), round(y, 2)))

        sv = _FakeStuckVictory()
        assert sv.is_main(esc=True) is False
        assert sv.clicks == []  # first frame only records timestamp
        fake_clock["t"] += 2.2
        assert sv.is_main(esc=True) is False
        assert sv.clicks == [(0.906, 0.898)]
        assert sv.moves == [(0.02, 0.5)]
    finally:
        hooks_mod.time.monotonic = orig_monotonic  # type: ignore[assignment]
        uninstall_hooks()
        assert WarEchoTask._handle_challenge_result is orig_war_echo
        assert GameFlowMixin.is_main is _spy_is_main
        GameFlowMixin.is_main = orig_is_main  # type: ignore[method-assign]


def test_p1_map_filter_clear_retries_when_pills_stay_checked():
    """Verify Hook #9 re-clicks '清空选中' if the filter panel pills stay checked/bright after 1st click."""
    import numpy as np
    from ok.feature.Box import Box
    from src.core.base_mixin.runtime_mixin import RuntimeMixin
    from src.data.FeatureList import FeatureList as fL

    fake_cap = type("C", (), {"connected": lambda self: True})()
    install_hooks(capture_getter=lambda: fake_cap)
    try:
        checked_frame = np.full((1080, 1920, 3), 200, dtype=np.uint8)
        cleared_frame = np.full((1080, 1920, 3), 35, dtype=np.uint8)

        class _FakeFilterTask(RuntimeMixin):
            def __init__(self):
                self.width = 1920
                self.height = 1080
                self.frame = checked_frame
                self.retry_clicks = 0

            def box_of_screen(self, x1, y1, x2, y2):
                return Box(int(x1 * self.width), int(y1 * self.height), int((x2 - x1) * self.width), int((y2 - y1) * self.height))

            def wait_until(self, cond, *args, **kwargs):
                return None

            def wait_click_ocr(self, **kwargs):
                return Box(100, 970, 120, 40, name="清空选中")

            def sleep(self, sec):
                pass

            def next_frame(self):
                return self.frame

            def click(self, target, **kwargs):
                self.retry_clicks += 1
                self.frame = cleared_frame

        t = _FakeFilterTask()
        res = t.wait_click_feature(
            feature=fL.to_max_produce_num,
            box=t.box_of_screen(0.117, 0.902, 0.141, 0.941),
            time_out=10,
            raise_if_not_found=False,
        )
        assert res is not None and res.name == "清空选中"
        assert t.retry_clicks == 1
    finally:
        uninstall_hooks()


def test_p1_demo_enter_page_f_fallback_and_activity_banner_dismiss():
    """Verify Hook #16 sends 'f' if enter_demo remains visible, and Hook #17 sends ESC for F7 banner."""
    from ok.feature.Box import Box
    from src.data.FeatureList import FeatureList as fL
    from src.tasks.onetime.ActivityBattleTask import ActivityBattleTask
    from src.tasks.onetime.DemoBattleTask import DemoBattleTask

    orig_enter_page = DemoBattleTask.enter_page
    orig_select_activity = ActivityBattleTask._select_activity
    fake_cap = type("C", (), {"connected": lambda self: True})()

    installed = install_hooks(capture_getter=lambda: fake_cap)
    try:
        assert installed["demo_enter_page_f_fallback"] is True
        assert installed["activity_center_banner_dismiss"] is True

        # 1. DemoBattleTask.enter_page: Alt+click leaves enter_demo visible -> Hook #16 presses 'f'
        class _FakeDemo(DemoBattleTask):
            width = 1920
            height = 1080

            def __init__(self):
                self.still_visible = True
                self.keys = []

            def box_of_screen(self, x1, y1, x2, y2):
                return Box(int(x1 * self.width), int(y1 * self.height), int((x2 - x1) * self.width), int((y2 - y1) * self.height))

            def wait_click_feature(self, **kwargs):
                return True

            def wait_ui_stable(self, **kwargs):
                return True

            def next_frame(self):
                return None

            def find_one(self, feature=None, box=None, **kwargs):
                if feature == fL.enter_demo and self.still_visible:
                    return Box(1260, 680, 40, 30, name="enter_demo")
                return None

            def press_key(self, key):
                self.keys.append(key)
                if key == "f":
                    self.still_visible = False

            def sleep(self, sec):
                pass

        demo = _FakeDemo()
        assert demo.enter_page() is True
        assert demo.keys == ["f"]

        # 2. ActivityBattleTask._select_activity: F7 opens announcement banner -> Hook #17 sends ESC & retries OCR
        class _FakeAct(ActivityBattleTask):
            def __init__(self):
                self.keys = []
                self.banner_open = True
                self.box = type("B", (), {"left": Box(0, 0, 500, 1080)})()

            def press_key(self, key):
                self.keys.append(key)
                if key == "esc":
                    self.banner_open = False

            def sleep(self, sec):
                pass

            def next_frame(self):
                return None

            def is_main(self, esc=False):
                return False

            def wait_click_ocr(self, match=None, box=None, time_out=5):
                if self.banner_open:
                    return None
                return Box(100, 400, 120, 40, name="战争回响")

        act = _FakeAct()
        res = act._select_activity("战争回响")
        assert res is not None and res.name == "战争回响"
        assert act.keys == ["f7", "esc"]
    finally:
        uninstall_hooks()
        assert DemoBattleTask.enter_page is orig_enter_page
        assert ActivityBattleTask._select_activity is orig_select_activity


def test_welink_dispatch_ignores_incomplete_sdk_msg_and_polls():
    """dispatch_and_wait must not return empty gs_url config from placeholder sdk_msg; falls back to poll."""
    from plugins.headless_cloud.native_stream import (
        HypergryphCloudHttpClient,
        _has_welink_endpoint,
    )

    assert _has_welink_endpoint({"ws_url": "wss://x/ws-proxy", "gs_url": "", "gs_ip": "", "webrtc_port": 0}) is False
    assert _has_welink_endpoint({"gs_url": "ws://1.2.3.4:22272"}) is True
    assert _has_welink_endpoint({"gs_url": "", "gs_ip": '[{"type":"CTCC","lineIp":"1.2.3.4"}]', "webrtc_port": 22272}) is True

    client = HypergryphCloudHttpClient(sessions_dir="/tmp/nonexistent_okef_test_sessions")
    client.tenant_info = {"tenant_key": "tk", "host_url": "https://isp.example"}
    poll_calls = []

    client.dispatch_session = lambda **kw: {  # type: ignore[method-assign]
        "ok": True,
        "data": {
            "session_id": "sess-123",
            "status": 1,
            "sdk_msg": "{}",  # placeholder without gsIp/gsUrl
        },
    }

    def _fake_poll(sid):
        poll_calls.append(sid)
        return {
            "ok": True,
            "data": {
                "session_id": sid,
                "status": 2,
                "sdk_msg": '{"gsIp":"27.128.219.186","gsPort":22272,"gsVer":"5.17.0"}',
            },
        }

    client.poll_session = _fake_poll  # type: ignore[method-assign]
    cfg = client.dispatch_and_wait(node_id="node-1", timeout=10.0, poll_interval=0.01)
    assert poll_calls == ["sess-123"]
    assert cfg["gs_url"] == "ws://27.128.219.186:22272"


def test_p1_space_get_claim_f_fallback_and_craft_unlock_modal_guards():
    """Verify:
    1. Hook #10 triggers 'f' fallback when click_with_alt is called with int coords and name='space_get_claim'.
    2. Hook #14 dismisses blocking '已解锁获得以下装备制造模板' + '确认' modal when stuck in is_main(esc=True) >= 2s.
    3. Hook #18 recovers CraftWeaponTask.make_weapon() when unlock modal blocks select_confirm.
    """
    import numpy as np
    from ok.feature.Box import Box
    import plugins.headless_cloud.hooks as hooks_mod
    from src.core.base_mixin.game_flow_mixin import GameFlowMixin
    from src.core.base_mixin.runtime_mixin import RuntimeMixin
    from src.data.FeatureList import FeatureList as fL
    from src.tasks.onetime.CraftWeaponTask import CraftWeaponTask

    orig_click_with_alt = RuntimeMixin.click_with_alt
    orig_is_main = GameFlowMixin.is_main
    orig_make_weapon = CraftWeaponTask.make_weapon
    orig_monotonic = hooks_mod.time.monotonic

    fake_clock = {"t": 500.0}
    hooks_mod.time.monotonic = lambda: fake_clock["t"]  # type: ignore[assignment]

    def _spy_click_with_alt(self_task, x=-1, y=-1, *args, **kwargs):
        self_task.alt_calls.append((x, y, kwargs.get("name")))
        return None

    def _spy_is_main(self_task, esc=False):
        return False

    RuntimeMixin.click_with_alt = _spy_click_with_alt  # type: ignore[method-assign]
    GameFlowMixin.is_main = _spy_is_main  # type: ignore[method-assign]
    fake_cap = type("C", (), {"connected": lambda self: True})()

    try:
        installed = install_hooks(capture_getter=lambda: fake_cap)
        assert installed["battle_reward_f_fallback"] is True
        assert installed["is_main_hovered_reward_modal_guard"] is True
        assert installed["craft_weapon_unlock_modal_guard"] is True

        # 1. Hook #10: wait_click_feature(..., alt=True) passes integer x,y + name="space_get_claim"
        class _FakeSpaceClaimTask(RuntimeMixin):
            def __init__(self):
                self.alt_calls = []
                self.keys = []

            def sleep(self, sec):
                pass

            def find_one(self, feature=None, **kwargs):
                return None  # get_claim_page did not open

            def press_key(self, key):
                self.keys.append(key)

        sc = _FakeSpaceClaimTask()
        sc.click_with_alt(1283, 725, name="space_get_claim")
        assert sc.alt_calls == [(1283, 725, "space_get_claim")]
        assert sc.keys == ["f"]

        # 2. Hook #14: is_main(esc=True) detects unlock modal after >=2s and clicks '确认'
        confirm_box = Box(860, 740, 200, 56, name="确认")

        class _FakeUnlockIsMain(GameFlowMixin):
            width = 1920
            height = 1080
            once_sleep_time = 2.0

            def __init__(self):
                self._frame = np.full((1080, 1920, 3), 20, dtype=np.uint8)
                self.clicks = []
                self.moves = []

            @property
            def frame(self):
                return self._frame

            def active_time(self):
                return fake_clock["t"]

            def box_of_screen(self, x1, y1, x2, y2):
                return Box(int(x1 * self.width), int(y1 * self.height), int((x2 - x1) * self.width), int((y2 - y1) * self.height))

            def ocr(self, box=None, **kwargs):
                # Bottom-right battle settlement box has no battle result text
                if box is not None and box.x > 1000:
                    return []
                # Center unlock modal ROI (0.30, 0.36, 0.70, 0.72) contains both title & '确认'
                return [Box(640, 420, 640, 50, name="已解锁获得以下装备制造模板"), confirm_box]

            def click(self, target, after_sleep=0, **kwargs):
                self.clicks.append(target)

            def sleep(self, sec):
                pass

            def move_relative(self, x, y):
                self.moves.append((round(x, 2), round(y, 2)))

        um = _FakeUnlockIsMain()
        assert um.is_main(esc=True) is False
        assert um.clicks == []
        fake_clock["t"] += 2.2
        assert um.is_main(esc=True) is False
        assert um.clicks == [confirm_box]
        assert um.moves == [(0.02, 0.5)]

        # 3. Hook #18: CraftWeaponTask.make_weapon dismisses unlock modal and retries select_confirm
        class _FakeRunner:
            def __init__(self):
                self.failure_details = {}

            def get_current_task_name(self):
                return "⭐造装备"

        class _FakeCraftTask(CraftWeaponTask):
            width = 1920
            height = 1080

            def __init__(self):
                self.modal_open = True
                self.clicked = []
                self.wait_pop_up_calls = 0
                self.daily_runner = _FakeRunner()
                self.box = type("B", (), {"right": Box(960, 0, 960, 1080)})()
                self.lang = type(
                    "L",
                    (),
                    {"daily_routine_mixin": type("D", (), {"k_1faf3321": "装备", "k_557911d7": "套组装备制造"})()},
                )()

            def info_set(self, key, value, **kwargs):
                pass

            def log_info(self, msg):
                pass

            def back(self):
                pass

            def mark_task_failure(self, msg, task_name=None):
                self.daily_runner.failure_details["⭐造装备"] = msg

            def box_of_screen(self, x1, y1, x2, y2):
                return Box(int(x1 * self.width), int(y1 * self.height), int((x2 - x1) * self.width), int((y2 - y1) * self.height))

            def wait_click_ocr(self, match=None, **kwargs):
                if match == "装备":
                    return Box(1200, 300, 100, 40, name="装备")
                if match == "套组装备制造" and not self.modal_open:
                    self.clicked.append("套组装备制造")
                    return Box(200, 20, 160, 40, name="套组装备制造")
                return None

            def wait_click_feature(self, feature=None, **kwargs):
                if feature == fL.select_confirm:
                    if self.modal_open:
                        return False
                    self.clicked.append("select_confirm")
                    return True
                return False

            def next_frame(self):
                return None

            def ocr(self, box=None, **kwargs):
                if not self.modal_open:
                    return []
                return [Box(640, 420, 640, 50, name="已解锁获得以下装备制造模板"), confirm_box]

            def click(self, target, after_sleep=0, **kwargs):
                self.clicked.append(getattr(target, "name", target))
                if target is confirm_box:
                    self.modal_open = False

            def move_relative(self, x, y):
                pass

            def sleep(self, sec):
                pass

            def wait_pop_up(self, **kwargs):
                self.wait_pop_up_calls += 1
                return True

        ct = _FakeCraftTask()
        assert ct.make_weapon() is True
        assert ct.clicked == ["确认", "套组装备制造", "select_confirm"]
        assert ct.wait_pop_up_calls == 1
        assert ct.daily_runner.failure_details == {}
    finally:
        hooks_mod.time.monotonic = orig_monotonic  # type: ignore[assignment]
        uninstall_hooks()
        RuntimeMixin.click_with_alt = orig_click_with_alt  # type: ignore[method-assign]
        GameFlowMixin.is_main = orig_is_main  # type: ignore[method-assign]
        assert CraftWeaponTask.make_weapon is orig_make_weapon


def test_p1_war_echo_stage_page_and_challenge_button_ocr_fallback(monkeypatch):
    """Verify Hook #15 falls back to OCR '开始挑战' when fL.to_max_produce_num misses on detail page."""
    import importlib.util
    import json
    import sys

    if importlib.util.find_spec("json5") is None and "json5" not in sys.modules:
        monkeypatch.setitem(sys.modules, "json5", json)

    from ok.feature.Box import Box
    from src.data.FeatureList import FeatureList as fL
    from src.tasks.onetime.ActivityBattleTask import ActivityBattleTask
    from src.tasks.onetime.WarEchoTask import WarEchoTask

    orig_stage_page = WarEchoTask._stage_page
    orig_click_btn = ActivityBattleTask._click_challenge_button
    fake_cap = type("C", (), {"connected": lambda self: True})()

    install_hooks(capture_getter=lambda: fake_cap)
    try:
        class _FakeWarEchoDetail(WarEchoTask):
            width = 1920
            height = 1080

            def __init__(self):
                self.ocr_clicks = []

            def box_of_screen(self, x1, y1, x2, y2):
                return Box(int(x1 * self.width), int(y1 * self.height), int((x2 - x1) * self.width), int((y2 - y1) * self.height))

            def _is_overview(self):
                return False

            def find_one(self, feature=None, box=None, **kwargs):
                return None  # to_max_produce_num scored 0.20 under H.264

            def wait_click_feature(self, **kwargs):
                return False

            def ocr(self, box=None, match=None, **kwargs):
                return [Box(1600, 960, 140, 44, name="开始挑战")]

            def wait_click_ocr(self, match=None, box=None, time_out=3, **kwargs):
                hit = Box(1600, 960, 140, 44, name="开始挑战")
                self.ocr_clicks.append(hit.name)
                return hit

        we = _FakeWarEchoDetail()
        assert we._stage_page() == "detail"
        clicked = we._click_challenge_button(fL.to_max_produce_num)
        assert clicked and clicked.name == "开始挑战"
        assert we.ocr_clicks == ["开始挑战"]
    finally:
        uninstall_hooks()
        assert WarEchoTask._stage_page is orig_stage_page
        assert ActivityBattleTask._click_challenge_button is orig_click_btn


def test_p0_is_main_anniversary_monthly_card_claim_guard(monkeypatch):
    """Hook #14 dismisses the anniversary/updated monthly-card overlay ('点击领取今日周年庆典月卡奖励')
    when stuck in is_main(esc=True) >= 2s, alternating center click and prompt click safely."""
    import importlib.util
    import json
    import sys
    import numpy as np
    if importlib.util.find_spec("json5") is None and "json5" not in sys.modules:
        monkeypatch.setitem(sys.modules, "json5", json)
    from ok.feature.Box import Box
    import plugins.headless_cloud.hooks as hooks_mod
    from src.core.base_mixin.game_flow_mixin import GameFlowMixin

    orig_is_main = GameFlowMixin.is_main
    orig_monotonic = hooks_mod.time.monotonic
    fake_clock = {"t": 1000.0}
    hooks_mod.time.monotonic = lambda: fake_clock["t"]  # type: ignore[assignment]

    GameFlowMixin.is_main = lambda self_task, esc=False: False  # type: ignore[method-assign]
    fake_cap = type("C", (), {"connected": lambda self: True})()

    try:
        installed = install_hooks(capture_getter=lambda: fake_cap)
        assert installed["is_main_hovered_reward_modal_guard"] is True

        prompt_box = Box(812, 778, 296, 36, name="点击领取今日周年庆典月卡奖励")

        class _FakeMonthlyCardTask(GameFlowMixin):
            width = 1920
            height = 1080
            once_sleep_time = 2.0

            def __init__(self):
                self._frame = np.full((1080, 1920, 3), 25, dtype=np.uint8)
                self.rel_clicks = []
                self.box_clicks = []
                self.moves = []

            @property
            def frame(self):
                return self._frame

            def active_time(self):
                return fake_clock["t"]

            def box_of_screen(self, x1, y1, x2, y2):
                return Box(
                    int(x1 * self.width),
                    int(y1 * self.height),
                    int((x2 - x1) * self.width),
                    int((y2 - y1) * self.height),
                )

            def ocr(self, box=None, **kwargs):
                # Lower-center monthly-card ROI (0.20, 0.65, 0.85, 0.92)
                if box is not None and box.x <= 400 and box.y >= 680:
                    return [Box(1340, 660, 180, 34, name="已领取次数:1"), prompt_box]
                return []

            def click_relative(self, x, y, after_sleep=0, **kwargs):
                self.rel_clicks.append((round(x, 2), round(y, 2)))

            def click(self, target, after_sleep=0, **kwargs):
                self.box_clicks.append(target)

            def sleep(self, sec):
                pass

            def move_relative(self, x, y):
                self.moves.append((round(x, 2), round(y, 2)))

        mc = _FakeMonthlyCardTask()
        # First sight sets persistence timer without clicking yet
        assert mc.is_main(esc=True) is False
        assert mc.rel_clicks == [] and mc.box_clicks == []

        # Attempt 1 (>=2s stuck): clicks screen center (0.50, 0.50) and parks cursor away
        fake_clock["t"] += 2.2
        assert mc.is_main(esc=True) is False
        assert mc.rel_clicks == [(0.5, 0.5)]
        assert mc.box_clicks == []
        assert mc.moves == [(0.02, 0.5)]

        # Attempt 2 (if overlay still persists after cooldown): clicks prompt box directly
        fake_clock["t"] += 3.2
        assert mc.is_main(esc=True) is False  # re-arms first_seen
        fake_clock["t"] += 2.2
        assert mc.is_main(esc=True) is False
        assert mc.box_clicks == [prompt_box]
        assert mc.moves == [(0.02, 0.5), (0.02, 0.5)]
    finally:
        hooks_mod.time.monotonic = orig_monotonic  # type: ignore[assignment]
        uninstall_hooks()
        GameFlowMixin.is_main = orig_is_main  # type: ignore[method-assign]













