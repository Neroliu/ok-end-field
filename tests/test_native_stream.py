"""Unit and local integration tests for OK-EF Native Protocol Mode (cgm-webrtc sidecar)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import socket
import struct
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import numpy as np
import pytest

from plugins.headless_cloud.win32_compat import install_win32_compat

install_win32_compat()

from plugins.headless_cloud import CloudLoginRequiredError, CloudPlaytimeExhaustedError, EXIT_OK
from plugins.headless_cloud.config_overlay import (
    PluginSettingsStore,
    build_headless_ok_config,
    validate_transport_mode,
)
from plugins.headless_cloud.native_stream import (
    CGMF_FORMAT_BGR24,
    CGMF_MAGIC_BYTES_BE,
    CGMF_MAGIC_BYTES_LE,
    DEFAULT_GAME_VERSION,
    DEFAULT_WELINK_SDK_VERSION,
    HypergryphCloudHttpClient,
    NativeCloudSessionManager,
    NativeStreamCaptureMethod,
    NativeStreamInteraction,
    _parse_wallet_to_cloud_quota,
    build_welink_client_sdp_info,
    compute_hypergryph_signature,
    decrypt_jwe_ecdh_es,
    encrypt_jwe_ecdh_es,
    extract_welink_dispatch,
    generate_ecdh_p256_keypair,
    parse_cgmf_frame,
    probe_native_sidecar,
)
from plugins.headless_cloud.runtime import HeadlessRuntime


# ── Helpers: Mock HTTP/WS cgm-webrtc sidecar & mock requests session ──


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _pack_cgmf(frame: np.ndarray, *, seq: int = 1, magic: bytes = CGMF_MAGIC_BYTES_BE) -> bytes:
    h, w, _ = frame.shape
    header = magic + struct.pack("<IIII", w, h, seq, CGMF_FORMAT_BGR24)
    return header + frame.astype(np.uint8).tobytes()


class MockSidecarServer:
    """In-process Starlette/Uvicorn-backed mock cgm-webrtc server supporting HTTP + WebSockets."""

    def __init__(self, *, token: str = "test-secret-token"):
        self.token = token
        self.port = _pick_free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.created_sessions: list[dict[str, Any]] = []
        self.deleted_sessions: list[str] = []
        self.inputs: list[dict[str, Any]] = []
        self.game_data_posts: list[dict[str, Any]] = []
        self.session_state: str = "streaming"
        self.ended_reason: str = ""
        self.frame_seq: int = 1
        self.frame_bgr: np.ndarray = np.zeros((36, 64, 3), dtype=np.uint8)
        self.frame_bgr[:, :, 0] = 40
        self.frame_bgr[:, :, 1] = 120
        self.frame_bgr[:, :, 2] = 220
        self.frame_jpg: bytes = b"\xff\xd8\xff\xe0MOCKJPEG\xff\xd9"
        self.events_to_push: list[dict[str, Any]] = []
        self._event_queues: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = []
        self._server: Any = None
        self._thread: threading.Thread | None = None

    def push_event(self, event: dict[str, Any]) -> None:
        if self._event_queues:
            for loop, q in list(self._event_queues):
                loop.call_soon_threadsafe(q.put_nowait, dict(event))
        else:
            self.events_to_push.append(dict(event))

    def start(self) -> None:
        from starlette.applications import Starlette
        from starlette.requests import Request
        from starlette.responses import JSONResponse, Response
        from starlette.routing import Route, WebSocketRoute
        from starlette.websockets import WebSocket
        import uvicorn

        srv = self

        def _check_auth(headers: Any, query: Any = None) -> bool:
            if not srv.token:
                return True
            auth = headers.get("authorization") or ""
            if auth == f"Bearer {srv.token}":
                return True
            if query is not None and query.get("token") == srv.token:
                return True
            return False

        async def health(request: Request) -> Response:
            return JSONResponse(
                {
                    "status": "ok",
                    "version": "0.1.0-test",
                    "protocols": ["welink", "mihoyo"],
                    "codecs": {"h264": True, "opus": True},
                }
            )

        async def create_session(request: Request) -> Response:
            if not _check_auth(request.headers):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            body = await request.json()
            sid = f"sess-{len(srv.created_sessions) + 1}"
            srv.created_sessions.append({"session_id": sid, "body": body})
            return JSONResponse({"session_id": sid, "protocol": body.get("protocol", "welink"), "state": srv.session_state})

        async def session_status(request: Request) -> Response:
            if not _check_auth(request.headers):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            sid = request.path_params["sid"]
            h, w, _ = srv.frame_bgr.shape
            return JSONResponse(
                {
                    "session_id": sid,
                    "state": srv.session_state,
                    "width": w,
                    "height": h,
                    "frame_seq": srv.frame_seq,
                    "fps": 30.0,
                    "color_space": "bt709",
                    "ended_reason": srv.ended_reason,
                    "last_error": srv.ended_reason if srv.session_state == "error" else "",
                }
            )

        async def frame_bgr(request: Request) -> Response:
            if not _check_auth(request.headers):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            h, w, _ = srv.frame_bgr.shape
            srv.frame_seq += 1
            return Response(
                content=srv.frame_bgr.tobytes(),
                media_type="application/octet-stream",
                headers={
                    "X-Frame-Width": str(w),
                    "X-Frame-Height": str(h),
                    "X-Frame-Seq": str(srv.frame_seq),
                    "X-Frame-ColorSpace": "bt709",
                },
            )

        async def frame_jpg(request: Request) -> Response:
            if not _check_auth(request.headers):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            return Response(content=srv.frame_jpg, media_type="image/jpeg")

        async def post_input(request: Request) -> Response:
            if not _check_auth(request.headers):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            body = await request.json()
            srv.inputs.append(body)
            return JSONResponse({"ok": True})

        async def post_game_data(request: Request) -> Response:
            if not _check_auth(request.headers):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            body = await request.json()
            srv.game_data_posts.append(body)
            return JSONResponse({"ok": True})

        async def delete_session(request: Request) -> Response:
            if not _check_auth(request.headers):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            sid = request.path_params["sid"]
            srv.deleted_sessions.append(sid)
            return JSONResponse({"ok": True})

        async def ws_video(websocket: WebSocket) -> None:
            if not _check_auth(websocket.headers, websocket.query_params):
                await websocket.close(code=4401)
                return
            await websocket.accept()
            try:
                _ = await websocket.receive_text()
                srv.frame_seq += 1
                await websocket.send_bytes(_pack_cgmf(srv.frame_bgr, seq=srv.frame_seq))
            except Exception:
                pass
            finally:
                try:
                    await websocket.close()
                except Exception:
                    pass

        async def ws_events(websocket: WebSocket) -> None:
            if not _check_auth(websocket.headers, websocket.query_params):
                await websocket.close(code=4401)
                return
            await websocket.accept()
            loop = asyncio.get_running_loop()
            q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            for pending in srv.events_to_push:
                q.put_nowait(pending)
            srv.events_to_push.clear()
            srv._event_queues.append((loop, q))
            try:
                while True:
                    ev = await asyncio.wait_for(q.get(), timeout=15.0)
                    await websocket.send_text(json.dumps(ev, ensure_ascii=False))
            except Exception:
                pass
            finally:
                srv._event_queues = [(l, item) for (l, item) in srv._event_queues if item is not q]
                try:
                    await websocket.close()
                except Exception:
                    pass

        app = Starlette(
            routes=[
                Route("/health", health, methods=["GET"]),
                Route("/api/sessions", create_session, methods=["POST"]),
                Route("/api/sessions/{sid}/status", session_status, methods=["GET"]),
                Route("/api/sessions/{sid}/frame.bgr", frame_bgr, methods=["GET"]),
                Route("/api/sessions/{sid}/frame.jpg", frame_jpg, methods=["GET"]),
                Route("/api/sessions/{sid}/input", post_input, methods=["POST"]),
                Route("/api/sessions/{sid}/game_data", post_game_data, methods=["POST"]),
                Route("/api/sessions/{sid}", delete_session, methods=["DELETE"]),
                WebSocketRoute("/api/sessions/{sid}/video", ws_video),
                WebSocketRoute("/api/sessions/{sid}/events", ws_events),
            ]
        )

        config = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error")
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True, name="MockCgmSidecar")
        self._thread.start()

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if probe_native_sidecar(self.base_url, self.token, timeout=0.5) is not None:
                return
            time.sleep(0.05)
        raise RuntimeError("MockSidecarServer failed to start")

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)


@pytest.fixture()
def mock_sidecar():
    srv = MockSidecarServer(token="sidecar-secret-123")
    srv.start()
    try:
        yield srv
    finally:
        srv.stop()


class _FakeHttpResponse:
    def __init__(self, payload: Any, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code
        self.text = json.dumps(payload, ensure_ascii=False) if isinstance(payload, (dict, list)) else str(payload)

    def json(self) -> Any:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _MockHypergryphSession:
    """In-memory mock of Hypergryph auth & cloud-game HTTP endpoints."""

    def __init__(self):
        self.calls: list[dict[str, Any]] = []
        self.dispatch_attempts: int = 0
        self.poll_attempts: int = 0
        self.dispatch_21002_count: int = 0
        self.poll_21002_count: int = 0
        self.poll_queue_count: int = 1
        self.grant_counter: int = 0
        self.wallet_payload: dict[str, Any] = {
            "play_card": {"active": True, "name": "畅玩卡", "remaining_days": 15},
            "free_minutes": 180,
            "pay_minutes": 60,
        }
        self.cancelled_sessions: list[str] = []
        self.expected_tenant = {
            "tenant_key": "tk_endfield_prod",
            "tenant_params": "tp_blob_xyz",
            "host_url": "https://paas-sdk.vlinkcloud.cn",
            "game_id": "gid_endfield_1001",
        }
        self.schedule_payload = {
            "wsUrl": "wss://webrtc-signaling.vlinkcloud.cn/ws-proxy",
            "gsIp": "10.20.30.40",
            "webRtcPort": 18888,
            "packedData": "packed-welink-data",
            "sdpInfo": {"codec": "h264", "fps": 60},
            "auth": "wl-auth-token",
            "verify": "wl-verify-token",
        }

    def request(self, method: str, url: str, *, data: Any = None, headers: dict[str, str] | None = None, timeout: float = 10.0) -> _FakeHttpResponse:
        parsed = urlsplit(url)
        body_text = data.decode("utf-8") if isinstance(data, (bytes, bytearray)) else (data or "")
        body_json = json.loads(body_text) if body_text else None
        self.calls.append({"method": method, "url": url, "path": parsed.path, "headers": dict(headers or {}), "body": body_json})

        if parsed.path == "/api/v1/user/exchange":
            assert isinstance(body_json["static_properties"], str), (
                f"static_properties must be a JSON string for proto unmarshal, got {type(body_json['static_properties'])}"
            )
            epk_jwk = json.loads(body_json["epk_jwk"])
            jwe = encrypt_jwe_ecdh_es(
                json.dumps(self.expected_tenant, separators=(",", ":")).encode("utf-8"),
                epk_jwk,
                enc="A256GCM",
            )
            return _FakeHttpResponse(
                {
                    "code": 0,
                    "data": {
                        "login_session_id": "hg_cloud_sess_token_999",
                        "vlink_tenant_data": jwe,
                    },
                }
            )
        if parsed.path == "/api/v1/user/wallet_info":
            return _FakeHttpResponse({"code": 0, "data": self.wallet_payload})
        if parsed.path == "/api/v1/game/node_list":
            return _FakeHttpResponse(
                {
                    "code": 0,
                    "data": {
                        "node_list": [
                            {"node_id": "shanghai-01", "node_name": "华东1", "delay": 18, "normal_wait_time": 10},
                            {"node_id": "beijing-01", "node_name": "华北1", "delay": 45, "normal_wait_time": 120},
                        ]
                    },
                }
            )
        if parsed.path == "/api/v1/session/dispatch":
            self.dispatch_attempts += 1
            if self.dispatch_attempts <= self.dispatch_21002_count:
                return _FakeHttpResponse({"code": 21002, "msg": "您上次游戏的数据正在火速处理中"})
            return _FakeHttpResponse(
                {
                    "code": 0,
                    "data": {
                        "session_id": "hg-dispatch-sid-42",
                        "status": 1,
                        "queuing_size": 5,
                        "queuing_seat_no": 2,
                        "estimated_wait_time": 15,
                    },
                }
            )
        if parsed.path.startswith("/api/v1/session/poll/"):
            self.poll_attempts += 1
            if self.poll_attempts <= self.poll_21002_count:
                return _FakeHttpResponse({"code": 21002, "msg": "您上次游戏的数据正在火速处理中"})
            if self.poll_attempts <= self.poll_21002_count + self.poll_queue_count:
                return _FakeHttpResponse(
                    {
                        "code": 0,
                        "data": {
                            "session_id": "hg-dispatch-sid-42",
                            "status": 1,
                            "queuing_size": 5,
                            "queuing_seat_no": 1,
                            "estimated_wait_time": 5,
                        },
                    }
                )
            return _FakeHttpResponse(
                {
                    "code": 0,
                    "data": {
                        "session_id": "hg-dispatch-sid-42",
                        "status": 2,
                        "sdk_msg": json.dumps(self.schedule_payload),
                    },
                }
            )
        if parsed.path == "/api/v1/session/cancel":
            self.cancelled_sessions.append(str((body_json or {}).get("session_id") or ""))
            return _FakeHttpResponse({"code": 0, "data": {}})
        return _FakeHttpResponse({"code": 404, "msg": "not found"}, status_code=404)

    def post(self, url: str, *, json: Any = None, cookies: Any = None, headers: Any = None, timeout: float = 10.0) -> _FakeHttpResponse:
        parsed = urlsplit(url)
        self.calls.append({"method": "POST", "url": url, "path": parsed.path, "cookies": cookies, "headers": dict(headers or {}), "body": json})
        if parsed.path == "/account/info/hg/check":
            assert cookies and cookies.get("ACCOUNT") == "cookie-account-val"
            return _FakeHttpResponse({"status": 0, "data": {"content": "hg_token_abc", "uid": "10086"}})
        if parsed.path == "/user/oauth2/v2/grant":
            self.grant_counter += 1
            return _FakeHttpResponse(
                {
                    "status": 0,
                    "data": {
                        "code": f"oauth_code_{self.grant_counter}",
                        "uid": "10086",
                        "token": f"app_oauth_tok_{self.grant_counter}",
                    },
                }
            )
        if parsed.path == "/u8/user/auth/v2/token_by_channel_token":
            return _FakeHttpResponse({"status": 0, "data": {"token": "u8_token_xyz", "uid": "u8_10086"}})
        return _FakeHttpResponse({"status": 404}, status_code=404)

    def get(self, url: str, *, params: Any = None, cookies: Any = None, headers: Any = None, timeout: float = 5.0) -> _FakeHttpResponse:
        parsed = urlsplit(url)
        self.calls.append({"method": "GET", "url": url, "path": parsed.path, "params": params, "cookies": cookies, "headers": dict(headers or {})})
        if parsed.path == "/user/info/v1/basic":
            return _FakeHttpResponse({"status": 0, "data": {"hgId": "hg_10086", "phone": "138****0000"}})
        return _FakeHttpResponse([], status_code=200)

    def close(self) -> None:
        pass


# ── 1. Crypto: P-256 ECDH-ES JWE decryption & X-Signature HMAC ──


@pytest.mark.parametrize("enc_alg", ["A256GCM", "A128GCM", "A256CBC-HS512"])
def test_ecdh_es_jwe_roundtrip_and_tamper_rejection(enc_alg: str):
    priv_key, pub_jwk = generate_ecdh_p256_keypair()
    assert pub_jwk["kty"] == "EC"
    assert pub_jwk["crv"] == "P-256"

    tenant_payload = {
        "tenant_key": "tk_123456",
        "tenant_params": "opaque_params_blob",
        "host_url": "https://paas-sdk.vlinkcloud.cn",
        "game_id": "endfield_cn",
    }
    raw = json.dumps(tenant_payload, separators=(",", ":")).encode("utf-8")
    compact_jwe = encrypt_jwe_ecdh_es(raw, pub_jwk, enc=enc_alg)
    assert len(compact_jwe.split(".")) == 5

    decrypted = decrypt_jwe_ecdh_es(compact_jwe, priv_key)
    assert json.loads(decrypted.decode("utf-8")) == tenant_payload

    # Wrong private key must fail
    other_priv, _ = generate_ecdh_p256_keypair()
    with pytest.raises(Exception):
        decrypt_jwe_ecdh_es(compact_jwe, other_priv)

    # Tampered tag must fail
    parts = compact_jwe.split(".")
    parts[4] = ("A" if parts[4][0] != "A" else "B") + parts[4][1:]
    with pytest.raises(Exception):
        decrypt_jwe_ecdh_es(".".join(parts), priv_key)


def test_hypergryph_x_signature_hmac_canonical():
    body = {"b": 2, "a": "终末地"}
    ts = "1734859200"
    auth = "Bearer sess_tok_123"
    sig = compute_hypergryph_signature("post", "/api/v1/session/dispatch?z=9&a=2&a=1", ts, auth, body)

    body_str = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
    body_sha = hashlib.sha256(body_str.encode("utf-8")).hexdigest()
    expected_msg = f"POST\n/api/v1/session/dispatch\na=1&a=2&z=9\n{ts}\n{body_sha}"
    expected_sig = hmac.new(auth.encode("utf-8"), expected_msg.encode("utf-8"), hashlib.sha256).hexdigest()
    assert sig == expected_sig

    # Empty auth and empty body (GET without query)
    sig_get = compute_hypergryph_signature("GET", "/api/v1/user/wallet_info", ts, "", None)
    empty_sha = hashlib.sha256(b"").hexdigest()
    expected_get = hmac.new(b"", f"GET\n/api/v1/user/wallet_info\n\n{ts}\n{empty_sha}".encode("utf-8"), hashlib.sha256).hexdigest()
    assert sig_get == expected_get


# ── 2. Config overlay transport_mode & sidecar env handling ──


def test_config_overlay_transport_mode_defaults_and_env_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for k in (
        "OKEF_TRANSPORT_MODE",
        "CGM_TRANSPORT_MODE",
        "OKEF_NATIVE_SIDECAR_URL",
        "CGM_NATIVE_SIDECAR_URL",
        "OKEF_NATIVE_SIDECAR_TOKEN",
        "CGM_NATIVE_SIDECAR_TOKEN",
    ):
        monkeypatch.delenv(k, raising=False)

    store = PluginSettingsStore(path=tmp_path / "headless_cloud.json")
    cfg = store.get()
    assert cfg["cloud"]["transport_mode"] == "browser"
    assert cfg["cloud"]["native_sidecar_url"] == ""
    assert cfg["cloud"]["native_sidecar_token"] == ""
    assert validate_transport_mode("invalid") == "browser"

    # Generic CGM_* env vars apply
    monkeypatch.setenv("CGM_TRANSPORT_MODE", "native")
    monkeypatch.setenv("CGM_NATIVE_SIDECAR_URL", "http://127.0.0.1:9225")
    monkeypatch.setenv("CGM_NATIVE_SIDECAR_TOKEN", "super-secret-sidecar-token")
    eff = store.get()
    assert eff["cloud"]["transport_mode"] == "native"
    assert eff["cloud"]["native_sidecar_url"] == "http://127.0.0.1:9225"
    assert eff["cloud"]["native_sidecar_token"] == "super-secret-sidecar-token"

    # Public settings mask the bearer token
    pub = store.get_public()
    assert pub["cloud"]["native_sidecar_token_set"] is True
    assert "****" in pub["cloud"]["native_sidecar_token"]
    assert "super-secret" not in pub["cloud"]["native_sidecar_token"]

    # Game-specific OKEF_TRANSPORT_MODE overrides CGM_TRANSPORT_MODE
    monkeypatch.setenv("OKEF_TRANSPORT_MODE", "browser")
    assert store.get()["cloud"]["transport_mode"] == "browser"

    ok_cfg = build_headless_ok_config({"browser": {}}, eff)
    assert ok_cfg["browser"]["transport_mode"] == "native"
    assert ok_cfg["browser"]["native_sidecar_url"] == "http://127.0.0.1:9225"


# ── 3. HypergryphCloudHttpClient: auth, wallet, dispatch/poll, 21002 backoff, cancel ──


def _write_test_snapshot(sessions_dir: Path, account_tag: str = "acc1") -> Path:
    sessions_dir.mkdir(parents=True, exist_ok=True)
    snap = {
        "cookies": [
            {"name": "ACCOUNT", "value": "cookie-account-val", "domain": ".hypergryph.com", "path": "/"},
        ],
        "origins": [
            {
                "origin": "https://endfield.hypergryph.com",
                "localStorage": [
                    {"name": "hg_sdk_device_id", "value": "dev-id-999"},
                    {"name": "hg_sdk_device_token", "value": "dev-tok-888"},
                ],
            }
        ],
    }
    out = sessions_dir / f"{account_tag}.json"
    out.write_text(json.dumps(snap), encoding="utf-8")
    return out


def test_hypergryph_http_client_auth_dispatch_21002_backoff_and_cancel(tmp_path: Path):
    _write_test_snapshot(tmp_path, "acc1")
    fake_sess = _MockHypergryphSession()
    fake_sess.dispatch_21002_count = 1
    fake_sess.poll_21002_count = 1
    fake_sess.poll_queue_count = 1

    client = HypergryphCloudHttpClient(account_tag="acc1", sessions_dir=tmp_path, session=fake_sess)
    auth_res = client.authenticate()
    assert auth_res["login_session_id"] == "hg_cloud_sess_token_999"
    assert auth_res["tenant_key"] == "tk_endfield_prod"
    assert auth_res["game_id"] == "gid_endfield_1001"
    assert client.device_id == "dev-id-999"
    assert client.device_token == "dev-tok-888"

    # Verify /api/v1/user/exchange sent static_properties as a JSON string (proto string field)
    exchange_call = [c for c in fake_sess.calls if c["path"] == "/api/v1/user/exchange"][-1]
    raw_static_props = exchange_call["body"]["static_properties"]
    assert isinstance(raw_static_props, str)
    parsed_static_props = json.loads(raw_static_props)
    assert parsed_static_props["#channel1"] == "1"
    assert parsed_static_props["#channel2"] == "87101098"
    assert parsed_static_props["#is_cloudgame_client"] is True
    assert parsed_static_props["platform"] == "web"
    assert parsed_static_props["device_id"] == "dev-id-999"
    assert parsed_static_props["device_token"] == "dev-tok-888"

    # Verify X-Signature & Bearer header were sent on wallet_info
    quota = client.get_wallet_info()
    assert quota["checked"] is True
    assert quota["has_pass"] is True
    assert quota["can_play"] is True
    assert quota["exhausted"] is False
    wallet_call = [c for c in fake_sess.calls if c["path"] == "/api/v1/user/wallet_info"][-1]
    assert wallet_call["headers"]["Authorization"] == "Bearer hg_cloud_sess_token_999"
    assert len(wallet_call["headers"]["X-Signature"]) == 64

    # Dispatch + poll with 21002 backoff on both steps
    queue_updates: list[dict[str, Any]] = []
    welink = client.dispatch_and_wait(
        timeout=30.0,
        poll_interval=0.01,
        backoff_21002=0.01,
        on_queue_update=queue_updates.append,
    )
    assert fake_sess.dispatch_attempts == 2
    assert fake_sess.poll_attempts == 3
    assert len(queue_updates) >= 2
    assert welink["gs_ip"] == "10.20.30.40"
    assert welink["webrtc_port"] == 18888
    assert welink["gs_url"] == "ws://10.20.30.40:18888"
    assert welink["packed_data"] == "packed-welink-data"
    assert welink["auth"] == "wl-auth-token"
    assert welink["verify"] == "wl-verify-token"

    # Test cancel on stop_event during poll
    fake_sess2 = _MockHypergryphSession()
    fake_sess2.poll_queue_count = 100
    client2 = HypergryphCloudHttpClient(account_tag="acc1", sessions_dir=tmp_path, session=fake_sess2)
    client2.authenticate()
    stop_ev = threading.Event()

    def _trigger_stop(_q: dict[str, Any]) -> None:
        stop_ev.set()

    with pytest.raises(RuntimeError, match="取消"):
        client2.dispatch_and_wait(timeout=10.0, poll_interval=0.01, stop_event=stop_ev, on_queue_update=_trigger_stop)
    assert "hg-dispatch-sid-42" in fake_sess2.cancelled_sessions


def test_hypergryph_http_client_missing_snapshot_raises_login_required(tmp_path: Path):
    client = HypergryphCloudHttpClient(account_tag="missing_acc", sessions_dir=tmp_path)
    with pytest.raises(CloudLoginRequiredError):
        client.authenticate()


def test_hypergryph_http_client_device_token_hgid_key_headers_basic_and_u8_v2(tmp_path: Path):
    """Verify full hg-account-web-sdk@3.6.4 protocol alignment:
    - GET /user/info/v1/basic retrieves hgId with all 5 X-Device* headers + cookies
    - hg_sdk_device_token:{hgId}:{appCode} exact match beats other accounts' keys
    - POST /user/oauth2/v2/grant carries deviceToken (when type=0), cookies, and all 5 X-Device* headers
    - POST /u8/user/auth/v2/token_by_channel_token uses exact channelMasterId/channelToken/platform payload
    - status=109 raises clear diagnostic mentioning deviceToken presence/absence
    """
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    snap = {
        "cookies": [
            {"name": "ACCOUNT", "value": "cookie-account-val", "domain": ".hypergryph.com", "path": "/"},
        ],
        "origins": [
            {
                "origin": "https://endfield.hypergryph.com",
                "localStorage": [
                    {"name": "hg_sdk_device_id", "value": "abcdef01234546789abcdef012345678"},
                    {"name": "hg_sdk_device_token:other_hg:dd7b852d5f1dd9da", "value": "wrong-account-dev-tok"},
                    {"name": "hg_sdk_device_token:hg_10086:dd7b852d5f1dd9da", "value": "exact-hg10086-dev-tok"},
                ],
            }
        ],
    }
    (sessions_dir / "acc_sdk.json").write_text(json.dumps(snap), encoding="utf-8")

    fake_sess = _MockHypergryphSession()
    client = HypergryphCloudHttpClient(account_tag="acc_sdk", sessions_dir=sessions_dir, session=fake_sess)
    res = client.authenticate()
    assert res["login_session_id"] == "hg_cloud_sess_token_999"
    assert client.hg_id == "hg_10086"
    assert client.device_id == "abcdef01234546789abcdef012345678"
    assert client.device_token == "exact-hg10086-dev-tok"

    # 1) Verify GET /user/info/v1/basic headers & params
    basic_calls = [c for c in fake_sess.calls if c["path"] == "/user/info/v1/basic"]
    assert len(basic_calls) == 1
    assert basic_calls[0]["params"] == {"token": "hg_token_abc"}
    assert basic_calls[0]["cookies"] == {"ACCOUNT": "cookie-account-val"}
    for h_key, h_val in (
        ("X-DeviceId", "abcdef01234546789abcdef012345678"),
        ("X-DeviceModel", "Chrome"),
        ("X-DeviceType", "7"),
        ("X-OSVer", "Linux"),
        ("X-Captcha-Version", "4.0"),
    ):
        assert basic_calls[0]["headers"][h_key] == h_val

    # 2) Verify POST /user/oauth2/v2/grant body, headers, and cookies
    grant_calls = [c for c in fake_sess.calls if c["path"] == "/user/oauth2/v2/grant"]
    assert len(grant_calls) == 1
    assert grant_calls[0]["body"] == {
        "token": "hg_token_abc",
        "appCode": "dd7b852d5f1dd9da",
        "type": 0,
        "deviceToken": "exact-hg10086-dev-tok",
    }
    assert grant_calls[0]["cookies"] == {"ACCOUNT": "cookie-account-val"}
    assert grant_calls[0]["headers"]["X-DeviceId"] == "abcdef01234546789abcdef012345678"
    assert grant_calls[0]["headers"]["X-DeviceModel"] == "Chrome"
    assert grant_calls[0]["headers"]["X-DeviceType"] == "7"
    assert grant_calls[0]["headers"]["X-OSVer"] == "Linux"
    assert grant_calls[0]["headers"]["X-Captcha-Version"] == "4.0"

    # 3) Verify POST /u8/user/auth/v2/token_by_channel_token exact payload & header
    u8_calls = [c for c in fake_sess.calls if c["path"] == "/u8/user/auth/v2/token_by_channel_token"]
    assert len(u8_calls) == 1
    assert u8_calls[0]["body"] == {
        "appCode": "4df8f5a7c2ad711b497a",
        "channelMasterId": 1,
        "channelToken": {"type": 1, "code": "oauth_code_1"},
        "type": 0,
        "platform": 7,
    }
    assert u8_calls[0]["headers"]["X-Captcha-Version"] == "4.0"

    # 4) Verify status=109 error diagnostics both with and without deviceToken
    class _Status109Sess(_MockHypergryphSession):
        def post(self, url: str, **kw: Any) -> _FakeHttpResponse:
            if urlsplit(url).path == "/user/oauth2/v2/grant":
                return _FakeHttpResponse({"status": 109, "msg": "需要进行设备验证"})
            return super().post(url, **kw)

    c_with_tok = HypergryphCloudHttpClient(account_tag="acc_sdk", sessions_dir=sessions_dir, session=_Status109Sess())
    with pytest.raises(CloudLoginRequiredError, match="已携带 deviceToken"):
        c_with_tok.authenticate()

    snap_no_tok = {"cookies": [{"name": "ACCOUNT", "value": "cookie-account-val", "domain": ".hypergryph.com"}], "origins": []}
    (sessions_dir / "acc_notok.json").write_text(json.dumps(snap_no_tok), encoding="utf-8")
    c_no_tok = HypergryphCloudHttpClient(account_tag="acc_notok", sessions_dir=sessions_dir, session=_Status109Sess())
    with pytest.raises(CloudLoginRequiredError, match="缺少 hg_sdk_device_token"):
        c_no_tok.authenticate()


def _encode_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _snappy_compress_literal_only(raw: bytes) -> bytes:
    """Valid Snappy stream using literal tags (for testing LevelDB .ldb Snappy block decode)."""
    out = bytearray(_encode_varint(len(raw)))
    pos = 0
    while pos < len(raw):
        chunk = raw[pos : pos + 60]
        out.append((len(chunk) - 1) << 2)
        out.extend(chunk)
        pos += len(chunk)
    return bytes(out)


def _build_minimal_leveldb_sstable(data_block_raw: bytes, *, snappy: bool = True) -> bytes:
    """Build a valid minimal LevelDB .ldb SSTable containing one data block (Snappy or raw)."""
    payload = _snappy_compress_literal_only(data_block_raw) if snappy else data_block_raw
    comp_type = b"\x01" if snappy else b"\x00"
    crc_placeholder = b"\x00\x00\x00\x00"
    buf = bytearray()
    data_off = 0
    buf.extend(payload)
    buf.extend(comp_type)
    buf.extend(crc_placeholder)
    data_sz = len(payload)

    # Empty metaindex block (uncompressed)
    meta_off = len(buf)
    meta_raw = struct.pack("<I", 0)
    buf.extend(meta_raw + b"\x00" + crc_placeholder)
    meta_sz = len(meta_raw)

    # Index block with 1 entry pointing to data block
    val_handle = _encode_varint(data_off) + _encode_varint(data_sz)
    idx_entry = _encode_varint(0) + _encode_varint(1) + _encode_varint(len(val_handle)) + b"z" + val_handle
    idx_raw = idx_entry + struct.pack("<II", 0, 1)  # 1 restart at offset 0
    idx_off = len(buf)
    buf.extend(idx_raw + b"\x00" + crc_placeholder)
    idx_sz = len(idx_raw)

    footer_handles = (
        _encode_varint(meta_off) + _encode_varint(meta_sz) + _encode_varint(idx_off) + _encode_varint(idx_sz)
    )
    footer = footer_handles.ljust(40, b"\x00") + b"\x57\xfb\x80\x8b\x24\x75\x47\xdb"
    buf.extend(footer)
    return bytes(buf)


def test_hypergryph_http_client_chromium_leveldb_fallback_ascii_utf16_and_snappy_ldb(tmp_path: Path):
    """Verify zero-relogin backfill from Chromium Default/Local Storage/leveldb/*.{log,ldb}."""
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    # Snapshot has ACCOUNT cookie only (missing hg_sdk_device_id and hg_sdk_device_token)
    snap = {
        "cookies": [{"name": "ACCOUNT", "value": "cookie-account-val", "domain": ".hypergryph.com"}],
        "origins": [],
    }
    (sessions_dir / "acc_ldb.json").write_text(json.dumps(snap), encoding="utf-8")

    # Case 1: UTF-16LE device_id + ASCII device_token in WAL .log
    prof1 = tmp_path / "profile1"
    ldb_dir1 = prof1 / "Default" / "Local Storage" / "leveldb"
    ldb_dir1.mkdir(parents=True, exist_ok=True)
    wal_bytes = (
        b"_https://endfield.hypergryph.com\x00\x01hg_sdk_device_id\x01\x00"
        + "1122334455664777888899990000aaaa".encode("utf-16le")
        + b"\x00\x00_https://endfield.hypergryph.com\x00\x01hg_sdk_device_token:hg_10086:dd7b852d5f1dd9da\x01"
        + b"DevTokenFromWalLog_XYZ1234567890"
    )
    (ldb_dir1 / "000003.log").write_bytes(wal_bytes)

    fake_sess = _MockHypergryphSession()
    client1 = HypergryphCloudHttpClient(
        account_tag="acc_ldb",
        sessions_dir=sessions_dir,
        profile_dir=prof1,
        session=fake_sess,
    )
    client1.authenticate()
    assert client1.device_id == "1122334455664777888899990000aaaa"
    assert client1.device_token == "DevTokenFromWalLog_XYZ1234567890"
    grant_call = [c for c in fake_sess.calls if c["path"] == "/user/oauth2/v2/grant"][-1]
    assert grant_call["body"]["deviceToken"] == "DevTokenFromWalLog_XYZ1234567890"
    assert grant_call["headers"]["X-DeviceId"] == "1122334455664777888899990000aaaa"

    # Case 2: Snappy-compressed .ldb SSTable block
    prof2 = tmp_path / "profile2"
    ldb_dir2 = prof2 / "Default" / "Local Storage" / "leveldb"
    ldb_dir2.mkdir(parents=True, exist_ok=True)
    raw_block = (
        b"_https://endfield.hypergryph.com\x00\x01hg_sdk_device_id\x01aabbccddeeff40118222333344445555"
        b"_https://endfield.hypergryph.com\x00\x01hg_sdk_device_token:hg_10086:dd7b852d5f1dd9da\x01SnappyLdbDeviceToken_99887766"
    )
    (ldb_dir2 / "000005.ldb").write_bytes(_build_minimal_leveldb_sstable(raw_block, snappy=True))

    fake_sess2 = _MockHypergryphSession()
    client2 = HypergryphCloudHttpClient(
        account_tag="acc_ldb",
        sessions_dir=sessions_dir,
        profile_dir=prof2,
        session=fake_sess2,
    )
    client2.authenticate()
    assert client2.device_id == "aabbccddeeff40118222333344445555"
    assert client2.device_token == "SnappyLdbDeviceToken_99887766"


def test_export_storage_state_merges_live_page_local_storage():
    """Verify HeadlessBrowserCaptureMethod.export_storage_state() persists live page localStorage."""
    from plugins.headless_cloud.headless_browser import HeadlessBrowserCaptureMethod

    class _FakeBrowser:
        async def storage_state(self) -> dict[str, Any]:
            return {
                "cookies": [{"name": "ACCOUNT", "value": "acct", "domain": ".hypergryph.com"}],
                "origins": [],
            }

    class _FakePage:
        def is_closed(self) -> bool:
            return False

        async def evaluate(self, _script: str) -> dict[str, Any]:
            return {
                "origin": "https://endfield.hypergryph.com",
                "items": {
                    "hg_sdk_device_id": "live-dev-id-1234",
                    "hg_sdk_device_token:hg_10086:dd7b852d5f1dd9da": "live-dev-token-5678",
                },
            }

    cap = HeadlessBrowserCaptureMethod.__new__(HeadlessBrowserCaptureMethod)
    cap.browser = _FakeBrowser()
    cap.page = _FakePage()
    cap._run_quietly = lambda coro, timeout=10.0: asyncio.run(coro)  # type: ignore[method-assign]

    state = cap.export_storage_state()
    assert state is not None
    assert state["local_storage"]["hg_sdk_device_id"] == "live-dev-id-1234"
    assert state["local_storage"]["hg_sdk_device_token:hg_10086:dd7b852d5f1dd9da"] == "live-dev-token-5678"
    assert len(state["origins"]) == 1
    assert state["origins"][0]["origin"] == "https://endfield.hypergryph.com"
    origin_ls = {item["name"]: item["value"] for item in state["origins"][0]["localStorage"]}
    assert origin_ls["hg_sdk_device_token:hg_10086:dd7b852d5f1dd9da"] == "live-dev-token-5678"


# ── 4. Sidecar integration: CGMF/BGR24/JPEG/PNG capture, Input ops, GameData RPC, Watchdog ──


def test_cgmf_binary_parser_both_endian_magics():
    img = np.arange(12 * 16 * 3, dtype=np.uint8).reshape((12, 16, 3))
    for magic in (CGMF_MAGIC_BYTES_BE, CGMF_MAGIC_BYTES_LE):
        pkt = _pack_cgmf(img, seq=7, magic=magic)
        frame, w, h, seq = parse_cgmf_frame(pkt)
        assert (w, h, seq) == (16, 12, 7)
        assert np.array_equal(frame, img)


def test_native_capture_interaction_gamedata_rpc_and_watchdog(mock_sidecar: MockSidecarServer, tmp_path: Path):
    _write_test_snapshot(tmp_path, "acc1")
    fake_sess = _MockHypergryphSession()
    http_client = HypergryphCloudHttpClient(account_tag="acc1", sessions_dir=tmp_path, session=fake_sess)
    http_client.authenticate()

    exit_ev = threading.Event()
    cap = NativeStreamCaptureMethod(
        {
            "resolution": (1920, 1080),
            "account_tag": "acc1",
            "native_sidecar_url": mock_sidecar.base_url,
            "native_sidecar_token": mock_sidecar.token,
            "max_capture_fps": 0,  # disable throttle for rapid unit test checks
        },
        exit_ev,
    )
    welink_cfg = {
        "ws_url": "wss://webrtc-signaling.vlinkcloud.cn/ws-proxy",
        "gs_url": "ws://10.20.30.40:18888",
        "gs_ip": "10.20.30.40",
        "webrtc_port": 18888,
        "isp_url": "https://paas-sdk.vlinkcloud.cn",
        "packed_data": "packed",
        "sdp_info": {},
        "auth": "a",
        "verify": "v",
    }

    cap.start_session(welink_cfg, game_data_handler=http_client.handle_game_data_event, connect_timeout=5.0)
    assert cap.connected()
    assert len(mock_sidecar.created_sessions) == 1
    assert mock_sidecar.created_sessions[0]["body"]["game_id"] == "okef"
    assert mock_sidecar.created_sessions[0]["body"]["protocol"] == "welink"
    assert mock_sidecar.created_sessions[0]["body"]["enable_audio"] is False

    # 1) Test in-band RequestLaunchInfo, RequestLogin, GetSafeArea over WS /events -> POST /game_data
    mock_sidecar.push_event({"type": "game_data", "key": "RequestLaunchInfo", "eventId": 101, "payload": "{}"})
    mock_sidecar.push_event({"type": "game_data", "key": "RequestLogin", "eventId": 102, "payload": "{}"})
    mock_sidecar.push_event({"type": "game_data", "key": "GetSafeArea", "eventId": 103, "payload": "{}"})

    deadline = time.monotonic() + 5.0
    while len(mock_sidecar.game_data_posts) < 3 and time.monotonic() < deadline:
        time.sleep(0.05)

    assert len(mock_sidecar.game_data_posts) == 3
    by_key = {item["key"]: json.loads(item["payload"]) for item in mock_sidecar.game_data_posts}
    assert "OnRequestLaunchInfo" in by_key
    assert by_key["OnRequestLaunchInfo"]["eventId"] == 101
    assert by_key["OnRequestLaunchInfo"]["data"]["loginInfo"]["msg"]["isSuc"] is True
    assert by_key["OnRequestLaunchInfo"]["data"]["loginInfo"]["msg"]["code"].startswith("oauth_code_")

    assert "OnLoginResult" in by_key
    assert by_key["OnLoginResult"]["eventId"] == 102
    assert by_key["OnLoginResult"]["data"]["code"] == 0
    assert by_key["OnLoginResult"]["data"]["msg"]["isSuc"] is True

    assert "OnGetSafeArea" in by_key
    assert by_key["OnGetSafeArea"]["eventId"] == 103
    assert by_key["OnGetSafeArea"]["data"]["displayResolution"] == {"width": 1920, "height": 1080}

    # 2) Test BGR24 HTTP capture, CGMF WS capture, JPEG preview, PNG encode
    bgr = cap.capture_bgr()
    assert bgr is not None and bgr.shape == (36, 64, 3)
    assert np.array_equal(bgr, mock_sidecar.frame_bgr)

    ws_frame = cap.fetch_frame_via_ws(timeout=3.0)
    assert ws_frame is not None and np.array_equal(ws_frame, mock_sidecar.frame_bgr)

    jpg = cap.capture_jpeg(quality=75, width=1280)
    assert jpg == mock_sidecar.frame_jpg

    png = cap.capture_png()
    assert png is not None and png.startswith(b"\x89PNG\r\n\x1a\n")

    # 3) Test NativeStreamInteraction all input ops
    inter = NativeStreamInteraction(cap)
    inter.move(300, 400)
    inter.click(500, 600, down_time=0.02, key="left")
    inter.mouse_down(510, 610, key="right")
    inter.mouse_up("right")
    inter.scroll(640, 360, 3)
    inter.scroll(640, 360, -2)
    inter.send_key_down("lshift")
    inter.send_key("esc", down_time=0.06)
    inter.send_key_up("lshift")
    assert inter.send_mouse_delta(50, -20, steps=2, delay=0.0) is True
    assert inter.smooth_drag((100, 100), (200, 200), duration=0.02) is True

    ops = [item["op"] for item in mock_sidecar.inputs]
    assert "mouse_move" in ops
    assert "mouse_click" in ops
    assert "mouse_down" in ops
    assert "mouse_up" in ops
    assert "mouse_wheel" in ops
    assert "key_down" in ops
    assert "key_press" in ops
    assert "key_up" in ops
    assert "mouse_move_rel" in ops

    wheel_ops = [item for item in mock_sidecar.inputs if item["op"] == "mouse_wheel"]
    assert wheel_ops[0]["delta"] == 120 and wheel_ops[0]["ticks"] == 3
    assert wheel_ops[1]["delta"] == -120 and wheel_ops[1]["ticks"] == 2

    rel_ops = [item for item in mock_sidecar.inputs if item["op"] == "mouse_move_rel"]
    assert sum(item["dx"] for item in rel_ops) == 50
    assert sum(item["dy"] for item in rel_ops) == -20

    # 4) Healthy session check
    health_ok = cap.check_runtime_session_health()
    assert health_ok["healthy"] is True

    # 5) Session-ended watchdog via sidecar status
    mock_sidecar.session_state = "ended"
    mock_sidecar.ended_reason = "kicked_other_device"
    health_bad = cap.check_runtime_session_health()
    assert health_bad["healthy"] is False
    assert health_bad["kind"] == "session_ended"
    assert "kicked_other_device" in health_bad["marker"]

    # 6) Close sends DELETE /api/sessions/{id}
    sid = cap.session_id
    cap.close()
    assert sid in mock_sidecar.deleted_sessions
    assert not cap.connected()


def test_native_watchdog_detects_async_session_ended_event(mock_sidecar: MockSidecarServer):
    exit_ev = threading.Event()
    cap = NativeStreamCaptureMethod(
        {
            "resolution": (1920, 1080),
            "account_tag": "acc1",
            "native_sidecar_url": mock_sidecar.base_url,
            "native_sidecar_token": mock_sidecar.token,
        },
        exit_ev,
    )
    ended_reasons: list[str] = []
    cap.start_session(
        {"ws_url": "wss://x", "gs_url": "ws://1.2.3.4:1", "gs_ip": "1.2.3.4", "webrtc_port": 1, "isp_url": "https://x", "packed_data": "", "sdp_info": {}, "auth": "", "verify": ""},
        on_session_ended=ended_reasons.append,
        connect_timeout=5.0,
    )
    mock_sidecar.push_event({"type": "session_ended", "ended_reason": "idle_timeout"})
    deadline = time.monotonic() + 3.0
    while not ended_reasons and time.monotonic() < deadline:
        time.sleep(0.05)

    assert ended_reasons == ["idle_timeout"]
    health = cap.check_runtime_session_health()
    assert health["healthy"] is False
    assert health["kind"] == "session_ended"
    assert health["marker"] == "idle_timeout"

    # Also verify fallback to payload when reason/ended_reason are omitted
    cap._handle_sidecar_event({"type": "session_ended", "payload": "KickOut"})
    assert cap._ended_reason == "KickOut"
    cap.close()


# ── 5. Runtime integration: default browser mode, unreachable sidecar fallback, native task run ──


def test_runtime_transport_mode_fallback_to_browser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    for k in ("OKEF_TRANSPORT_MODE", "CGM_TRANSPORT_MODE", "OKEF_NATIVE_SIDECAR_URL", "CGM_NATIVE_SIDECAR_URL", "OKEF_NATIVE_SIDECAR_TOKEN", "CGM_NATIVE_SIDECAR_TOKEN"):
        monkeypatch.delenv(k, raising=False)

    rt = HeadlessRuntime(configs_dir=tmp_path / "configs", logs_dir=tmp_path / "logs")

    # Default is browser
    assert rt._resolve_task_transport_mode() == ("browser", "", "")

    # Native requested but URL empty -> logs WARNING & falls back to browser
    monkeypatch.setenv("OKEF_TRANSPORT_MODE", "native")
    with caplog.at_level(logging.WARNING, logger="headless_cloud.runtime"):
        mode, url, tok = rt._resolve_task_transport_mode()
    assert mode == "browser"
    assert url == ""
    assert tok == ""
    assert any("falling back to 'browser'" in rec.message for rec in caplog.records)

    # Native requested but sidecar unreachable -> logs WARNING & falls back to browser
    caplog.clear()
    dead_port = _pick_free_port()
    monkeypatch.setenv("CGM_NATIVE_SIDECAR_URL", f"http://127.0.0.1:{dead_port}")
    with caplog.at_level(logging.WARNING, logger="headless_cloud.runtime"):
        mode2, _, _ = rt._resolve_task_transport_mode()
    assert mode2 == "browser"
    assert any("unreachable" in rec.message for rec in caplog.records)


def test_runtime_native_mode_runs_task_browserless_and_cleans_up(
    mock_sidecar: MockSidecarServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    configs_dir = tmp_path / "configs"
    logs_dir = tmp_path / "logs"
    _write_test_snapshot(configs_dir / "cloud_sessions", "acc1")

    monkeypatch.setenv("OKEF_TRANSPORT_MODE", "native")
    monkeypatch.setenv("CGM_NATIVE_SIDECAR_URL", mock_sidecar.base_url)
    monkeypatch.setenv("CGM_NATIVE_SIDECAR_TOKEN", mock_sidecar.token)

    rt = HeadlessRuntime(configs_dir=configs_dir, logs_dir=logs_dir)
    assert rt._resolve_task_transport_mode() == ("native", mock_sidecar.base_url, mock_sidecar.token)
    assert rt._should_isolate_task_worker() is False

    # Fail test if Chromium browser start is ever touched in native mode!
    def _forbid_browser(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("ensure_browser_started must NOT be called in native mode!")

    monkeypatch.setattr(rt, "ensure_browser_started", _forbid_browser)
    monkeypatch.setattr(rt, "bootstrap", lambda: {})

    fake_hg_sess = _MockHypergryphSession()
    fake_hg_sess.poll_queue_count = 0

    orig_start_native = rt._start_native_task_session

    def _patched_start_native(*, account_tag: str, sidecar_url: str, sidecar_token: str):
        cap, native_cloud = orig_start_native(
            account_tag=account_tag,
            sidecar_url=sidecar_url,
            sidecar_token=sidecar_token,
        )
        native_cloud.http_client._session = fake_hg_sess
        native_cloud.http_client._owns_session = False
        return cap, native_cloud

    monkeypatch.setattr(rt, "_start_native_task_session", _patched_start_native)

    executed: list[tuple[str, Any, Any]] = []

    class _DummyOk:
        pass

    monkeypatch.setattr(rt, "ensure_ok_initialized", lambda: _DummyOk())

    def _fake_exec(ok_inst: Any, selector: str | int) -> None:
        assert isinstance(rt._browser_capture, NativeStreamCaptureMethod)
        assert rt._browser_capture.connected()
        assert rt._active_transport_mode == "native"
        st = rt.get_cloud_status(live=False)
        assert st["transport_mode"] == "native"
        assert st["state"] == "in_game"
        executed.append((str(selector), rt._browser_capture, rt._native_cloud))

    monkeypatch.setattr(rt, "_execute_single_ok_task", _fake_exec)

    rc = rt.run_tasks_blocking(["DailyTask"], account_tag="acc1", exit_browser_after=True, notify=False)
    assert rc == EXIT_OK
    assert len(executed) == 1
    assert rt.task_status["last_result"] == "success"
    assert rt.task_status["cloud_quota"]["has_pass"] is True
    # Session deleted cleanly after task finish
    assert len(mock_sidecar.deleted_sessions) == 1
    assert rt._native_cloud is None
    assert rt._browser_capture is None
    assert rt._active_transport_mode == "browser"


def test_native_cloud_session_manager_aborts_on_exhausted_quota(mock_sidecar: MockSidecarServer, tmp_path: Path):
    _write_test_snapshot(tmp_path, "acc_empty")
    fake_sess = _MockHypergryphSession()
    fake_sess.wallet_payload = {
        "play_card": {"active": False},
        "free_minutes": 0,
        "pay_minutes": 0,
    }
    http_client = HypergryphCloudHttpClient(account_tag="acc_empty", sessions_dir=tmp_path, session=fake_sess)
    cap = NativeStreamCaptureMethod(
        {
            "resolution": (1920, 1080),
            "account_tag": "acc_empty",
            "native_sidecar_url": mock_sidecar.base_url,
            "native_sidecar_token": mock_sidecar.token,
        },
        threading.Event(),
    )
    mgr = NativeCloudSessionManager(capture=cap, http_client=http_client, settings_getter=lambda: {"cloud": {}})

    with pytest.raises(CloudPlaytimeExhaustedError) as exc_info:
        mgr.enter_game(account_tag="acc_empty")
    assert exc_info.value.cloud_quota["exhausted"] is True
    # Should NEVER have dispatched or opened a sidecar session
    assert len(mock_sidecar.created_sessions) == 0
    cap.close()


def test_hooks_preserve_native_capture_and_route_mouse_ops(mock_sidecar: MockSidecarServer):
    from plugins.headless_cloud.hooks import install_hooks, uninstall_hooks

    exit_ev = threading.Event()
    cap = NativeStreamCaptureMethod(
        {
            "resolution": (1920, 1080),
            "account_tag": "acc1",
            "native_sidecar_url": mock_sidecar.base_url,
            "native_sidecar_token": mock_sidecar.token,
        },
        exit_ev,
    )
    cap.start_session(
        {"ws_url": "wss://x", "gs_url": "ws://1.2.3.4:1", "gs_ip": "1.2.3.4", "webrtc_port": 1, "isp_url": "https://x", "packed_data": "", "sdp_info": {}, "auth": "", "verify": ""},
        connect_timeout=5.0,
    )

    try:
        installed = install_hooks(capture_getter=lambda: cap)
        assert installed.get("device_manager") is True
        assert installed.get("ef_mouse") is True

        from ok.device.DeviceManager import DeviceManager
        import src.interaction.Mouse as ef_mouse

        class _FakeDm:
            def __init__(self):
                self.browser_config = {"url": "https://endfield.hypergryph.com/cloud", "resolution": (1920, 1080)}
                self.device_dict: dict[str, Any] = {}
                self.config: dict[str, Any] = {"preferred": "browser"}
                self.capture_method = cap
                self.interaction = None
                self.exit_event = exit_ev
                self.global_config = None

            def get_preferred_device(self):
                return self.device_dict.get("browser")

        dm = _FakeDm()
        DeviceManager.update_browser_device(dm)
        assert dm.device_dict["browser"]["connected"] is True

        DeviceManager.do_start(dm, notify=False)
        # Must keep the NativeStreamCaptureMethod and attach NativeStreamInteraction
        assert dm.capture_method is cap
        assert isinstance(dm.interaction, NativeStreamInteraction)

        # Mouse hook routes relative delta & clicks straight to sidecar
        assert ef_mouse.active_and_send_mouse_delta(1, dx=30, dy=-10, steps=2, delay=0.0) is True
        ef_mouse.click_down(1, 400, 300, key="left")
        ef_mouse.click_up(1, key="left")
        ops = [item["op"] for item in mock_sidecar.inputs]
        assert "mouse_move_rel" in ops
        assert "mouse_down" in ops
        assert "mouse_up" in ops
    finally:
        uninstall_hooks()
        cap.close()


def test_runtime_browser_mode_default_stays_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for k in (
        "OKEF_TRANSPORT_MODE",
        "CGM_TRANSPORT_MODE",
        "OKEF_NATIVE_SIDECAR_URL",
        "CGM_NATIVE_SIDECAR_URL",
    ):
        monkeypatch.delenv(k, raising=False)

    rt = HeadlessRuntime(configs_dir=tmp_path / "configs", logs_dir=tmp_path / "logs")
    calls: list[str] = []

    monkeypatch.setattr(rt, "ensure_browser_started", lambda **kw: calls.append("browser_start") or {"state": "in_game"})
    monkeypatch.setattr(rt.cloud, "enter_game", lambda **kw: calls.append("browser_enter") or {"ok": True, "state": "in_game"})
    monkeypatch.setattr(rt, "ensure_ok_initialized", lambda: object())
    monkeypatch.setattr(rt, "_execute_single_ok_task", lambda ok_inst, sel: calls.append(f"exec:{sel}"))
    monkeypatch.setattr(rt, "shutdown_ok", lambda: calls.append("shutdown_ok"))
    monkeypatch.setattr(rt, "stop_browser", lambda **kw: calls.append("stop_browser"))

    rc = rt.run_tasks_blocking(["DailyTask"], account_tag="default", exit_browser_after=True, notify=False)
    assert rc == EXIT_OK
    assert calls[:3] == ["browser_start", "browser_enter", "exec:DailyTask"]
    assert rt._native_cloud is None
    assert rt._active_transport_mode == "browser"


# ── 6. WeLink 5.15+/5.17+ Alignment: multi-ISP gsIp, gsVer>=5 gsPort, client sdpInfo, keyed/unkeyed RPCs ──


def test_extract_welink_dispatch_multi_isp_gsver5_and_client_sdp_info():
    tenant = {
        "tenant_key": "tk_endfield_live",
        "host_url": "https://paas-sdk.vlinkcloud.cn",
        "game_id": "gid_ef",
    }

    # Case 1: Multi-ISP gsIp JSON array string + gsVer >= 5 -> gsPort + omitted sdpInfo
    multi_isp_list = [
        {"type": "CTCC", "lineIp": "11.22.33.44"},
        {"type": "CUCC", "lineIp": "55.66.77.88"},
    ]
    sdk_msg_v5 = {
        "signalDomain": "wss://webrtc-signaling.vlinkcloud.cn",
        "gsIp": json.dumps(multi_isp_list),
        "webRtcPort": 18888,
        "gsVer": "5.2.1",
        "gsPort": 29999,
        "packedData": "opaque-packed-data",
        "userId": "u_12345",
        "gsmToken": "gsm_tok_abc",
        "playerId": "p_99",
        "playerRole": 0,
        "codecType": "18",
        "auth": "a1",
        "verify": "v1",
    }
    cfg = extract_welink_dispatch(json.dumps(sdk_msg_v5), tenant_info=tenant, resolution=(1920, 1080))
    assert cfg["ws_url"] == "wss://webrtc-signaling.vlinkcloud.cn/ws-proxy"
    assert cfg["signal_domain"] == "wss://webrtc-signaling.vlinkcloud.cn"
    # Multi-ISP gsIp must stay valid JSON array for Go ResolveGSIP, and gs_url must NOT be broken ws://[{...}]
    assert json.loads(cfg["gs_ip"]) == multi_isp_list
    assert cfg["gs_url"] == ""
    # gsVer >= 5 overrides webRtcPort with gsPort
    assert cfg["gs_ver"] == "5.2.1"
    assert cfg["gs_port"] == 29999
    assert cfg["webrtc_port"] == 29999
    assert cfg["isp_url"] == "https://paas-sdk.vlinkcloud.cn"
    assert cfg["tenant_key"] == "tk_endfield_live"
    assert cfg["is_old_gs"] is False
    assert cfg["user_id"] == "u_12345"
    assert cfg["gsm_token"] == "gsm_tok_abc"
    assert cfg["player_id"] == "p_99"
    assert cfg["player_role"] == "0"
    assert cfg["codec_type"] == 18
    assert cfg["sdk_version"] == DEFAULT_WELINK_SDK_VERSION
    # Client-built sdp_info matches live WelinkCloudGame 5.17.6 getSDPInfo()
    sdp = cfg["sdp_info"]
    assert sdp["local"]["v"] == DEFAULT_WELINK_SDK_VERSION
    assert sdp["local"]["decode"] == 18
    assert sdp["local"]["screen_width"] == 1920
    assert sdp["local"]["screen_height"] == 1080
    assert sdp["local"]["audio_format"] == "opus"
    assert sdp["user"] == {"u": "u_12345", "t": "gsm_tok_abc", "p": "p_99", "r": "0"}
    assert sdp["function"]["input_ver"] == [1, 2, 3]
    assert sdp["function"]["support_cmd_v2"] is True
    assert sdp["net"] == {"t": "connected"}

    # Case 2: Already-parsed Python list gsIp + nested dispatchResult.dispatchMsg
    nested_msg = {
        "dispatchResult": {
            "dispatchMsg": json.dumps(
                {
                    "gsIp": multi_isp_list,
                    "webRtcPort": 17777,
                    "gsVer": "4.9.0",
                    "gsPort": 29999,
                    "packedData": "packed-nested",
                }
            )
        }
    }
    cfg2 = extract_welink_dispatch(nested_msg, tenant_info=tenant)
    assert json.loads(cfg2["gs_ip"]) == multi_isp_list
    assert cfg2["gs_url"] == ""
    # gsVer < 5 keeps webRtcPort
    assert cfg2["webrtc_port"] == 17777
    assert cfg2["gs_ver"] == "4.9.0"
    assert cfg2["gs_port"] == 29999
    assert cfg2["packed_data"] == "packed-nested"

    # Case 3: Single IP + gsVer >= 5 builds ws://<ip>:<gsPort>
    single_v5 = {
        "gsIp": "10.99.88.77",
        "webRtcPort": 18000,
        "gsVer": "5.0.0",
        "gsPort": 28000,
        "packedData": "p5",
    }
    cfg3 = extract_welink_dispatch(single_v5, tenant_info=tenant, resolution=(1280, 720))
    assert cfg3["gs_ip"] == "10.99.88.77"
    assert cfg3["webrtc_port"] == 28000
    assert cfg3["gs_url"] == "ws://10.99.88.77:28000"
    assert cfg3["sdp_info"]["local"]["screen_width"] == 1280
    assert cfg3["sdp_info"]["local"]["screen_height"] == 720

    # Direct helper check
    direct_sdp = build_welink_client_sdp_info(width=1920, height=1080, codec_type=18, user_id="u1")
    assert direct_sdp["user"]["u"] == "u1"
    assert direct_sdp["local"]["sample_rate"] == 48000


def test_native_gamedata_handles_keyed_unkeyed_and_proto_ready(mock_sidecar: MockSidecarServer, tmp_path: Path):
    """Verify fixed Go welink events: game_data_with_key, unkeyed game_data (JSON & bare string), and proto_ready."""
    _write_test_snapshot(tmp_path, "acc_rpc")
    fake_sess = _MockHypergryphSession()
    http_client = HypergryphCloudHttpClient(account_tag="acc_rpc", sessions_dir=tmp_path, session=fake_sess)
    http_client.authenticate()

    # Verify dispatch_session default biz_data uses live WeLink 5.17.6 clientVer & isOneLine
    http_client.dispatch_session(node_id="shanghai-01")
    disp_call = [c for c in fake_sess.calls if c["path"] == "/api/v1/session/dispatch"][-1]
    biz_obj = json.loads(disp_call["body"]["biz_data"])
    assert biz_obj["clientVer"] == DEFAULT_WELINK_SDK_VERSION
    assert biz_obj["isOneLine"] == 1

    cap = NativeStreamCaptureMethod(
        {
            "resolution": (1920, 1080),
            "account_tag": "acc_rpc",
            "native_sidecar_url": mock_sidecar.base_url,
            "native_sidecar_token": mock_sidecar.token,
        },
        threading.Event(),
    )
    cap.start_session(
        extract_welink_dispatch(fake_sess.schedule_payload, tenant_info=http_client.tenant_info),
        game_data_handler=http_client.handle_game_data_event,
        connect_timeout=5.0,
    )
    try:
        # 1) proto_ready (sent twice to simulate WS reconnect replay) -> sends PipelineConnected ONCE
        mock_sidecar.push_event({"type": "proto_ready", "payload": "5.17.6"})
        mock_sidecar.push_event({"type": "proto_ready", "payload": "5.17.6"})

        # 2) Keyed game_data_with_key (Go BusinessData + inner SimpleCmd Arg2="wl*")
        mock_sidecar.push_event(
            {
                "type": "game_data_with_key",
                "key": "RequestLaunchInfo",
                "payload": json.dumps({"eventId": 201, "key": "RequestLaunchInfo", "data": {}}),
            }
        )

        # 3) Unkeyed game_data with JSON string payload (no top-level "key")
        mock_sidecar.push_event(
            {
                "type": "game_data",
                "payload": json.dumps({"eventId": 202, "key": "RequestLogin", "data": {}}),
            }
        )

        # 4) Unkeyed game_data with bare RPC string payload (no top-level "key")
        mock_sidecar.push_event(
            {
                "type": "game_data",
                "payload": "GetSafeArea",
            }
        )

        deadline = time.monotonic() + 5.0
        while len(mock_sidecar.game_data_posts) < 4 and time.monotonic() < deadline:
            time.sleep(0.05)

        # Give a tiny grace window to confirm duplicate proto_ready did NOT trigger a 5th post
        time.sleep(0.15)
        assert len(mock_sidecar.game_data_posts) == 4

        by_key = {item["key"]: json.loads(item["payload"]) for item in mock_sidecar.game_data_posts}
        assert set(by_key.keys()) == {
            "PipelineConnected",
            "OnRequestLaunchInfo",
            "OnLoginResult",
            "OnGetSafeArea",
        }
        assert by_key["PipelineConnected"]["isGlobalEvent"] is True
        assert by_key["PipelineConnected"]["eventId"] == 0
        assert by_key["PipelineConnected"]["data"]["loginInfo"]["msg"]["isSuc"] is True

        assert by_key["OnRequestLaunchInfo"]["isGlobalEvent"] is False
        assert by_key["OnRequestLaunchInfo"]["eventId"] == 201
        assert by_key["OnRequestLaunchInfo"]["data"]["loginInfo"]["msg"]["isSuc"] is True

        assert by_key["OnLoginResult"]["eventId"] == 202
        assert by_key["OnLoginResult"]["data"]["code"] == 0
        assert by_key["OnLoginResult"]["data"]["msg"]["isSuc"] is True

        assert by_key["OnGetSafeArea"]["eventId"] == 0
        assert by_key["OnGetSafeArea"]["data"]["displayResolution"] == {"width": 1920, "height": 1080}
    finally:
        cap.close()


def test_exchange_static_properties_string_and_overrides(tmp_path: Path):
    """Verify /api/v1/user/exchange always sends static_properties as a proto string field."""
    _write_test_snapshot(tmp_path, "acc_ex")
    fake_sess = _MockHypergryphSession()
    client = HypergryphCloudHttpClient(account_tag="acc_ex", sessions_dir=tmp_path, session=fake_sess)
    client.load_persisted_session()

    # 1) Default dict serialization includes required live channel properties
    client.exchange_cloud_session("hg_tok_1", "u8_tok_1")
    ex1 = [c for c in fake_sess.calls if c["path"] == "/api/v1/user/exchange"][-1]
    assert isinstance(ex1["body"]["static_properties"], str)
    props1 = json.loads(ex1["body"]["static_properties"])
    assert props1["#channel1"] == "1"
    assert props1["#channel2"] == "87101098"
    assert props1["#is_cloudgame_client"] is True
    assert props1["device_id"] == "dev-id-999"
    assert props1["device_token"] == "dev-tok-888"

    # 2) Custom dict merges into serialized JSON string
    client.exchange_cloud_session("hg_tok_1", "u8_tok_1", static_properties={"custom_k": "v1"})
    ex2 = [c for c in fake_sess.calls if c["path"] == "/api/v1/user/exchange"][-1]
    assert isinstance(ex2["body"]["static_properties"], str)
    props2 = json.loads(ex2["body"]["static_properties"])
    assert props2["#channel1"] == "1"
    assert props2["#channel2"] == "87101098"
    assert props2["#is_cloudgame_client"] is True
    assert props2["custom_k"] == "v1"

    # 3) Explicit JSON string is forwarded verbatim
    raw_str = '{"#channel1":"1","#channel2":"87101098","#is_cloudgame_client":true}'
    client.exchange_cloud_session("hg_tok_1", "u8_tok_1", static_properties=raw_str)
    ex3 = [c for c in fake_sess.calls if c["path"] == "/api/v1/user/exchange"][-1]
    assert ex3["body"]["static_properties"] == raw_str


def test_parse_wallet_to_cloud_quota_live_and_legacy_schemas():
    """Verify _parse_wallet_to_cloud_quota parses live GET /api/v1/user/wallet_info schema & legacy flat keys."""
    now = 1_760_000_000

    # 1) Active play_card_info (takes priority over trial_card_info) + free/paid seconds
    q_play = _parse_wallet_to_cloud_quota(
        {
            "play_card_info": {"expire_time_seconds": now + 5 * 86400 + 3 * 3600 + 45},
            "trial_card_info": {"expire_time_seconds": now + 2 * 86400},
            "free_time_info": {"left_time_seconds": 3659},  # floor(3659/60) = 60 min
            "pay_time_info": {"left_time_seconds": 1800},   # 30 min
        },
        now_ts=now,
    )
    assert q_play["checked"] is True
    assert q_play["has_pass"] is True
    assert q_play["pass_name"] == "畅玩卡"
    assert q_play["pass_days_left"] == 5
    assert q_play["pass_expire_text"] == "剩余5天3小时"
    assert q_play["free_minutes"] == 60
    assert q_play["paid_minutes"] == 30
    assert q_play["remaining_minutes"] == 90
    assert q_play["can_play"] is True
    assert q_play["exhausted"] is False

    # 2) Expired play_card_info + active trial_card_info (< 1 hour) + 0 playtime -> NOT exhausted
    q_trial = _parse_wallet_to_cloud_quota(
        {
            "play_card_info": {"expire_time_seconds": now - 10},
            "trial_card_info": {"expire_time_seconds": now + 1800},
            "free_time_info": {"left_time_seconds": 0},
            "pay_time_info": {"left_time_seconds": 0},
        },
        now_ts=now,
    )
    assert q_trial["checked"] is True
    assert q_trial["has_pass"] is True
    assert q_trial["pass_name"] == "体验卡"
    assert q_trial["pass_days_left"] == 0
    assert q_trial["pass_expire_text"] == "剩余不到1小时"
    assert q_trial["remaining_minutes"] == 0
    assert q_trial["can_play"] is True
    assert q_trial["exhausted"] is False

    # 3) Expired passes + free/paid time only (including < 60s anti-false-exhaustion clamp to 1 min)
    q_time = _parse_wallet_to_cloud_quota(
        {
            "play_card_info": {"expire_time_seconds": 0},
            "trial_card_info": {"expire_time_seconds": now - 60},
            "free_time_info": {"left_time_seconds": 45},
            "pay_time_info": {"left_time_seconds": 7200},
        },
        now_ts=now,
    )
    assert q_time["checked"] is True
    assert q_time["has_pass"] is False
    assert q_time["free_minutes"] == 1
    assert q_time["paid_minutes"] == 120
    assert q_time["remaining_minutes"] == 121
    assert q_time["can_play"] is True
    assert q_time["exhausted"] is False

    # 4) Expired passes + 0 free/paid seconds -> exhausted=True
    q_zero = _parse_wallet_to_cloud_quota(
        {
            "play_card_info": {"expire_time_seconds": now - 1},
            "trial_card_info": {"expire_time_seconds": 0},
            "free_time_info": {"left_time_seconds": 0},
            "pay_time_info": {"left_time_seconds": 0},
        },
        now_ts=now,
    )
    assert q_zero["checked"] is True
    assert q_zero["has_pass"] is False
    assert q_zero["remaining_minutes"] == 0
    assert q_zero["can_play"] is False
    assert q_zero["exhausted"] is True

    # 5) Proto3 zero-elided empty sub-objects -> exhausted=True
    q_proto_empty = _parse_wallet_to_cloud_quota(
        {
            "play_card_info": {},
            "trial_card_info": {},
            "free_time_info": {},
            "pay_time_info": {},
        },
        now_ts=now,
    )
    assert q_proto_empty["checked"] is True
    assert q_proto_empty["has_pass"] is False
    assert q_proto_empty["remaining_minutes"] == 0
    assert q_proto_empty["exhausted"] is True

    # 6) Legacy flat schema stays backward-compatible
    q_legacy = _parse_wallet_to_cloud_quota(
        {
            "play_card": {"active": True, "name": "畅玩卡", "remaining_days": 15},
            "free_minutes": 180,
            "pay_minutes": 60,
        },
        now_ts=now,
    )
    assert q_legacy["checked"] is True
    assert q_legacy["has_pass"] is True
    assert q_legacy["pass_days_left"] == 15
    assert q_legacy["remaining_minutes"] == 240
    assert q_legacy["exhausted"] is False


def test_authenticate_passes_grant_oauth_token_to_exchange_and_preserves_hg_token(tmp_path: Path):
    """Verify authenticate() exchanges grant['token'] while _fresh_oauth_code_for_game() keeps using account hg_token."""
    _write_test_snapshot(tmp_path, "acc_oauth")
    fake_sess = _MockHypergryphSession()
    client = HypergryphCloudHttpClient(account_tag="acc_oauth", sessions_dir=tmp_path, session=fake_sess)

    client.authenticate()
    # Account cookie token from /account/info/hg/check stays on self.hg_token
    assert client.hg_token == "hg_token_abc"
    # App-scoped oauth token from grantSilent is saved on self.oauth_token and sent to /api/v1/user/exchange
    assert client.oauth_token == "app_oauth_tok_1"
    exchange_call = [c for c in fake_sess.calls if c["path"] == "/api/v1/user/exchange"][-1]
    assert exchange_call["body"]["hg_token"] == "app_oauth_tok_1"
    assert exchange_call["body"]["hg_token"] != client.hg_token

    # Subsequent in-band _fresh_oauth_code_for_game() still calls grant_silent with account cookie self.hg_token
    fresh_code = client._fresh_oauth_code_for_game()
    assert fresh_code == "oauth_code_2"
    grant_calls = [c for c in fake_sess.calls if c["path"] == "/user/oauth2/v2/grant"]
    assert len(grant_calls) == 2
    assert grant_calls[0]["body"]["token"] == "hg_token_abc"
    assert grant_calls[1]["body"]["token"] == "hg_token_abc"

    # Fallback: if grant_silent omits data.token, authenticate() falls back cleanly to account hg_token
    class _NoGrantTokenSess(_MockHypergryphSession):
        def post(self, url: str, **kw: Any) -> _FakeHttpResponse:
            if urlsplit(url).path == "/user/oauth2/v2/grant":
                self.grant_counter += 1
                self.calls.append({"method": "POST", "url": url, "path": "/user/oauth2/v2/grant", "body": kw.get("json")})
                return _FakeHttpResponse({"status": 0, "data": {"code": f"oauth_code_{self.grant_counter}", "uid": "10086"}})
            return super().post(url, **kw)

    fallback_sess = _NoGrantTokenSess()
    client_fb = HypergryphCloudHttpClient(account_tag="acc_oauth", sessions_dir=tmp_path, session=fallback_sess)
    client_fb.authenticate()
    fb_exchange = [c for c in fallback_sess.calls if c["path"] == "/api/v1/user/exchange"][-1]
    assert fb_exchange["body"]["hg_token"] == "hg_token_abc"


def test_get_node_list_parses_utf8_lines_dedups_and_dispatch_prefers_recommended(tmp_path: Path):
    """Verify live Welink ping UTF-8 {"lines": [...]} parsing, dedup, default delay=30, recommended sort, and v1.0."""
    assert DEFAULT_GAME_VERSION == "v1.0"
    _write_test_snapshot(tmp_path, "acc_nodes")

    ping_payload = {
        "lines": [
            {"nodeId": "2001010", "nodeName": "华北", "ip": "1.1.1.1"},
            {"nodeId": "2001010", "nodeName": "华北重复", "delay": 99},
            {"nodeId": "2002020", "nodeName": "华东", "delay": 18},
            {"nodeId": "2003030", "nodeName": "华南", "delay": 0},
        ]
    }
    raw_utf8_bytes = json.dumps(ping_payload, ensure_ascii=False).encode("utf-8")

    class _IsoMisdetectedPingResponse:
        """Simulates requests.Response on .html where .content is UTF-8 but .json() would mis-decode as latin1."""

        status_code = 200
        content = raw_utf8_bytes

        def json(self) -> Any:
            return json.loads(self.content.decode("latin1"))

    class _NodesMockSession(_MockHypergryphSession):
        def get(self, url: str, **kw: Any) -> Any:
            parsed = urlsplit(url)
            if parsed.path.startswith("/ping/") and parsed.path.endswith(".html"):
                self.calls.append({"method": "GET", "url": url, "path": parsed.path})
                return _IsoMisdetectedPingResponse()
            return super().get(url, **kw)

        def request(self, method: str, url: str, **kw: Any) -> _FakeHttpResponse:
            parsed = urlsplit(url)
            if parsed.path == "/api/v1/game/node_list":
                data = kw.get("data")
                body_text = data.decode("utf-8") if isinstance(data, (bytes, bytearray)) else (data or "")
                body_json = json.loads(body_text) if body_text else None
                self.calls.append({"method": method, "url": url, "path": parsed.path, "body": body_json})
                return _FakeHttpResponse(
                    {
                        "code": 0,
                        "data": {
                            "node_list": [
                                {
                                    "node_id": "2002020",
                                    "node_name": "华东",
                                    "delay": 10,
                                    "normal_wait_time": 0,
                                    "recommended": False,
                                },
                                {
                                    "node_id": "2001010",
                                    "node_name": "华北",
                                    "delay": 35,
                                    "normal_wait_time": 20,
                                    "recommended": True,
                                },
                                {
                                    "node_id": "2003030",
                                    "node_name": "华南",
                                    "delay": 25,
                                    "normal_wait_time": 5,
                                    "recommended": True,
                                },
                            ]
                        },
                    }
                )
            return super().request(method, url, **kw)

    fake_sess = _NodesMockSession()
    fake_sess.poll_queue_count = 0
    client = HypergryphCloudHttpClient(account_tag="acc_nodes", sessions_dir=tmp_path, session=fake_sess)
    client.authenticate()

    nodes = client.get_node_list()
    assert len(nodes) == 3

    # Verify ping payload was decoded as UTF-8, parsed from "lines", deduplicated preserving first, and delay defaulted to 30
    node_list_call = [c for c in fake_sess.calls if c["path"] == "/api/v1/game/node_list"][-1]
    sent_candidates = node_list_call["body"]["node_list"]
    assert sent_candidates == [
        {"node_id": "2001010", "node_name": "华北", "delay": 30},
        {"node_id": "2002020", "node_name": "华东", "delay": 18},
        {"node_id": "2003030", "node_name": "华南", "delay": 30},
    ]

    # Verify dispatch_and_wait() prefers recommended=True (and among recommended, lower normal_wait_time) and version="v1.0"
    client.dispatch_and_wait(timeout=10.0, poll_interval=0.01)
    disp_call = [c for c in fake_sess.calls if c["path"] == "/api/v1/session/dispatch"][-1]
    assert disp_call["body"]["node"] == "2003030"
    assert disp_call["body"]["default_node_id"] == "2003030"
    assert disp_call["body"]["version"] == "v1.0"


def test_hypergryph_resolve_native_bitrate_env_and_clamping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _write_test_snapshot(tmp_path, "acc_br")
    client = HypergryphCloudHttpClient(account_tag="acc_br", sessions_dir=tmp_path, session=_MockHypergryphSession())
    monkeypatch.delenv("OKEF_NATIVE_BITRATE", raising=False)
    assert client._resolve_native_bitrate() == 6000
    assert client._resolve_native_bitrate(9000) == 9000
    monkeypatch.setenv("OKEF_NATIVE_BITRATE", "8000")
    assert client._resolve_native_bitrate() == 8000
    assert client._resolve_native_bitrate(5000) == 5000
    monkeypatch.setenv("OKEF_NATIVE_BITRATE", "100")
    assert client._resolve_native_bitrate() == 6000
    monkeypatch.setenv("OKEF_NATIVE_BITRATE", "80000")
    assert client._resolve_native_bitrate() == 6000
    monkeypatch.setenv("OKEF_NATIVE_BITRATE", "invalid")
    assert client._resolve_native_bitrate() == 6000


def test_native_stream_interaction_lifecycle_hooks_and_key_cleanup():
    sent: list[dict[str, Any]] = []
    drags: list[tuple] = []

    class _FakeCapture:
        width = 1920
        height = 1080

        def send_input(self, payload: dict[str, Any]) -> bool:
            sent.append(payload)
            return True

        def remote_drag(self, x1: int, y1: int, x2: int, y2: int, **kw: Any) -> bool:
            drags.append((x1, y1, x2, y2, kw))
            return True

    inter = NativeStreamInteraction(_FakeCapture())
    assert inter.should_capture() is True
    inter.on_run()
    assert inter.activated is True

    inter.send_key_down("w")
    inter.mouse_down(100, 200)
    inter.back()
    inter.swipe(10, 20, 300, 400, duration=0.1)
    assert len(drags) == 1
    assert any(p.get("op") == "key_press" and p.get("key") == "Escape" for p in sent)

    sent.clear()
    inter.on_destroy()
    assert any(p.get("op") == "key_up" and p.get("key") == "w" for p in sent)
    assert any(p.get("op") == "mouse_up" for p in sent)
    assert inter._pressed_keys == {}
    assert inter._mouse_button_down is False






