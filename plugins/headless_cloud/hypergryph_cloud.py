"""Hypergryph Cloud Game (《云·终末地》) state machine, QR/SMS/password login, queue & maintenance guard.

Tailored for https://endfield.hypergryph.com/cloud (Welink WebRTC stream + Hypergryph Account SDK):
- Real WebRTC stream detection prioritizing ``#game-video #WelinkGameVideo`` (ignoring ``silent.*.mp4``)
- QR code login extraction & expiry refresh (for Web Console & CloudGameUID)
- Stepwise phone + SMS / password + GeeTest captcha login APIs (aligned with OK-WW / SRA)
- Queue progress tracking, resume-queue confirmation, and timeout/reconnect recovery
- Two-stage (web DOM + in-game OCR) server maintenance detection
"""

from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from plugins.headless_cloud import CloudLoginRequiredError, ServerMaintenanceError
from plugins.headless_cloud.config_overlay import DEFAULT_MAINTENANCE_KEYWORDS
from plugins.headless_cloud.headless_browser import sanitize_account_tag

logger = logging.getLogger("headless_cloud.hypergryph")

# Official strings extracted from endfield.hypergryph.com/cloud frontend bundle
LOBBY_AUTH_TEXTS = (
    "开始游戏",
    "准备开始游戏",
    "退出登录",
    "免费时长",
    "协议点",
    "畅玩卡",
    "体验卡生效中",
)

QUEUE_TEXT_MARKERS = (
    "排队中",
    "排队中，预计",
    "正在恢复排队进程",
    "免费时长队列",
    "使用协议点加速排队中",
    "正在使用协议点加速排队",
    "正在使用畅玩卡加速排队",
    "有正在进行中的排队",
    "排队完成，点击进入游戏",
    "模拟排队中",
)

LOGIN_PROMPT_MARKERS = (
    "您的通行证账号登录已失效",
    "请重新登录",
    "扫码登录",
    "手机号登录",
    "验证码登录",
    "密码登录",
    "获取验证码",
    "鹰角网络通行证",
    "登录鹰角",
    "注册/登录",
)

CONNECTION_ERROR_MARKERS = (
    "连接服务器超时",
    "服务器连接超时",
    "游戏重连失败，已退出游戏",
    "开始游戏失败，请稍后再试",
    "断开连接",
)

CAPTCHA_SELECTORS = [
    ".geetest_panel .geetest_panel_box",
    ".geetest_popup_box",
    ".geetest_box",
    ".geetest_widget",
    "[class*='geetest_panel']",
    "[class*='geetest']",
    "[class*='captcha']",
    "iframe[src*='geetest']",
    "iframe[src*='captcha']",
]

PHONE_INPUT_SELECTORS = [
    "input[type='tel']",
    "input[placeholder*='手机']",
    "input[placeholder*='电话']",
    "input[placeholder*='账号']",
    "input[name*='phone']",
    "input[name*='mobile']",
]

CODE_INPUT_SELECTORS = [
    "input[placeholder*='验证码']",
    "input[name*='code']",
    "input[name*='sms']",
    "input[maxlength='6']",
    "input[maxlength='4']",
]

PASSWORD_INPUT_SELECTORS = [
    "input[type='password']",
    "input[placeholder*='密码']",
]

AGREE_CHECKBOX_SELECTORS = [
    "input[type='checkbox']",
    "[role='checkbox']",
    "[class*='checkbox']",
    "[class*='agree']",
]


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _extract_queue_info(text: str) -> dict[str, Any] | None:
    norm = _normalize_text(text)
    if not any(m in norm for m in QUEUE_TEXT_MARKERS):
        return None
    pos = None
    eta = ""
    m_pos = re.search(r"(?:前面还有|当前排队|排在|第)\s*(\d+)\s*(?:人|位)?", norm)
    if m_pos:
        try:
            pos = int(m_pos.group(1))
        except ValueError:
            pos = None
    m_eta = re.search(r"预计(?:等待|还需)?\s*([^\s，,。]{1,20})", norm)
    if m_eta:
        eta = m_eta.group(1)
    return {
        "in_queue": True,
        "ready_to_enter": "排队完成" in norm,
        "resume_prompt": "有正在进行中的排队" in norm,
        "position": pos,
        "eta": eta,
        "excerpt": norm[:240],
    }


class HypergryphCloudManager:
    """Manages 《云·终末地》 login, queue, game entry, session persistence, and maintenance detection."""

    def __init__(
        self,
        capture_getter: Callable[[], Any],
        settings_getter: Callable[[], dict[str, Any]],
        llm_vision_getter: Callable[[], Any] | None = None,
        logs_dir: str | Path = "logs",
        sessions_dir: str | Path = "configs/cloud_sessions",
    ):
        self._capture_getter = capture_getter
        self._settings_getter = settings_getter
        self._llm_vision_getter = llm_vision_getter
        self.logs_dir = Path(logs_dir)
        self.sessions_dir = Path(sessions_dir)

        self._lock = threading.Lock()
        self.state: str = "stopped"
        self.detail: str = ""
        self.url: str = ""
        self.queue_info: dict[str, Any] | None = None
        self.maintenance_info: dict[str, Any] | None = None
        self.last_checked_at: float = 0.0
        self._last_login_stage: str = "idle"
        self._last_login_error: str = ""
        self._last_phone: str = ""

    def _capture(self) -> Any:
        return self._capture_getter()

    def _maintenance_keywords(self) -> list[str]:
        mcfg = (self._settings_getter() or {}).get("maintenance") or {}
        kws = mcfg.get("keywords") or DEFAULT_MAINTENANCE_KEYWORDS
        return [str(k).strip() for k in kws if str(k).strip()]

    def reset_maintenance(self) -> None:
        with self._lock:
            self.maintenance_info = None
            if self.state == "maintenance":
                self.state = "loading"

    def get_status(self) -> dict[str, Any]:
        cap = self._capture()
        connected = bool(cap is not None and cap.connected())
        with self._lock:
            eff_state = self.state if connected or self.state == "maintenance" else "stopped"
            return {
                "state": eff_state,
                "connected": connected,
                "logged_in": eff_state in ("logged_in_lobby", "in_queue", "in_game"),
                "frame_source": str(getattr(cap, "frame_source", "none") or "none") if connected else "none",
                "url": self.url or (cap.get_current_url() if connected else ""),
                "detail": self.detail,
                "queue": self.queue_info,
                "maintenance": self.maintenance_info,
                "last_checked_at": self.last_checked_at,
                "login_stage": self._last_login_stage,
                "login_error": self._last_login_error,
            }

    # ── Maintenance detection ──

    def _match_maintenance_text(self, text: str) -> str | None:
        if not text:
            return None
        lower = text.lower()
        for kw in self._maintenance_keywords():
            if kw.lower() in lower:
                idx = lower.find(kw.lower())
                start = max(0, idx - 30)
                end = min(len(text), idx + len(kw) + 60)
                return _normalize_text(text[start:end])
        return None

    def check_web_maintenance(self, *, confirm: bool = False) -> str | None:
        mcfg = (self._settings_getter() or {}).get("maintenance") or {}
        if not mcfg.get("enabled", True):
            return None
        cap = self._capture()
        if cap is None or not cap.connected():
            return None

        checks = int(mcfg.get("confirm_checks", 2)) if confirm else 1
        interval = float(mcfg.get("confirm_interval", 2.0))
        matched_detail: str | None = None

        for i in range(max(1, checks)):
            http_err = getattr(cap, "_last_http_error", None)
            err_status = 0
            err_url = ""
            err_fresh = True
            if isinstance(http_err, (tuple, list)) and len(http_err) >= 2:
                try:
                    err_status = int(http_err[0])
                except (TypeError, ValueError):
                    err_status = 0
                err_url = str(http_err[1] or "")
                if len(http_err) >= 3 and isinstance(http_err[2], (int, float)):
                    err_fresh = (time.monotonic() - float(http_err[2])) <= 60.0
            elif isinstance(http_err, dict):
                try:
                    err_status = int(http_err.get("status", 0))
                except (TypeError, ValueError):
                    err_status = 0
                err_url = str(http_err.get("url", "") or "")

            if err_fresh and err_status in (502, 503, 504):
                matched_detail = f"HTTP {err_status} ({err_url})"
            else:
                text = cap.get_visible_text()
                matched_detail = self._match_maintenance_text(text)
            if not matched_detail:
                return None
            if i + 1 < checks:
                time.sleep(max(0.2, interval))

        screenshot_path = ""
        if matched_detail and mcfg.get("save_screenshot", True):
            screenshot_path = self._save_maintenance_screenshot()

        with self._lock:
            self.state = "maintenance"
            self.detail = matched_detail
            self.maintenance_info = {
                "detected_at": datetime.now().isoformat(timespec="seconds"),
                "stage": "web",
                "detail": matched_detail,
                "screenshot_path": screenshot_path,
            }
        return matched_detail

    def check_ingame_ocr_maintenance(self, ocr_boxes: list[Any], _task: Any = None) -> str | None:
        mcfg = (self._settings_getter() or {}).get("maintenance") or {}
        if not mcfg.get("enabled", True):
            return None
        joined = " ".join(str(getattr(b, "name", b) or "") for b in (ocr_boxes or []))
        matched = self._match_maintenance_text(joined)
        if not matched:
            return None
        screenshot_path = self._save_maintenance_screenshot() if mcfg.get("save_screenshot", True) else ""
        with self._lock:
            self.state = "maintenance"
            self.detail = matched
            self.maintenance_info = {
                "detected_at": datetime.now().isoformat(timespec="seconds"),
                "stage": "ingame_ocr",
                "detail": matched,
                "screenshot_path": screenshot_path,
            }
        return matched

    def _save_maintenance_screenshot(self) -> str:
        cap = self._capture()
        if cap is None or not cap.connected():
            return ""
        try:
            jpg = cap.capture_jpeg(quality=80)
            if not jpg:
                return ""
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            path = self.logs_dir / f"maintenance_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jpg"
            path.write_bytes(jpg)
            return str(path)
        except Exception:
            return ""

    # ── Page inspection & state machine ──

    def _collect_page_snapshot(self) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"connected": False}

        url = cap.get_current_url()
        has_stream = bool(cap.has_live_webrtc_video())
        auth = cap.get_auth_signals()
        frame_texts: list[str] = []
        main_text = ""
        try:
            frames = cap.evaluate_all_frames(
                "() => (document.body && document.body.innerText) ? document.body.innerText.slice(0, 4000) : ''"
            )
            for item in frames:
                t = str(item.get("result") or "")
                if t:
                    frame_texts.append(t)
                    if item.get("is_main"):
                        main_text = t
        except Exception:
            main_text = cap.get_visible_text()
            if main_text:
                frame_texts.append(main_text)

        combined_text = _normalize_text("\n".join(frame_texts))
        return {
            "connected": True,
            "url": url,
            "has_stream": has_stream,
            "auth": auth,
            "main_text": _normalize_text(main_text),
            "combined_text": combined_text,
        }

    def inspect_state(self) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            with self._lock:
                self.state = "stopped"
                self.detail = "浏览器未启动"
                self.queue_info = None
                self.last_checked_at = time.time()
            return self.get_status()

        snap = self._collect_page_snapshot()
        url = snap.get("url", "")
        text = snap.get("combined_text", "")
        has_stream = bool(snap.get("has_stream"))
        auth = snap.get("auth") or {}

        # 1. Maintenance check (unless already streaming live game)
        if not has_stream:
            maint = self._match_maintenance_text(text)
            if maint:
                self.check_web_maintenance(confirm=False)
                return self.get_status()

        # 2. Live WebRTC game stream active
        if has_stream:
            with self._lock:
                self.state = "in_game"
                self.url = url
                self.detail = "已进入《云·终末地》实时画面"
                self.queue_info = None
                self.last_checked_at = time.time()
            return self.get_status()

        # 3. Queue state
        q_info = _extract_queue_info(text)
        if q_info is not None:
            with self._lock:
                self.state = "in_queue"
                self.url = url
                self.detail = q_info["excerpt"][:120]
                self.queue_info = q_info
                self.last_checked_at = time.time()
            return self.get_status()

        # 4. Login prompt / expired session
        login_prompt_hit = any(m in text for m in LOGIN_PROMPT_MARKERS)
        lobby_hit = any(m in text for m in LOBBY_AUTH_TEXTS)
        session_expired = "登录已失效" in text or "请重新登录" in text

        if session_expired or (login_prompt_hit and not ("退出登录" in text or "开始游戏" in text)):
            with self._lock:
                self.state = "need_login"
                self.url = url
                self.detail = "需要完成鹰角通行证登录（支持扫码或手机号验证码）"
                self.queue_info = None
                self.last_checked_at = time.time()
            return self.get_status()

        # 5. Logged-in lobby
        if lobby_hit or bool(auth.get("has_token")):
            with self._lock:
                self.state = "logged_in_lobby"
                self.url = url
                self.detail = "已登录《云·终末地》大厅，等待开始游戏"
                self.queue_info = None
                self.last_checked_at = time.time()
            return self.get_status()

        # 6. Loading / transitional
        with self._lock:
            self.state = "loading"
            self.url = url
            self.detail = text[:120] if text else "云游戏页面加载中"
            self.queue_info = None
            self.last_checked_at = time.time()
        return self.get_status()

    # ── UI button click helpers ──

    def _click_text_button(self, labels: list[str] | tuple[str, ...]) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"clicked": False, "label": ""}
        script = """(labels) => {
            const norm = (s) => String(s || '').replace(/\\s+/g, ' ').trim();
            const isVisible = (el) => {
                if (!el) return false;
                const st = window.getComputedStyle(el);
                if (!st || st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
                const r = el.getBoundingClientRect();
                return r.width >= 10 && r.height >= 10;
            };
            const nodes = Array.from(document.querySelectorAll('button, [role="button"], a, div, span'));
            for (const want of labels) {
                let best = null;
                let bestLen = 1e9;
                for (const el of nodes) {
                    if (!isVisible(el)) continue;
                    const txt = norm(el.innerText || el.textContent);
                    if (!txt || !txt.includes(want)) continue;
                    if (txt.length > want.length + 18) continue;
                    if (txt.length < bestLen) {
                        best = el;
                        bestLen = txt.length;
                    }
                }
                if (best) {
                    const r = best.getBoundingClientRect();
                    best.click();
                    return { clicked: true, label: want, x: r.left + r.width / 2, y: r.top + r.height / 2 };
                }
            }
            return { clicked: false, label: '' };
        }"""
        frames = cap.evaluate_all_frames(script, list(labels))
        for item in frames:
            res = item.get("result")
            if isinstance(res, dict) and res.get("clicked"):
                return res
        return {"clicked": False, "label": ""}

    def _dismiss_transient_modals(self) -> bool:
        """Handle connection timeout / failed start / resume-queue modals."""
        snap = self._collect_page_snapshot()
        text = snap.get("combined_text", "")
        if "有正在进行中的排队" in text:
            res = self._click_text_button(["继续排队", "继续", "确定", "确认"])
            return bool(res.get("clicked"))
        if "排队完成" in text:
            res = self._click_text_button(["进入游戏", "点击进入游戏", "立即进入"])
            return bool(res.get("clicked"))
        if any(m in text for m in CONNECTION_ERROR_MARKERS):
            res = self._click_text_button(["重试连接", "重新连接", "知道了", "确定", "退出游戏"])
            return bool(res.get("clicked"))
        if "点击空白处继续" in text:
            cap = self._capture()
            if cap is not None and cap.connected():
                cap.remote_click(cap.width / 2, cap.height / 2)
                return True
        return False

    # ── Enter game & queue polling ──

    def enter_game(
        self,
        *,
        timeout: float | None = None,
        stop_event: threading.Event | None = None,
        account_tag: str = "default",
    ) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            raise RuntimeError("无头浏览器尚未启动")

        cloud_cfg = (self._settings_getter() or {}).get("cloud") or {}
        max_wait = float(timeout if timeout is not None else cloud_cfg.get("queue_timeout", 3600))
        deadline = time.monotonic() + max(10.0, max_wait)
        last_start_click = 0.0
        loading_since = time.monotonic()

        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                return {"ok": False, "state": self.state, "message": "已取消进入游戏"}

            st = self.inspect_state()
            state = st.get("state")

            if state == "maintenance":
                info = self.maintenance_info or {}
                raise ServerMaintenanceError(
                    "检测到《云·终末地》服务器正在维护",
                    detail=str(info.get("detail") or self.detail),
                    screenshot_path=str(info.get("screenshot_path") or ""),
                )

            if state == "in_game":
                self.save_session_snapshot(account_tag=account_tag)
                cap.focus_game_surface()
                return {"ok": True, "state": "in_game", "message": "已成功进入《云·终末地》"}

            if state == "need_login":
                raise CloudLoginRequiredError("《云·终末地》登录态不存在或已过期，请先通过 Web 控制台扫码或手机号登录")

            # Dismiss transient prompts / resume queue / ready-to-enter
            if self._dismiss_transient_modals():
                time.sleep(1.0)
                continue

            if state == "logged_in_lobby":
                if time.monotonic() - last_start_click >= 4.0:
                    clicked = self._click_text_button(["开始游戏", "进入游戏", "立即体验", "启动游戏"])
                    if clicked.get("clicked"):
                        logger.info("Clicked cloud game start button: %s", clicked.get("label"))
                        last_start_click = time.monotonic()
            elif state == "in_queue":
                q = self.queue_info or {}
                if q.get("ready_to_enter"):
                    self._click_text_button(["进入游戏", "点击进入游戏", "立即进入"])
                logger.info("Waiting in《云·终末地》queue: %s", q.get("excerpt", "")[:80])
            elif state == "loading":
                if time.monotonic() - loading_since > 25.0:
                    self._click_text_button(["开始游戏", "重新加载"])
                    loading_since = time.monotonic()

            time.sleep(1.5)

        return {"ok": False, "state": self.state, "message": f"等待进入《云·终末地》超时 ({int(max_wait)}s)"}

    # ── Session persistence snapshot ──

    def save_session_snapshot(self, account_tag: str = "default") -> Path | None:
        cap = self._capture()
        if cap is None or not cap.connected():
            return None
        try:
            state = cap.export_storage_state()
            if not state:
                return None
            safe = sanitize_account_tag(account_tag)
            self.sessions_dir.mkdir(parents=True, exist_ok=True)
            out = self.sessions_dir / f"{safe}.json"
            out.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            return out
        except Exception as e:
            logger.debug("Saving session snapshot failed: %s", e)
            return None

    # ── Captcha & QR Code extraction ──

    def _find_visible_box(self, selectors: list[str]) -> dict[str, Any] | None:
        cap = self._capture()
        if cap is None or not cap.connected():
            return None
        script = """(selectors) => {
            for (const sel of selectors) {
                const els = document.querySelectorAll(sel);
                for (const el of els) {
                    const st = window.getComputedStyle(el);
                    if (!st || st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) continue;
                    const r = el.getBoundingClientRect();
                    if (r.width >= 60 && r.height >= 60) {
                        return { selector: sel, x: r.left, y: r.top, width: r.width, height: r.height };
                    }
                }
            }
            return null;
        }"""
        frames = cap.evaluate_all_frames(script, selectors)
        for item in frames:
            res = item.get("result")
            if isinstance(res, dict) and res.get("width", 0) >= 60:
                ox, oy = item.get("offset") or [0.0, 0.0]
                return {
                    "selector": res["selector"],
                    "frame_url": item.get("url", ""),
                    "x": float(res["x"]) + float(ox),
                    "y": float(res["y"]) + float(oy),
                    "width": float(res["width"]),
                    "height": float(res["height"]),
                }
        return None

    def _find_qrcode_element(self) -> dict[str, Any] | None:
        cap = self._capture()
        if cap is None or not cap.connected():
            return None
        script = """() => {
            const isVisible = (el) => {
                const st = window.getComputedStyle(el);
                if (!st || st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
                const r = el.getBoundingClientRect();
                return r.width >= 90 && r.height >= 90 && r.width <= 480 && r.height <= 480;
            };
            const isSquare = (r) => Math.abs(r.width - r.height) <= Math.max(24, r.width * 0.25);

            // 1. Prefer canvas/img inside QR-named containers
            const qrHints = ['qr', 'qrcode', 'scan', 'code'];
            const candidates = Array.from(document.querySelectorAll('canvas, img'));
            for (const el of candidates) {
                if (!isVisible(el)) continue;
                const r = el.getBoundingClientRect();
                if (!isSquare(r)) continue;
                const meta = (
                    String(el.id || '') + ' ' +
                    String(el.className || '') + ' ' +
                    String(el.alt || '') + ' ' +
                    String(el.parentElement ? el.parentElement.className : '')
                ).toLowerCase();
                if (qrHints.some((h) => meta.includes(h)) || String(el.src || '').startsWith('data:image/')) {
                    let dataUrl = '';
                    try {
                        if (el.tagName === 'CANVAS') dataUrl = el.toDataURL('image/png');
                        else if (String(el.src || '').startsWith('data:image/')) dataUrl = el.src;
                    } catch (e) {}
                    return {
                        tag: el.tagName,
                        x: r.left, y: r.top, width: r.width, height: r.height,
                        data_url: dataUrl
                    };
                }
            }
            return null;
        }"""
        frames = cap.evaluate_all_frames(script)
        for item in frames:
            res = item.get("result")
            if isinstance(res, dict) and res.get("width", 0) >= 90:
                ox, oy = item.get("offset") or [0.0, 0.0]
                return {
                    "tag": res.get("tag", ""),
                    "frame_url": item.get("url", ""),
                    "x": float(res["x"]) + float(ox),
                    "y": float(res["y"]) + float(oy),
                    "width": float(res["width"]),
                    "height": float(res["height"]),
                    "data_url": str(res.get("data_url") or ""),
                }
        return None

    def login_get_qrcode(self, *, refresh_if_expired: bool = True) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "available": False, "message": "无头浏览器尚未启动"}

        snap = self._collect_page_snapshot()
        text = snap.get("combined_text", "")
        if "二维码已过期" in text and refresh_if_expired:
            self._click_text_button(["刷新", "重新获取", "点击刷新"])
            time.sleep(0.8)

        qr = self._find_qrcode_element()
        if qr is None:
            # Try switching to QR login tab / opening login modal
            self._click_text_button(["扫码登录", "二维码登录", "登录", "立即登录", "开始游戏"])
            time.sleep(0.8)
            qr = self._find_qrcode_element()

        if qr is None:
            return {
                "ok": False,
                "available": False,
                "message": "当前页面未检测到登录二维码（可能已登录或需要先打开登录弹窗）",
                "state": self.inspect_state().get("state"),
            }

        self._last_login_stage = "qrcode_ready"
        return {
            "ok": True,
            "available": True,
            "message": "已获取登录二维码",
            "box": {"x": qr["x"], "y": qr["y"], "width": qr["width"], "height": qr["height"]},
            "expired": "二维码已过期" in text,
            "data_url_present": bool(qr.get("data_url")),
        }

    def login_get_qrcode_image(self) -> bytes | None:
        cap = self._capture()
        if cap is None or not cap.connected():
            return None
        qr = self._find_qrcode_element()
        if qr is None:
            self._click_text_button(["扫码登录", "二维码登录"])
            time.sleep(0.6)
            qr = self._find_qrcode_element()
        if qr is None:
            return None
        data_url = str(qr.get("data_url") or "")
        if data_url.startswith("data:image/") and "," in data_url:
            try:
                return base64.b64decode(data_url.split(",", 1)[1])
            except Exception:
                pass
        return cap.capture_clip_png(qr["x"] - 8, qr["y"] - 8, qr["width"] + 16, qr["height"] + 16)

    # ── Stepwise Phone / SMS / Password / Captcha Login (aligned with OK-WW API) ──

    def login_status(self) -> dict[str, Any]:
        st = self.inspect_state()
        cap = self._capture()
        connected = bool(cap is not None and cap.connected())
        captcha_box = self._find_visible_box(CAPTCHA_SELECTORS) if connected else None
        qr_box = self._find_qrcode_element() if connected else None
        phone_vis = cap.has_visible_selector_in_frames(PHONE_INPUT_SELECTORS) if connected else {"found": False}
        auth = cap.get_auth_signals() if connected else {}

        logged_in = st.get("state") in ("logged_in_lobby", "in_queue", "in_game")
        stage = "logged_in" if logged_in else (
            "captcha" if captcha_box else (
                "qrcode_ready" if qr_box else (
                    "login_dialog" if phone_vis.get("found") else self._last_login_stage
                )
            )
        )
        return {
            "ok": True,
            "logged_in": logged_in,
            "has_token": bool(auth.get("has_token")),
            "state": st.get("state"),
            "stage": stage,
            "login_dialog_visible": bool(phone_vis.get("found") or qr_box),
            "qrcode_available": bool(qr_box),
            "captcha_required": bool(captcha_box),
            "captcha": {"active": bool(captcha_box), "box": captcha_box, "hint": "请完成人机滑块/点选验证" if captcha_box else ""},
            "sms_countdown": 0,
            "error_message": self._last_login_error,
            "message": "已登录" if logged_in else (st.get("detail") or "未登录"),
        }

    def login_open(self, *, force: bool = False, timeout: float = 8.0, poll_interval: float = 0.4) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "message": "无头浏览器尚未启动"}

        st = self.login_status()
        if st.get("logged_in") and not force:
            return {**st, "ok": True, "message": "当前已处于登录状态"}

        deadline = time.monotonic() + max(1.0, float(timeout))
        self._click_text_button(["登录", "立即登录", "注册/登录", "手机号登录", "开始游戏"])
        while time.monotonic() < deadline:
            cur = self.login_status()
            if cur.get("logged_in") or cur.get("login_dialog_visible") or cur.get("qrcode_available"):
                self._last_login_stage = cur.get("stage", "login_dialog")
                return {**cur, "ok": True, "message": "登录界面已就绪"}
            time.sleep(max(0.15, float(poll_interval)))

        cur = self.login_status()
        return {**cur, "ok": False, "message": "未检测到登录弹窗，请通过实时画面点击登录入口"}

    def login_input_phone(self, phone: str, *, agree: bool = True) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "message": "无头浏览器尚未启动"}
        clean = re.sub(r"\D", "", str(phone or ""))
        if len(clean) < 7:
            return {"ok": False, "message": "请输入有效的手机号"}

        # Switch to phone/SMS tab if currently on QR tab
        res = cap.find_frame_and_fill(PHONE_INPUT_SELECTORS, clean)
        if not res.get("ok"):
            self._click_text_button(["验证码登录", "手机号登录", "短信登录", "其他登录方式", "密码登录"])
            time.sleep(0.5)
            res = cap.find_frame_and_fill(PHONE_INPUT_SELECTORS, clean)
        if not res.get("ok"):
            self._last_login_error = "未找到手机号输入框"
            return {"ok": False, "message": self._last_login_error}

        self._last_phone = clean
        if agree:
            cap.find_frame_and_click(AGREE_CHECKBOX_SELECTORS, only_if_unchecked=True)
        self._last_login_stage = "phone_entered"
        self._last_login_error = ""
        return {**self.login_status(), "ok": True, "message": "已填入手机号"}

    def login_send_code(self, *, timeout: float = 4.0, poll_interval: float = 0.4) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "message": "无头浏览器尚未启动"}
        clicked = self._click_text_button(["获取验证码", "发送验证码", "重新获取"])
        if not clicked.get("clicked"):
            self._last_login_error = "未找到获取验证码按钮"
            return {"ok": False, "message": self._last_login_error}

        deadline = time.monotonic() + max(0.5, float(timeout))
        while time.monotonic() < deadline:
            st = self.login_status()
            if st.get("captcha_required"):
                self._last_login_stage = "captcha"
                return {**st, "ok": True, "message": "已触发人机验证，请完成滑块/点选验证"}
            time.sleep(max(0.15, float(poll_interval)))

        self._last_login_stage = "code_sent"
        return {**self.login_status(), "ok": True, "message": "已触发发送短信验证码"}

    def login_get_captcha(self) -> dict[str, Any]:
        st = self.login_status()
        return {
            "ok": True,
            "captcha_required": bool(st.get("captcha_required")),
            "captcha": st.get("captcha"),
            "message": "检测到人机验证" if st.get("captcha_required") else "当前无活跃人机验证",
        }

    def login_get_captcha_image(self) -> bytes | None:
        cap = self._capture()
        if cap is None or not cap.connected():
            return None
        box = self._find_visible_box(CAPTCHA_SELECTORS)
        if box is None:
            return None
        return cap.capture_clip_png(box["x"], box["y"], box["width"], box["height"])

    def login_interact_captcha(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        wait_after: float = 1.5,
    ) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "message": "无头浏览器尚未启动"}
        p = params or {}
        act = (action or "").strip().lower()
        box = self._find_visible_box(CAPTCHA_SELECTORS)
        ox = float(box["x"]) if (box and p.get("relative_to_box")) else 0.0
        oy = float(box["y"]) if (box and p.get("relative_to_box")) else 0.0

        if act == "refresh":
            self._click_text_button(["刷新", "换一张"])
        elif act == "click":
            cap.remote_click(float(p["x"]) + ox, float(p["y"]) + oy)
        elif act == "drag":
            cap.remote_drag(
                float(p["x1"]) + ox,
                float(p["y1"]) + oy,
                float(p["x2"]) + ox,
                float(p["y2"]) + oy,
                duration_ms=int(p.get("duration_ms", 420)),
                steps=int(p.get("steps", 20)),
            )
        else:
            return {"ok": False, "message": f"不支持的验证码操作: {action}"}

        if wait_after > 0:
            time.sleep(min(5.0, float(wait_after)))
        return {**self.login_status(), "ok": True, "message": f"已执行人机验证操作: {act}"}

    def login_input_code(self, code: str) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "message": "无头浏览器尚未启动"}
        clean = str(code or "").strip()
        if not clean:
            return {"ok": False, "message": "验证码不能为空"}
        res = cap.find_frame_and_fill(CODE_INPUT_SELECTORS, clean)
        if not res.get("ok"):
            self._last_login_error = "未找到验证码输入框"
            return {"ok": False, "message": self._last_login_error}
        self._last_login_stage = "code_entered"
        return {**self.login_status(), "ok": True, "message": "已填入短信验证码"}

    def login_input_password(self, password: str) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "message": "无头浏览器尚未启动"}
        if not password:
            return {"ok": False, "message": "密码不能为空"}
        res = cap.find_frame_and_fill(PASSWORD_INPUT_SELECTORS, password)
        if not res.get("ok"):
            self._click_text_button(["密码登录", "账号密码登录"])
            time.sleep(0.5)
            res = cap.find_frame_and_fill(PASSWORD_INPUT_SELECTORS, password)
        if not res.get("ok"):
            self._last_login_error = "未找到密码输入框"
            return {"ok": False, "message": self._last_login_error}
        self._last_login_stage = "password_entered"
        return {**self.login_status(), "ok": True, "message": "已填入密码"}

    def login_submit(
        self,
        *,
        account_tag: str = "default",
        timeout: float = 15.0,
        poll_interval: float = 0.5,
    ) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "logged_in": False, "message": "无头浏览器尚未启动"}

        self._click_text_button(["登录", "立即登录", "确认登录", "下一步"])
        deadline = time.monotonic() + max(1.0, float(timeout))
        while time.monotonic() < deadline:
            st = self.login_status()
            if st.get("logged_in"):
                self.save_session_snapshot(account_tag=account_tag)
                self._last_login_stage = "logged_in"
                self._last_login_error = ""
                return {**st, "ok": True, "logged_in": True, "message": "《云·终末地》登录成功"}
            if st.get("captcha_required"):
                return {**st, "ok": False, "logged_in": False, "message": "需要完成人机验证"}
            time.sleep(max(0.2, float(poll_interval)))

        st = self.login_status()
        return {**st, "ok": False, "logged_in": False, "message": "等待登录态生效超时，请检查验证码或人机验证"}

    def sms_send_code(self, phone: str) -> dict[str, Any]:
        open_res = self.login_open(force=False, timeout=5.0)
        if open_res.get("logged_in"):
            return open_res
        p_res = self.login_input_phone(phone, agree=True)
        if not p_res.get("ok"):
            return p_res
        return self.login_send_code(timeout=4.0)

    def sms_verify_code(
        self,
        code: str,
        *,
        account_tag: str = "default",
        timeout: float = 15.0,
        poll_interval: float = 0.5,
    ) -> dict[str, Any]:
        c_res = self.login_input_code(code)
        if not c_res.get("ok"):
            return {**c_res, "logged_in": False}
        return self.login_submit(account_tag=account_tag, timeout=timeout, poll_interval=poll_interval)
