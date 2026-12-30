"""Reversible runtime hooks wiring the headless cloud plugin into ok-script 2.x & ok-end-field.

Zero upstream files are modified. Hooks are only active when started via ``main_headless.py``
and can be cleanly restored with ``uninstall_hooks()``.
"""

from __future__ import annotations

import logging
import re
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

# Reward modal ("获得奖励" / "分解获得") dismissal & hover-inversion guard constants.
# When the mouse cursor stays parked at reward_ok (~(961, 947) on 1080p), the checkmark
# button switches to its inverted hover state (dark-gray double-ring circle + white check),
# dropping fL.reward_ok NCC from >0.85 to ~0.31 and trapping is_main() in a 90s ESC loop.
_REWARD_MODAL_TITLE_RE = re.compile(r"(获得奖励|分解获得|获得物品|Reward)", re.IGNORECASE)
_REWARD_OK_CENTER_REL = (0.5005, 0.8768)
_REWARD_CURSOR_PARK_REL = (0.02, 0.50)
_REWARD_MODAL_PRE_CLICK_SETTLE_SEC = 0.15
_REWARD_MODAL_CLICK_RELEASE_SEC = 0.12
_REWARD_MODAL_DISMISS_SETTLE_SEC = 0.38
_REWARD_MODAL_IS_MAIN_PERSIST_SEC = 0.80
_REWARD_MODAL_IS_MAIN_CLICK_COOLDOWN_SEC = 1.50
_REWARD_MODAL_MAX_DISMISS_ATTEMPTS = 3

# Battle victory/settlement screen ("挑战成功" with bottom-right "再次挑战" + "完成")
# where ESC does nothing and fL.select_confirm can drop to ~0.45 NCC on cloud H.264.
_BATTLE_RESULT_RETRY_RE = re.compile(r"再次挑战")
_BATTLE_RESULT_FINISH_RE = re.compile(r"完成")
_BATTLE_RESULT_FINISH_CENTER_REL = (0.906, 0.898)
_BATTLE_RESULT_IS_MAIN_PERSIST_SEC = 2.0
_BATTLE_RESULT_IS_MAIN_COOLDOWN_SEC = 3.0

# One-time unlock modal ("已解锁获得以下装备制造模板" + yellow "确认" button) that
# blocks CraftWeaponTask and ignores ESC during ensure_main().
_UNLOCK_MODAL_TITLE_RE = re.compile(r"(已解锁|装备制造模板)")
_UNLOCK_MODAL_CONFIRM_RE = re.compile(r"^确认$")
_UNLOCK_MODAL_CONFIRM_CENTER_REL = (0.50, 0.648)

# Promotional / anniversary / updated monthly-card login overlay (e.g. "周年庆典月卡"
# showing "点击领取今日周年庆典月卡奖励" in the lower-center band) that does not match
# upstream's legacy fL.monthly_card/monthly_card2 templates or "点击空白处继续" OCR,
# and ignores ESC during ensure_main().
_MONTHLY_CARD_CLAIM_PROMPT_RE = re.compile(
    r"(点击领取.{0,12}月卡|点击领取今日.{0,12}奖励|点击.{0,6}领取.{0,8}月卡)",
    re.IGNORECASE,
)
_MONTHLY_CARD_CLICK_CENTER_REL = (0.50, 0.50)


def _detect_monthly_card_claim_modal(task: Any) -> Any:
    """Detect blocking monthly-card claim modal (e.g. '点击领取今日周年庆典月卡奖励') via lower-center OCR."""
    try:
        roi = task.box_of_screen(0.20, 0.65, 0.85, 0.92)
        boxes = task.ocr(box=roi)
        if not boxes:
            return None
        for b in boxes:
            text = str(getattr(b, "name", "") or "").strip()
            if _MONTHLY_CARD_CLAIM_PROMPT_RE.search(text):
                return b
        return None
    except Exception as exc:
        logger.debug("Monthly card claim modal OCR check failed: %s", exc)
        return None


def _detect_unlock_confirm_modal(task: Any) -> Any:
    """Detect blocking unlock banner ('已解锁...' + '确认') via center OCR; returns confirm box or None."""
    try:
        roi = task.box_of_screen(0.30, 0.36, 0.70, 0.72)
        boxes = task.ocr(box=roi)
        if not boxes:
            return None
        has_title = False
        confirm_box = None
        for b in boxes:
            text = str(getattr(b, "name", "") or "").strip()
            if _UNLOCK_MODAL_TITLE_RE.search(text):
                has_title = True
            if _UNLOCK_MODAL_CONFIRM_RE.search(text):
                confirm_box = b
        if has_title and confirm_box is not None:
            return confirm_box
        return None
    except Exception as exc:
        logger.debug("Unlock confirm modal OCR check failed: %s", exc)
        return None


def _map_filter_items_still_checked(frame: Any) -> bool:
    """Return True if the left map-filter panel still shows predominantly light/checked pills."""
    if frame is None or getattr(frame, "ndim", 0) != 3:
        return False
    h, w = int(frame.shape[0]), int(frame.shape[1])
    if h < 100 or w < 100 or int(frame.shape[2]) < 3:
        return False
    try:
        # Left filter list area (x=3%..26%, y=12%..86%): checked items have bright light-gray
        # fill (~160..220), unchecked items have dark fill (~30..50).
        roi = frame[int(0.12 * h) : int(0.86 * h), int(0.03 * w) : int(0.26 * w), :3]
        if roi.size == 0:
            return False
        bright_ratio = float((roi.mean(axis=2) >= 135.0).mean())
        return bright_ratio >= 0.32
    except Exception:
        return False


def _detect_battle_result_finish_screen(task: Any) -> bool:
    """Detect battle victory/settlement screen via bottom-right OCR ('再次挑战' + '完成')."""
    try:
        roi = task.box_of_screen(0.68, 0.86, 0.98, 0.96)
        boxes = task.ocr(box=roi)
        if not boxes:
            return False
        texts = [str(getattr(b, "name", "") or "") for b in boxes]
        has_retry = any(_BATTLE_RESULT_RETRY_RE.search(t) for t in texts)
        has_finish = any(_BATTLE_RESULT_FINISH_RE.search(t) for t in texts)
        return has_retry and has_finish
    except Exception as exc:
        logger.debug("Battle settlement OCR check failed: %s", exc)
        return False


def _frame_looks_like_reward_modal(frame: Any) -> bool:
    """Fast (<0.5ms) pixel pre-filter for the dark-backdrop bottom-center reward modal.

    Matches both normal (unhovered) and inverted (hovered) checkmark buttons while
    rejecting normal gameplay, maps, menus, and shop pages.
    """
    if frame is None or getattr(frame, "ndim", 0) != 3:
        return False
    h, w = int(frame.shape[0]), int(frame.shape[1])
    if h < 100 or w < 100 or int(frame.shape[2]) < 3:
        return False
    try:
        import numpy as np

        y1, y2 = int(0.84 * h), int(0.91 * h)
        bg_l = frame[y1:y2, int(0.35 * w) : int(0.44 * w), :3]
        bg_r = frame[y1:y2, int(0.56 * w) : int(0.65 * w), :3]
        if bg_l.size == 0 or bg_r.size == 0:
            return False
        bg_mean = 0.5 * (float(bg_l.mean()) + float(bg_r.mean()))
        bg_std = 0.5 * (float(bg_l.std()) + float(bg_r.std()))
        if bg_mean > 55.0 or bg_std > 12.0:
            return False

        inner = frame[int(0.860 * h) : int(0.895 * h), int(0.490 * w) : int(0.510 * w), :3]
        if inner.size == 0:
            return False
        inner_luma = (
            0.114 * inner[:, :, 0].astype(np.float32)
            + 0.587 * inner[:, :, 1].astype(np.float32)
            + 0.299 * inner[:, :, 2].astype(np.float32)
        )
        white_ratio = float((inner_luma >= 210.0).mean())
        return white_ratio >= 0.04
    except Exception:
        return False


def _detect_hovered_reward_modal_title(task: Any) -> bool:
    """Confirm a reward modal via top-center title OCR after the fast pixel pre-filter passes."""
    frame = getattr(task, "frame", None)
    if not _frame_looks_like_reward_modal(frame):
        return False
    try:
        title_box = task.box_of_screen(0.40, 0.08, 0.60, 0.19)
        matches = task.ocr(box=title_box, match=_REWARD_MODAL_TITLE_RE)
        return bool(matches)
    except Exception as exc:
        logger.debug("Reward modal title OCR check failed: %s", exc)
        return False


def _park_cursor_away(task: Any) -> None:
    """Move cursor off the bottom-center reward_ok button so it cannot stay in inverted hover state."""
    try:
        move_rel = getattr(task, "move_relative", None)
        if callable(move_rel):
            move_rel(*_REWARD_CURSOR_PARK_REL)
            return
        move_fn = getattr(task, "move", None)
        if callable(move_fn):
            w = int(getattr(task, "width", 1920) or 1920)
            h = int(getattr(task, "height", 1080) or 1080)
            move_fn(int(w * _REWARD_CURSOR_PARK_REL[0]), int(h * _REWARD_CURSOR_PARK_REL[1]))
    except Exception as exc:
        logger.debug("Parking cursor away from reward_ok failed: %s", exc)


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

    # 9. P1: Map filter "清空选中" OCR fallback when to_max_produce_num misses inside
    #    MapMixin.clear_icon_in_map / FarmRelatedTask._click_farm_related.
    #    The game's "清空选中" pill uses an inverted white-circle-on-gray icon (NCC ~0.105
    #    against to_max_produce_num, which is dark-circle-on-white), whereas OCR reads
    #    "清空选中" at 1.00 confidence.
    try:
        from src.core.base_mixin.runtime_mixin import RuntimeMixin

        orig_wait_click_feature = _get_original(RuntimeMixin, "wait_click_feature")
        _CLEAR_SELECTED_RE = re.compile("清空选中")

        def _is_map_filter_clear_call(self_task: Any, feature: Any, box: Any) -> bool:
            feat_name = getattr(feature, "value", feature)
            if str(feat_name or "") != "to_max_produce_num" or box is None:
                return False
            w = float(getattr(self_task, "width", 0) or 0)
            h = float(getattr(self_task, "height", 0) or 0)
            if w <= 0 or h <= 0:
                return False
            try:
                bx1 = float(getattr(box, "x", -1)) / w
                by1 = float(getattr(box, "y", -1)) / h
                bx2 = (float(getattr(box, "x", -1)) + float(getattr(box, "width", 0))) / w
                by2 = (float(getattr(box, "y", -1)) + float(getattr(box, "height", 0))) / h
            except Exception:
                return False
            return (0.10 <= bx1 <= 0.15) and (0.88 <= by1 <= 0.95) and (bx2 <= 0.18) and (by2 <= 0.98)

        def _map_filter_clear_wait_click_feature(self_task: Any, feature: Any, *args: Any, **kwargs: Any) -> Any:
            cap = _get_active_capture()
            box = kwargs.get("box")
            if cap is not None and cap.connected() and _is_map_filter_clear_call(self_task, feature, box):
                orig_timeout = float(kwargs.get("time_out", 0) or 0)
                orig_raise = bool(kwargs.get("raise_if_not_found", True))
                fast_kwargs = dict(kwargs)
                if orig_timeout > 1.5:
                    fast_kwargs["time_out"] = 1.5
                fast_kwargs["raise_if_not_found"] = False
                res = orig_wait_click_feature(self_task, feature, *args, **fast_kwargs)
                if res:
                    return res
                ocr_box = self_task.box_of_screen(0.02, 0.88, 0.20, 0.96)
                ocr_timeout = max(3.0, min(orig_timeout if orig_timeout > 0 else 6.0, 6.0))
                ocr_res = self_task.wait_click_ocr(
                    match=_CLEAR_SELECTED_RE,
                    box=ocr_box,
                    time_out=ocr_timeout,
                )
                if ocr_res:
                    logger.info("Map filter clear fallback: clicked '清空选中' via OCR.")
                    # Verify the panel actually cleared (first click can be swallowed during
                    # panel slide-in animation, leaving all pills checked/bright so
                    # dark-background fL.farm_related_icon fails to match).
                    for clear_retry in range(2):
                        try:
                            self_task.sleep(0.4)
                            if callable(getattr(self_task, "next_frame", None)):
                                self_task.next_frame()
                            if not _map_filter_items_still_checked(getattr(self_task, "frame", None)):
                                break
                            logger.info(
                                "Map filter items still checked after '清空选中'; retrying click (%d/2).",
                                clear_retry + 1,
                            )
                            self_task.click(ocr_res, after_sleep=0)
                        except Exception:
                            break
                    return ocr_res
                if orig_raise:
                    from ok.task.exceptions import WaitFailedException

                    raise WaitFailedException(f"wait_click_feature timeout: {feature}")
                return False
            return orig_wait_click_feature(self_task, feature, *args, **kwargs)

        _patch(RuntimeMixin, "wait_click_feature", _map_filter_clear_wait_click_feature)
        installed["map_filter_clear_ocr_fallback"] = True
    except Exception as e:
        logger.debug("Skipping RuntimeMixin.wait_click_feature map-filter fallback hook: %s", e)
        installed["map_filter_clear_ocr_fallback"] = False

    # 10. P2: BattleTask "领取奖励" "f" key fallback if click_with_alt fails to open claim page
    #     under headless cloud pointer-lock/WebRTC input.
    try:
        from src.core.base_mixin.runtime_mixin import RuntimeMixin
        from src.data.FeatureList import FeatureList as _fL

        orig_click_with_alt = _get_original(RuntimeMixin, "click_with_alt")

        def _reward_f_fallback_click_with_alt(
            self_task: Any,
            x: Any = -1,
            y: Any = -1,
            *args: Any,
            **kwargs: Any,
        ) -> Any:
            res = orig_click_with_alt(self_task, x, y, *args, **kwargs)
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return res
            box_name = str(getattr(x, "name", "") or kwargs.get("name", "") or "")
            battle_ctx = getattr(self_task, "battle_ctx", None)
            is_space_claim = "space_get_claim" in box_name.lower()
            is_reward_prompt = is_space_claim or ("领取奖励" in box_name) or (
                battle_ctx is not None and not getattr(battle_ctx, "is_extra_mode", False) and "领取" in box_name
            )
            if is_reward_prompt and (
                is_space_claim
                or (battle_ctx is not None and not getattr(battle_ctx, "is_extra_mode", False))
            ):
                try:
                    self_task.sleep(0.8)
                    if not self_task.find_one(feature=_fL.get_claim_page):
                        logger.info(
                            "click_with_alt on '%s' did not open claim page; sending 'f' key fallback.",
                            box_name,
                        )
                        self_task.press_key("f")
                        self_task.sleep(0.5)
                except Exception as fb_err:
                    logger.debug("Reward 'f' key fallback check failed: %s", fb_err)
            return res

        _patch(RuntimeMixin, "click_with_alt", _reward_f_fallback_click_with_alt)
        installed["battle_reward_f_fallback"] = True
    except Exception as e:
        logger.debug("Skipping RuntimeMixin.click_with_alt reward fallback hook: %s", e)
        installed["battle_reward_f_fallback"] = False

    # 11. P2: BattleMixin.start_touch_challenge verify/retry "f" up to 3x if "触碰" prompt
    #     remains visible & not yet in combat (prevents 420s auto_battle timeout hang).
    try:
        from src.tasks.mixin.battle_mixin import BattleMixin

        orig_start_touch_challenge = _get_original(BattleMixin, "start_touch_challenge")
        _TOUCH_PROMPT_FALLBACK_RE = re.compile("触碰")

        def _verified_start_touch_challenge(self_task: Any, *args: Any, **kwargs: Any) -> Any:
            res = orig_start_touch_challenge(self_task, *args, **kwargs)
            cap = _get_active_capture()
            if not res or cap is None or not cap.connected():
                return res
            try:
                matcher = getattr(
                    getattr(getattr(self_task, "lang", None), "daily_battle_mixin", None),
                    "k_4cc61900",
                    _TOUCH_PROMPT_FALLBACK_RE,
                )
                bottom_right = getattr(getattr(self_task, "box", None), "bottom_right", None)
                for attempt in range(3):
                    self_task.sleep(0.6)
                    if self_task.in_combat():
                        break
                    still_prompt = self_task.wait_ocr(
                        match=matcher,
                        time_out=1.0,
                        box=bottom_right,
                    )
                    if not still_prompt or self_task.in_combat():
                        break
                    logger.info(
                        "start_touch_challenge: '触碰' prompt still visible after 'f' (retry %d/3).",
                        attempt + 1,
                    )
                    self_task.press_key("f")
            except Exception as touch_err:
                logger.debug("start_touch_challenge verify/retry failed: %s", touch_err)
            return res

        _patch(BattleMixin, "start_touch_challenge", _verified_start_touch_challenge)
        installed["touch_challenge_f_retry"] = True
    except Exception as e:
        logger.debug("Skipping BattleMixin.start_touch_challenge verify/retry hook: %s", e)
        installed["touch_challenge_f_retry"] = False

    # 12. P2: LiaisonMixin strafe_search headless timeout bump (5s -> 14s) to compensate for
    #     cloud WebRTC OCR + input round-trip latency when walking toward liaison operator.
    try:
        from src.tasks.mixin.liaison_mixin import LiaisonMixin
        from src.tasks.mixin.search_mixin import SearchMixin

        orig_strafe_search = _get_original(SearchMixin, "strafe_search")

        def _liaison_tolerant_strafe_search(
            self_task: Any,
            check_func: Any,
            passes: Any = 3,
            duration: float = 0.2,
            keys: Any = ("w", "a", "s", "d"),
            time_out: float = -1,
            reset_position: bool = False,
        ) -> Any:
            cap = _get_active_capture()
            if (
                cap is not None
                and cap.connected()
                and isinstance(self_task, LiaisonMixin)
                and tuple(keys) == ("w",)
                and passes is None
                and 0 < float(time_out) <= 6.0
            ):
                time_out = 14.0
            return orig_strafe_search(
                self_task,
                check_func,
                passes=passes,
                duration=duration,
                keys=keys,
                time_out=time_out,
                reset_position=reset_position,
            )

        _patch(SearchMixin, "strafe_search", _liaison_tolerant_strafe_search)
        installed["liaison_strafe_timeout_bump"] = True
    except Exception as e:
        logger.debug("Skipping SearchMixin.strafe_search liaison timeout hook: %s", e)
        installed["liaison_strafe_timeout_bump"] = False

    # 13. P0: GameFlowMixin.wait_pop_up cloud-latency & hover-inversion guard.
    #     Upstream clicks reward_ok with after_sleep=0, leaves the mouse parked at (961, 947)
    #     (turning any subsequent/unclosed reward_ok button into its inverted hover state),
    #     and returns immediately before the cloud stream reflects popup dismissal — causing
    #     stale-frame double-clicks (DeliverySendTask), swallowed fade-in clicks (FarmRelatedTask),
    #     and premature ESC exits (CreditShopTask).
    try:
        from src.core.base_mixin.game_flow_mixin import GameFlowMixin
        from src.data.FeatureList import FeatureList as _fL

        orig_wait_pop_up = _get_original(GameFlowMixin, "wait_pop_up")

        def _guarded_wait_pop_up(self_task: Any, time_out: float = 15, after_sleep: float = 0) -> bool:
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return bool(orig_wait_pop_up(self_task, time_out=time_out, after_sleep=after_sleep))

            count = 0
            start_time = self_task.active_time()
            while True:
                elapsed = self_task.active_time() - start_time
                if elapsed > time_out or count >= 30:
                    return False

                result = self_task.find_one(feature=_fL.reward_ok, box=self_task.box.bottom, threshold=0.8)
                used_hovered_fallback = False
                is_reward_ok = bool(result)
                if not result and _detect_hovered_reward_modal_title(self_task):
                    used_hovered_fallback = True
                    is_reward_ok = True
                if not result and not used_hovered_fallback:
                    remaining = max(0.1, time_out - (self_task.active_time() - start_time))
                    result = self_task.wait_ocr(
                        match=self_task.lang.game_flow_mixin.k_8b2ca27a,
                        time_out=min(1, remaining),
                        box=self_task.box.bottom,
                    )

                if result or used_hovered_fallback:
                    if self_task.active_time() - start_time > time_out:
                        return False
                    if is_reward_ok and not used_hovered_fallback:
                        remaining = time_out - (self_task.active_time() - start_time)
                        if remaining > _REWARD_MODAL_PRE_CLICK_SETTLE_SEC + 0.1:
                            self_task.sleep(_REWARD_MODAL_PRE_CLICK_SETTLE_SEC)

                    target = result
                    hovered_target = used_hovered_fallback
                    for attempt in range(_REWARD_MODAL_MAX_DISMISS_ATTEMPTS):
                        if hovered_target or target is None:
                            self_task.click_relative(*_REWARD_OK_CENTER_REL, after_sleep=0)
                        else:
                            self_task.click(target, after_sleep=0)
                        # Wait for async WebRTC mouse_click (hold_ms=50) to complete mouse_up
                        # BEFORE moving the cursor away, otherwise mouse_move drags off the button
                        # during hold and cancels the click!
                        self_task.sleep(_REWARD_MODAL_CLICK_RELEASE_SEC)
                        _park_cursor_away(self_task)
                        self_task.sleep(_REWARD_MODAL_DISMISS_SETTLE_SEC)
                        try:
                            self_task.next_frame()
                        except Exception:
                            pass

                        if not is_reward_ok:
                            break
                        still_ok = self_task.find_one(
                            feature=_fL.reward_ok,
                            box=self_task.box.bottom,
                            threshold=0.8,
                        )
                        if still_ok:
                            target = still_ok
                            hovered_target = False
                        elif _detect_hovered_reward_modal_title(self_task):
                            target = None
                            hovered_target = True
                        else:
                            break
                        if attempt + 1 < _REWARD_MODAL_MAX_DISMISS_ATTEMPTS:
                            logger.info(
                                "Headless wait_pop_up: reward modal still visible after click (retry %d/%d).",
                                attempt + 1,
                                _REWARD_MODAL_MAX_DISMISS_ATTEMPTS - 1,
                            )

                    extra_sleep = float(after_sleep or 0) - (
                        _REWARD_MODAL_CLICK_RELEASE_SEC + _REWARD_MODAL_DISMISS_SETTLE_SEC
                    )
                    if extra_sleep > 0:
                        self_task.sleep(extra_sleep)
                    return True

                count += 1

        _patch(GameFlowMixin, "wait_pop_up", _guarded_wait_pop_up)
        installed["reward_popup_dismiss_guard"] = True
    except Exception as e:
        logger.debug("Skipping GameFlowMixin.wait_pop_up dismiss guard hook: %s", e)
        installed["reward_popup_dismiss_guard"] = False

    # 14. P0: GameFlowMixin.is_main hovered reward-modal recovery guard.
    #     If a reward modal ("获得奖励" / "分解获得") is left open with the cursor hovering over
    #     reward_ok (inverting its template colors so fL.reward_ok NCC drops to ~0.31), upstream
    #     is_main() cannot recognize it and loops ESC for 90s until ensure_main() raises.
    #     Phase 1 (first sight): park cursor away immediately (un-hovers without double-clicking).
    #     Phase 2 (persists >= 0.8s + top-center OCR confirms reward title): click checkmark,
    #     park cursor away, settle, and advance _next_main_recovery_time.
    try:
        from src.core.base_mixin.game_flow_mixin import GameFlowMixin

        orig_is_main = _get_original(GameFlowMixin, "is_main")

        def _reward_modal_safe_is_main(self_task: Any, esc: bool = False) -> Any:
            res = orig_is_main(self_task, esc=esc)
            if res or not esc:
                if res:
                    setattr(self_task, "_headless_reward_modal_first_seen", 0.0)
                    setattr(self_task, "_headless_battle_result_first_seen", 0.0)
                    setattr(self_task, "_headless_monthly_card_attempts", 0)
                return res

            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return res

            now = time.monotonic()
            frame = getattr(self_task, "frame", None)
            if _frame_looks_like_reward_modal(frame):
                first_seen = float(getattr(self_task, "_headless_reward_modal_first_seen", 0.0) or 0.0)
                last_click = float(getattr(self_task, "_headless_reward_modal_last_click", 0.0) or 0.0)
                if first_seen <= 0.0:
                    setattr(self_task, "_headless_reward_modal_first_seen", now)
                    _park_cursor_away(self_task)
                    return res

                if (
                    (now - first_seen) >= _REWARD_MODAL_IS_MAIN_PERSIST_SEC
                    and (now - last_click) >= _REWARD_MODAL_IS_MAIN_CLICK_COOLDOWN_SEC
                    and _detect_hovered_reward_modal_title(self_task)
                ):
                    logger.info(
                        "Headless is_main fallback: detected persistent/hovered reward modal, "
                        "clicking confirm and parking cursor away."
                    )
                    self_task.click_relative(*_REWARD_OK_CENTER_REL, after_sleep=0)
                    self_task.sleep(_REWARD_MODAL_CLICK_RELEASE_SEC)
                    _park_cursor_away(self_task)
                    self_task.sleep(_REWARD_MODAL_DISMISS_SETTLE_SEC)
                    setattr(self_task, "_headless_reward_modal_last_click", time.monotonic())
                    setattr(self_task, "_headless_reward_modal_first_seen", 0.0)
                    try:
                        once_sleep = float(getattr(self_task, "once_sleep_time", 2.0) or 2.0)
                        self_task._next_main_recovery_time = self_task.active_time() + once_sleep
                    except Exception:
                        pass
                return res

            setattr(self_task, "_headless_reward_modal_first_seen", 0.0)

            # Secondary safety net: battle victory/settlement screen ("再次挑战" + "完成")
            # ignores ESC; if stuck in is_main(esc=True) >= 2s, detect via bottom-right OCR
            # and click "完成" so DailyTask never times out for 90s.
            br_first = float(getattr(self_task, "_headless_battle_result_first_seen", 0.0) or 0.0)
            br_last = float(getattr(self_task, "_headless_battle_result_last_click", 0.0) or 0.0)
            if br_first <= 0.0:
                setattr(self_task, "_headless_battle_result_first_seen", now)
            elif (
                (now - br_first) >= _BATTLE_RESULT_IS_MAIN_PERSIST_SEC
                and (now - br_last) >= _BATTLE_RESULT_IS_MAIN_COOLDOWN_SEC
            ):
                setattr(self_task, "_headless_battle_result_last_click", now)
                if _detect_battle_result_finish_screen(self_task):
                    logger.info(
                        "Headless is_main fallback: detected battle settlement ('再次挑战'/'完成'), clicking '完成'."
                    )
                    self_task.click_relative(*_BATTLE_RESULT_FINISH_CENTER_REL, after_sleep=0)
                    self_task.sleep(_REWARD_MODAL_CLICK_RELEASE_SEC)
                    _park_cursor_away(self_task)
                    self_task.sleep(0.5)
                    setattr(self_task, "_headless_battle_result_first_seen", 0.0)
                    try:
                        once_sleep = float(getattr(self_task, "once_sleep_time", 2.0) or 2.0)
                        self_task._next_main_recovery_time = self_task.active_time() + once_sleep
                    except Exception:
                        pass
                else:
                    unlock_confirm = _detect_unlock_confirm_modal(self_task)
                    if unlock_confirm is not None:
                        logger.info(
                            "Headless is_main fallback: detected blocking unlock modal ('已解锁...'), clicking '确认'."
                        )
                        self_task.click(unlock_confirm, after_sleep=0)
                        self_task.sleep(_REWARD_MODAL_CLICK_RELEASE_SEC)
                        _park_cursor_away(self_task)
                        self_task.sleep(0.5)
                        setattr(self_task, "_headless_battle_result_first_seen", 0.0)
                        try:
                            once_sleep = float(getattr(self_task, "once_sleep_time", 2.0) or 2.0)
                            self_task._next_main_recovery_time = self_task.active_time() + once_sleep
                        except Exception:
                            pass
                    else:
                        monthly_prompt = _detect_monthly_card_claim_modal(self_task)
                        if monthly_prompt is not None:
                            attempts = int(getattr(self_task, "_headless_monthly_card_attempts", 0) or 0)
                            setattr(self_task, "_headless_monthly_card_attempts", attempts + 1)
                            logger.info(
                                "Headless is_main fallback: detected blocking monthly-card claim modal (%r, attempt=%d), "
                                "clicking to claim and parking cursor away.",
                                getattr(monthly_prompt, "name", ""),
                                attempts + 1,
                            )
                            if attempts % 2 == 0:
                                self_task.click_relative(*_MONTHLY_CARD_CLICK_CENTER_REL, after_sleep=0)
                            else:
                                self_task.click(monthly_prompt, after_sleep=0)
                            self_task.sleep(_REWARD_MODAL_CLICK_RELEASE_SEC)
                            _park_cursor_away(self_task)
                            self_task.sleep(0.6)
                            setattr(self_task, "_headless_battle_result_first_seen", 0.0)
                            try:
                                once_sleep = float(getattr(self_task, "once_sleep_time", 2.0) or 2.0)
                                self_task._next_main_recovery_time = self_task.active_time() + once_sleep
                            except Exception:
                                pass

            return res

        _patch(GameFlowMixin, "is_main", _reward_modal_safe_is_main)
        installed["is_main_hovered_reward_modal_guard"] = True
    except Exception as e:
        logger.debug("Skipping GameFlowMixin.is_main hovered reward modal guard hook: %s", e)
        installed["is_main_hovered_reward_modal_guard"] = False

    # 15. P1: WarEchoTask._handle_challenge_result & _stage_page OCR fallback for cloud H.264.
    #     On the War Echoes victory screen ("挑战成功"), fL.select_confirm template can drop
    #     to ~0.45 NCC under cloud compression, and on the War Echoes stage detail screen
    #     ("开始挑战"), fL.to_max_produce_num can drop to ~0.20 NCC on inverted/dimmed icons,
    #     causing WarEchoTask to fail with "战斗未正常完成" even after winning and returning
    #     to the stage page. Fallback to bottom-right OCR for both screens.
    try:
        from src.data.FeatureList import FeatureList as _fL
        from src.tasks.onetime.ActivityBattleTask import ActivityBattleTask
        from src.tasks.onetime.WarEchoTask import WarEchoTask

        orig_handle_challenge_result = _get_original(WarEchoTask, "_handle_challenge_result")
        orig_war_echo_stage_page = _get_original(WarEchoTask, "_stage_page")
        orig_click_challenge_button = _get_original(ActivityBattleTask, "_click_challenge_button")
        _WAR_ECHO_START_CHALLENGE_RE = re.compile(r"开始挑战")

        def _ocr_resilient_war_echo_stage_page(self_task: Any) -> Any:
            res = orig_war_echo_stage_page(self_task)
            if res is not None:
                return res
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return res
            try:
                btn_box = self_task.box_of_screen(0.78, 0.87, 0.98, 0.97)
                if self_task.ocr(box=btn_box, match=_WAR_ECHO_START_CHALLENGE_RE):
                    return "detail"
            except Exception as exc:
                logger.debug("WarEchoTask._stage_page OCR fallback failed: %s", exc)
            return None

        def _ocr_resilient_click_challenge_button(self_task: Any, feature: Any) -> Any:
            res = orig_click_challenge_button(self_task, feature)
            if res:
                return res
            cap = _get_active_capture()
            if cap is None or not cap.connected() or feature != _fL.to_max_produce_num:
                return res
            try:
                btn_box = self_task.box_of_screen(0.78, 0.87, 0.98, 0.97)
                ocr_hit = self_task.wait_click_ocr(
                    match=_WAR_ECHO_START_CHALLENGE_RE,
                    box=btn_box,
                    time_out=3,
                )
                if ocr_hit:
                    logger.info("ActivityBattleTask._click_challenge_button: clicked '开始挑战' via OCR fallback.")
                    return ocr_hit
            except Exception as exc:
                logger.debug("ActivityBattleTask._click_challenge_button OCR fallback failed: %s", exc)
            return res

        def _ocr_resilient_war_echo_result(self_task: Any, stage: Any) -> Any:
            res = orig_handle_challenge_result(self_task, stage)
            if res is not None:
                return res
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return res
            if not _detect_battle_result_finish_screen(self_task):
                return None
            logger.info(
                "Headless WarEchoTask fallback: fL.select_confirm missed on victory screen; "
                "matched '再次挑战'+'完成' via OCR, clicking '完成'."
            )
            return self_task._click_until_transition(
                lambda: _detect_battle_result_finish_screen(self_task),
                lambda wait: self_task.wait_until(
                    self_task._stage_page,
                    time_out=wait,
                    settle_time=0.3,
                    raise_if_not_found=False,
                ),
                point=_BATTLE_RESULT_FINISH_CENTER_REL,
                timeout=60,
            )

        _patch(WarEchoTask, "_stage_page", _ocr_resilient_war_echo_stage_page)
        _patch(WarEchoTask, "_handle_challenge_result", _ocr_resilient_war_echo_result)
        _patch(ActivityBattleTask, "_click_challenge_button", _ocr_resilient_click_challenge_button)
        installed["war_echo_result_ocr_fallback"] = True
    except Exception as e:
        logger.debug("Skipping WarEchoTask._handle_challenge_result OCR fallback hook: %s", e)
        installed["war_echo_result_ocr_fallback"] = False

    # 16. P1: DemoBattleTask.enter_page 'f' key fallback under cloud pointer-lock.
    #     Upstream calls wait_click_feature(fL.enter_demo, ..., alt=True) which Alt+clicks the
    #     'F 进入演算' interaction prompt; under cloud pointer-lock WebRTC input, that click can
    #     silently fail to trigger interaction, leaving the character in front of the monument.
    try:
        from src.data.FeatureList import FeatureList as _fL
        from src.tasks.onetime.DemoBattleTask import DemoBattleTask

        orig_enter_page = _get_original(DemoBattleTask, "enter_page")

        def _f_fallback_demo_enter_page(self_task: Any) -> Any:
            res = orig_enter_page(self_task)
            cap = _get_active_capture()
            if not res or cap is None or not cap.connected():
                return res
            try:
                enter_box = self_task.box_of_screen(0.653, 0.574, 0.679, 0.817)
                for attempt in range(2):
                    if callable(getattr(self_task, "next_frame", None)):
                        self_task.next_frame()
                    if not self_task.find_one(feature=_fL.enter_demo, box=enter_box):
                        break
                    logger.info(
                        "DemoBattleTask.enter_page: fL.enter_demo still visible after Alt+click; "
                        "sending 'f' key fallback (%d/2).",
                        attempt + 1,
                    )
                    self_task.press_key("f")
                    self_task.sleep(1.0)
                else:
                    if callable(getattr(self_task, "wait_ui_stable", None)):
                        self_task.wait_ui_stable(refresh_interval=1)
            except Exception as demo_err:
                logger.debug("DemoBattleTask.enter_page 'f' fallback check failed: %s", demo_err)
            return res

        _patch(DemoBattleTask, "enter_page", _f_fallback_demo_enter_page)
        installed["demo_enter_page_f_fallback"] = True
    except Exception as e:
        logger.debug("Skipping DemoBattleTask.enter_page 'f' fallback hook: %s", e)
        installed["demo_enter_page_f_fallback"] = False

    # 17. P1: ActivityBattleTask._select_activity announcement banner dismissal.
    #     Pressing F7 to open the Activity Center can first display a full-screen new-event
    #     announcement banner (e.g. '密境行者 — 新内容已开放') covering the left-hand activity
    #     list so OCR never sees '战争回响'. Sending a single ESC closes the banner and reveals
    #     the Activity Center underneath.
    try:
        from src.tasks.onetime.ActivityBattleTask import ActivityBattleTask

        orig_select_activity = _get_original(ActivityBattleTask, "_select_activity")

        def _banner_aware_select_activity(self_task: Any, matcher: Any) -> Any:
            res = orig_select_activity(self_task, matcher)
            if res:
                return res
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return res
            try:
                if callable(getattr(self_task, "is_main", None)) and self_task.is_main(esc=False):
                    return res
                logger.info(
                    "ActivityBattleTask._select_activity: entry not found after F7; "
                    "sending ESC to dismiss any announcement banner and retrying OCR."
                )
                self_task.press_key("esc")
                self_task.sleep(0.8)
                if callable(getattr(self_task, "next_frame", None)):
                    self_task.next_frame()
                if callable(getattr(self_task, "is_main", None)) and self_task.is_main(esc=False):
                    return res
                return self_task.wait_click_ocr(match=matcher, box=self_task.box.left, time_out=5)
            except Exception as act_err:
                logger.debug("ActivityBattleTask._select_activity banner recovery failed: %s", act_err)
                return res

        _patch(ActivityBattleTask, "_select_activity", _banner_aware_select_activity)
        installed["activity_center_banner_dismiss"] = True
    except Exception as e:
        logger.debug("Skipping ActivityBattleTask._select_activity banner dismiss hook: %s", e)
        installed["activity_center_banner_dismiss"] = False

    # 18. P1: CraftWeaponTask.make_weapon unlock-modal recovery.
    #     Opening the Equipment Crafting page can pop up a one-time '已解锁获得以下装备制造模板'
    #     banner with a yellow '确认' button that ignores ESC, causing CraftWeaponTask to fail
    #     and trapping the subsequent DailyTask ensure_main() in a 90s ESC timeout.
    try:
        from src.data.FeatureList import FeatureList as _fL
        from src.tasks.onetime.CraftWeaponTask import CraftWeaponTask

        orig_make_weapon = _get_original(CraftWeaponTask, "make_weapon")

        def _unlock_modal_safe_make_weapon(self_task: Any) -> Any:
            res = orig_make_weapon(self_task)
            if res:
                return res
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return res
            try:
                if callable(getattr(self_task, "next_frame", None)):
                    self_task.next_frame()
                unlock_confirm = _detect_unlock_confirm_modal(self_task)
                if unlock_confirm is None:
                    return res
                logger.info(
                    "CraftWeaponTask.make_weapon: dismissing '已解锁获得以下装备制造模板' modal and retrying craft."
                )
                self_task.click(unlock_confirm, after_sleep=0)
                self_task.sleep(_REWARD_MODAL_CLICK_RELEASE_SEC)
                _park_cursor_away(self_task)
                self_task.sleep(0.6)
                if callable(getattr(self_task, "next_frame", None)):
                    self_task.next_frame()
                tab_matcher = getattr(
                    getattr(getattr(self_task, "lang", None), "daily_routine_mixin", None),
                    "k_557911d7",
                    None,
                )
                if tab_matcher is not None and callable(getattr(self_task, "wait_click_ocr", None)):
                    self_task.wait_click_ocr(
                        match=tab_matcher,
                        box=self_task.box_of_screen(0, 0, 0.5, 80 / 1080),
                        time_out=3,
                        recheck_time=1,
                        after_sleep=1,
                    )
                if self_task.wait_click_feature(
                    feature=_fL.select_confirm,
                    box=self_task.box_of_screen(0.938, 0.902, 0.964, 0.941),
                    time_out=5,
                    raise_if_not_found=False,
                ):
                    self_task.wait_pop_up()
                    runner = getattr(self_task, "daily_runner", None)
                    details = getattr(runner, "failure_details", None)
                    if isinstance(details, dict):
                        cur_name = (
                            runner.get_current_task_name()
                            if callable(getattr(runner, "get_current_task_name", None))
                            else None
                        )
                        if cur_name and cur_name in details:
                            details.pop(cur_name, None)
                    return True
            except Exception as craft_err:
                logger.debug("CraftWeaponTask unlock modal recovery failed: %s", craft_err)
            return res

        _patch(CraftWeaponTask, "make_weapon", _unlock_modal_safe_make_weapon)
        installed["craft_weapon_unlock_modal_guard"] = True
    except Exception as e:
        logger.debug("Skipping CraftWeaponTask.make_weapon unlock modal guard hook: %s", e)
        installed["craft_weapon_unlock_modal_guard"] = False

    _ACTIVE = True
    return installed
