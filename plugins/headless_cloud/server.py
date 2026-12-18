"""SRA/OKWW-aligned external HTTP API & Web Console server for OK-EF (ok-end-field) Headless Cloud."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Any

from plugins.headless_cloud import (
    CloudPlaytimeExhaustedError,
    LlmVisionError,
    PLUGIN_VERSION,
    ServerMaintenanceError,
)
from plugins.headless_cloud.runtime import HeadlessRuntime

logger = logging.getLogger("headless_cloud.server")

STATIC_INDEX_PATH = Path(__file__).resolve().parent / "static" / "index.html"
SSE_KEEPALIVE_INTERVAL = 15.0


def _parse_int(value: Any, default: int, *, name: str = "param", minimum: int | None = None, maximum: int | None = None) -> int:
    if value is None or value == "":
        num = default
    else:
        try:
            num = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid integer for '{name}': {value!r}") from exc
    if minimum is not None and num < minimum:
        num = minimum
    if maximum is not None and num > maximum:
        num = maximum
    return num


def _parse_float(value: Any, default: float, *, name: str = "param", minimum: float | None = None) -> float:
    if value is None or value == "":
        num = default
    else:
        try:
            num = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid number for '{name}': {value!r}") from exc
    if minimum is not None and num < minimum:
        num = minimum
    return num


def envelope(success: bool, message: str = "ok", data: Any = None) -> dict[str, Any]:
    return {"success": bool(success), "message": message, "data": data}


def build_openapi_spec() -> dict[str, Any]:
    return {
        "openapi": "3.0.3",
        "info": {
            "title": "OK-EF Headless Cloud API",
            "version": PLUGIN_VERSION,
            "description": "External HTTP API for OK-EF (Arknights: Endfield) Headless Cloud Gaming.",
        },
        "paths": {
            "/api/health": {"get": {"summary": "Health check (unauthenticated)"}},
            "/api/auth": {"post": {"summary": "Verify access token"}},
            "/api/app/system-info": {"get": {"summary": "System, cloud, task, and LLM vision status"}},
            "/api/tasks": {"get": {"summary": "List available OK-EF tasks (Chinese names & config counts)"}},
            "/api/tasks/{task_id}/config": {
                "get": {"summary": "Get full Chinese task config schema & values"},
                "put": {"summary": "Update task config"},
            },
            "/api/tasks/{task_id}/config/reset": {"post": {"summary": "Reset a task config to defaults"}},
            "/api/global-configs": {"get": {"summary": "List OK-EF global configs"}},
            "/api/global-configs/{name}": {"put": {"summary": "Update a global config"}},
            "/api/task/run": {"post": {"summary": "Run one or more OK-EF tasks"}},
            "/api/task/single": {"post": {"summary": "Run a single OK-EF task"}},
            "/api/task/stop": {"post": {"summary": "Stop running tasks"}},
            "/api/task/status": {"get": {"summary": "Get task execution status"}},
            "/api/backend/restart": {"post": {"summary": "Restart headless browser"}},
            "/api/backend/stop": {"post": {"summary": "Stop tasks and close headless browser"}},
            "/api/backend/logs": {"get": {"summary": "Fetch recent logs"}},
            "/api/backend/logs/stream": {"get": {"summary": "SSE real-time log stream"}},
            "/api/backend/screenshot": {"get": {"summary": "Capture current browser screen (JPEG/PNG)"}},
            "/api/cloudgame/status": {"get": {"summary": "Cloud game state machine & maintenance status"}},
            "/api/cloudgame/start": {"post": {"summary": "Start headless browser"}},
            "/api/cloudgame/stop": {"post": {"summary": "Stop headless browser"}},
            "/api/cloudgame/enter": {"post": {"summary": "Enter game & poll queue"}},
            "/api/cloudgame/reload": {"post": {"summary": "Reload cloud page"}},
            "/api/cloudgame/sms/send": {"post": {"summary": "Phone SMS login helper: send code"}},
            "/api/cloudgame/sms/verify": {"post": {"summary": "Phone SMS login helper: submit code"}},
            "/api/cloudgame/login/status": {"get": {"summary": "Cloud game login status"}},
            "/api/cloudgame/login/open": {"post": {"summary": "Open cloud game login modal"}},
            "/api/cloudgame/login/qrcode": {"get": {"summary": "Inspect QR code login availability"}},
            "/api/cloudgame/login/qrcode/start": {"post": {"summary": "Start QR code login flow and prepare QR image"}},
            "/api/cloudgame/login/qrcode/refresh": {"post": {"summary": "Refresh QR code login image"}},
            "/api/cloudgame/login/qrcode/image": {"get": {"summary": "Fetch current QR code image (PNG)"}},
            "/api/cloudgame/login/phone": {"post": {"summary": "Input phone number and accept terms"}},
            "/api/cloudgame/login/password": {"post": {"summary": "Input account password"}},
            "/api/cloudgame/login/code/send": {"post": {"summary": "Send SMS login code"}},
            "/api/cloudgame/login/captcha": {"get": {"summary": "Fetch current captcha state"}},
            "/api/cloudgame/login/captcha/image": {"get": {"summary": "Fetch current captcha image (PNG)"}},
            "/api/cloudgame/login/captcha/interact": {"post": {"summary": "Interact with captcha"}},
            "/api/cloudgame/login/code/input": {"post": {"summary": "Input SMS login code"}},
            "/api/cloudgame/login/submit": {"post": {"summary": "Submit login and require logged-in state"}},
            "/api/cloudgame/session/inject": {"post": {"summary": "Inject external storage/cookies and reload"}},
            "/api/vision/test": {"post": {"summary": "Test OpenAI-compatible multimodal LLM connection"}},
            "/api/vision/locate": {"post": {"summary": "Locate target via LLM vision"}},
            "/api/vision/analyze": {"post": {"summary": "Analyze current screen via LLM vision"}},
            "/api/configs": {"get": {"summary": "List native config files"}},
            "/api/configs/{name}": {"get": {"summary": "Read config file"}, "put": {"summary": "Update config file"}},
            "/api/settings": {"get": {"summary": "Read plugin settings"}, "put": {"summary": "Update plugin settings"}},
            "/api/notify/test": {"post": {"summary": "Send test notification"}},
            "/api/operator/list": {"get": {"summary": "List remote operator methods"}},
            "/api/operator/help/{method}": {"get": {"summary": "Describe an operator method"}},
            "/api/operator/call": {"post": {"summary": "Invoke a remote operator method"}},
        },
    }


class HeadlessApiService:
    """Framework-agnostic API controller backing Starlette and stdlib HTTP servers."""

    def __init__(self, runtime: HeadlessRuntime, access_token: str | None = None):
        self.runtime = runtime
        env_token = os.environ.get("OKEF_ACCESS_TOKEN", "")
        self.access_token = (access_token if access_token is not None else env_token).strip()

    def is_authorized(self, auth_header: str = "", query_token: str = "", x_access_token: str = "") -> bool:
        if not self.access_token:
            return True
        candidate = ""
        if auth_header:
            parts = auth_header.strip().split(" ", 1)
            candidate = parts[1].strip() if len(parts) == 2 and parts[0].lower() == "bearer" else auth_header.strip()
        if not candidate and x_access_token:
            candidate = x_access_token.strip()
        if not candidate and query_token:
            candidate = query_token.strip()
        return bool(candidate) and secrets.compare_digest(candidate, self.access_token)

    def _ensure_login_browser_for_tag(self, account_tag: Any = None) -> None:
        from plugins.headless_cloud.headless_browser import sanitize_account_tag

        raw_tag = str(account_tag or "").strip()
        cap = self.runtime.get_login_capture()
        if cap is None or not cap.connected():
            self.runtime.ensure_browser_started(
                account_tag=raw_tag or None,
                persist_tag=False,
                purpose="login",
            )
            return
        if raw_tag:
            cur_tag = sanitize_account_tag(getattr(cap, "account_tag", "default"))
            want_tag = sanitize_account_tag(raw_tag)
            if cur_tag != want_tag:
                self.runtime.ensure_browser_started(
                    account_tag=raw_tag,
                    persist_tag=False,
                    purpose="login",
                )

    def handle_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        query: dict[str, str] | None = None,
        auth_header: str = "",
        x_access_token: str = "",
    ) -> tuple[int, dict[str, Any]]:
        m = method.upper()
        q = query or {}
        p = path.rstrip("/") or "/"
        payload = body if isinstance(body, dict) else {}

        if m == "GET" and p == "/api/health":
            return 200, envelope(True, "healthy", {"status": "ok", "version": PLUGIN_VERSION, "game": "okef"})
        if m == "GET" and p == "/openapi.json":
            return 200, build_openapi_spec()

        if m == "POST" and p == "/api/auth":
            if "token" in payload:
                ok = self.is_authorized(query_token=str(payload.get("token", "")))
            else:
                ok = self.is_authorized(
                    auth_header=auth_header,
                    x_access_token=x_access_token,
                    query_token=q.get("token", ""),
                )
            return (200, envelope(True, "authorized", {"auth_required": bool(self.access_token)})) if ok else (
                401,
                envelope(False, "Invalid access token"),
            )

        if not self.is_authorized(
            auth_header=auth_header,
            x_access_token=x_access_token,
            query_token=q.get("token", ""),
        ):
            return 401, envelope(False, "Unauthorized: invalid or missing access token")

        try:
            if m == "GET" and p == "/api/app/system-info":
                return 200, envelope(True, "ok", self.runtime.get_system_info())

            if m == "GET" and p == "/api/tasks":
                return 200, envelope(True, "ok", self.runtime.list_tasks())
            if p.startswith("/api/tasks/"):
                from urllib.parse import unquote

                rest = p[len("/api/tasks/"):]
                if m == "POST" and rest.endswith("/config/reset"):
                    task_id = unquote(rest[:-len("/config/reset")])
                    data = self.runtime.reset_task_config(task_id)
                    return 200, envelope(True, f"已重置任务配置：{data['name']}", data)
                if rest.endswith("/config"):
                    task_id = unquote(rest[:-len("/config")])
                    if m == "GET":
                        data = self.runtime.get_task_config(task_id)
                        return 200, envelope(True, "ok", data)
                    if m == "PUT":
                        data = self.runtime.update_task_config(task_id, payload)
                        return 200, envelope(True, f"已保存任务配置：{data['name']}", data)
            if m == "GET" and p == "/api/global-configs":
                return 200, envelope(True, "ok", self.runtime.list_global_configs())
            if m == "PUT" and p.startswith("/api/global-configs/"):
                from urllib.parse import unquote

                cfg_key = unquote(p[len("/api/global-configs/"):])
                data = self.runtime.update_global_config(cfg_key, payload)
                return 200, envelope(True, f"已保存全局配置：{data['name']}", data)
            if m == "GET" and p == "/api/task/status":
                return 200, envelope(True, "ok", self.runtime.get_task_status())
            if m == "POST" and p == "/api/task/run":
                tasks = payload.get("tasks") or ["DailyTask"]
                if not isinstance(tasks, list) or not tasks:
                    return 400, envelope(False, "tasks must be a non-empty list")
                res = self.runtime.run_tasks_async(
                    tasks,
                    account_tag=payload.get("account_tag"),
                    exit_browser_after=bool(payload.get("exit_browser_after", True)),
                    notify=bool(payload.get("notify", True)),
                    isolate_worker=payload.get("isolate_worker"),
                )
                return (200 if res.get("started") else 409), envelope(
                    bool(res.get("started")), res.get("message", "tasks started"), res
                )
            if m == "POST" and p == "/api/task/single":
                task = payload.get("task")
                if not task:
                    return 400, envelope(False, "task is required")
                res = self.runtime.run_tasks_async(
                    [task],
                    account_tag=payload.get("account_tag"),
                    exit_browser_after=bool(payload.get("exit_browser_after", True)),
                    notify=bool(payload.get("notify", True)),
                    isolate_worker=payload.get("isolate_worker"),
                )
                return (200 if res.get("started") else 409), envelope(
                    bool(res.get("started")), res.get("message", "task started"), res
                )
            if m == "POST" and p == "/api/task/stop":
                return 200, envelope(True, "task stop requested", self.runtime.stop_tasks())

            if m == "POST" and p == "/api/backend/restart":
                st = self.runtime.restart_browser()
                return 200, envelope(True, "browser restarted", st)
            if m == "POST" and p == "/api/backend/stop":
                self.runtime.stop_tasks()
                self.runtime.stop_browser()
                self.runtime.shutdown_ok()
                return 200, envelope(True, "backend stopped", self.runtime.get_cloud_status(live=False))
            if m == "GET" and p == "/api/backend/logs":
                limit = _parse_int(q.get("limit"), 200, name="limit", minimum=1, maximum=2000)
                return 200, envelope(True, "ok", self.runtime.log_buffer.recent(limit=limit))

            # Cloud game lifecycle & login
            if m == "GET" and p == "/api/cloudgame/status":
                live = q.get("inspect", "true").lower() in ("1", "true", "yes")
                purpose = str(q.get("purpose", "task") or "task").strip().lower()
                return 200, envelope(True, "ok", self.runtime.get_cloud_status(live=live, purpose=purpose))
            if m == "POST" and p == "/api/cloudgame/start":
                purpose = str(payload.get("purpose", "task") or "task").strip().lower()
                st = self.runtime.ensure_browser_started(
                    account_tag=payload.get("account_tag"),
                    purpose=purpose,
                )
                return 200, envelope(True, "browser started", st)
            if m == "POST" and p == "/api/cloudgame/stop":
                purpose = str(payload.get("purpose", "all") or "all").strip().lower()
                self.runtime.stop_browser(purpose=purpose)
                status_data = (
                    self.runtime.get_login_cloud().get_status()
                    if purpose == "login"
                    else self.runtime.cloud.get_status()
                )
                return 200, envelope(True, "browser stopped", status_data)
            if m == "POST" and p == "/api/cloudgame/enter":
                timeout = _parse_float(payload.get("timeout"), 120.0, name="timeout", minimum=1.0)
                tag = payload.get("account_tag") or (self.runtime.settings_store.get().get("cloud") or {}).get(
                    "account_tag", "default"
                )
                res = self.runtime.cloud.enter_game(timeout=timeout, account_tag=tag)
                return 200, envelope(bool(res.get("ok")), res.get("message", ""), res)
            if m == "POST" and p == "/api/cloudgame/reload":
                purpose = str(payload.get("purpose", "task") or "task").strip().lower()
                ok, msg, data = self.runtime.operator_call("reload", {"purpose": purpose})
                return (200 if ok else 400), envelope(ok, msg, data)
            if m == "POST" and p == "/api/cloudgame/sms/send":
                res = self.runtime.get_login_cloud().sms_send_code(str(payload.get("phone", "")))
                return (200 if res.get("ok") else 400), envelope(bool(res.get("ok")), res.get("message", ""), res)
            if m == "POST" and p == "/api/cloudgame/sms/verify":
                tag = payload.get("account_tag") or (self.runtime.settings_store.get().get("cloud") or {}).get(
                    "account_tag", "default"
                )
                res = self.runtime.get_login_cloud().sms_verify_code(
                    str(payload.get("code", "")),
                    account_tag=tag,
                    timeout=_parse_float(payload.get("timeout"), 15.0, name="timeout", minimum=1.0),
                    poll_interval=_parse_float(payload.get("poll_interval"), 0.5, name="poll_interval", minimum=0.1),
                )
                ok = bool(res.get("ok")) and bool(res.get("logged_in"))
                return (200 if ok else 400), envelope(ok, res.get("message", ""), res)

            if m == "GET" and p == "/api/cloudgame/login/status":
                res = self.runtime.get_login_cloud().login_status()
                return 200, envelope(bool(res.get("ok", True)), res.get("message", "ok"), res)
            if m == "POST" and p == "/api/cloudgame/login/open":
                if payload.get("account_tag"):
                    self._ensure_login_browser_for_tag(payload.get("account_tag"))
                res = self.runtime.get_login_cloud().login_open(
                    force=bool(payload.get("force", False)),
                    timeout=_parse_float(payload.get("timeout"), 8.0, name="timeout", minimum=0.5),
                    poll_interval=_parse_float(payload.get("poll_interval"), 0.4, name="poll_interval", minimum=0.1),
                )
                return (200 if res.get("ok") else 400), envelope(bool(res.get("ok")), res.get("message", ""), res)
            if m == "POST" and p in ("/api/cloudgame/login/qrcode/start", "/api/cloudgame/qrcode/start"):
                if payload.get("account_tag") or self.runtime.get_login_capture() is None:
                    self._ensure_login_browser_for_tag(payload.get("account_tag"))
                res = self.runtime.get_login_cloud().login_get_qrcode(
                    refresh_if_expired=True,
                    force_refresh=bool(payload.get("refresh", False)),
                    timeout=_parse_float(payload.get("timeout"), 10.0, name="timeout", minimum=1.0),
                )
                return 200, envelope(bool(res.get("ok")), res.get("message", ""), res)
            if m == "POST" and p in ("/api/cloudgame/login/qrcode/refresh", "/api/cloudgame/qrcode/refresh"):
                if payload.get("account_tag") or self.runtime.get_login_capture() is None:
                    self._ensure_login_browser_for_tag(payload.get("account_tag"))
                res = self.runtime.get_login_cloud().login_get_qrcode(
                    refresh_if_expired=True,
                    force_refresh=True,
                    timeout=_parse_float(payload.get("timeout"), 10.0, name="timeout", minimum=1.0),
                )
                return 200, envelope(bool(res.get("ok")), res.get("message", ""), res)
            if m == "GET" and p in ("/api/cloudgame/login/qrcode", "/api/cloudgame/qrcode"):
                refresh = q.get("refresh", "true").lower() in ("1", "true", "yes")
                force_refresh = q.get("force", "false").lower() in ("1", "true", "yes")
                res = self.runtime.get_login_cloud().login_get_qrcode(
                    refresh_if_expired=refresh,
                    force_refresh=force_refresh,
                )
                return (200 if res.get("ok") else 404), envelope(bool(res.get("ok")), res.get("message", ""), res)
            if m == "POST" and p == "/api/cloudgame/login/phone":
                res = self.runtime.get_login_cloud().login_input_phone(
                    str(payload.get("phone", "")), agree=bool(payload.get("agree", True))
                )
                return (200 if res.get("ok") else 400), envelope(bool(res.get("ok")), res.get("message", ""), res)
            if m == "POST" and p == "/api/cloudgame/login/password":
                res = self.runtime.get_login_cloud().login_input_password(str(payload.get("password", "")))
                return (200 if res.get("ok") else 400), envelope(bool(res.get("ok")), res.get("message", ""), res)
            if m == "POST" and p == "/api/cloudgame/login/code/send":
                res = self.runtime.get_login_cloud().login_send_code(
                    timeout=_parse_float(payload.get("timeout"), 4.0, name="timeout", minimum=0.5),
                    poll_interval=_parse_float(payload.get("poll_interval"), 0.4, name="poll_interval", minimum=0.1),
                )
                return (200 if res.get("ok") else 400), envelope(bool(res.get("ok")), res.get("message", ""), res)
            if m == "GET" and p == "/api/cloudgame/login/captcha":
                res = self.runtime.get_login_cloud().login_get_captcha()
                return 200, envelope(bool(res.get("ok", True)), res.get("message", ""), res)
            if m == "POST" and p == "/api/cloudgame/login/captcha/interact":
                action = str(payload.get("action", ""))
                wait_after = _parse_float(payload.get("wait_after"), 1.5, name="wait_after", minimum=0.0)
                raw_params = payload.get("params")
                params = raw_params if isinstance(raw_params, dict) else {
                    k: v for k, v in payload.items() if k not in ("action", "wait_after")
                }
                res = self.runtime.get_login_cloud().login_interact_captcha(action, params, wait_after=wait_after)
                return (200 if res.get("ok") else 400), envelope(bool(res.get("ok")), res.get("message", ""), res)
            if m == "POST" and p == "/api/cloudgame/login/code/input":
                res = self.runtime.get_login_cloud().login_input_code(str(payload.get("code", "")))
                return (200 if res.get("ok") else 400), envelope(bool(res.get("ok")), res.get("message", ""), res)
            if m == "POST" and p == "/api/cloudgame/login/submit":
                tag = payload.get("account_tag") or (self.runtime.settings_store.get().get("cloud") or {}).get(
                    "account_tag", "default"
                )
                res = self.runtime.get_login_cloud().login_submit(
                    account_tag=tag,
                    timeout=_parse_float(payload.get("timeout"), 15.0, name="timeout", minimum=1.0),
                    poll_interval=_parse_float(payload.get("poll_interval"), 0.5, name="poll_interval", minimum=0.1),
                )
                ok = bool(res.get("ok")) and bool(res.get("logged_in"))
                return (200 if ok else 400), envelope(ok, res.get("message", ""), res)
            if m == "POST" and p == "/api/cloudgame/session/inject":
                tag = payload.get("account_tag") or (self.runtime.settings_store.get().get("cloud") or {}).get(
                    "account_tag", "default"
                )
                default_purpose = "login" if self.runtime.has_dedicated_login_browser() else "task"
                purpose = str(payload.get("purpose", default_purpose) or default_purpose).strip().lower()
                if bool(payload.get("auto_start", False)):
                    self.runtime.ensure_browser_started(account_tag=tag, purpose=purpose)
                cap = self.runtime.get_login_capture() if purpose == "login" else self.runtime._browser_capture
                if cap is None or not cap.connected():
                    return 400, envelope(False, "无头浏览器尚未启动")
                inj = cap.inject_storage_session(
                    local_storage=payload.get("local_storage"),
                    cookies=payload.get("cookies"),
                    reload=bool(payload.get("reload", True)),
                )
                target_cloud = self.runtime.get_login_cloud() if purpose == "login" else self.runtime.cloud
                st = target_cloud.login_status()
                ok = bool(inj.get("ok")) and bool(st.get("logged_in"))
                return (200 if ok else 400), envelope(ok, st.get("message", ""), {**inj, **st})

            # Multimodal LLM vision
            if m == "POST" and p == "/api/vision/test":
                if payload.get("base_url") or payload.get("model"):
                    from plugins.headless_cloud.llm_vision import LlmVision

                    current = self.runtime.settings_store.get().get("llm_vision") or {}
                    merged = dict(current)
                    merged.update({k: v for k, v in payload.items() if v is not None and "****" not in str(v)})
                    merged["enabled"] = True
                    client = LlmVision.from_dict(merged)
                else:
                    client = self.runtime.llm_vision
                res = client.test_connection()
                return 200, envelope(True, "LLM vision connection OK", res)
            if m == "POST" and p == "/api/vision/locate":
                res = self.runtime.vision_locate(
                    prompt=str(payload.get("prompt", "")),
                    template_name=str(payload.get("template_name", "")),
                    template_base64=str(payload.get("template_base64", "")),
                )
                return 200, envelope(bool(res.get("found")), res.get("reason") or "ok", res)
            if m == "POST" and p == "/api/vision/analyze":
                question = str(payload.get("question", "")).strip()
                if not question:
                    return 400, envelope(False, "question is required")
                res = self.runtime.vision_analyze(question)
                return 200, envelope(True, "ok", res)

            # Native configs
            if m == "GET" and p == "/api/configs":
                return 200, envelope(True, "ok", self.runtime.list_ok_configs())
            if p.startswith("/api/configs/"):
                cfg_name = p[len("/api/configs/"):]
                if m == "GET":
                    data = self.runtime.get_ok_config(cfg_name)
                    if data is None:
                        return 404, envelope(False, f"Config '{cfg_name}' not found")
                    return 200, envelope(True, "ok", data)
                if m == "PUT":
                    updated = self.runtime.update_ok_config(cfg_name, payload)
                    return 200, envelope(True, "config updated", updated)

            # Plugin settings & notifications
            if m == "GET" and p == "/api/settings":
                return 200, envelope(True, "ok", self.runtime.get_settings_public())
            if m == "PUT" and p == "/api/settings":
                updated = self.runtime.update_settings(payload)
                return 200, envelope(True, "settings updated", updated)
            if m == "POST" and p == "/api/notify/test":
                res = self.runtime.notifier.send_test()
                return 200, envelope(bool(res.get("sent")), "test notification dispatched", res)

            # Operator endpoints
            if m == "GET" and p == "/api/operator/list":
                return 200, envelope(True, "Operator methods", self.runtime.operator_list())
            if m == "GET" and p.startswith("/api/operator/help/"):
                op_name = p[len("/api/operator/help/"):]
                info = self.runtime.operator_help(op_name)
                if info is None:
                    return 404, envelope(False, f"Method '{op_name}' not found")
                return 200, envelope(True, op_name, info)
            if m == "POST" and p == "/api/operator/call":
                op_method = str(payload.get("method", "")).strip()
                if not op_method:
                    return 400, envelope(False, "method is required")
                ok, msg, res = self.runtime.operator_call(op_method, payload.get("params"))
                return (200 if ok else 400), envelope(ok, msg, res)

            return 404, envelope(False, f"Endpoint not found: {m} {p}")
        except ServerMaintenanceError as err:
            info = self.runtime.handle_maintenance(err)
            return 503, envelope(False, f"服务器维护中: {err.detail or err}", info)
        except CloudPlaytimeExhaustedError as err:
            return 400, envelope(
                False,
                str(err),
                {"last_result": "no_playtime", "cloud_quota": err.cloud_quota},
            )
        except LlmVisionError as err:
            return 400, envelope(False, str(err))
        except ValueError as err:
            return 400, envelope(False, str(err))
        except Exception as err:
            logger.exception("API error on %s %s", m, p)
            return 500, envelope(False, str(err))

    def get_screenshot_bytes(
        self, *, fmt: str = "jpeg", quality: int = 70, width: int | None = None, purpose: str = "task"
    ) -> tuple[int, bytes, str]:
        norm_purpose = str(purpose or "task").strip().lower()
        cap = self.runtime.get_login_capture() if norm_purpose == "login" else self.runtime._browser_capture
        if cap is None or not cap.connected():
            if norm_purpose != "login":
                worker_jpg = self.runtime.get_worker_preview_bytes()
                if worker_jpg:
                    return 200, worker_jpg, "image/jpeg"
            return 404, json.dumps(envelope(False, "Browser not running")).encode("utf-8"), "application/json"
        if fmt.lower() == "png":
            data = cap.capture_png()
            media = "image/png"
        else:
            data = cap.capture_jpeg(quality=quality, width=width)
            media = "image/jpeg"
        if not data:
            return 503, json.dumps(envelope(False, "Screenshot unavailable")).encode("utf-8"), "application/json"
        return 200, data, media

    def get_captcha_image_bytes(self) -> tuple[int, bytes, str]:
        data = self.runtime.get_login_cloud().login_get_captcha_image()
        if isinstance(data, (bytes, bytearray)) and data:
            return 200, bytes(data), "image/png"
        return 404, json.dumps(envelope(False, "No active captcha")).encode("utf-8"), "application/json"

    def get_qrcode_image_bytes(self) -> tuple[int, bytes, str]:
        data = self.runtime.get_login_cloud().login_get_qrcode_image()
        if isinstance(data, (bytes, bytearray)) and data:
            return 200, bytes(data), "image/png"
        return 404, json.dumps(envelope(False, "No active QR code")).encode("utf-8"), "application/json"


def _is_fast_api_route(method: str, path: str, query: dict[str, str]) -> bool:
    m = method.upper()
    p = path.rstrip("/") or "/"
    if p in (
        "/api/health",
        "/openapi.json",
        "/api/auth",
        "/api/task/status",
        "/api/task/run",
        "/api/task/single",
        "/api/task/stop",
        "/api/tasks",
        "/api/global-configs",
        "/api/configs",
        "/api/settings",
        "/api/backend/logs",
        "/api/app/system-info",
        "/api/operator/list",
    ):
        return True
    if p.startswith(("/api/tasks/", "/api/global-configs/", "/api/configs/", "/api/operator/help/")):
        return True
    if m == "GET" and p == "/api/cloudgame/status":
        return query.get("inspect", "true").lower() not in ("1", "true", "yes")
    return False


def create_starlette_app(runtime: HeadlessRuntime, access_token: str | None = None):
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
    from starlette.routing import Route

    service = HeadlessApiService(runtime, access_token=access_token)
    fast_executor = ThreadPoolExecutor(max_workers=12, thread_name_prefix="okef-api-fast")
    io_executor = ThreadPoolExecutor(max_workers=16, thread_name_prefix="okef-api-io")

    async def _run_in_pool(pool: ThreadPoolExecutor, fn, *args, **kwargs):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(pool, lambda: fn(*args, **kwargs))

    @asynccontextmanager
    async def _lifespan(_app):
        try:
            yield
        finally:
            fast_executor.shutdown(wait=False, cancel_futures=True)
            io_executor.shutdown(wait=False, cancel_futures=True)

    async def index_page(_request: Request) -> Response:
        if STATIC_INDEX_PATH.is_file():
            return HTMLResponse(STATIC_INDEX_PATH.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>OK-EF Headless Cloud Server</h1><p>UI file missing.</p>")

    async def screenshot_endpoint(request: Request) -> Response:
        if not service.is_authorized(
            auth_header=request.headers.get("authorization", ""),
            x_access_token=request.headers.get("x-access-token", ""),
            query_token=request.query_params.get("token", ""),
        ):
            return JSONResponse(envelope(False, "Unauthorized"), status_code=401)
        fmt = request.query_params.get("format", "jpeg")
        purpose = request.query_params.get("purpose", "task")
        try:
            quality = _parse_int(request.query_params.get("quality"), 70, name="quality", minimum=10, maximum=95)
            width_raw = request.query_params.get("width")
            width = _parse_int(width_raw, 0, name="width", minimum=1, maximum=3840) if width_raw else None
        except ValueError as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)
        status, data, media = await _run_in_pool(
            io_executor,
            service.get_screenshot_bytes,
            fmt=fmt,
            quality=quality,
            width=width,
            purpose=purpose,
        )
        return Response(content=data, status_code=status, media_type=media, headers={"Cache-Control": "no-store"})

    async def captcha_image_endpoint(request: Request) -> Response:
        if not service.is_authorized(
            auth_header=request.headers.get("authorization", ""),
            x_access_token=request.headers.get("x-access-token", ""),
            query_token=request.query_params.get("token", ""),
        ):
            return JSONResponse(envelope(False, "Unauthorized"), status_code=401)
        status, data, media = await _run_in_pool(io_executor, service.get_captcha_image_bytes)
        return Response(content=data, status_code=status, media_type=media, headers={"Cache-Control": "no-store"})

    async def qrcode_image_endpoint(request: Request) -> Response:
        if not service.is_authorized(
            auth_header=request.headers.get("authorization", ""),
            x_access_token=request.headers.get("x-access-token", ""),
            query_token=request.query_params.get("token", ""),
        ):
            return JSONResponse(envelope(False, "Unauthorized"), status_code=401)
        status, data, media = await _run_in_pool(io_executor, service.get_qrcode_image_bytes)
        return Response(content=data, status_code=status, media_type=media, headers={"Cache-Control": "no-store"})

    async def logs_stream_endpoint(request: Request) -> Response:
        if not service.is_authorized(
            auth_header=request.headers.get("authorization", ""),
            x_access_token=request.headers.get("x-access-token", ""),
            query_token=request.query_params.get("token", ""),
        ):
            return JSONResponse(envelope(False, "Unauthorized"), status_code=401)

        async def event_gen():
            q = runtime.log_buffer.subscribe()
            last_seq = 0
            last_emit = time.monotonic()
            try:
                for entry in runtime.log_buffer.recent(limit=80):
                    seq = int(entry.get("seq", 0) or 0)
                    if seq > last_seq:
                        last_seq = seq
                    yield f"data: {json.dumps(entry, ensure_ascii=False)}\n\n"
                    last_emit = time.monotonic()
                while not runtime.exit_event.is_set():
                    if await request.is_disconnected():
                        break
                    if q:
                        while q:
                            entry = q.popleft()
                            seq = int(entry.get("seq", 0) or 0)
                            if seq and seq <= last_seq:
                                continue
                            if seq > last_seq:
                                last_seq = seq
                            yield f"data: {json.dumps(entry, ensure_ascii=False)}\n\n"
                            last_emit = time.monotonic()
                    else:
                        if time.monotonic() - last_emit >= SSE_KEEPALIVE_INTERVAL:
                            yield ": keepalive\n\n"
                            last_emit = time.monotonic()
                        await asyncio.sleep(0.3)
            finally:
                runtime.log_buffer.unsubscribe(q)

        return StreamingResponse(
            event_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def api_catchall(request: Request) -> Response:
        method = request.method.upper()
        path = request.url.path.rstrip("/") or "/"
        query = dict(request.query_params)
        auth_header = request.headers.get("authorization", "")
        x_access_token = request.headers.get("x-access-token", "")

        # Fast-path non-blocking status/health endpoints directly on event loop so slow browser I/O can never starve them
        if method == "GET" and path == "/api/health":
            return JSONResponse(envelope(True, "healthy", {"status": "ok", "version": PLUGIN_VERSION}), status_code=200)
        if method == "GET" and path == "/api/task/status" and not runtime._is_worker_proc_alive():
            if not service.is_authorized(
                auth_header=auth_header,
                x_access_token=x_access_token,
                query_token=query.get("token", ""),
            ):
                return JSONResponse(envelope(False, "Unauthorized: invalid or missing access token"), status_code=401)
            return JSONResponse(envelope(True, "ok", runtime.get_task_status()), status_code=200)

        body: dict[str, Any] = {}
        if method in ("POST", "PUT", "PATCH"):
            raw = await request.body()
            if raw:
                try:
                    body = json.loads(raw.decode("utf-8"))
                except json.JSONDecodeError:
                    return JSONResponse(envelope(False, "Invalid JSON body"), status_code=400)
        pool = fast_executor if _is_fast_api_route(method, path, query) else io_executor
        status, resp_data = await _run_in_pool(
            pool,
            service.handle_json,
            method,
            request.url.path,
            body=body,
            query=query,
            auth_header=auth_header,
            x_access_token=x_access_token,
        )
        return JSONResponse(resp_data, status_code=status)

    routes = [
        Route("/", index_page, methods=["GET"]),
        Route("/openapi.json", api_catchall, methods=["GET"]),
        Route("/api/backend/screenshot", screenshot_endpoint, methods=["GET"]),
        Route("/api/cloudgame/login/captcha/image", captcha_image_endpoint, methods=["GET"]),
        Route("/api/cloudgame/login/qrcode/image", qrcode_image_endpoint, methods=["GET"]),
        Route("/api/cloudgame/qrcode/image", qrcode_image_endpoint, methods=["GET"]),
        Route("/api/backend/logs/stream", logs_stream_endpoint, methods=["GET"]),
        Route("/api/{rest:path}", api_catchall, methods=["GET", "POST", "PUT", "PATCH", "DELETE"]),
    ]
    return Starlette(routes=routes, lifespan=_lifespan)


def run_server(runtime: HeadlessRuntime, host: str = "0.0.0.0", port: int = 5076) -> None:
    try:
        import uvicorn

        app = create_starlette_app(runtime)
        logger.info("Starting OK-EF Headless Cloud Server (uvicorn) on http://%s:%d", host, port)
        uvicorn.run(app, host=host, port=port, log_level="info")
    except ImportError:
        logger.warning("uvicorn/starlette not installed; falling back to stdlib ThreadingHTTPServer.")
        _run_stdlib_server(runtime, host, port)


def _run_stdlib_server(runtime: HeadlessRuntime, host: str, port: int) -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlsplit

    service = HeadlessApiService(runtime)

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            logger.debug("HTTP " + fmt, *args)

        def _dispatch(self) -> None:
            parsed = urlsplit(self.path)
            path = parsed.path
            query = {k: v[0] for k, v in parse_qs(parsed.query).items() if v}
            auth = self.headers.get("Authorization", "")
            x_tok = self.headers.get("X-Access-Token", "")

            if self.command == "GET" and path == "/":
                html = STATIC_INDEX_PATH.read_bytes() if STATIC_INDEX_PATH.is_file() else b"<h1>OK-EF</h1>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return

            if self.command == "GET" and path == "/api/backend/logs/stream":
                if not service.is_authorized(auth_header=auth, x_access_token=x_tok, query_token=query.get("token", "")):
                    self._send_json(401, envelope(False, "Unauthorized"))
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                q = runtime.log_buffer.subscribe()
                last_seq = 0
                last_emit = time.monotonic()
                try:
                    for entry in runtime.log_buffer.recent(limit=80):
                        seq = int(entry.get("seq", 0) or 0)
                        if seq > last_seq:
                            last_seq = seq
                        self.wfile.write(f"data: {json.dumps(entry, ensure_ascii=False)}\n\n".encode("utf-8"))
                        last_emit = time.monotonic()
                    self.wfile.flush()

                    while not runtime.exit_event.is_set():
                        if q:
                            while q:
                                entry = q.popleft()
                                seq = int(entry.get("seq", 0) or 0)
                                if seq and seq <= last_seq:
                                    continue
                                if seq > last_seq:
                                    last_seq = seq
                                self.wfile.write(f"data: {json.dumps(entry, ensure_ascii=False)}\n\n".encode("utf-8"))
                                last_emit = time.monotonic()
                            self.wfile.flush()
                        else:
                            if time.monotonic() - last_emit >= SSE_KEEPALIVE_INTERVAL:
                                self.wfile.write(b": keepalive\n\n")
                                self.wfile.flush()
                                last_emit = time.monotonic()
                            time.sleep(0.3)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    runtime.log_buffer.unsubscribe(q)
                return

            if self.command == "GET" and path in (
                "/api/backend/screenshot",
                "/api/cloudgame/login/captcha/image",
                "/api/cloudgame/login/qrcode/image",
                "/api/cloudgame/qrcode/image",
            ):
                if not service.is_authorized(auth_header=auth, x_access_token=x_tok, query_token=query.get("token", "")):
                    self._send_json(401, envelope(False, "Unauthorized"))
                    return
                if path == "/api/backend/screenshot":
                    try:
                        quality = _parse_int(query.get("quality"), 70, name="quality", minimum=10, maximum=95)
                        w_raw = query.get("width")
                        w = _parse_int(w_raw, 0, name="width", minimum=1, maximum=3840) if w_raw else None
                    except ValueError as err:
                        self._send_json(400, envelope(False, str(err)))
                        return
                    st, data, media = service.get_screenshot_bytes(
                        fmt=query.get("format", "jpeg"),
                        quality=quality,
                        width=w,
                        purpose=query.get("purpose", "task"),
                    )
                elif path == "/api/cloudgame/login/captcha/image":
                    st, data, media = service.get_captcha_image_bytes()
                else:
                    st, data, media = service.get_qrcode_image_bytes()
                self.send_response(st)
                self.send_header("Content-Type", media)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            body: dict[str, Any] = {}
            if self.command in ("POST", "PUT", "PATCH"):
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                if raw:
                    try:
                        body = json.loads(raw.decode("utf-8"))
                    except json.JSONDecodeError:
                        self._send_json(400, envelope(False, "Invalid JSON"))
                        return
            st, resp = service.handle_json(
                self.command, path, body=body, query=query, auth_header=auth, x_access_token=x_tok
            )
            self._send_json(st, resp)

        def _send_json(self, status: int, data: dict[str, Any]) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = _dispatch
        do_POST = _dispatch
        do_PUT = _dispatch
        do_DELETE = _dispatch

    srv = ThreadingHTTPServer((host, port), _Handler)
    logger.info("Starting OK-EF Headless Cloud Server (stdlib) on http://%s:%d", host, port)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
