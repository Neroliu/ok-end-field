"""Unified lifecycle runtime for the OK-EF (ok-end-field) Headless Cloud Gaming plugin.

Coordinates:
- Win32 & headless Qt compatibility shim + zero-invasion runtime hooks
- Plugin settings, notifier, LLM vision client, browser capture, and HypergryphCloudManager
- Lazy initialization of ok-end-field's OK/TaskExecutor runtime
- Isolated worker subprocess option (to reclaim 100% idle RAM after task completion)
- Maintenance detection -> auto-abort -> browser shutdown -> notification
- SRA/OKWW-compatible Operator methods & task/global config read/write
"""

from __future__ import annotations

import collections
import ctypes
import gc
import inspect
import json
import logging
import os
import platform
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from plugins.headless_cloud import (
    CloudLoginRequiredError,
    CloudPlaytimeExhaustedError,
    CloudSessionDisconnectedError,
    EXIT_CANCELLED,
    EXIT_ERROR,
    EXIT_LOGIN_REQUIRED,
    EXIT_MAINTENANCE,
    EXIT_NO_PLAYTIME,
    EXIT_OK,
    PLUGIN_VERSION,
    ServerMaintenanceError,
)
from plugins.headless_cloud.browser_interaction import EfBrowserInteraction
from plugins.headless_cloud.config_overlay import (
    DEFAULT_CLOUD_URL,
    PluginSettingsStore,
    build_headless_ok_config,
    validate_transport_mode,
)
from plugins.headless_cloud.headless_browser import (
    HeadlessBrowserCaptureMethod,
    ensure_loopback_no_proxy,
    resolve_profile_dir,
    sanitize_account_tag,
)
from plugins.headless_cloud.hooks import (
    install_hooks,
    install_non_gui_upstream_patches,
    uninstall_hooks,
)
from plugins.headless_cloud.hypergryph_cloud import CLOUD_NO_PLAYTIME_MESSAGE, HypergryphCloudManager
from plugins.headless_cloud.llm_vision import LlmVision
from plugins.headless_cloud.native_stream import (
    HypergryphCloudHttpClient,
    NativeCloudSessionManager,
    NativeStreamCaptureMethod,
    NativeStreamInteraction,
    probe_native_sidecar,
)
from plugins.headless_cloud.notifier import CloudNotifier
from plugins.headless_cloud.task_catalog import TaskCatalog
from plugins.headless_cloud.win32_compat import install_win32_compat, release_posix_mutex

logger = logging.getLogger("headless_cloud.runtime")


class LogRingBufferHandler(logging.Handler):
    """Captures recent log lines in memory for HTTP /logs and SSE /logs/stream."""

    def __init__(self, maxlen: int = 500):
        super().__init__()
        self._lock = threading.Lock()
        self._entries: collections.deque[dict[str, Any]] = collections.deque(maxlen=maxlen)
        self._seq: int = 0
        self._subscribers: list[collections.deque[dict[str, Any]]] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
        except Exception:
            msg = record.getMessage()
        with self._lock:
            self._seq += 1
            entry = {
                "seq": self._seq,
                "time": datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S"),
                "level": record.levelname,
                "logger": record.name,
                "message": msg,
            }
            self._entries.append(entry)
            for q in list(self._subscribers):
                q.append(entry)

    def append_raw(self, message: str, *, level: str = "INFO", logger_name: str = "worker") -> None:
        clean = (message or "").rstrip("\r\n")
        if not clean:
            return
        with self._lock:
            self._seq += 1
            entry = {
                "seq": self._seq,
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "level": level,
                "logger": logger_name,
                "message": clean,
            }
            self._entries.append(entry)
            for q in list(self._subscribers):
                q.append(entry)

    def recent(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._entries)[-max(1, int(limit)):]

    def subscribe(self) -> collections.deque[dict[str, Any]]:
        q: collections.deque[dict[str, Any]] = collections.deque(maxlen=200)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: collections.deque[dict[str, Any]]) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)


class HeadlessRuntime:
    """Central runtime facade consumed by both main_headless.py (CLI) and server.py (HTTP)."""

    TASK_HEALTH_CHECK_INTERVAL: float = 4.0

    def __init__(
        self,
        settings_path: str | Path | None = None,
        configs_dir: str | Path = "configs",
        logs_dir: str | Path = "logs",
    ):
        self.configs_dir = Path(configs_dir)
        self.logs_dir = Path(logs_dir)
        os.environ.setdefault("OKEF_LOGS_DIR", str(self.logs_dir.resolve()))
        self.repo_root = Path(__file__).resolve().parents[2]
        eff_settings_path = Path(settings_path) if settings_path else (self.configs_dir / "headless_cloud.json")
        self.settings_store = PluginSettingsStore(path=eff_settings_path)
        self.notifier = CloudNotifier(self.settings_store.get().get("notify"))
        self.llm_vision = LlmVision.from_dict(
            self.settings_store.get().get("llm_vision") or {},
            debug_dir=self.logs_dir / "llm_vision",
        )
        self.catalog = TaskCatalog(repo_root=self.repo_root, configs_dir=self.configs_dir)

        self.exit_event = threading.Event()
        self._task_stop_event = threading.Event()
        self._task_lock = threading.Lock()
        self._task_thread: threading.Thread | None = None
        self._worker_generation: int = 0
        self._worker_proc: subprocess.Popen[str] | None = None
        self._worker_status_path: Path | None = None
        self._worker_preview_path: Path | None = None
        self._worker_cloud_status: dict[str, Any] | None = None
        self._ok_instance: Any = None
        self._browser_lock = threading.RLock()
        self._browser_capture: HeadlessBrowserCaptureMethod | NativeStreamCaptureMethod | None = None
        self._login_browser_capture: HeadlessBrowserCaptureMethod | None = None
        self._active_transport_mode: str = "browser"
        self._native_cloud: NativeCloudSessionManager | None = None
        self._hooks_installed = False

        self.cloud = HypergryphCloudManager(
            capture_getter=lambda: self._browser_capture,
            settings_getter=self.settings_store.get,
            llm_vision_getter=lambda: self.llm_vision,
            logs_dir=self.logs_dir,
            sessions_dir=self.configs_dir / "cloud_sessions",
        )
        self.login_cloud = HypergryphCloudManager(
            capture_getter=lambda: self._login_browser_capture,
            settings_getter=self.settings_store.get,
            llm_vision_getter=lambda: self.llm_vision,
            logs_dir=self.logs_dir,
            sessions_dir=self.configs_dir / "cloud_sessions",
        )

        self.task_status: dict[str, Any] = {
            "running": False,
            "run_id": None,
            "current_task": None,
            "current_task_name": None,
            "queue": [],
            "queue_names": [],
            "last_result": None,
            "last_exit_code": EXIT_OK,
            "last_error": "",
            "cloud_quota": None,
            "started_at": None,
            "finished_at": None,
        }

        self.log_buffer = LogRingBufferHandler(maxlen=600)
        self.log_buffer.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        self._attach_log_buffer()

    def _attach_log_buffer(self) -> None:
        """Re-attach log_buffer and preserve a single console StreamHandler for headless_cloud.* logs.

        ``ok.util.logger.config_logger()`` clears ``logging.getLogger().handlers = []`` when ``OK(...)``
        initializes. Attaching a tagged console handler to the ``headless_cloud`` parent logger when
        root has no StreamHandler keeps ``headless_cloud.*`` output visible in ``process.log`` across
        repeated runs without duplicating ``ok`` log lines.
        """
        for logger_name in ("", "ok"):
            lg = logging.getLogger(logger_name)
            if self.log_buffer not in lg.handlers:
                lg.addHandler(self.log_buffer)

        root_logger = logging.getLogger()
        hc_logger = logging.getLogger("headless_cloud")
        has_root_stream = any(
            isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
            for h in root_logger.handlers
        )
        tagged_hc_handlers = [h for h in hc_logger.handlers if getattr(h, "_headless_cloud_console", False)]
        if has_root_stream:
            for h in tagged_hc_handlers:
                try:
                    hc_logger.removeHandler(h)
                except Exception:
                    pass
            return

        has_hc_stream = any(
            isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
            for h in hc_logger.handlers
        )
        if not has_hc_stream and sys.stderr is not None:
            console_handler = logging.StreamHandler(sys.stderr)
            console_handler.setFormatter(
                logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
            )
            setattr(console_handler, "_headless_cloud_console", True)
            hc_logger.addHandler(console_handler)

    # ── Bootstrap & settings ──

    def bootstrap(self) -> dict[str, bool]:
        """Install Linux Win32/Qt shims (if needed) and zero-invasion runtime hooks."""
        install_win32_compat()
        if not self._hooks_installed:
            result = install_hooks(
                maintenance_checker=self.cloud.check_ingame_ocr_maintenance,
                on_maintenance=lambda err: self.handle_maintenance(
                    err,
                    account_tag=(self.settings_store.get().get("cloud") or {}).get("account_tag", "default"),
                ),
                llm_vision_getter=lambda: self.llm_vision,
                on_browser_created=self._bind_browser_capture,
                capture_getter=lambda: self._browser_capture,
                browser_exit_event=self.exit_event,
                logs_dir=self.logs_dir,
            )
            install_non_gui_upstream_patches()
            self._hooks_installed = True
            return result
        return {}

    def _bind_browser_capture(self, capture: HeadlessBrowserCaptureMethod) -> None:
        with self._browser_lock:
            old = self._browser_capture
            if old is not None and old is not capture:
                try:
                    old.close()
                except Exception as e:
                    logger.debug("Error closing replaced browser capture: %s", e)
            self._browser_capture = capture

    def get_settings_public(self) -> dict[str, Any]:
        return self.settings_store.get_public()

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        public = self.settings_store.update(patch)
        full = self.settings_store.get()
        self.notifier.update_config(full.get("notify") or {})
        self.llm_vision = LlmVision.from_dict(
            full.get("llm_vision") or {},
            debug_dir=self.logs_dir / "llm_vision",
        )
        logger.info("Updated headless cloud plugin settings.")
        return public

    # ── Browser & OK instance lifecycle ──

    def _is_worker_proc_alive(self) -> bool:
        proc = self._worker_proc
        return proc is not None and proc.poll() is None

    def _effective_login_cdp_url(self) -> str:
        cloud_cfg = self.settings_store.get().get("cloud") or {}
        cdp_url = str(cloud_cfg.get("cdp_url") or "").strip()
        login_cdp_url = str(cloud_cfg.get("login_cdp_url") or "").strip()
        if login_cdp_url and login_cdp_url != cdp_url:
            return login_cdp_url
        return ""

    def has_dedicated_login_browser(self) -> bool:
        return bool(self._effective_login_cdp_url())

    def _active_task_cloud(self) -> HypergryphCloudManager | NativeCloudSessionManager:
        return self._native_cloud if self._native_cloud is not None else self.cloud

    def _resolve_task_transport_mode(self) -> tuple[str, str, str]:
        """Resolve effective task transport mode ('browser' or 'native') with graceful fallback."""
        cloud_cfg = self.settings_store.get().get("cloud") or {}
        desired = validate_transport_mode(cloud_cfg.get("transport_mode"), default="browser")
        if desired != "native":
            return "browser", "", ""
        sidecar_url = str(cloud_cfg.get("native_sidecar_url") or "").strip()
        sidecar_token = str(cloud_cfg.get("native_sidecar_token") or "").strip()
        if not sidecar_url:
            logger.warning(
                "cloud.transport_mode='native' requested but cloud.native_sidecar_url is not configured; "
                "falling back to 'browser' mode."
            )
            return "browser", "", ""
        health = probe_native_sidecar(sidecar_url, sidecar_token)
        if health is None:
            logger.warning(
                "Native cgm-webrtc sidecar at %s is unreachable or unhealthy; falling back to 'browser' mode.",
                sidecar_url,
            )
            return "browser", "", ""
        logger.info(
            "Using Native Protocol Mode via cgm-webrtc sidecar at %s (protocols=%s).",
            sidecar_url,
            health.get("protocols", []),
        )
        return "native", sidecar_url, sidecar_token

    def _start_native_task_session(
        self,
        *,
        account_tag: str,
        sidecar_url: str,
        sidecar_token: str,
    ) -> tuple[NativeStreamCaptureMethod, NativeCloudSessionManager]:
        self.bootstrap()
        settings = self.settings_store.get()
        cloud_cfg = settings.get("cloud") or {}
        effective_tag = sanitize_account_tag(account_tag or cloud_cfg.get("account_tag") or "default")
        res = tuple(cloud_cfg.get("resolution") or (1920, 1080))
        w, h = int(res[0]), int(res[1])
        if w < 1600 or h < 900:
            w, h = 1920, 1080

        native_cfg = {
            "url": cloud_cfg.get("url") or DEFAULT_CLOUD_URL,
            "resolution": (w, h),
            "account_tag": effective_tag,
            "transport_mode": "native",
            "native_sidecar_url": sidecar_url,
            "native_sidecar_token": sidecar_token,
        }
        with self._browser_lock:
            self._stop_task_browser_locked()
            native_cap = NativeStreamCaptureMethod(native_cfg, self.exit_event)
            profile_dir = resolve_profile_dir(
                cloud_cfg.get("profile_root") or "cache/playwright_headless",
                effective_tag,
            )
            http_client = HypergryphCloudHttpClient(
                account_tag=effective_tag,
                sessions_dir=self.configs_dir / "cloud_sessions",
                profile_dir=profile_dir,
                resolution=(w, h),
            )
            native_cloud = NativeCloudSessionManager(
                capture=native_cap,
                http_client=http_client,
                settings_getter=self.settings_store.get,
            )
            self._browser_capture = native_cap
            self._native_cloud = native_cloud
            self._active_transport_mode = "native"
        return native_cap, native_cloud

    def get_login_cloud(self) -> HypergryphCloudManager:
        return self.login_cloud if self.has_dedicated_login_browser() else self.cloud

    def get_login_capture(self) -> HeadlessBrowserCaptureMethod | None:
        return self._login_browser_capture if self.has_dedicated_login_browser() else self._browser_capture

    @staticmethod
    def _build_browser_cfg(
        cloud_cfg: dict[str, Any],
        *,
        account_tag: str,
        cdp_url: str,
    ) -> dict[str, Any]:
        res = tuple(cloud_cfg.get("resolution") or (1920, 1080))
        if int(res[0]) < 1600 or int(res[1]) < 900:
            res = (1920, 1080)
        return {
            "url": cloud_cfg.get("url") or DEFAULT_CLOUD_URL,
            "resolution": (int(res[0]), int(res[1])),
            "headless": bool(cloud_cfg.get("headless", True)),
            "mute_audio": bool(cloud_cfg.get("mute_audio", True)),
            "capture": cloud_cfg.get("capture") or "webrtc",
            "fake_pointer_lock": bool(cloud_cfg.get("fake_pointer_lock", True)),
            "account_tag": account_tag,
            "profile_root": cloud_cfg.get("profile_root") or "cache/playwright_headless",
            "cdp_url": cdp_url,
            "executable_path": cloud_cfg.get("executable_path") or "",
            "channels": list(cloud_cfg.get("channels") or ["msedge", "chrome", "chromium"]),
            "args": list(cloud_cfg.get("extra_args") or []),
            "navigation_timeout": int(cloud_cfg.get("navigation_timeout", 60)),
        }

    def ensure_login_browser_started(
        self,
        account_tag: str | None = None,
        *,
        persist_tag: bool = False,
    ) -> dict[str, Any]:
        login_cdp_url = self._effective_login_cdp_url()
        if not login_cdp_url:
            return self.ensure_browser_started(account_tag=account_tag, persist_tag=persist_tag, purpose="task")

        self.bootstrap()
        self.login_cloud.reset_maintenance()
        settings = self.settings_store.get()
        cloud_cfg = settings.get("cloud") or {}
        effective_tag = sanitize_account_tag(account_tag or cloud_cfg.get("account_tag") or "default")

        with self._browser_lock:
            if self._login_browser_capture is not None:
                cur_tag = sanitize_account_tag(getattr(self._login_browser_capture, "account_tag", "default"))
                cur_cdp = str(getattr(self._login_browser_capture, "cdp_url", "") or "").strip()
                if self._login_browser_capture.connected() and cur_tag == effective_tag and cur_cdp == login_cdp_url:
                    need_start = False
                else:
                    logger.info(
                        "Resetting login browser capture (connected=%s, tag=%s->%s, cdp=%s->%s)",
                        self._login_browser_capture.connected(),
                        cur_tag,
                        effective_tag,
                        bool(cur_cdp),
                        bool(login_cdp_url),
                    )
                    self.stop_login_browser()
                    need_start = True
            else:
                need_start = True

            if need_start:
                browser_cfg = self._build_browser_cfg(cloud_cfg, account_tag=effective_tag, cdp_url=login_cdp_url)
                cap = HeadlessBrowserCaptureMethod(browser_cfg, self.exit_event)
                try:
                    cap.start_browser()
                except BaseException:
                    try:
                        cap.close()
                    except Exception as close_err:
                        logger.debug("Error closing failed login browser capture: %s", close_err)
                    raise
                self._login_browser_capture = cap

        return self.login_cloud.inspect_state()

    def ensure_browser_started(
        self,
        account_tag: str | None = None,
        *,
        persist_tag: bool = True,
        purpose: str = "task",
    ) -> dict[str, Any]:
        norm_purpose = str(purpose or "task").strip().lower()
        if norm_purpose == "login" and self.has_dedicated_login_browser():
            return self.ensure_login_browser_started(account_tag=account_tag, persist_tag=False)

        if self._is_worker_proc_alive():
            raise RuntimeError("任务正在隔离进程中运行，请等待任务完成或先停止任务再操作浏览器")
        self.bootstrap()
        self.cloud.reset_maintenance()
        if account_tag and persist_tag:
            self.update_settings({"cloud": {"account_tag": sanitize_account_tag(account_tag)}})

        settings = self.settings_store.get()
        cloud_cfg = settings.get("cloud") or {}
        effective_tag = sanitize_account_tag(account_tag or cloud_cfg.get("account_tag") or "default")
        effective_cdp = str(cloud_cfg.get("cdp_url") or "").strip()

        with self._browser_lock:
            if self._browser_capture is not None:
                cur_tag = sanitize_account_tag(getattr(self._browser_capture, "account_tag", "default"))
                cur_cdp = str(getattr(self._browser_capture, "cdp_url", "") or "").strip()
                if self._browser_capture.connected() and cur_tag == effective_tag and cur_cdp == effective_cdp:
                    need_start = False
                else:
                    logger.info(
                        "Resetting browser capture (connected=%s, tag=%s->%s, cdp=%s->%s)",
                        self._browser_capture.connected(),
                        cur_tag,
                        effective_tag,
                        bool(cur_cdp),
                        bool(effective_cdp),
                    )
                    self.stop_browser(purpose="task")
                    need_start = True
            else:
                need_start = True

            if need_start:
                if self._ok_instance is not None:
                    dm = self._ok_instance.device_manager
                    if isinstance(getattr(dm, "browser_config", None), dict):
                        dm.browser_config["account_tag"] = effective_tag
                        dm.browser_config["cdp_url"] = effective_cdp
                    dm.update_browser_device()
                    dm.config["preferred"] = "browser"
                    dm.do_start(notify=False)
                    if isinstance(dm.capture_method, HeadlessBrowserCaptureMethod):
                        self._browser_capture = dm.capture_method
                else:
                    browser_cfg = self._build_browser_cfg(cloud_cfg, account_tag=effective_tag, cdp_url=effective_cdp)
                    cap = HeadlessBrowserCaptureMethod(browser_cfg, self.exit_event)
                    try:
                        cap.start_browser()
                    except BaseException:
                        try:
                            cap.close()
                        except Exception as close_err:
                            logger.debug("Error closing failed browser capture: %s", close_err)
                        raise
                    self._browser_capture = cap

        return self.cloud.inspect_state()

    @staticmethod
    def _trim_process_memory() -> None:
        try:
            gc.collect()
        except Exception:
            pass
        if sys.platform.startswith("linux"):
            try:
                libc = ctypes.CDLL("libc.so.6")
                libc.malloc_trim(0)
            except Exception:
                pass

    @staticmethod
    def _reset_ok_exit_event(ok_cls: Any = None) -> None:
        """Replace class attribute OK.exit_event with a fresh unset ExitEvent."""
        try:
            import ok as ok_mod
        except Exception:
            return
        if ok_cls is None:
            ok_cls = getattr(ok_mod, "OK", None)
        exit_event_cls = getattr(ok_mod, "ExitEvent", None)
        if exit_event_cls is None:
            try:
                from ok.util.handler import ExitEvent as _ExitEvent

                exit_event_cls = _ExitEvent
            except Exception:
                exit_event_cls = None
        if ok_cls is not None:
            if callable(exit_event_cls):
                ok_cls.exit_event = exit_event_cls()
            else:
                cur = getattr(ok_cls, "exit_event", None)
                if cur is not None:
                    try:
                        ok_cls.exit_event = type(cur)()
                    except Exception:
                        clear_fn = getattr(cur, "clear", None)
                        if callable(clear_fn):
                            clear_fn()
        og = getattr(ok_mod, "og", None)
        if og is not None:
            try:
                setattr(og, "exit_event", None)
            except Exception:
                pass

    @staticmethod
    def _disconnect_ok_subscribers(ok_inst: Any) -> None:
        """Disconnect communicate.* callbacks leaked by HeadlessApp / Screenshot / TaskExecutor."""
        try:
            from ok.core.events import communicate
        except Exception:
            return

        def _safe_disconnect(signal_name: str, cb: Any) -> None:
            if not callable(cb):
                return
            sig = getattr(communicate, signal_name, None)
            disc = getattr(sig, "disconnect", None)
            if callable(disc):
                try:
                    disc(cb)
                except Exception:
                    pass

        inst_dict = getattr(ok_inst, "__dict__", {})
        headless_app = getattr(ok_inst, "_headless_app", None)
        if headless_app is None and "headless_app" in inst_dict:
            headless_app = inst_dict.get("headless_app")
        if headless_app is not None:
            _safe_disconnect("quit", getattr(headless_app, "quit", None))
            _safe_disconnect("notification", getattr(headless_app, "show_notification", None))

        gui_app = getattr(ok_inst, "_app", None)
        if gui_app is not None:
            _safe_disconnect("quit", getattr(gui_app, "quit", None))

        screenshot = getattr(ok_inst, "screenshot", None)
        if screenshot is not None:
            _safe_disconnect("draw_box", getattr(screenshot, "draw_box", None))
            _safe_disconnect("clear_box", getattr(screenshot, "clear_box", None))
            _safe_disconnect("screenshot", getattr(screenshot, "screenshot", None))

        executor = getattr(ok_inst, "task_executor", None)
        blur_proc = getattr(executor, "blur_overlay_processor", None) if executor is not None else None
        if blur_proc is not None:
            _safe_disconnect("window", getattr(blur_proc, "set_visible", None))

    def shutdown_ok(self) -> None:
        """Release the in-process OK-EF engine (OCR / FeatureSet / TaskExecutor) and trim heap."""
        if self._ok_instance is not None:
            ok_inst = self._ok_instance
            try:
                self._stop_ok_executor(force=True)
            except Exception as e:
                logger.debug("Error stopping task executor during shutdown_ok: %s", e)
            executor = getattr(ok_inst, "task_executor", None)
            exec_thread = getattr(executor, "thread", None) if executor is not None else None
            if (
                exec_thread is not None
                and callable(getattr(exec_thread, "is_alive", None))
                and exec_thread.is_alive()
                and threading.current_thread() is not exec_thread
            ):
                try:
                    exec_thread.join(timeout=1.5)
                except Exception:
                    pass
            self._ok_instance = None
            try:
                ok_inst.quit()
            except Exception as e:
                logger.debug("Error quitting OK instance: %s", e)
            self._disconnect_ok_subscribers(ok_inst)
            try:
                from ok import og

                for attr in (
                    "ok",
                    "executor",
                    "task_manager",
                    "device_manager",
                    "app",
                    "global_config",
                    "exit_event",
                    "handler",
                    "my_app",
                ):
                    if hasattr(og, attr):
                        setattr(og, attr, None)
            except Exception:
                pass
            self._reset_ok_exit_event()
            release_posix_mutex()
            self._trim_process_memory()
            logger.info("Released in-process OK-EF runtime to reclaim memory.")

    def _stop_login_browser_locked(self) -> None:
        if self._login_browser_capture is not None:
            login_cap = self._login_browser_capture
            self._login_browser_capture = None
            if (
                self.login_cloud.state in ("logged_in_lobby", "in_queue", "in_game")
                and login_cap.connected()
            ):
                promote_fn = getattr(login_cap, "promote_session_cookies", None)
                if callable(promote_fn):
                    try:
                        promote_fn()
                    except Exception as e:
                        logger.debug("Promoting session cookies before closing login browser failed: %s", e)
            try:
                login_cap.close()
            except Exception as e:
                logger.debug("Error closing login browser capture: %s", e)

    def stop_login_browser(self) -> None:
        with self._browser_lock:
            self._stop_login_browser_locked()
        self._trim_process_memory()

    def _stop_task_browser_locked(self) -> None:
        if self._native_cloud is not None:
            native_cloud = self._native_cloud
            self._native_cloud = None
            self._active_transport_mode = "browser"
            try:
                native_cloud.exit_game(timeout=2.5)
            except Exception as e:
                logger.debug("Error closing native cloud session: %s", e)
            if self._browser_capture is not None:
                task_cap = self._browser_capture
                self._browser_capture = None
                try:
                    task_cap.close()
                except Exception:
                    pass
        elif self._browser_capture is not None:
            task_cap = self._browser_capture
            if (
                self.cloud.state in ("in_game", "in_queue")
                and task_cap.connected()
            ):
                exit_fn = getattr(self.cloud, "exit_game", None)
                if callable(exit_fn):
                    try:
                        exit_fn(timeout=2.5)
                    except Exception as e:
                        logger.debug("Best-effort cloud exit_game before browser close failed: %s", e)
            self._browser_capture = None
            try:
                task_cap.close()
            except Exception as e:
                logger.debug("Error closing browser capture: %s", e)
        self._active_transport_mode = "browser"
        if self._ok_instance is not None and getattr(self._ok_instance, "device_manager", None):
            dm = self._ok_instance.device_manager
            if dm.capture_method is not None:
                try:
                    dm.capture_method.close()
                except Exception:
                    pass
                dm.capture_method = None
            interaction = getattr(dm, "interaction", None)
            if interaction is not None and hasattr(interaction, "capture"):
                try:
                    interaction.capture = None
                except Exception:
                    pass

    def _stop_task_browser(self) -> None:
        with self._browser_lock:
            self._stop_task_browser_locked()

    def stop_browser(self, *, purpose: str = "all") -> None:
        norm_purpose = str(purpose or "all").strip().lower()
        with self._browser_lock:
            if norm_purpose == "login":
                if self.has_dedicated_login_browser() or self._login_browser_capture is not None:
                    self._stop_login_browser_locked()
                elif not self.task_status.get("running") and not self._is_worker_proc_alive():
                    if (
                        self._browser_capture is not None
                        and self._browser_capture.connected()
                        and self.cloud.state in ("logged_in_lobby", "in_queue", "in_game")
                    ):
                        promote_fn = getattr(self._browser_capture, "promote_session_cookies", None)
                        if callable(promote_fn):
                            try:
                                promote_fn()
                            except Exception as e:
                                logger.debug("Promoting session cookies before closing single-browser login failed: %s", e)
                    self._stop_task_browser_locked()
            elif norm_purpose == "task":
                self._stop_task_browser_locked()
            else:
                self._stop_task_browser_locked()
                self._stop_login_browser_locked()
        self._trim_process_memory()

    def restart_browser(self, *, purpose: str = "task") -> dict[str, Any]:
        norm_purpose = str(purpose or "task").strip().lower()
        if norm_purpose == "login" and self.has_dedicated_login_browser():
            self.stop_login_browser()
            return self.ensure_login_browser_started()
        self.stop_tasks()
        self.stop_browser(purpose="task")
        return self.ensure_browser_started(purpose="task")

    def ensure_ok_initialized(self) -> Any:
        """Lazily initialize ok-end-field's OK engine using a zero-invasion runtime config copy."""
        if self._ok_instance is not None:
            dm = getattr(self._ok_instance, "device_manager", None)
            if (
                dm is not None
                and self._browser_capture is not None
                and self._browser_capture.connected()
                and dm.capture_method is not self._browser_capture
            ):
                dm.capture_method = self._browser_capture
                dm.interaction = (
                    NativeStreamInteraction(self._browser_capture)
                    if isinstance(self._browser_capture, NativeStreamCaptureMethod)
                    else EfBrowserInteraction(self._browser_capture)
                )
                if "browser" in getattr(dm, "device_dict", {}):
                    dm.device_dict["browser"]["connected"] = True
            return self._ok_instance
        self.bootstrap()
        from ok import OK
        from src.config import config as upstream_config

        self._reset_ok_exit_event(OK)
        headless_cfg = build_headless_ok_config(upstream_config, self.settings_store.get())
        headless_cfg["config_folder"] = str(self.configs_dir)
        headless_cfg["screenshots_folder"] = str(self.logs_dir / "screenshots")
        headless_cfg["logs_folder"] = str(self.logs_dir)
        ok_inst = OK(headless_cfg)
        # ok-script's config_logger() clears root handlers; re-attach ring buffer so SSE logs keep streaming
        self._attach_log_buffer()
        dm = ok_inst.device_manager
        dm.update_browser_device()
        dm.config["preferred"] = "browser"
        if self._browser_capture is not None and self._browser_capture.connected():
            dm.capture_method = self._browser_capture
            dm.interaction = (
                NativeStreamInteraction(self._browser_capture)
                if isinstance(self._browser_capture, NativeStreamCaptureMethod)
                else EfBrowserInteraction(self._browser_capture)
            )
            if "browser" in dm.device_dict:
                dm.device_dict["browser"]["connected"] = True
        self._ok_instance = ok_inst
        return ok_inst

    # ── Maintenance handling ──

    def handle_maintenance(self, err: ServerMaintenanceError, *, account_tag: str = "default") -> dict[str, Any]:
        logger.error("Server maintenance detected: %s | detail=%s", err, err.detail)
        self._task_stop_event.set()
        self._stop_ok_executor(force=True)
        mcfg = self.settings_store.get().get("maintenance") or {}
        if mcfg.get("auto_exit", True):
            self.stop_browser(purpose="task")

        screenshot_path = err.screenshot_path or (self.cloud.maintenance_info or {}).get("screenshot_path", "")
        notify_res = self.notifier.notify(
            "server_maintenance",
            "《云·终末地》服务器维护中，已自动退出",
            str(err),
            detail=err.detail,
            account_tag=account_tag,
            screenshot_path=screenshot_path,
        )
        task_thread_alive = self._task_thread is not None and self._task_thread.is_alive()
        status_update: dict[str, Any] = {
            "current_task": None,
            "current_task_name": None,
            "last_result": "maintenance",
            "last_exit_code": EXIT_MAINTENANCE,
            "last_error": err.detail or str(err),
            "finished_at": datetime.now().isoformat(timespec="seconds"),
        }
        if not task_thread_alive:
            status_update["running"] = False
        self.task_status.update(status_update)
        return {"maintenance": self.cloud.maintenance_info, "notification": notify_res}

    def _stop_ok_executor(self, *, force: bool = False) -> None:
        ok_inst = self._ok_instance
        if ok_inst is None:
            return
        executor = getattr(ok_inst, "task_executor", None)
        if executor is not None:
            try:
                executor.pause()
            except Exception:
                pass
            current_task = getattr(executor, "current_task", None)
            if current_task is not None:
                try:
                    current_task.disable()
                except Exception:
                    pass
            for t in getattr(executor, "onetime_tasks", []):
                try:
                    t.disable()
                except Exception:
                    pass
            if force:
                ex_exit = getattr(executor, "exit_event", None)
                if ex_exit is not None and callable(getattr(ex_exit, "set", None)):
                    try:
                        ex_exit.set()
                    except Exception:
                        pass
                stop_fn = getattr(executor, "stop", None)
                if callable(stop_fn):
                    try:
                        stop_fn()
                    except Exception:
                        pass
        if force:
            ok_exit = getattr(ok_inst, "exit_event", None)
            if ok_exit is not None and callable(getattr(ok_exit, "set", None)):
                try:
                    ok_exit.set()
                except Exception:
                    pass

    def _terminate_worker_proc(
        self,
        proc: subprocess.Popen[str] | None,
        *,
        terminate_timeout: float = 3.0,
        kill_timeout: float = 2.0,
    ) -> None:
        """Escalate stopping an isolated task worker: cooperative SIGTERM -> SIGKILL."""
        if proc is None or proc.poll() is not None:
            return
        logger.info("Stopping isolated OK-EF task worker (pid=%d)...", proc.pid)
        try:
            if os.name != "nt":
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    return
                except Exception:
                    proc.terminate()
            else:
                proc.terminate()
            proc.wait(timeout=max(0.1, float(terminate_timeout)))
            return
        except Exception:
            pass
        if proc.poll() is not None:
            return
        logger.warning("Isolated OK-EF task worker (pid=%d) ignored SIGTERM; escalating to SIGKILL.", proc.pid)
        try:
            if os.name != "nt":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    return
                except Exception:
                    proc.kill()
            else:
                proc.kill()
            proc.wait(timeout=max(0.1, float(kill_timeout)))
        except Exception:
            pass

    # ── Task execution & structured Chinese task/global config ──

    def list_tasks(self) -> list[dict[str, Any]]:
        return self.catalog.list_tasks(ok_inst=self._ok_instance)

    def get_task_config(self, task_id: str | int) -> dict[str, Any]:
        return self.catalog.get_task_config_detail(task_id, ok_inst=self._ok_instance)

    def update_task_config(self, task_id: str | int, patch: dict[str, Any]) -> dict[str, Any]:
        return self.catalog.update_task_config(task_id, patch, ok_inst=self._ok_instance)

    def reset_task_config(self, task_id: str | int) -> dict[str, Any]:
        return self.catalog.reset_task_config(task_id, ok_inst=self._ok_instance)

    def list_global_configs(self) -> list[dict[str, Any]]:
        return self.catalog.list_global_configs(ok_inst=self._ok_instance)

    def update_global_config(self, name: str, patch: dict[str, Any]) -> dict[str, Any]:
        return self.catalog.update_global_config(name, patch, ok_inst=self._ok_instance)

    def _resolve_task_selectors(self, tasks: list[str | int]) -> list[tuple[str, str]]:
        resolved: list[tuple[str, str]] = []
        for item in tasks:
            try:
                entry = self.catalog.resolve_task_entry(item, ok_inst=self._ok_instance)
                resolved.append((entry["class_name"], entry["name"]))
            except ValueError:
                resolved.append((str(item), str(item)))
        return resolved

    def _should_isolate_task_worker(self, override: bool | None = None) -> bool:
        if override is not None:
            return bool(override)
        cloud_cfg = self.settings_store.get().get("cloud") or {}
        if cloud_cfg.get("cdp_url"):
            return False
        if (
            validate_transport_mode(cloud_cfg.get("transport_mode"), default="browser") == "native"
            and str(cloud_cfg.get("native_sidecar_url") or "").strip()
        ):
            return False
        return bool(cloud_cfg.get("isolate_task_worker", True))

    def _write_worker_status(self, status_path: Path | None, exit_code: int | None = None) -> None:
        if status_path is None:
            return
        cloud_status = self._active_task_cloud().get_status()
        cloud_quota = cloud_status.get("cloud_quota")
        if (
            self.task_status.get("cloud_quota") is None
            and isinstance(cloud_quota, dict)
            and cloud_quota.get("checked")
        ):
            self.task_status["cloud_quota"] = dict(cloud_quota)
        payload = {
            "task_status": dict(self.task_status),
            "cloud_status": cloud_status,
            "exit_code": exit_code,
            "updated_at": time.time(),
        }
        try:
            status_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = status_path.with_suffix(status_path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, status_path)
        except Exception as e:
            logger.debug("Failed writing worker status file %s: %s", status_path, e)

    def _sync_worker_status(self) -> dict[str, Any] | None:
        path = self._worker_status_path
        if path is None or not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        ts = data.get("task_status")
        if isinstance(ts, dict):
            for k in (
                "current_task",
                "current_task_name",
                "last_result",
                "last_exit_code",
                "last_error",
                "cloud_quota",
                "finished_at",
            ):
                if k in ts and ts[k] is not None:
                    self.task_status[k] = ts[k]
        cs = data.get("cloud_status")
        if isinstance(cs, dict):
            self._worker_cloud_status = cs
            cs_quota = cs.get("cloud_quota")
            if (
                self.task_status.get("cloud_quota") is None
                and isinstance(cs_quota, dict)
                and cs_quota.get("checked")
            ):
                self.task_status["cloud_quota"] = dict(cs_quota)
            if cs.get("state") == "maintenance" and cs.get("maintenance"):
                with self.cloud._lock:
                    self.cloud.state = "maintenance"
                    self.cloud.maintenance_info = cs.get("maintenance")
        return data

    def get_task_status(self) -> dict[str, Any]:
        active_cloud = self._active_task_cloud()
        if self._is_worker_proc_alive():
            self._sync_worker_status()
        elif (
            self.task_status.get("running")
            and self.task_status.get("cloud_quota") is None
            and isinstance(getattr(active_cloud, "cloud_quota", None), dict)
            and active_cloud.cloud_quota.get("checked")
        ):
            self.task_status["cloud_quota"] = dict(active_cloud.cloud_quota)
        return dict(self.task_status)

    def get_cloud_status(self, *, live: bool = False, purpose: str = "task") -> dict[str, Any]:
        norm_purpose = str(purpose or "task").strip().lower()
        if norm_purpose == "login" and self.has_dedicated_login_browser():
            return self.login_cloud.inspect_state() if live else self.login_cloud.get_status()
        if self._is_worker_proc_alive():
            self._sync_worker_status()
            if isinstance(self._worker_cloud_status, dict):
                return dict(self._worker_cloud_status)
        active_cloud = self._active_task_cloud()
        return active_cloud.inspect_state() if live else active_cloud.get_status()

    def get_worker_preview_bytes(self) -> bytes | None:
        path = self._worker_preview_path
        if not self._is_worker_proc_alive() or path is None or not path.is_file():
            return None
        try:
            st = path.stat()
            if time.time() - st.st_mtime > 15.0:
                return None
            data = path.read_bytes()
            return data if data else None
        except OSError:
            return None

    def run_tasks_async(
        self,
        tasks: list[str | int],
        *,
        account_tag: str | None = None,
        exit_browser_after: bool = True,
        notify: bool = True,
        isolate_worker: bool | None = None,
    ) -> dict[str, Any]:
        pairs = self._resolve_task_selectors(tasks)
        class_names = [p[0] for p in pairs]
        zh_names = [p[1] for p in pairs]
        use_subprocess = self._should_isolate_task_worker(isolate_worker)
        with self._task_lock:
            if self.task_status["running"]:
                return {"started": False, "message": "已有任务正在运行中"}
            self._task_stop_event.clear()
            self._worker_cloud_status = None
            self._worker_generation += 1
            worker_gen = self._worker_generation
            run_id = uuid.uuid4().hex[:12]
            self.task_status.update(
                {
                    "running": True,
                    "run_id": run_id,
                    "current_task": None,
                    "current_task_name": None,
                    "queue": class_names,
                    "queue_names": zh_names,
                    "last_result": None,
                    "last_exit_code": None,
                    "last_error": "",
                    "cloud_quota": None,
                    "started_at": datetime.now().isoformat(timespec="seconds"),
                    "finished_at": None,
                }
            )
            target_fn = self._run_tasks_subprocess_worker if use_subprocess else self._run_tasks_worker
            self._task_thread = threading.Thread(
                target=target_fn,
                args=(pairs, account_tag, exit_browser_after, notify),
                kwargs={"worker_gen": worker_gen},
                daemon=True,
                name="HeadlessTaskWorker",
            )
            self._task_thread.start()
            return {
                "started": True,
                "run_id": run_id,
                "isolated_worker": use_subprocess,
                "queue": class_names,
                "queue_names": zh_names,
                "message": f"已启动任务：{'、'.join(zh_names)}",
            }

    def _run_tasks_subprocess_worker(
        self,
        task_pairs: list[tuple[str, str]],
        account_tag: str | None,
        exit_browser_after: bool,
        notify: bool,
        *,
        worker_gen: int | None = None,
    ) -> int:
        tag = account_tag or (self.settings_store.get().get("cloud") or {}).get("account_tag") or "default"
        if self._browser_capture is not None:
            logger.info("Closing server browser before handing off profile '%s' to isolated worker...", tag)
            self.stop_browser(purpose="task")
        if self._ok_instance is not None:
            self.shutdown_ok()

        self.logs_dir.mkdir(parents=True, exist_ok=True)
        run_id = f"{os.getpid()}_{int(time.time() * 1000)}"
        status_path = self.logs_dir / f".worker_status_{run_id}.json"
        preview_path = self.logs_dir / f".worker_preview_{run_id}.jpg"
        self._worker_status_path = status_path
        self._worker_preview_path = preview_path
        self._worker_cloud_status = None

        cmd = [
            sys.executable,
            str(self.repo_root / "main_headless.py"),
            "--worker",
            "--exit",
            "--settings-path",
            str(self.settings_store.path),
            "--configs-dir",
            str(self.configs_dir),
            "--logs-dir",
            str(self.logs_dir),
            "--status-file",
            str(status_path),
            "--preview-file",
            str(preview_path),
            "--account",
            str(tag),
        ]
        if not notify:
            cmd.append("--no-notify")
        for cls_name, _ in task_pairs:
            cmd.extend(["--task", str(cls_name)])

        worker_env = dict(os.environ)
        ensure_loopback_no_proxy(worker_env)

        exit_code = EXIT_ERROR
        try:
            popen_kwargs: dict[str, Any] = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "bufsize": 1,
                "cwd": str(self.repo_root),
                "env": worker_env,
            }
            if os.name != "nt":
                popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(cmd, **popen_kwargs)
            self._worker_proc = proc
            if proc.stdout is not None:
                for raw_line in proc.stdout:
                    line = raw_line.rstrip("\r\n")
                    if line:
                        self.log_buffer.append_raw(line, logger_name="worker")
                    self._sync_worker_status()
            exit_code = int(proc.wait())
            final_data = self._sync_worker_status()
            if self._task_stop_event.is_set():
                self.task_status.update(
                    {
                        "last_result": "cancelled",
                        "last_exit_code": EXIT_CANCELLED,
                        "last_error": "任务已中止",
                    }
                )
                exit_code = EXIT_CANCELLED
            elif final_data is None:
                err_msg = f"隔离任务进程异常退出 (exit_code={exit_code})"
                self.task_status.update(
                    {
                        "last_result": "error",
                        "last_exit_code": exit_code if exit_code != 0 else EXIT_ERROR,
                        "last_error": err_msg,
                    }
                )
                if notify:
                    self.notifier.notify("task_error", "OK-EF 云游戏任务执行异常", err_msg, account_tag=tag)
            else:
                if self.task_status.get("last_result") is None:
                    self.task_status["last_result"] = "success" if exit_code == EXIT_OK else "error"
                self.task_status["last_exit_code"] = exit_code
        except Exception as err:
            exit_code = EXIT_ERROR
            logger.exception("Failed running isolated task worker: %s", err)
            self.task_status.update({"last_result": "error", "last_exit_code": EXIT_ERROR, "last_error": str(err)})
            if notify:
                self.notifier.notify("task_error", "OK-EF 云游戏任务启动失败", str(err), account_tag=tag)
        finally:
            self._worker_proc = None
            self._worker_cloud_status = None
            if worker_gen is None or worker_gen == self._worker_generation:
                self.task_status.update(
                    {
                        "running": False,
                        "current_task": None,
                        "current_task_name": None,
                        "finished_at": self.task_status.get("finished_at") or datetime.now().isoformat(timespec="seconds"),
                    }
                )
            for p in (status_path, preview_path):
                try:
                    if p.exists():
                        p.unlink()
                except OSError:
                    pass
            self._worker_status_path = None
            self._worker_preview_path = None
            self._trim_process_memory()
        return exit_code

    def run_tasks_blocking(
        self,
        tasks: list[str | int],
        *,
        account_tag: str | None = None,
        exit_browser_after: bool = True,
        notify: bool = True,
        status_file: str | Path | None = None,
        preview_file: str | Path | None = None,
    ) -> int:
        pairs = self._resolve_task_selectors(tasks)
        self._task_stop_event.clear()
        self.task_status.update(
            {
                "running": True,
                "run_id": uuid.uuid4().hex[:12],
                "current_task": None,
                "current_task_name": None,
                "queue": [p[0] for p in pairs],
                "queue_names": [p[1] for p in pairs],
                "last_result": None,
                "last_exit_code": None,
                "last_error": "",
                "cloud_quota": None,
                "started_at": datetime.now().isoformat(timespec="seconds"),
                "finished_at": None,
            }
        )
        return self._run_tasks_worker(
            pairs,
            account_tag,
            exit_browser_after,
            notify,
            status_path=Path(status_file) if status_file else None,
            preview_path=Path(preview_file) if preview_file else None,
        )

    def _run_tasks_worker(
        self,
        task_pairs: list[tuple[str, str]],
        account_tag: str | None,
        exit_browser_after: bool,
        notify: bool,
        *,
        status_path: Path | None = None,
        preview_path: Path | None = None,
        worker_gen: int | None = None,
    ) -> int:
        tag = account_tag or (self.settings_store.get().get("cloud") or {}).get("account_tag") or "default"
        exit_code = EXIT_OK
        preview_stop = threading.Event()
        preview_thread: threading.Thread | None = None

        if preview_path is not None:
            def _preview_loop() -> None:
                while not preview_stop.is_set() and not self.exit_event.is_set():
                    cap = self._browser_capture
                    if cap is not None and cap.connected():
                        try:
                            jpg = cap.capture_jpeg(quality=65, width=1280)
                            if jpg:
                                preview_path.parent.mkdir(parents=True, exist_ok=True)
                                tmp = preview_path.with_suffix(preview_path.suffix + ".tmp")
                                tmp.write_bytes(jpg)
                                os.replace(tmp, preview_path)
                        except Exception:
                            pass
                    self._write_worker_status(status_path)
                    preview_stop.wait(timeout=1.5)

            preview_thread = threading.Thread(target=_preview_loop, daemon=True, name="WorkerPreview")
            preview_thread.start()

        try:
            def _on_quota_update(quota: dict[str, Any]) -> None:
                if isinstance(quota, dict) and quota.get("checked"):
                    self.task_status["cloud_quota"] = dict(quota)
                    self._write_worker_status(status_path)

            self._write_worker_status(status_path)
            eff_mode, sidecar_url, sidecar_token = self._resolve_task_transport_mode()
            if eff_mode == "native":
                _, active_cloud = self._start_native_task_session(
                    account_tag=tag,
                    sidecar_url=sidecar_url,
                    sidecar_token=sidecar_token,
                )
            else:
                self.ensure_browser_started(account_tag=tag, persist_tag=False)
                active_cloud = self.cloud
            self._write_worker_status(status_path)
            enter_kwargs: dict[str, Any] = {"stop_event": self._task_stop_event, "account_tag": tag}
            try:
                sig = inspect.signature(active_cloud.enter_game)
                if "on_quota" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                ):
                    enter_kwargs["on_quota"] = _on_quota_update
            except (TypeError, ValueError):
                pass
            enter_res = active_cloud.enter_game(**enter_kwargs)
            if (
                isinstance(getattr(active_cloud, "cloud_quota", None), dict)
                and active_cloud.cloud_quota.get("checked")
            ):
                self.task_status["cloud_quota"] = dict(active_cloud.cloud_quota)
            self._write_worker_status(status_path)
            if not enter_res.get("ok"):
                raise RuntimeError(enter_res.get("message") or "未能进入《云·终末地》")

            ok_inst = self.ensure_ok_initialized()
            for task_selector, zh_name in task_pairs:
                if self._task_stop_event.is_set() or self.exit_event.is_set():
                    break
                if active_cloud.state == "maintenance" or self.cloud.state == "maintenance":
                    break
                self.llm_vision.reset_task_budget()
                self.task_status["current_task"] = task_selector
                self.task_status["current_task_name"] = zh_name
                self._write_worker_status(status_path)
                logger.info("Starting OK-EF task: %s (%s)", zh_name, task_selector)
                self._execute_single_ok_task(ok_inst, task_selector)
                if active_cloud.state == "maintenance" or self.cloud.state == "maintenance":
                    break
                logger.info("Finished OK-EF task: %s (%s)", zh_name, task_selector)

            if active_cloud.state == "maintenance" or self.cloud.state == "maintenance":
                exit_code = EXIT_MAINTENANCE
                self.task_status.update(
                    {
                        "last_result": "maintenance",
                        "last_exit_code": EXIT_MAINTENANCE,
                        "last_error": self.task_status.get("last_error") or active_cloud.detail or self.cloud.detail or "服务器维护中",
                    }
                )
            elif self._task_stop_event.is_set() or self.exit_event.is_set():
                exit_code = EXIT_CANCELLED
                self.task_status.update(
                    {
                        "last_result": "cancelled",
                        "last_exit_code": EXIT_CANCELLED,
                        "last_error": "任务已中止",
                    }
                )
            else:
                exit_code = EXIT_OK
                self.task_status.update(
                    {
                        "last_result": "success",
                        "last_exit_code": EXIT_OK,
                        "last_error": "",
                    }
                )
                if notify:
                    self.notifier.notify(
                        "task_finish",
                        "OK-EF 云游戏任务已完成",
                        f"已完成任务：{'、'.join(p[1] for p in task_pairs)}",
                        account_tag=tag,
                    )
        except ServerMaintenanceError as err:
            exit_code = EXIT_MAINTENANCE
            self.handle_maintenance(err, account_tag=tag)
        except CloudPlaytimeExhaustedError as err:
            exit_code = EXIT_NO_PLAYTIME
            active_cloud = self._active_task_cloud()
            quota = err.cloud_quota or (
                dict(active_cloud.cloud_quota) if isinstance(getattr(active_cloud, "cloud_quota", None), dict) else {}
            )
            if quota:
                self.task_status["cloud_quota"] = dict(quota)
            err_msg = str(err) or CLOUD_NO_PLAYTIME_MESSAGE
            logger.warning("Cloud playtime exhausted; aborting task cleanly: %s", err_msg)
            self.task_status.update(
                {
                    "last_result": "no_playtime",
                    "last_exit_code": EXIT_NO_PLAYTIME,
                    "last_error": err_msg,
                }
            )
            if notify:
                self.notifier.notify("no_playtime", "《云·终末地》可用游戏时长为 0，已自动停止任务", err_msg, account_tag=tag)
        except CloudLoginRequiredError as err:
            exit_code = EXIT_LOGIN_REQUIRED
            logger.warning("Cloud login required: %s", err)
            self.task_status.update(
                {
                    "last_result": "login_required",
                    "last_exit_code": EXIT_LOGIN_REQUIRED,
                    "last_error": str(err),
                }
            )
            if notify:
                self.notifier.notify("login_required", "《云·终末地》登录态已过期", str(err), account_tag=tag)
        except CloudSessionDisconnectedError as err:
            exit_code = EXIT_ERROR
            logger.error("Cloud session disconnected; aborting task cleanly: %s", err)
            self.task_status.update(
                {
                    "last_result": "error",
                    "last_exit_code": EXIT_ERROR,
                    "last_error": str(err),
                }
            )
            if notify:
                self.notifier.notify("task_error", "《云·终末地》云游戏会话已断开", str(err), account_tag=tag)
        except Exception as err:
            if self._task_stop_event.is_set() or self.exit_event.is_set():
                exit_code = EXIT_CANCELLED
                self.task_status.update(
                    {
                        "last_result": "cancelled",
                        "last_exit_code": EXIT_CANCELLED,
                        "last_error": "任务已中止",
                    }
                )
            else:
                exit_code = EXIT_ERROR
                logger.exception("Task execution failed: %s", err)
                self.task_status.update(
                    {
                        "last_result": "error",
                        "last_exit_code": EXIT_ERROR,
                        "last_error": str(err),
                    }
                )
                if notify:
                    self.notifier.notify("task_error", "OK-EF 云游戏任务执行异常", str(err), account_tag=tag)
        finally:
            preview_stop.set()
            if preview_thread is not None and preview_thread.is_alive():
                preview_thread.join(timeout=2.0)
            is_current_worker = worker_gen is None or worker_gen == self._worker_generation
            if is_current_worker and (
                exit_browser_after
                or self._task_stop_event.is_set()
                or self.exit_event.is_set()
                or self.task_status.get("last_result") == "no_playtime"
            ):
                # Stop OK/TaskExecutor BEFORE closing browser & clearing dm.capture_method so
                # background trigger tasks (e.g. AutoInteractionTask) never hit NoneType.height.
                try:
                    self.shutdown_ok()
                except Exception as e:
                    logger.warning("Post-task shutdown_ok error: %s", e)
                try:
                    self.stop_browser(purpose="task")
                except Exception as e:
                    logger.warning("Post-task stop_browser error: %s", e)
            if is_current_worker:
                self.task_status.update(
                    {
                        "running": False,
                        "current_task": None,
                        "current_task_name": None,
                        "finished_at": datetime.now().isoformat(timespec="seconds"),
                    }
                )
            self._write_worker_status(status_path, exit_code=exit_code)
        return exit_code

    def _execute_single_ok_task(self, ok_inst: Any, task_selector: str | int) -> None:
        task_obj, is_trigger = ok_inst.get_task(task_selector)
        if hasattr(ok_inst, "exit_event") and ok_inst.exit_event.is_set():
            ok_inst.exit_event.clear()

        if is_trigger:
            ok_inst.run_trigger_task(task_obj)
            return

        captured_error: list[BaseException] = []
        orig_run = getattr(task_obj, "run", None)
        wrapped_run = False
        if callable(orig_run):
            def _wrapped_run(*args: Any, **kwargs: Any) -> Any:
                try:
                    return orig_run(*args, **kwargs)
                except BaseException as exc:
                    captured_error.append(exc)
                    raise

            try:
                setattr(task_obj, "run", _wrapped_run)
                wrapped_run = True
            except Exception:
                wrapped_run = False

        try:
            sc = ok_inst.headless_app.start_controller
            try:
                sc._last_headless_device_error = ""
            except Exception:
                pass
            started = sc.do_start(task_obj, exit_after=False)
            if not started:
                detail = str(getattr(sc, "_last_headless_device_error", "") or "").strip()
                base_msg = f"Start task failed: {getattr(task_obj, 'name', task_selector)}"
                raise RuntimeError(f"{base_msg}: {detail}" if detail else base_msg)

            executor = ok_inst.task_executor
            disconnect_error: CloudSessionDisconnectedError | None = None
            health_interval = max(0.05, float(getattr(self, "TASK_HEALTH_CHECK_INTERVAL", 4.0) or 4.0))
            next_health_check = time.monotonic() + health_interval
            active_cloud = self._active_task_cloud()
            health_fn = getattr(active_cloud, "check_runtime_session_health", None)
            while not self.exit_event.is_set() and not self._task_stop_event.is_set():
                if active_cloud.state == "maintenance" or self.cloud.state == "maintenance":
                    break
                if not getattr(task_obj, "enabled", False) and getattr(executor, "current_task", None) is not task_obj:
                    break
                now_mono = time.monotonic()
                if callable(health_fn) and now_mono >= next_health_check:
                    next_health_check = now_mono + health_interval
                    try:
                        health = health_fn()
                    except Exception as health_err:
                        logger.debug("In-task cloud health check failed: %s", health_err)
                        health = None
                    if isinstance(health, dict) and health.get("healthy") is False:
                        kind = str(health.get("kind") or "")
                        if kind == "maintenance" or active_cloud.state == "maintenance" or self.cloud.state == "maintenance":
                            break
                        reason = str(health.get("reason") or "云游戏会话已断开")
                        marker = str(health.get("marker") or "")
                        logger.error(
                            "Cloud session unhealthy during task %s (kind=%s, marker=%r): %s; stopping executor.",
                            getattr(task_obj, "name", task_selector),
                            kind,
                            marker,
                            reason,
                        )
                        disconnect_error = CloudSessionDisconnectedError(reason, detail=marker)
                        self._stop_ok_executor(force=True)
                        stop_wait_until = time.monotonic() + 1.5
                        while (
                            time.monotonic() < stop_wait_until
                            and getattr(executor, "current_task", None) is task_obj
                        ):
                            time.sleep(0.05)
                        break
                time.sleep(min(0.5, health_interval))
        finally:
            if wrapped_run:
                try:
                    setattr(task_obj, "run", orig_run)
                except Exception:
                    pass

        if disconnect_error is not None and not self._task_stop_event.is_set() and not self.exit_event.is_set():
            raise disconnect_error

        if captured_error and not self._task_stop_event.is_set() and not self.exit_event.is_set():
            err = captured_error[0]
            if isinstance(err, Exception):
                raise err
            raise RuntimeError(str(err))

    def stop_tasks(self, *, join_timeout: float = 6.0) -> dict[str, Any]:
        self._task_stop_event.set()
        proc = self._worker_proc
        if proc is not None and proc.poll() is None:
            self._terminate_worker_proc(proc, terminate_timeout=3.0, kill_timeout=2.0)
        self._stop_ok_executor(force=True)
        worker_thread = self._task_thread
        total_join = max(0.0, float(join_timeout))
        if (
            worker_thread is not None
            and worker_thread.is_alive()
            and threading.current_thread() is not worker_thread
        ):
            first_wait = min(2.5, total_join)
            worker_thread.join(timeout=first_wait)
            if worker_thread.is_alive():
                logger.warning("In-process OK-EF task worker still alive after %.1fs; forcing browser/OK teardown.", first_wait)
                try:
                    self.shutdown_ok()
                except Exception as e:
                    logger.debug("Forced shutdown_ok during stop_tasks failed: %s", e)
                try:
                    self.stop_browser(purpose="task")
                except Exception as e:
                    logger.debug("Forced stop_browser during stop_tasks failed: %s", e)
                rem = max(0.0, total_join - first_wait)
                if rem > 0:
                    worker_thread.join(timeout=rem)
        if self._ok_instance is not None:
            try:
                self.shutdown_ok()
            except Exception as e:
                logger.debug("Post-stop shutdown_ok failed: %s", e)
        if self._browser_capture is not None:
            try:
                self.stop_browser(purpose="task")
            except Exception as e:
                logger.debug("Post-stop stop_browser failed: %s", e)
        with self._task_lock:
            if (
                worker_thread is not None
                and worker_thread.is_alive()
                and threading.current_thread() is not worker_thread
            ):
                self._worker_generation += 1
            if self.task_status.get("running"):
                self.task_status["running"] = False
                self.task_status["current_task"] = None
                self.task_status["current_task_name"] = None
                if self.task_status.get("last_result") is None:
                    self.task_status["last_result"] = "cancelled"
                    self.task_status["last_exit_code"] = EXIT_CANCELLED
                    self.task_status["last_error"] = "任务已中止"
                self.task_status["finished_at"] = (
                    self.task_status.get("finished_at") or datetime.now().isoformat(timespec="seconds")
                )
        return dict(self.task_status)

    # ── Native task config files (configs/*.json) ──

    def list_ok_configs(self) -> list[str]:
        if not self.configs_dir.is_dir():
            return []
        return sorted(
            p.stem
            for p in self.configs_dir.glob("*.json")
            if p.name != self.settings_store.path.name
        )

    def _safe_config_path(self, name: str) -> Path:
        from urllib.parse import unquote

        decoded = unquote(name or "")
        if not decoded or "/" in decoded or "\\" in decoded or ".." in decoded:
            raise ValueError("Invalid config name")
        target = (self.configs_dir / f"{decoded}.json").resolve()
        if target.parent != self.configs_dir.resolve():
            raise ValueError("Invalid config name")
        return target

    def get_ok_config(self, name: str) -> dict[str, Any] | None:
        path = self._safe_config_path(name)
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def update_ok_config(self, name: str, data: dict[str, Any]) -> dict[str, Any]:
        path = self._safe_config_path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return data

    # ── SRA/OKWW-aligned Operator remote call interface ──

    _OPERATOR_DOCS: dict[str, str] = {
        "click": "点击坐标: {x: float, y: float, button?: 'left'|'right'|'middle', delay_ms?: int}",
        "pointer": "底层鼠标事件: {action: 'down'|'move'|'up', x: float, y: float, button?: str}",
        "drag": "平滑拖拽(适合滑块/地图): {x1: float, y1: float, x2: float, y2: float, duration_ms?: int, steps?: int}",
        "mouse_delta": "3D视角相对鼠标位移: {dx: int, dy: int, steps?: int, delay?: float}",
        "wheel": "滚轮滚动: {x: float, y: float, delta_y: float, delta_x?: float}",
        "press_key": "按键: {key: str, action?: 'press'|'down'|'up', delay_ms?: int}",
        "type_text": "输入文本: {text: str, delay_ms?: int}",
        "goto": "跳转 URL: {url: str}",
        "reload": "刷新当前页面: {}",
        "check_maintenance": "立即执行网页维护状态检查: {confirm?: bool}",
        "llm_locate_prompt": "多模态 LLM 语义定位: {prompt: str}",
        "llm_analyze": "多模态 LLM 画面分析: {question: str}",
    }

    def operator_list(self) -> list[str]:
        return sorted(self._OPERATOR_DOCS.keys())

    def operator_help(self, method: str) -> dict[str, str] | None:
        doc = self._OPERATOR_DOCS.get(method)
        if doc is None:
            return None
        return {"method": method, "description": doc}

    def operator_call(self, method: str, params: dict[str, Any] | None = None) -> tuple[bool, str, Any]:
        p = params or {}
        purpose = str(p.get("purpose", "task") or "task").strip().lower()
        if method == "check_maintenance":
            target_cloud = self.get_login_cloud() if purpose == "login" else self.cloud
            excerpt = target_cloud.check_web_maintenance(confirm=bool(p.get("confirm", False)))
            return True, "ok", {"is_maintenance": bool(excerpt), "detail": excerpt or ""}

        cap = self.get_login_capture() if purpose == "login" else self._browser_capture
        if cap is None or not cap.connected():
            return False, "无头浏览器尚未启动", None

        try:
            if method == "click":
                ok = cap.remote_click(p["x"], p["y"], button=p.get("button", "left"), delay_ms=p.get("delay_ms", 30))
                return ok, "ok" if ok else "click failed", {"clicked": ok}
            if method == "pointer":
                ok = cap.remote_pointer(p["action"], p["x"], p["y"], button=p.get("button", "left"))
                return ok, "ok" if ok else "pointer failed", {"ok": ok}
            if method == "drag":
                ok = cap.remote_drag(
                    p["x1"],
                    p["y1"],
                    p["x2"],
                    p["y2"],
                    duration_ms=int(p.get("duration_ms", 350)),
                    steps=int(p.get("steps", 16)),
                    button=p.get("button", "left"),
                )
                return ok, "ok" if ok else "drag failed", {"ok": ok}
            if method == "mouse_delta":
                ok = cap.remote_mouse_delta(
                    int(p.get("dx", 0)),
                    int(p.get("dy", 0)),
                    steps=int(p.get("steps", 5)),
                    delay=float(p.get("delay", 0.005)),
                )
                return ok, "ok" if ok else "mouse_delta failed", {"ok": ok}
            if method == "wheel":
                ok = cap.remote_wheel(
                    p.get("x", -1), p.get("y", -1), delta_y=p.get("delta_y", 0), delta_x=p.get("delta_x", 0)
                )
                return ok, "ok" if ok else "wheel failed", {"ok": ok}
            if method == "press_key":
                ok = cap.remote_key(p["key"], action=p.get("action", "press"), delay_ms=int(p.get("delay_ms", 30)))
                return ok, "ok" if ok else "press_key failed", {"ok": ok}
            if method == "type_text":
                ok = cap.remote_type_text(p["text"], delay_ms=int(p.get("delay_ms", 20)))
                return ok, "ok" if ok else "type_text failed", {"ok": ok}
            if method == "goto":
                ok = cap.goto_url(p["url"])
                return ok, "ok" if ok else "goto failed", {"url": cap.get_current_url()}
            if method == "reload":
                ok = cap.reload_page()
                return ok, "ok" if ok else "reload failed", {"url": cap.get_current_url()}
            if method == "llm_locate_prompt":
                shot = cap.capture_jpeg(quality=85)
                if not shot:
                    return False, "截图失败", None
                res = self.llm_vision.locate_by_prompt(str(p.get("prompt", "")), shot)
                return True, "ok", res.to_dict(cap.width, cap.height)
            if method == "llm_analyze":
                shot = cap.capture_jpeg(quality=85)
                if not shot:
                    return False, "截图失败", None
                ans = self.llm_vision.analyze_screen(shot, str(p.get("question", "")))
                return True, "ok", ans
            return False, f"Unknown operator method: {method}", None
        except Exception as e:
            return False, str(e), None

    def vision_locate(
        self,
        *,
        prompt: str = "",
        template_name: str = "",
        template_base64: str = "",
    ) -> dict[str, Any]:
        cap = self._browser_capture
        if cap is None or not cap.connected():
            raise RuntimeError("无头浏览器未启动")
        shot = cap.capture_jpeg(quality=85)
        if not shot:
            raise RuntimeError("无法获取当前浏览器截图")

        if template_base64:
            import base64

            tpl_bytes = base64.b64decode(template_base64)
            res = self.llm_vision.locate(tpl_bytes, shot, description=prompt, label=template_name or "api_template")
            return res.to_dict(cap.width, cap.height)

        if template_name:
            tpl_path = Path("assets") / "images" / f"{template_name}.png"
            if not tpl_path.is_file():
                tpl_path = Path(template_name)
            if tpl_path.is_file():
                res = self.llm_vision.locate(
                    tpl_path.read_bytes(), shot, description=prompt or template_name, label=template_name
                )
                return res.to_dict(cap.width, cap.height)

        if not prompt:
            raise ValueError("必须提供 prompt、template_name 或 template_base64")
        res = self.llm_vision.locate_by_prompt(prompt, shot, label="api_prompt")
        return res.to_dict(cap.width, cap.height)

    def vision_analyze(self, question: str) -> dict[str, Any]:
        cap = self._browser_capture
        if cap is None or not cap.connected():
            raise RuntimeError("无头浏览器未启动")
        shot = cap.capture_jpeg(quality=85)
        if not shot:
            raise RuntimeError("无法获取当前浏览器截图")
        return self.llm_vision.analyze_screen(shot, question)

    def get_system_info(self) -> dict[str, Any]:
        settings = self.settings_store.get()
        cloud_cfg = settings.get("cloud") or {}
        worker_alive = self._is_worker_proc_alive()
        return {
            "plugin_version": PLUGIN_VERSION,
            "platform": sys.platform,
            "python": platform.python_version(),
            "pid": os.getpid(),
            "ok_initialized": self._ok_instance is not None,
            "transport_mode": validate_transport_mode(cloud_cfg.get("transport_mode"), default="browser"),
            "active_transport_mode": self._active_transport_mode,
            "worker_isolated": self._should_isolate_task_worker(),
            "worker_pid": self._worker_proc.pid if (worker_alive and self._worker_proc is not None) else None,
            "cloud": self.get_cloud_status(live=False),
            "login_browser_dedicated": self.has_dedicated_login_browser(),
            "login_cloud": self.get_login_cloud().get_status(),
            "task": self.get_task_status(),
            "llm_vision_enabled": self.llm_vision.enabled,
            "llm_vision_model": self.llm_vision.model,
            "scheduler": settings.get("scheduler"),
        }

    def shutdown(self) -> None:
        logger.info("Shutting down HeadlessRuntime...")
        self.exit_event.set()
        self.stop_tasks()
        self.shutdown_ok()
        self.stop_browser()
        if self._hooks_installed:
            uninstall_hooks()
            self._hooks_installed = False
        release_posix_mutex()
