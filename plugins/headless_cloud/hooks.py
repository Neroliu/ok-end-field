"""Reversible runtime hooks wiring the headless cloud plugin into ok-script 2.x & ok-end-field.

Zero upstream files are modified. Hooks are only active when started via ``main_headless.py``
and can be cleanly restored with ``uninstall_hooks()``.
"""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path
from typing import Any, Callable

from plugins.headless_cloud import ServerMaintenanceError
from plugins.headless_cloud.browser_interaction import EfBrowserInteraction
from plugins.headless_cloud.headless_browser import HeadlessBrowserCaptureMethod
from plugins.headless_cloud.native_stream import NativeStreamCaptureMethod, NativeStreamInteraction

logger = logging.getLogger("headless_cloud.hooks")

_CAPTURE_CLASSES = (HeadlessBrowserCaptureMethod, NativeStreamCaptureMethod)
_ORIGINALS: dict[tuple[Any, str], Any] = {}
_ACTIVE = False
_ACTIVE_CAPTURE_GETTER: Callable[[], Any] | None = None

# Narrow grayscale fallback bounds for tiny icons (e.g. 17x13 fL.give_gift) whose
# 4:2:0 WebRTC chroma subsampling degrades BGR TM_CCOEFF_NORMED from ~0.82 to ~0.78.
TINY_CHROMA_FALLBACK_MAX_DIM = 24
TINY_CHROMA_FALLBACK_MIN_GRAY_THRESHOLD = 0.81
TINY_CHROMA_FALLBACK_MAX_ORIG_THRESHOLD = 0.85
TINY_CHROMA_FALLBACK_MAX_LAB_AB_DIFF = 18.0


def _mark_hook(replacement: Any, original: Any) -> Any:
    """Tag a hook wrapper with its true underlying original for safe re-patching & restoration."""
    true_orig = getattr(original, "_headless_hook_origin", original)
    try:
        setattr(replacement, "_headless_hook_origin", true_orig)
    except Exception:
        pass
    return replacement


def _patch(obj: Any, attr: str, replacement: Any) -> None:
    key = (obj, attr)
    if key not in _ORIGINALS:
        cur = getattr(obj, attr)
        _ORIGINALS[key] = getattr(cur, "_headless_hook_origin", cur)
    setattr(obj, attr, replacement)


def _get_original(obj: Any, attr: str) -> Any:
    if (obj, attr) in _ORIGINALS:
        return _ORIGINALS[(obj, attr)]
    cur = getattr(obj, attr)
    return getattr(cur, "_headless_hook_origin", cur)


def _rebind_imported_symbol(
    original: Any,
    replacement: Any,
    *,
    module_prefixes: tuple[str, ...] = ("src.",),
) -> int:
    """Rebind already-imported ``from ... import ...`` references in loaded upstream modules.

    Matches both the exact original function and any prior hook wrapper derived from it.
    Every rebinding goes through ``_patch()`` so ``uninstall_hooks()`` restores exact originals.
    """
    _mark_hook(replacement, original)
    rebound = 0
    for mod_name, mod in list(sys.modules.items()):
        if mod is None or not mod_name.startswith(module_prefixes):
            continue
        mod_dict = getattr(mod, "__dict__", None)
        if not isinstance(mod_dict, dict):
            continue
        for attr_name, attr_val in list(mod_dict.items()):
            if attr_val is original or getattr(attr_val, "_headless_hook_origin", None) is original:
                _patch(mod, attr_name, replacement)
                rebound += 1
    return rebound


def uninstall_hooks() -> None:
    """Restore every monkey-patched attribute to its exact original object."""
    global _ACTIVE, _ACTIVE_CAPTURE_GETTER
    for (obj, attr), orig in list(_ORIGINALS.items()):
        try:
            setattr(obj, attr, orig)
        except Exception:
            pass
    # Also restore any `from ... import ...` bindings created while hooks were active
    for mod_name, mod in list(sys.modules.items()):
        if mod is None or not mod_name.startswith("src."):
            continue
        mod_dict = getattr(mod, "__dict__", None)
        if not isinstance(mod_dict, dict):
            continue
        for attr_name, attr_val in list(mod_dict.items()):
            true_orig = getattr(attr_val, "_headless_hook_origin", None)
            if true_orig is not None:
                try:
                    setattr(mod, attr_name, true_orig)
                except Exception:
                    pass
    _ORIGINALS.clear()
    _ACTIVE = False
    _ACTIVE_CAPTURE_GETTER = None
    logger.debug("Uninstalled headless cloud runtime hooks.")


def are_hooks_installed() -> bool:
    return _ACTIVE


def _get_active_capture() -> Any:
    if _ACTIVE_CAPTURE_GETTER is not None:
        try:
            cap = _ACTIVE_CAPTURE_GETTER()
            if cap is not None:
                return cap
        except Exception:
            pass
    try:
        from ok import og

        cm = getattr(getattr(og, "device_manager", None), "capture_method", None)
        if isinstance(cm, _CAPTURE_CLASSES):
            return cm
    except Exception:
        pass
    return None


def install_non_gui_upstream_patches() -> list[str]:
    """Selectively install non-GUI business patches from ok-end-field's src/patches/."""
    applied: list[str] = []
    patch_specs = [
        ("src.patches.pre_config_patch", "install_pre_config_patch"),
        ("src.patches.no_frame_task_patch", "install_no_frame_task_patch"),
        ("src.patches.ocr_text_fix_patch", "install_ocr_text_fix_patch"),
        ("src.patches.enemy_direction_recovery_patch", "install_enemy_direction_recovery_patch"),
        ("src.patches.timed_enemy_absence_stability_patch", "install_timed_enemy_absence_stability_patch"),
        ("src.patches.timed_team_detection_patch", "install_timed_team_detection_patch"),
        ("src.patches.combat_decision_trace_patch", "install_combat_decision_trace_patch"),
        ("src.patches.position_service_patch", "install_position_service_patch"),
    ]
    for mod_name, fn_name in patch_specs:
        try:
            mod = __import__(mod_name, fromlist=[fn_name])
            fn = getattr(mod, fn_name, None)
            if callable(fn):
                fn()
                applied.append(fn_name)
        except Exception as e:
            logger.debug("Skipped optional upstream patch %s.%s: %s", mod_name, fn_name, e)
    return applied


def install_hooks(
    *,
    maintenance_checker: Callable[[list[Any], Any], str | None] | None = None,
    on_maintenance: Callable[[ServerMaintenanceError], None] | None = None,
    llm_vision_getter: Callable[[], Any] | None = None,
    on_browser_created: Callable[[HeadlessBrowserCaptureMethod], None] | None = None,
    capture_getter: Callable[[], HeadlessBrowserCaptureMethod | None] | None = None,
    browser_exit_event: Any = None,
    logs_dir: str | Path | None = None,
) -> dict[str, bool]:
    """Install all zero-invasion runtime hooks into ok-script and ok-end-field."""
    global _ACTIVE, _ACTIVE_CAPTURE_GETTER
    _ACTIVE_CAPTURE_GETTER = capture_getter
    installed: dict[str, bool] = {}

    # 0. Redirect ok-script logger file paths (logs / logs/*) into logs_dir instead of repo_dir
    if logs_dir is not None:
        try:
            import ok.util.logger as ok_logger

            orig_get_rel = getattr(ok_logger, "get_relative_path", None)
            if callable(orig_get_rel):
                target_logs_dir = Path(logs_dir).resolve()

                def _redirected_logger_path(*paths: Any) -> str:
                    joined = "/".join(str(p).replace("\\", "/").strip("/") for p in paths if str(p))
                    if joined == "logs":
                        target_logs_dir.mkdir(parents=True, exist_ok=True)
                        return str(target_logs_dir)
                    if joined.startswith("logs/"):
                        rel = joined[len("logs/"):]
                        out = target_logs_dir / rel
                        out.parent.mkdir(parents=True, exist_ok=True)
                        return str(out)
                    return orig_get_rel(*paths)

                _patch(ok_logger, "get_relative_path", _redirected_logger_path)
                installed["ok_logger_path"] = True
        except Exception as e:
            logger.debug("Skipping ok.util.logger path hook: %s", e)
            installed["ok_logger_path"] = False

    # 1. Linux process mutex, shortcut, and screenshot font guards in ok-script
    if sys.platform != "win32":
        try:
            import ok.util.process as ok_process
            from plugins.headless_cloud.win32_compat import posix_check_mutex

            _patch(ok_process, "check_mutex", posix_check_mutex)
            installed["posix_mutex"] = True
        except Exception as e:
            logger.debug("Skipping ok.util.process hook: %s", e)
            installed["posix_mutex"] = False

        try:
            import ok.util.shortcut as ok_shortcut

            _patch(ok_shortcut, "create_app_shortcut", lambda *a, **kw: None)
            installed["shortcut_noop"] = True
        except Exception as e:
            logger.debug("Skipping ok.util.shortcut hook: %s", e)
            installed["shortcut_noop"] = False

        try:
            import ok.core.screenshot as ok_screenshot

            orig_find_font = getattr(ok_screenshot, "find_first_existing_file", None)
            if callable(orig_find_font):
                def _safe_find_first_existing_file(filenames: Any, directory: Any) -> str:
                    found = orig_find_font(filenames, directory)
                    return str(found) if found else ""

                _patch(ok_screenshot, "find_first_existing_file", _safe_find_first_existing_file)
                installed["screenshot_font_guard"] = True
        except Exception as e:
            logger.debug("Skipping ok.core.screenshot font guard: %s", e)
            installed["screenshot_font_guard"] = False

    # 2. DeviceManager headless browser registration & EfBrowserInteraction instantiation
    try:
        from ok.device.DeviceManager import DeviceManager

        orig_do_start = DeviceManager.do_start

        def _headless_update_browser_device(self_dm: Any) -> None:
            if not self_dm.browser_config:
                return
            width, height = self_dm.browser_config.get("resolution", (1920, 1080))
            nick = self_dm.browser_config.get("nick", "云·终末地 (Headless)")
            connected = False
            if isinstance(self_dm.capture_method, _CAPTURE_CLASSES):
                connected = self_dm.capture_method.connected()
            self_dm.device_dict["browser"] = {
                "address": self_dm.browser_config.get("url"),
                "imei": "browser",
                "device": "browser",
                "nick": nick,
                "width": width,
                "height": height,
                "connected": connected,
                "resolution": f"{width}x{height}",
            }

        def _headless_do_start(self_dm: Any, notify: bool = True) -> Any:
            preferred = self_dm.get_preferred_device()
            if preferred is None and "browser" in self_dm.device_dict:
                self_dm.config["preferred"] = "browser"
                preferred = self_dm.device_dict["browser"]

            if preferred and preferred.get("device") == "browser":
                if isinstance(self_dm.capture_method, NativeStreamCaptureMethod):
                    if not isinstance(self_dm.interaction, NativeStreamInteraction):
                        self_dm.interaction = NativeStreamInteraction(self_dm.capture_method)
                    else:
                        self_dm.interaction.capture = self_dm.capture_method
                    if not self_dm.capture_method.connected():
                        self_dm.capture_method.start_browser()
                    preferred["connected"] = self_dm.capture_method.connected()
                    if notify:
                        try:
                            from ok.core.events import communicate

                            communicate.adb_devices.emit(True)
                        except Exception:
                            pass
                    return None
                created_new = False
                if not isinstance(self_dm.capture_method, HeadlessBrowserCaptureMethod):
                    if self_dm.capture_method is not None:
                        try:
                            self_dm.capture_method.close()
                        except Exception:
                            pass
                    capture = HeadlessBrowserCaptureMethod(
                        self_dm.browser_config,
                        browser_exit_event if browser_exit_event is not None else self_dm.exit_event,
                        global_config=self_dm.global_config,
                    )
                    self_dm.capture_method = capture
                    created_new = True
                if not isinstance(self_dm.interaction, EfBrowserInteraction):
                    self_dm.interaction = EfBrowserInteraction(self_dm.capture_method)
                else:
                    self_dm.interaction.capture = self_dm.capture_method
                if not self_dm.capture_method.connected():
                    try:
                        self_dm.capture_method.start_browser()
                    except BaseException:
                        if created_new:
                            try:
                                self_dm.capture_method.close()
                            except Exception:
                                pass
                            self_dm.capture_method = None
                            if getattr(self_dm, "interaction", None) is not None and hasattr(self_dm.interaction, "capture"):
                                self_dm.interaction.capture = None
                        raise
                if created_new and on_browser_created is not None:
                    on_browser_created(self_dm.capture_method)
                preferred["connected"] = self_dm.capture_method.connected()
                if notify:
                    try:
                        from ok.core.events import communicate

                        communicate.adb_devices.emit(True)
                    except Exception:
                        pass
                return None
            return orig_do_start(self_dm, notify=notify)

        _patch(DeviceManager, "update_browser_device", _headless_update_browser_device)
        _patch(DeviceManager, "do_start", _headless_do_start)
        installed["device_manager"] = True
    except Exception as e:
        logger.debug("Skipping DeviceManager hook: %s", e)
        installed["device_manager"] = False

    # 2b. StartController.check_device_error: auto-start HeadlessBrowserCaptureMethod
    try:
        from ok.core.start_controller import StartController

        orig_check_device_error = StartController.check_device_error

        def _headless_check_device_error(self_sc: Any) -> Any:
            from ok import og

            self_sc._last_headless_device_error = ""
            cm = getattr(getattr(og, "device_manager", None), "capture_method", None)
            if isinstance(cm, NativeStreamCaptureMethod):
                if not cm.connected():
                    msg = "Native WebRTC stream session is not connected"
                    self_sc._last_headless_device_error = msg
                    logger.error(msg)
                    return msg
            elif isinstance(cm, HeadlessBrowserCaptureMethod) and not cm.connected():
                try:
                    cm.start_browser()
                except Exception as start_err:
                    msg = f"Headless browser start failed: {start_err}"
                    self_sc._last_headless_device_error = msg
                    logger.error(msg)
                    return msg
            err = orig_check_device_error(self_sc)
            if err:
                self_sc._last_headless_device_error = str(err)
            return err

        _patch(StartController, "check_device_error", _headless_check_device_error)
        installed["start_controller"] = True
    except Exception as e:
        logger.debug("Skipping StartController hook: %s", e)
        installed["start_controller"] = False

    # 3. Endfield Mouse.py hooks: route relative mouse deltas, smooth drags, and clicks to browser
    try:
        import src.interaction.Mouse as ef_mouse

        orig_delta = _get_original(ef_mouse, "active_and_send_mouse_delta")
        orig_drag = _get_original(ef_mouse, "smooth_drag")
        orig_down = _get_original(ef_mouse, "click_down")
        orig_up = _get_original(ef_mouse, "click_up")
        orig_run_pos = _get_original(ef_mouse, "run_at_window_pos")
        orig_run_win = _get_original(ef_mouse, "run_in_window")

        def _browser_mouse_delta(
            hwnd: Any,
            dx: int = 1,
            dy: int = 1,
            activate: bool = True,
            only_activate: bool = False,
            delay: float = 0.005,
            steps: int = 5,
        ) -> bool:
            cap = _get_active_capture()
            if cap is not None and cap.connected():
                if only_activate:
                    cap.focus_game_surface()
                    return True
                return bool(cap.remote_mouse_delta(int(dx), int(dy), steps=int(steps), delay=float(delay)))
            return orig_delta(hwnd, dx=dx, dy=dy, activate=activate, only_activate=only_activate, delay=delay, steps=steps)

        def _browser_smooth_drag(hwnd: Any, start: tuple[int, int], end: tuple[int, int], duration: float = 0.12) -> None:
            cap = _get_active_capture()
            if cap is not None and cap.connected():
                cap.remote_drag(
                    float(start[0]),
                    float(start[1]),
                    float(end[0]),
                    float(end[1]),
                    duration_ms=max(30, int(duration * 1000)),
                    steps=max(4, int(duration * 60)),
                )
                return
            orig_drag(hwnd, start, end, duration=duration)

        def _browser_click_down(hwnd: Any, x: int, y: int, key: str = "left") -> None:
            cap = _get_active_capture()
            if cap is not None and cap.connected():
                button = "right" if key == "right" else ("middle" if key == "middle" else "left")
                cap.remote_pointer("down", float(x), float(y), button=button)
                return
            orig_down(hwnd, x, y, key=key)

        def _browser_click_up(hwnd: Any, key: str = "left") -> None:
            cap = _get_active_capture()
            if cap is not None and cap.connected():
                button = "right" if key == "right" else ("middle" if key == "middle" else "left")
                cap.remote_pointer("up", -1.0, -1.0, button=button)
                return
            orig_up(hwnd, key=key)

        def _browser_run_at_window_pos(hwnd: Any, func: Any, x: int, y: int, sleep_time: float = 0.5, *args: Any, **kwargs: Any) -> Any:
            cap = _get_active_capture()
            if cap is not None and cap.connected():
                cap.remote_pointer("move", float(x), float(y))
                if sleep_time > 0:
                    time.sleep(sleep_time)
                res = func(*args, **kwargs)
                if sleep_time > 0:
                    time.sleep(sleep_time)
                return res
            return orig_run_pos(hwnd, func, x, y, sleep_time, *args, **kwargs)

        def _browser_run_in_window(hwnd: Any, func: Any, *args: Any, **kwargs: Any) -> Any:
            cap = _get_active_capture()
            if cap is not None and cap.connected():
                return func(*args, **kwargs)
            return orig_run_win(hwnd, func, *args, **kwargs)

        _patch(ef_mouse, "active_and_send_mouse_delta", _browser_mouse_delta)
        _patch(ef_mouse, "smooth_drag", _browser_smooth_drag)
        _patch(ef_mouse, "click_down", _browser_click_down)
        _patch(ef_mouse, "click_up", _browser_click_up)
        _patch(ef_mouse, "run_at_window_pos", _browser_run_at_window_pos)
        _patch(ef_mouse, "run_in_window", _browser_run_in_window)
        _rebind_imported_symbol(orig_delta, _browser_mouse_delta)
        _rebind_imported_symbol(orig_drag, _browser_smooth_drag)
        _rebind_imported_symbol(orig_down, _browser_click_down)
        _rebind_imported_symbol(orig_up, _browser_click_up)
        _rebind_imported_symbol(orig_run_pos, _browser_run_at_window_pos)
        _rebind_imported_symbol(orig_run_win, _browser_run_in_window)
        installed["ef_mouse"] = True
    except Exception as e:
        logger.debug("Skipping src.interaction.Mouse hook: %s", e)
        installed["ef_mouse"] = False

    # 4. Endfield login_screenshot.py hook: return current browser frame as PIL Image
    try:
        import src.image.login_screenshot as ef_login_shot

        orig_cap_win = _get_original(ef_login_shot, "capture_window")
        orig_cap_scr = _get_original(ef_login_shot, "capture_window_by_screen")

        def _capture_browser_pil() -> Any:
            cap = _get_active_capture()
            if cap is not None and cap.connected():
                import io
                from PIL import Image

                png = cap.capture_png()
                if png:
                    return Image.open(io.BytesIO(png)).convert("RGB")
                bgr = cap.capture_bgr()
                if bgr is not None:
                    return Image.fromarray(bgr[:, :, ::-1])
            return None

        def _browser_capture_window(hwnd: Any) -> Any:
            img = _capture_browser_pil()
            if img is not None:
                return img
            return orig_cap_win(hwnd)

        def _browser_capture_window_by_screen(hwnd: Any) -> Any:
            img = _capture_browser_pil()
            if img is not None:
                return img
            return orig_cap_scr(hwnd)

        _patch(ef_login_shot, "capture_window", _browser_capture_window)
        _patch(ef_login_shot, "capture_window_by_screen", _browser_capture_window_by_screen)
        _rebind_imported_symbol(orig_cap_win, _browser_capture_window)
        _rebind_imported_symbol(orig_cap_scr, _browser_capture_window_by_screen)
        installed["ef_login_screenshot"] = True
    except Exception as e:
        logger.debug("Skipping src.image.login_screenshot hook: %s", e)
        installed["ef_login_screenshot"] = False

    # 5. Endfield game_window.find_game_hwnd hook: return synthetic non-zero hwnd when browser is active
    try:
        import src.core.game_window as ef_gw

        orig_find_hwnd = _get_original(ef_gw, "find_game_hwnd")

        def _browser_find_game_hwnd(window_config: dict[str, Any], timeout: float = 10.0, interval: float = 0.2) -> int:
            cap = _get_active_capture()
            if cap is not None and cap.connected():
                return 1
            return orig_find_hwnd(window_config, timeout=timeout, interval=interval)

        _patch(ef_gw, "find_game_hwnd", _browser_find_game_hwnd)
        _rebind_imported_symbol(orig_find_hwnd, _browser_find_game_hwnd)
        installed["ef_game_window"] = True
    except Exception as e:
        logger.debug("Skipping src.core.game_window hook: %s", e)
        installed["ef_game_window"] = False

    # 6. Endfield ProcessManager, GameFlowMixin.press_esc, TopmostMixin, NavigationMixin.do_scroll & Ctrl-click hooks
    try:
        from src.core.base_mixin.process_manager import ProcessManager

        def _safe_kill_game(self_pm: Any) -> None:
            cap = _get_active_capture()
            if cap is not None and cap.connected():
                logger.info("Headless cloud mode: ignoring native kill_game() (browser lifecycle managed by runtime).")
                return

        _patch(ProcessManager, "kill_game", _safe_kill_game)
        _patch(ProcessManager, "kill_all_related_processes", _safe_kill_game)
        installed["ef_process_manager"] = True
    except Exception as e:
        logger.debug("Skipping ProcessManager hook: %s", e)
        installed["ef_process_manager"] = False

    try:
        from src.core.base_mixin.game_flow_mixin import GameFlowMixin

        orig_press_esc = _get_original(GameFlowMixin, "press_esc")

        def _browser_press_esc(self_gf: Any) -> None:
            cap = _get_active_capture()
            if cap is not None and cap.connected():
                cap.remote_key("Escape", action="press", delay_ms=50)
                return
            orig_press_esc(self_gf)

        _patch(GameFlowMixin, "press_esc", _browser_press_esc)
        installed["ef_press_esc"] = True
    except Exception as e:
        logger.debug("Skipping GameFlowMixin.press_esc hook: %s", e)
        installed["ef_press_esc"] = False

    try:
        from src.core.base_mixin.topmost_mixin import TopmostMixin

        for attr in (
            "start_topmost_monitor",
            "stop_topmost_monitor",
            "pause_topmost_monitor",
            "resume_topmost_monitor",
            "_topmost_check_foreground",
            "_reapply_modified",
            "_restore_all_modified",
        ):
            if hasattr(TopmostMixin, attr):
                _patch(TopmostMixin, attr, lambda self_tm, *a, **kw: None)
        for attr in ("_is_topmost_enabled", "ensure_topmost", "restore_topmost", "set_topmost"):
            if hasattr(TopmostMixin, attr):
                _patch(TopmostMixin, attr, lambda self_tm, *a, **kw: False)
        installed["ef_topmost"] = True
    except Exception as e:
        logger.debug("Skipping TopmostMixin hook: %s", e)
        installed["ef_topmost"] = False

    try:
        from src.tasks.navigation.mixin.navigation_mixin import NavigationMixin

        orig_do_scroll = _get_original(NavigationMixin, "do_scroll")

        def _browser_do_scroll(self_nav: Any, times: int, delta: int) -> None:
            cap = _get_active_capture()
            if cap is not None and cap.connected():
                n_times = max(0, int(times))
                if n_times <= 0 or not delta:
                    return
                scale_fn = getattr(self_nav, "resolution_scale", None)
                scale = float(scale_fn()) if callable(scale_fn) else 1.0
                scaled = int(round(scale * float(delta)))
                if scaled == 0:
                    scaled = 1 if delta > 0 else -1
                # pyautogui.scroll(positive) scrolls UP; browser wheel deltaY < 0 scrolls UP
                ticks = max(1, min(20, int(round(abs(scaled) / 120.0))))
                step_delta_y = -120.0 if scaled > 0 else 120.0
                cx = float(getattr(cap, "width", 1920) or 1920) * 0.5
                cy = float(getattr(cap, "height", 1080) or 1080) * 0.5
                for _ in range(n_times):
                    for tick_idx in range(ticks):
                        cap.remote_wheel(cx, cy, delta_y=step_delta_y)
                        if tick_idx + 1 < ticks:
                            time.sleep(0.012)
                return
            orig_do_scroll(self_nav, times, delta)

        _patch(NavigationMixin, "do_scroll", _browser_do_scroll)
        installed["ef_do_scroll"] = True
    except Exception as e:
        logger.debug("Skipping NavigationMixin.do_scroll hook: %s", e)
        installed["ef_do_scroll"] = False

    try:
        from src.tasks.onetime.WarehouseTransferTask import WarehouseTransferTask

        orig_ctrl_click = _get_original(WarehouseTransferTask, "_ctrl_click")

        def _browser_ctrl_click(self_wt: Any, box: Any) -> None:
            cap = _get_active_capture()
            if cap is not None and cap.connected():
                cap.remote_key("ControlLeft", action="down")
                try:
                    self_wt.sleep(0.03)
                    self_wt.click(box, down_time=0.03, after_sleep=0, key="left")
                    self_wt.sleep(0.03)
                finally:
                    cap.remote_key("ControlLeft", action="up")
                self_wt.sleep(0.15)
                return
            orig_ctrl_click(self_wt, box)

        _patch(WarehouseTransferTask, "_ctrl_click", _browser_ctrl_click)
        installed["ef_warehouse_ctrl_click"] = True
    except Exception as e:
        logger.debug("Skipping WarehouseTransferTask._ctrl_click hook: %s", e)
        installed["ef_warehouse_ctrl_click"] = False

    # 6b. In-game OCR maintenance detection hook
    if maintenance_checker is not None:
        ocr_cls = None
        for mod_path in ("ok.ocr.OCR", "ok.task.task"):
            try:
                mod = __import__(mod_path, fromlist=["OCR"])
                cand = getattr(mod, "OCR", None)
                if cand is not None and callable(getattr(cand, "ocr", None)):
                    ocr_cls = cand
                    break
            except Exception:
                continue
        if ocr_cls is not None:
            try:
                orig_ocr = _ORIGINALS.get((ocr_cls, "ocr"), ocr_cls.ocr)

                def _maintenance_aware_ocr(self_ocr: Any, *args: Any, **kwargs: Any) -> Any:
                    boxes = orig_ocr(self_ocr, *args, **kwargs)
                    if boxes:
                        try:
                            detail = maintenance_checker(boxes, self_ocr)
                        except Exception as check_err:
                            logger.debug("OCR maintenance_checker error: %s", check_err)
                            detail = None
                        if detail:
                            err = ServerMaintenanceError(
                                "检测到游戏内服务器维护提示",
                                detail=str(detail),
                            )
                            if on_maintenance is not None:
                                try:
                                    on_maintenance(err)
                                except Exception as cb_err:
                                    logger.debug("on_maintenance callback error: %s", cb_err)
                            raise err
                    return boxes

                _patch(ocr_cls, "ocr", _maintenance_aware_ocr)
                installed["ocr_maintenance"] = True
            except Exception as e:
                logger.debug("Skipping OCR maintenance hook: %s", e)
                installed["ocr_maintenance"] = False
        else:
            installed["ocr_maintenance"] = False

    # 7. Optional rate-limited LLM Vision fallback on required FindFeature.wait_feature timeout
    if llm_vision_getter is not None:
        try:
            from ok.feature.Box import Box
            from ok.task.task import FindFeature

            orig_wait_feature = _ORIGINALS.get((FindFeature, "wait_feature"), FindFeature.wait_feature)

            def _llm_enhanced_wait_feature(
                self_ff: Any,
                feature: Any,
                horizontal_variance: float = 0,
                vertical_variance: float = 0,
                threshold: float = 0,
                time_out: float = 0,
                pre_action: Any = None,
                post_action: Any = None,
                use_gray_scale: bool = False,
                box: Any = None,
                raise_if_not_found: bool = False,
                canny_lower: int = 0,
                canny_higher: int = 0,
                settle_time: float = -1,
                frame_processor: Any = None,
                target_height: int = 0,
            ) -> Any:
                found = orig_wait_feature(
                    self_ff,
                    feature,
                    horizontal_variance=horizontal_variance,
                    vertical_variance=vertical_variance,
                    threshold=threshold,
                    time_out=time_out,
                    pre_action=pre_action,
                    post_action=post_action,
                    use_gray_scale=use_gray_scale,
                    box=box,
                    raise_if_not_found=False,
                    canny_lower=canny_lower,
                    canny_higher=canny_higher,
                    settle_time=settle_time,
                    frame_processor=frame_processor,
                    target_height=target_height,
                )
                if found is not None:
                    return found

                vision = llm_vision_getter()
                if raise_if_not_found and vision is not None and isinstance(feature, str) and time_out >= 1.0:
                    if getattr(vision, "enabled", False) and getattr(vision, "fallback_enabled", False):
                        try:
                            cap = _get_active_capture()
                            if cap is not None and cap.connected():
                                budget_fn = getattr(vision, "try_consume_fallback_budget", None)
                                if not callable(budget_fn) or budget_fn():
                                    shot = cap.capture_jpeg(quality=85)
                                    if shot:
                                        res = vision.locate_by_prompt(feature, shot, label=f"fallback:{feature}")
                                        min_conf = float(getattr(vision, "min_confidence", 0.7))
                                        conf = res.confidence if res.confidence is not None else 0.0
                                        if res.found and conf >= min_conf:
                                            pbox = res.to_pixel_box(cap.width, cap.height)
                                            if pbox is not None:
                                                px1, py1, px2, py2 = pbox
                                                return Box(
                                                    px1,
                                                    py1,
                                                    max(1, px2 - px1),
                                                    max(1, py2 - py1),
                                                    confidence=conf,
                                                    name=feature,
                                                )
                        except Exception as llm_err:
                            logger.debug("LLM fallback locate failed for %s: %s", feature, llm_err)

                if raise_if_not_found:
                    from ok.task.exceptions import WaitFailedException

                    raise WaitFailedException(f"wait_feature timeout: {feature}")
                return None

            _patch(FindFeature, "wait_feature", _llm_enhanced_wait_feature)
            installed["llm_wait_feature"] = True
        except Exception as e:
            logger.debug("Skipping FindFeature LLM fallback hook: %s", e)
            installed["llm_wait_feature"] = False

    # 8. Tiny chroma-sensitive icon grayscale fallback on FeatureSet.find_one_feature
    #    WebRTC 4:2:0 chroma subsampling blurs color channels on tiny icons (<= 24px, e.g.
    #    17x13 give_gift yellow checkmark on dark gray), dropping BGR correlation below 0.80
    #    while luma/grayscale remains > 0.81. Only activates when BGR returns [] under
    #    active headless cloud capture with default TM_CCOEFF_NORMED and no Canny/processor.
    try:
        import cv2
        from ok.feature.FeatureSet import FeatureSet

        orig_find_one_feature = _get_original(FeatureSet, "find_one_feature")

        def _chroma_resilient_find_one_feature(
            self_fs: Any,
            mat: Any,
            category_name: Any,
            horizontal_variance: float = 0,
            vertical_variance: float = 0,
            threshold: float = 0,
            use_gray_scale: bool = False,
            x: float = -1,
            y: float = -1,
            to_x: float = -1,
            to_y: float = -1,
            width: float = -1,
            height: float = -1,
            box: Any = None,
            canny_lower: int = 0,
            canny_higher: int = 0,
            frame_processor: Any = None,
            template: Any = None,
            mask_function: Any = None,
            match_method: int = cv2.TM_CCOEFF_NORMED,
            screenshot: bool = False,
            limit: int = 0,
            target_height: int = 0,
        ) -> Any:
            boxes = orig_find_one_feature(
                self_fs,
                mat,
                category_name,
                horizontal_variance=horizontal_variance,
                vertical_variance=vertical_variance,
                threshold=threshold,
                use_gray_scale=use_gray_scale,
                x=x,
                y=y,
                to_x=to_x,
                to_y=to_y,
                width=width,
                height=height,
                box=box,
                canny_lower=canny_lower,
                canny_higher=canny_higher,
                frame_processor=frame_processor,
                template=template,
                mask_function=mask_function,
                match_method=match_method,
                screenshot=screenshot,
                limit=limit,
                target_height=target_height,
            )
            if (
                boxes
                or use_gray_scale
                or canny_lower != 0
                or canny_higher != 0
                or frame_processor is not None
                or mask_function is not None
                or match_method != cv2.TM_CCOEFF_NORMED
                or mat is None
                or getattr(mat, "ndim", 0) != 3
                or mat.shape[2] < 3
            ):
                return boxes

            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return boxes

            tpl = template
            if tpl is None:
                feat = getattr(self_fs, "feature_dict", {}).get(category_name)
                if feat is not None and getattr(feat, "mask", None) is not None:
                    return boxes
                tpl = getattr(feat, "mat", None) if feat is not None else None
            if (
                tpl is None
                or getattr(tpl, "ndim", 0) != 3
                or tpl.shape[2] < 3
                or max(int(tpl.shape[0]), int(tpl.shape[1])) > TINY_CHROMA_FALLBACK_MAX_DIM
            ):
                return boxes

            eff_threshold = float(threshold or getattr(self_fs, "default_threshold", 0.8) or 0.8)
            if eff_threshold > TINY_CHROMA_FALLBACK_MAX_ORIG_THRESHOLD:
                return boxes

            gray_threshold = max(eff_threshold, TINY_CHROMA_FALLBACK_MIN_GRAY_THRESHOLD)
            gray_boxes = orig_find_one_feature(
                self_fs,
                mat,
                category_name,
                horizontal_variance=horizontal_variance,
                vertical_variance=vertical_variance,
                threshold=gray_threshold,
                use_gray_scale=True,
                x=x,
                y=y,
                to_x=to_x,
                to_y=to_y,
                width=width,
                height=height,
                box=box,
                canny_lower=canny_lower,
                canny_higher=canny_higher,
                frame_processor=frame_processor,
                template=template,
                mask_function=mask_function,
                match_method=match_method,
                screenshot=screenshot,
                limit=limit,
                target_height=target_height,
            )
            if not gray_boxes:
                return gray_boxes

            import numpy as np

            tpl_bgr = tpl[:, :, :3]
            tpl_ab = (
                cv2.cvtColor(tpl_bgr, cv2.COLOR_BGR2LAB)[:, :, 1:]
                .astype(np.float32)
                .mean(axis=(0, 1))
            )
            mat_h, mat_w = mat.shape[:2]
            filtered = []
            for candidate in gray_boxes:
                cx = int(getattr(candidate, "x", -1))
                cy = int(getattr(candidate, "y", -1))
                cw = int(getattr(candidate, "width", 0))
                ch = int(getattr(candidate, "height", 0))
                if cx < 0 or cy < 0 or cw <= 0 or ch <= 0 or cx + cw > mat_w or cy + ch > mat_h:
                    continue
                patch = mat[cy : cy + ch, cx : cx + cw, :3]
                if patch.size == 0:
                    continue
                patch_ab = (
                    cv2.cvtColor(patch, cv2.COLOR_BGR2LAB)[:, :, 1:]
                    .astype(np.float32)
                    .mean(axis=(0, 1))
                )
                if float(np.linalg.norm(tpl_ab - patch_ab)) <= TINY_CHROMA_FALLBACK_MAX_LAB_AB_DIFF:
                    filtered.append(candidate)
            return filtered

        _patch(FeatureSet, "find_one_feature", _chroma_resilient_find_one_feature)
        installed["tiny_chroma_gray_fallback"] = True
    except Exception as e:
        logger.debug("Skipping FeatureSet tiny chroma grayscale fallback hook: %s", e)
        installed["tiny_chroma_gray_fallback"] = False

    _ACTIVE = True
    return installed
