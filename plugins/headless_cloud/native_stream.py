"""Native Protocol Mode (browserless WeLink via cgm-webrtc sidecar) for OK-EF (ok-end-field).

Implements:
- RFC 7516 Compact JWE (ECDH-ES / P-256) decryption for Hypergryph ``vlink_tenant_data``
- Hypergryph ``X-Signature`` HMAC-SHA256 request signing
- ``HypergryphCloudHttpClient``: pure-HTTP auth exchange, wallet/quota check, node list,
  session dispatch/poll (with 21002 backoff & cancel), and in-band ``RequestLaunchInfo`` /
  ``RequestLogin`` / ``GetSafeArea`` GameData RPC handling
- ``CgmSidecarHttpClient``: authenticated HTTP/WebSocket client for CloudGameManager's
  Go ``cgm-webrtc`` sidecar
- ``NativeStreamCaptureMethod(_OkBaseCaptureMethod)``: drop-in replacement for
  ``HeadlessBrowserCaptureMethod`` (CGMF WS video + BGR24 HTTP fallback, JPEG/PNG preview,
  remote input forwarding, events WS listener, and sidecar session-health watchdog)
- ``NativeStreamInteraction``: drop-in replacement for ``EfBrowserInteraction``
- ``NativeCloudSessionManager``: task-session lifecycle facade matching
  ``HypergryphCloudManager``'s task execution contract
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import io
import json
import logging
import os
import re
import struct
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

from plugins.headless_cloud import (
    CloudLoginRequiredError,
    CloudPlaytimeExhaustedError,
    ServerMaintenanceError,
)
from plugins.headless_cloud.config_overlay import DEFAULT_CLOUD_URL
from plugins.headless_cloud.headless_browser import (
    CaptureBusyException,
    CaptureException,
    _OkBaseCaptureMethod,
    _resolve_max_capture_fps,
    sanitize_account_tag,
)
from plugins.headless_cloud.hypergryph_cloud import (
    CLOUD_NO_PLAYTIME_MESSAGE,
    _format_minutes_cn,
    default_cloud_quota,
)

logger = logging.getLogger("headless_cloud.native_stream")

# ── Hypergryph Cloud Endfield Protocol Constants (verified against prod web bundle v1.7.0) ──

HYPERGRYPH_WEB_API_BASE = "https://web-api.hypergryph.com"
HYPERGRYPH_AS_API_BASE = "https://as.hypergryph.com"
HYPERGRYPH_U8_API_BASE = "https://u8.hypergryph.com"
HYPERGRYPH_CLOUD_API_BASE = "https://cloud-game.hypergryph.com"
WELINK_PING_CONFIG_BASE = "https://paas-sdk-config.vlinkcloud.cn"
DEFAULT_WELINK_WS_URL = "wss://webrtc-signaling.vlinkcloud.cn/ws-proxy"
DEFAULT_WELINK_ISP_URL = "https://paas-sdk.vlinkcloud.cn"
DEFAULT_WELINK_SDK_VERSION = "5.17.6.261207134815-wlweb-release"

DEFAULT_SERVER_APP_CODE = "be6ybz1j0UpYIS8V"
DEFAULT_HG_APP_CODE = "dd7b852d5f1dd9da"
DEFAULT_U8_APP_CODE = "4df8f5a7c2ad711b497a"
DEFAULT_CLIENT_APP_VERSION = "1.7.0"
DEFAULT_GAME_VERSION = "v1.0"

# Hypergryph Account Web SDK (hg-account-web-sdk@3.6.4) device & U8 auth constants
DEFAULT_AS_DEVICE_MODEL = "Chrome"
DEFAULT_AS_DEVICE_TYPE = "7"
DEFAULT_AS_OS_VER = "Linux"
DEFAULT_AS_CAPTCHA_VERSION = "4.0"
DEFAULT_U8_CHANNEL_MASTER_ID = 1
DEFAULT_U8_PLATFORM = 7
AS_ERR_INVALID_TOKEN = 3
AS_ERR_NEED_DEVICE_VERIFY = 109
_HG_DEVICE_ID_KEY = "hg_sdk_device_id"
_HG_DEVICE_TOKEN_PREFIX = "hg_sdk_device_token"
_SNAPPY_MAX_UNCOMPRESSED_BYTES = 2 * 1024 * 1024

# Hypergryph cloud API error codes
ERR_CODE_TOKEN_EXPIRED = frozenset({12006, 12007, 12008, 12010})
ERR_CODE_MAINTENANCE = 12009
ERR_CODE_RATE_LIMIT = 12105
ERR_CODE_NEW_VERSION = 12107
ERR_CODE_DATA_PROCESSING = 21002
ERR_CODE_NODE_CROWDED = 21003
ERR_CODE_QUEUE_EXPIRED = 22003

# cgm-webrtc CGMF binary frame header:
# [4B magic "CGMF" (0x43474D46 BE or LE)][4B width LE][4B height LE][4B seq LE][4B format=1 (BGR24)][BGR24 bytes]
CGMF_HEADER_SIZE = 20
CGMF_MAGIC_BYTES_BE = b"CGMF"
CGMF_MAGIC_BYTES_LE = b"FMGC"
CGMF_FORMAT_BGR24 = 1

MIN_CLICK_HOLD_MS = 50
MIN_KEY_HOLD_MS = 50
SCROLL_TICK_DELTA_PX = 120
SCROLL_MAX_TICKS = 80


# ── Base64url, JWE (RFC 7516 / RFC 7518 ECDH-ES), & Hypergryph X-Signature ──


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    raw = segment.encode("ascii") if isinstance(segment, str) else bytes(segment)
    pad = (-len(raw)) % 4
    if pad:
        raw += b"=" * pad
    return base64.urlsafe_b64decode(raw)


def _concat_kdf_sha256(
    shared_secret: bytes,
    key_data_len_bits: int,
    alg_id: str,
    apu: bytes = b"",
    apv: bytes = b"",
) -> bytes:
    """RFC 7518 Section 4.6.2 Concat KDF (NIST SP 800-56A) with SHA-256."""
    alg_bytes = alg_id.encode("ascii")
    other_info = (
        struct.pack(">I", len(alg_bytes))
        + alg_bytes
        + struct.pack(">I", len(apu))
        + apu
        + struct.pack(">I", len(apv))
        + apv
        + struct.pack(">I", key_data_len_bits)
    )
    key_bytes = key_data_len_bits // 8
    reps = (key_bytes + 31) // 32
    derived = bytearray()
    for counter in range(1, reps + 1):
        h = hashlib.sha256()
        h.update(struct.pack(">I", counter))
        h.update(shared_secret)
        h.update(other_info)
        derived.extend(h.digest())
    return bytes(derived[:key_bytes])


def generate_ecdh_p256_keypair() -> tuple[Any, dict[str, str]]:
    """Generate an ephemeral P-256 ECDH private key and RFC 7517 public JWK dict."""
    from cryptography.hazmat.primitives.asymmetric import ec

    private_key = ec.generate_private_key(ec.SECP256R1())
    pub_nums = private_key.public_key().public_numbers()
    x_bytes = pub_nums.x.to_bytes(32, "big")
    y_bytes = pub_nums.y.to_bytes(32, "big")
    public_jwk = {
        "kty": "EC",
        "crv": "P-256",
        "x": _b64url_encode(x_bytes),
        "y": _b64url_encode(y_bytes),
    }
    return private_key, public_jwk


def _ec_public_key_from_jwk(jwk: dict[str, Any]) -> Any:
    from cryptography.hazmat.primitives.asymmetric import ec

    if not isinstance(jwk, dict) or jwk.get("kty") != "EC" or jwk.get("crv") != "P-256":
        raise ValueError(f"Unsupported EC JWK curve/type: {jwk!r}")
    x = int.from_bytes(_b64url_decode(str(jwk["x"])), "big")
    y = int.from_bytes(_b64url_decode(str(jwk["y"])), "big")
    return ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()


def _enc_key_bits(enc: str) -> int:
    mapping = {
        "A128GCM": 128,
        "A192GCM": 192,
        "A256GCM": 256,
        "A128CBC-HS256": 256,
        "A192CBC-HS384": 384,
        "A256CBC-HS512": 512,
    }
    if enc not in mapping:
        raise ValueError(f"Unsupported JWE enc algorithm: {enc!r}")
    return mapping[enc]


def encrypt_jwe_ecdh_es(
    plaintext: bytes,
    recipient_public_jwk: dict[str, Any],
    *,
    enc: str = "A256GCM",
) -> str:
    """Encrypt bytes into RFC 7516 Compact JWE using ECDH-ES (P-256)."""
    from cryptography.hazmat.primitives import padding as sym_padding
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key_bits = _enc_key_bits(enc)
    epk_priv, epk_pub_jwk = generate_ecdh_p256_keypair()
    recipient_pub = _ec_public_key_from_jwk(recipient_public_jwk)
    shared_secret = epk_priv.exchange(ec.ECDH(), recipient_pub)
    cek = _concat_kdf_sha256(shared_secret, key_bits, enc)

    header = {"alg": "ECDH-ES", "enc": enc, "epk": epk_pub_jwk}
    protected_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    aad = protected_b64.encode("ascii")

    if enc.endswith("GCM"):
        iv = os.urandom(12)
        ct_and_tag = AESGCM(cek).encrypt(iv, plaintext, aad)
        ciphertext, tag = ct_and_tag[:-16], ct_and_tag[-16:]
    else:
        iv = os.urandom(16)
        half = len(cek) // 2
        mac_key, enc_key = cek[:half], cek[half:]
        padder = sym_padding.PKCS7(128).padder()
        padded = padder.update(plaintext) + padder.finalize()
        encryptor = Cipher(algorithms.AES(enc_key), modes.CBC(iv)).encryptor()
        ciphertext = encryptor.update(padded) + encryptor.finalize()
        al = struct.pack(">Q", len(aad) * 8)
        hash_mod = {"A128CBC-HS256": hashlib.sha256, "A192CBC-HS384": hashlib.sha384, "A256CBC-HS512": hashlib.sha512}[enc]
        mac = hmac.new(mac_key, aad + iv + ciphertext + al, hash_mod).digest()
        tag = mac[:half]

    return ".".join(
        [
            protected_b64,
            "",
            _b64url_encode(iv),
            _b64url_encode(ciphertext),
            _b64url_encode(tag),
        ]
    )


def decrypt_jwe_ecdh_es(compact_jwe: str, private_key: Any) -> bytes:
    """Decrypt RFC 7516 Compact JWE (alg='ECDH-ES', P-256) using ``private_key``."""
    from cryptography.hazmat.primitives import padding as sym_padding
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    parts = str(compact_jwe or "").strip().split(".")
    if len(parts) != 5:
        raise ValueError(f"Invalid Compact JWE format (expected 5 parts, got {len(parts)})")
    protected_b64, encrypted_key_b64, iv_b64, ciphertext_b64, tag_b64 = parts
    if encrypted_key_b64:
        raise ValueError("ECDH-ES direct key agreement requires empty JWE Encrypted Key")

    header = json.loads(_b64url_decode(protected_b64).decode("utf-8"))
    alg = str(header.get("alg") or "")
    enc = str(header.get("enc") or "")
    if alg != "ECDH-ES":
        raise ValueError(f"Unsupported JWE alg: {alg!r} (expected 'ECDH-ES')")
    key_bits = _enc_key_bits(enc)

    epk_jwk = header.get("epk")
    peer_pub = _ec_public_key_from_jwk(epk_jwk)
    shared_secret = private_key.exchange(ec.ECDH(), peer_pub)

    apu = _b64url_decode(header["apu"]) if header.get("apu") else b""
    apv = _b64url_decode(header["apv"]) if header.get("apv") else b""
    cek = _concat_kdf_sha256(shared_secret, key_bits, enc, apu=apu, apv=apv)

    aad = protected_b64.encode("ascii")
    iv = _b64url_decode(iv_b64)
    ciphertext = _b64url_decode(ciphertext_b64)
    tag = _b64url_decode(tag_b64)

    if enc.endswith("GCM"):
        if len(iv) != 12:
            raise ValueError(f"Invalid AES-GCM IV length: {len(iv)} (expected 12)")
        if len(tag) != 16:
            raise ValueError(f"Invalid AES-GCM tag length: {len(tag)} (expected 16)")
        return AESGCM(cek).decrypt(iv, ciphertext + tag, aad)

    if len(iv) != 16:
        raise ValueError(f"Invalid AES-CBC IV length: {len(iv)} (expected 16)")
    half = len(cek) // 2
    mac_key, enc_key = cek[:half], cek[half:]
    al = struct.pack(">Q", len(aad) * 8)
    hash_mod = {"A128CBC-HS256": hashlib.sha256, "A192CBC-HS384": hashlib.sha384, "A256CBC-HS512": hashlib.sha512}[enc]
    expected_tag = hmac.new(mac_key, aad + iv + ciphertext + al, hash_mod).digest()[:half]
    if not hmac.compare_digest(tag, expected_tag):
        raise ValueError("JWE AES-CBC-HMAC authentication tag mismatch")
    decryptor = Cipher(algorithms.AES(enc_key), modes.CBC(iv)).decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    unpadder = sym_padding.PKCS7(128).unpadder()
    return unpadder.update(padded) + unpadder.finalize()


def serialize_hypergryph_body(body: Any) -> str:
    """Serialize request body identically to Hypergryph cloud web JS (compact JSON)."""
    if body is None:
        return ""
    if isinstance(body, str):
        return body
    if isinstance(body, (bytes, bytearray)):
        return body.decode("utf-8")
    return json.dumps(body, separators=(",", ":"), ensure_ascii=False)


def compute_hypergryph_signature(
    method: str,
    url_or_path: str,
    timestamp: str | int,
    authorization: str = "",
    body: Any = None,
) -> str:
    """Compute Hypergryph Cloud ``X-Signature`` header.

    Exact formula verified from prod ``endfield.hypergryph.com/cloud`` bundle:
    ``HMAC-SHA256(key=Authorization, msg="METHOD\\npath\\nsortedQuery\\ntimestamp\\nsha256(body)")``
    """
    parsed = urlsplit(url_or_path if "://" in str(url_or_path) else f"https://cloud-game.local/{str(url_or_path).lstrip('/')}")
    pathname = parsed.path or "/"
    query_pairs = parse_qsl(parsed.query, keep_blank_values=True)
    query_pairs.sort(key=lambda kv: (kv[0], kv[1]))
    sorted_query = urlencode(query_pairs, doseq=False)

    body_str = serialize_hypergryph_body(body)
    body_sha256 = hashlib.sha256(body_str.encode("utf-8")).hexdigest()
    canonical = "\n".join(
        [
            str(method or "GET").upper(),
            pathname,
            sorted_query,
            str(timestamp),
            body_sha256,
        ]
    )
    return hmac.new(
        str(authorization or "").encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


# ── CGMF Binary Video Frame Parser ──


def parse_cgmf_frame(message: bytes | bytearray | memoryview) -> tuple[Any | None, int, int, int]:
    """Parse a ``CGMF`` binary video frame from ``WS /api/sessions/{id}/video``.

    Header layout (20 bytes):
      [0:4]   magic ("CGMF" BE or "FMGC" LE)
      [4:8]   width (uint32 LE)
      [8:12]  height (uint32 LE)
      [12:16] seq (uint32 LE)
      [16:20] format (uint32 LE, 1 = BGR24)
      [20:]   pixel payload (width * height * 3 bytes for BGR24)
    Returns ``(bgr_ndarray, width, height, seq)``.
    """
    raw = memoryview(message)
    if len(raw) < CGMF_HEADER_SIZE:
        raise ValueError(f"CGMF packet too short: {len(raw)} bytes")
    magic = bytes(raw[:4])
    if magic not in (CGMF_MAGIC_BYTES_BE, CGMF_MAGIC_BYTES_LE):
        raise ValueError(f"Invalid CGMF magic: {magic!r}")
    width, height, seq, fmt = struct.unpack("<IIII", raw[4:20])
    if fmt != CGMF_FORMAT_BGR24:
        raise ValueError(f"Unsupported CGMF pixel format: {fmt}")
    expected_len = int(width) * int(height) * 3
    if width <= 0 or height <= 0 or len(raw) - CGMF_HEADER_SIZE < expected_len:
        raise ValueError(
            f"Invalid CGMF frame payload: {width}x{height} needs {expected_len}B, got {len(raw) - CGMF_HEADER_SIZE}B"
        )
    import numpy as np

    frame = np.frombuffer(raw[CGMF_HEADER_SIZE : CGMF_HEADER_SIZE + expected_len], dtype=np.uint8).reshape(
        (int(height), int(width), 3)
    ).copy()
    return frame, int(width), int(height), int(seq)


# ── Sidecar Health Probe & HTTP/WS Client ──


def _is_loopback_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").strip().lower()
    return host in ("127.0.0.1", "localhost", "::1")


def probe_native_sidecar(
    sidecar_url: str,
    token: str = "",
    *,
    timeout: float = 2.0,
) -> dict[str, Any] | None:
    """Check ``GET /health`` on ``cgm-webrtc`` sidecar; return payload dict if healthy + welink supported."""
    base = str(sidecar_url or "").strip().rstrip("/")
    if not base:
        return None
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        sess = requests.Session()
        if _is_loopback_url(base):
            sess.trust_env = False
        try:
            resp = sess.get(f"{base}/health", headers=headers, timeout=max(0.2, float(timeout)))
        finally:
            sess.close()
        if resp.status_code != 200:
            return None
        data = resp.json()
        if not isinstance(data, dict) or data.get("status") != "ok":
            return None
        protocols = data.get("protocols")
        if isinstance(protocols, list) and protocols and "welink" not in [str(p).lower() for p in protocols]:
            return None
        return data
    except Exception as err:
        logger.debug("probe_native_sidecar(%s) failed: %s", base, err)
        return None


class CgmSidecarHttpClient:
    """Authenticated HTTP/WS client for CloudGameManager's ``cgm-webrtc`` sidecar."""

    def __init__(self, base_url: str, token: str = "", *, timeout: float = 10.0):
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.token = str(token or "").strip()
        self.timeout = max(1.0, float(timeout))
        self._session = requests.Session()
        if _is_loopback_url(self.base_url):
            self._session.trust_env = False

    def close(self) -> None:
        try:
            self._session.close()
        except Exception:
            pass

    def _headers(self, *, json_body: bool = False) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if json_body:
            headers["Content-Type"] = "application/json"
        return headers

    def ws_url(self, path: str) -> str:
        parsed = urlsplit(self.base_url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        clean_path = "/" + str(path or "").lstrip("/")
        query_items = list(parse_qsl(parsed.query, keep_blank_values=True))
        if self.token:
            query_items.append(("token", self.token))
        return urlunsplit((scheme, parsed.netloc, clean_path, urlencode(query_items), ""))

    def health(self, *, timeout: float = 2.0) -> dict[str, Any]:
        resp = self._session.get(
            f"{self.base_url}/health",
            headers=self._headers(),
            timeout=max(0.2, float(timeout)),
        )
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else {}

    def create_session(self, payload: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        resp = self._session.post(
            f"{self.base_url}/api/sessions",
            json=payload,
            headers=self._headers(json_body=True),
            timeout=timeout or self.timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict) or not data.get("session_id"):
            raise RuntimeError(f"Invalid /api/sessions response: {data!r}")
        return data

    def get_status(self, session_id: str, *, timeout: float = 3.0) -> dict[str, Any]:
        resp = self._session.get(
            f"{self.base_url}/api/sessions/{session_id}/status",
            headers=self._headers(),
            timeout=max(0.5, float(timeout)),
        )
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else {}

    def get_frame_bgr(
        self,
        session_id: str,
        *,
        wait_seq: int = 0,
        timeout_ms: int = 2000,
    ) -> tuple[Any | None, int, int, int, str]:
        req_timeout = max(2.0, (int(timeout_ms) / 1000.0) + 1.5)
        resp = self._session.get(
            f"{self.base_url}/api/sessions/{session_id}/frame.bgr",
            params={"wait_seq": int(wait_seq), "timeout_ms": int(timeout_ms)},
            headers=self._headers(),
            timeout=req_timeout,
        )
        if resp.status_code == 204 or not resp.content:
            return None, 0, 0, int(wait_seq), ""
        resp.raise_for_status()
        width = int(resp.headers.get("X-Frame-Width") or 0)
        height = int(resp.headers.get("X-Frame-Height") or 0)
        seq = int(resp.headers.get("X-Frame-Seq") or 0)
        color_space = str(resp.headers.get("X-Frame-ColorSpace") or "")
        expected = width * height * 3
        if width <= 0 or height <= 0 or len(resp.content) < expected:
            return None, width, height, seq, color_space
        import numpy as np

        frame = np.frombuffer(resp.content[:expected], dtype=np.uint8).reshape((height, width, 3)).copy()
        return frame, width, height, seq, color_space

    def get_frame_jpeg(
        self,
        session_id: str,
        *,
        quality: int = 75,
        width: int | None = 1280,
        timeout: float = 5.0,
    ) -> bytes | None:
        params: dict[str, Any] = {"quality": max(10, min(95, int(quality)))}
        if width is not None and int(width) > 0:
            params["width"] = int(width)
        resp = self._session.get(
            f"{self.base_url}/api/sessions/{session_id}/frame.jpg",
            params=params,
            headers=self._headers(),
            timeout=max(1.0, float(timeout)),
        )
        if resp.status_code == 204 or not resp.content:
            return None
        resp.raise_for_status()
        return bytes(resp.content)

    def send_input(self, session_id: str, payload: dict[str, Any], *, timeout: float = 5.0) -> bool:
        resp = self._session.post(
            f"{self.base_url}/api/sessions/{session_id}/input",
            json=payload,
            headers=self._headers(json_body=True),
            timeout=max(0.5, float(timeout)),
        )
        resp.raise_for_status()
        return True

    def send_game_data(
        self,
        session_id: str,
        key: str,
        payload: str | dict[str, Any],
        *,
        timeout: float = 5.0,
    ) -> bool:
        payload_str = payload if isinstance(payload, str) else json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        body: dict[str, Any] = {"payload": payload_str}
        if key:
            body["key"] = str(key)
        resp = self._session.post(
            f"{self.base_url}/api/sessions/{session_id}/game_data",
            json=body,
            headers=self._headers(json_body=True),
            timeout=max(0.5, float(timeout)),
        )
        resp.raise_for_status()
        return True

    def delete_session(self, session_id: str, *, timeout: float = 5.0) -> bool:
        resp = self._session.delete(
            f"{self.base_url}/api/sessions/{session_id}",
            headers=self._headers(),
            timeout=max(0.5, float(timeout)),
        )
        return resp.status_code in (200, 202, 204, 404)


# ── Pure-HTTP Hypergryph Cloud Control Plane Client ──


def _parse_wallet_to_cloud_quota(wallet: dict[str, Any], *, now_ts: float | None = None) -> dict[str, Any]:
    """Convert Hypergryph ``GET /api/v1/user/wallet_info`` payload into unified ``cloud_quota`` schema."""
    quota = default_cloud_quota(supported=True)
    if not isinstance(wallet, dict):
        return quota

    def _int_or_none(val: Any) -> int | None:
        if val is None or isinstance(val, bool):
            return None
        try:
            n = int(round(float(val)))
            return max(0, n)
        except (TypeError, ValueError):
            return None

    def _seconds_to_minutes(sec: int | None) -> int | None:
        if sec is None:
            return None
        if sec <= 0:
            return 0
        # Match live web UI's Math.floor(sec / 60) for >= 60s, while keeping 1 min
        # for 0 < sec < 60 so remaining_minutes == 0 never falsely flags exhaustion.
        return max(1, sec // 60)

    # Support live nested wallet_info schema (free_time_info/pay_time_info/play_card_info/trial_card_info)
    # as well as legacy flat fields (free_minutes/pay_minutes/play_card/trial_play_card).
    free_min = _int_or_none(
        wallet.get("free_minutes")
        if wallet.get("free_minutes") is not None
        else wallet.get("freeMinutes")
    )
    paid_min = _int_or_none(
        wallet.get("pay_minutes")
        if wallet.get("pay_minutes") is not None
        else (
            wallet.get("paid_minutes")
            if wallet.get("paid_minutes") is not None
            else wallet.get("payMinutes")
        )
    )
    if free_min is None:
        free_info = (
            wallet.get("free_time_info")
            if isinstance(wallet.get("free_time_info"), dict)
            else wallet.get("freeTimeInfo")
        )
        if isinstance(free_info, dict):
            raw_sec = (
                free_info.get("left_time_seconds")
                if free_info.get("left_time_seconds") is not None
                else free_info.get("leftTimeSeconds")
            )
            if raw_sec is not None:
                free_min = _seconds_to_minutes(_int_or_none(raw_sec))
            elif not free_info:
                free_min = 0
    if paid_min is None:
        pay_info = (
            wallet.get("pay_time_info")
            if isinstance(wallet.get("pay_time_info"), dict)
            else wallet.get("payTimeInfo")
        )
        if isinstance(pay_info, dict):
            raw_sec = (
                pay_info.get("left_time_seconds")
                if pay_info.get("left_time_seconds") is not None
                else pay_info.get("leftTimeSeconds")
            )
            if raw_sec is not None:
                paid_min = _seconds_to_minutes(_int_or_none(raw_sec))
            elif not pay_info:
                paid_min = 0

    if free_min is None and wallet.get("free_seconds") is not None:
        sec = _int_or_none(wallet.get("free_seconds"))
        free_min = 0 if sec == 0 else ((sec + 59) // 60 if sec is not None else None)
    if paid_min is None and wallet.get("pay_seconds") is not None:
        sec = _int_or_none(wallet.get("pay_seconds"))
        paid_min = 0 if sec == 0 else ((sec + 59) // 60 if sec is not None else None)

    pay_tokens = _int_or_none(wallet.get("pay_tokens") if wallet.get("pay_tokens") is not None else wallet.get("tokens"))
    if paid_min is None and pay_tokens is not None:
        # Official billing rule: 10 协议点 / 分钟
        paid_min = pay_tokens // 10

    has_pass: bool | None = None
    pass_name = ""
    pass_days_left: int | None = None
    pass_expire_text = ""

    now_sec = int(time.time() if now_ts is None else now_ts)
    saw_live_card_info = False
    for card_key, label in (
        ("play_card_info", "畅玩卡"),
        ("playCardInfo", "畅玩卡"),
        ("trial_card_info", "体验卡"),
        ("trialCardInfo", "体验卡"),
    ):
        card = wallet.get(card_key)
        if not isinstance(card, dict):
            continue
        saw_live_card_info = True
        exp_raw = (
            card.get("expire_time_seconds")
            if card.get("expire_time_seconds") is not None
            else card.get("expireTimeSeconds")
        )
        exp_ts = _int_or_none(exp_raw)
        rem_sec = max(exp_ts - now_sec, 0) if (exp_ts is not None and exp_ts > 0) else 0
        if rem_sec > 0:
            has_pass = True
            pass_name = str(card.get("name") or label)
            days = rem_sec // 86400
            hours = (rem_sec % 86400) // 3600
            pass_days_left = days
            if days > 0 and hours > 0:
                pass_expire_text = f"剩余{days}天{hours}小时"
            elif days > 0:
                pass_expire_text = f"剩余{days}天"
            elif hours > 0:
                pass_expire_text = f"剩余{hours}小时"
            else:
                pass_expire_text = "剩余不到1小时"
            break

    if has_pass is None:
        for card_key, label in (
            ("play_card", "畅玩卡"),
            ("playCard", "畅玩卡"),
            ("trial_play_card", "体验卡"),
            ("trialPlayCard", "体验卡"),
        ):
            card = wallet.get(card_key)
            if isinstance(card, dict):
                active = bool(card.get("active") or card.get("valid") or card.get("is_active") or card.get("status") == 1)
                rem_days = _int_or_none(card.get("remaining_days") if card.get("remaining_days") is not None else card.get("days_left"))
                rem_sec = _int_or_none(card.get("remaining_seconds"))
                if rem_days is None and rem_sec is not None and rem_sec > 0:
                    rem_days = max(1, (rem_sec + 86399) // 86400)
                    active = True
                elif rem_days is not None and rem_days > 0:
                    active = True
                if active:
                    has_pass = True
                    pass_name = str(card.get("name") or label)
                    pass_days_left = rem_days
                    pass_expire_text = f"剩余{rem_days}天" if rem_days is not None else "生效中"
                    break
            elif isinstance(card, bool) and card:
                has_pass = True
                pass_name = label
                pass_expire_text = "生效中"
                break

    if has_pass is None:
        if isinstance(wallet.get("has_pass"), bool):
            has_pass = wallet["has_pass"]
            if has_pass:
                pass_name = str(wallet.get("pass_name") or "畅玩卡")
        elif saw_live_card_info or free_min is not None or paid_min is not None:
            has_pass = False

    remaining_min: int | None = None
    if free_min is not None or paid_min is not None:
        remaining_min = (free_min or 0) + (paid_min or 0)
    elif wallet.get("remaining_minutes") is not None:
        remaining_min = _int_or_none(wallet.get("remaining_minutes"))

    checked = has_pass is not None or remaining_min is not None
    if not checked:
        return quota

    can_play = bool(has_pass) or (remaining_min is not None and remaining_min > 0)
    exhausted = (has_pass is not True) and (remaining_min == 0)

    parts: list[str] = []
    if has_pass:
        parts.append(f"{pass_name or '畅玩卡'}({pass_expire_text or '生效中'})")
    else:
        parts.append("未开通畅玩卡")
    if free_min is not None:
        parts.append(f"免费时长 {_format_minutes_cn(free_min)}")
    if paid_min is not None:
        parts.append(f"付费时长 {_format_minutes_cn(paid_min)}")
    if remaining_min is not None and free_min is None and paid_min is None:
        parts.append(f"剩余时长 {_format_minutes_cn(remaining_min)}")

    quota.update(
        {
            "checked": True,
            "has_pass": has_pass,
            "pass_name": pass_name,
            "pass_days_left": pass_days_left,
            "pass_expire_text": pass_expire_text,
            "remaining_minutes": remaining_min,
            "free_minutes": free_min,
            "paid_minutes": paid_min,
            "remaining_text": _format_minutes_cn(remaining_min) if remaining_min is not None else "",
            "can_play": can_play,
            "exhausted": exhausted,
            "raw_summary": " | ".join(parts),
        }
    )
    return quota


def _parse_major_version(ver: Any) -> int:
    text = str(ver or "").strip()
    if not text:
        return 0
    head = text.split(".", 1)[0].strip()
    try:
        return int(head)
    except (TypeError, ValueError):
        return 0


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        try:
            return int(float(val))
        except (TypeError, ValueError):
            return default


def _normalize_welink_gs_ip(raw_gs_ip: Any) -> tuple[str, bool]:
    """Normalize WeLink ``gsIp`` (plain IP string or multi-ISP JSON array) for ``cgm-webrtc``.

    Returns ``(gs_ip_str, is_multi_isp)``. When ``gsIp`` is a multi-ISP list
    (``[{"type": "...", "lineIp": "..."}]``), it is kept as a valid JSON array string so
    ``cgm-webrtc`` can resolve the optimal line via ``POST {isp_url}/sdk_api/web/getIsp``
    with fallback to the first ``lineIp``.
    """
    if isinstance(raw_gs_ip, list):
        if raw_gs_ip:
            return json.dumps(raw_gs_ip, separators=(",", ":"), ensure_ascii=False), True
        return "", False
    text = str(raw_gs_ip or "").strip()
    if not text:
        return "", False
    if text.startswith("[") or '"lineIp"' in text or '"type"' in text:
        try:
            loaded = json.loads(text)
            if isinstance(loaded, list) and loaded:
                return json.dumps(loaded, separators=(",", ":"), ensure_ascii=False), True
        except Exception:
            pass
    return text, False


def build_welink_client_sdp_info(
    *,
    width: int = 1920,
    height: int = 1080,
    codec_type: int = 18,
    sdk_version: str = DEFAULT_WELINK_SDK_VERSION,
    user_id: str = "",
    gsm_token: str = "",
    player_id: str = "",
    player_role: str = "",
) -> dict[str, Any]:
    """Build live WelinkCloudGame 5.17.x client ``sdpInfo`` JSON matching ``endfield.hypergryph.com/cloud``."""
    return {
        "local": {
            "v": str(sdk_version or DEFAULT_WELINK_SDK_VERSION),
            "os": "Windows",
            "t": "h5",
            "dpi": 0,
            "decode": int(codec_type) if int(codec_type or 0) > 0 else 18,
            "sample_rate": 48000,
            "channel": 2,
            "audio_format": "opus",
            "screen_width": int(width) if int(width or 0) > 0 else 1920,
            "screen_height": int(height) if int(height or 0) > 0 else 1080,
        },
        "user": {
            "u": str(user_id or ""),
            "t": str(gsm_token or ""),
            "p": str(player_id or ""),
            "r": str(player_role or ""),
        },
        "function": {
            "tr_file_pb": 0,
            "tr_json_pb": 0,
            "input_ver": [1, 2, 3],
            "support_cmd_v2": True,
        },
        "net": {
            "t": "connected",
        },
    }


def _extract_welink_config_from_sdk_msg(
    sdk_msg: Any,
    *,
    tenant_info: dict[str, Any] | None = None,
    resolution: tuple[int, int] = (1920, 1080),
) -> dict[str, Any]:
    """Parse Hypergryph ``sdk_msg`` (schedule JSON or dict) into ``cgm-webrtc`` ``welink`` payload."""
    parsed: dict[str, Any]
    if isinstance(sdk_msg, str):
        text = sdk_msg.strip()
        if not text:
            raise RuntimeError("Hypergryph session returned empty sdk_msg")
        parsed = json.loads(text)
    elif isinstance(sdk_msg, dict):
        parsed = dict(sdk_msg)
    else:
        raise RuntimeError(f"Unsupported sdk_msg type: {type(sdk_msg).__name__}")

    def _maybe_unwrap_dict(val: Any) -> dict[str, Any] | None:
        if isinstance(val, dict):
            return val
        if isinstance(val, str) and val.strip().startswith("{"):
            try:
                loaded = json.loads(val)
                if isinstance(loaded, dict):
                    return loaded
            except Exception:
                return None
        return None

    # Schedule payload may be nested under ``schedule``, ``dispatchResult.dispatchMsg``,
    # ``dispatchMsg``, or flat at top level.
    nested = _maybe_unwrap_dict(parsed.get("schedule"))
    if nested is None:
        disp_res = _maybe_unwrap_dict(parsed.get("dispatchResult"))
        if disp_res is not None:
            nested = _maybe_unwrap_dict(disp_res.get("dispatchMsg")) or disp_res
    if nested is None:
        nested = _maybe_unwrap_dict(parsed.get("dispatchMsg"))
    src = nested if isinstance(nested, dict) else parsed

    def _pick(*keys: str) -> Any:
        for container in (src, parsed):
            for k in keys:
                if k in container and container[k] is not None and container[k] != "":
                    return container[k]
        return None

    gs_ip, is_multi_isp = _normalize_welink_gs_ip(_pick("gsIp", "gs_ip"))
    raw_webrtc_port = _safe_int(_pick("webRtcPort", "webrtc_port", "webrtcPort"), 0)
    gs_ver = str(_pick("gsVer", "gs_ver") or "").strip()
    gs_port = _safe_int(_pick("gsPort", "gs_port"), 0)
    effective_port = (
        gs_port if (_parse_major_version(gs_ver) >= 5 and gs_port > 0) else (raw_webrtc_port or gs_port)
    )

    gs_url = str(_pick("gsUrl", "gs_url") or "").strip()
    if "[" in gs_url or '"' in gs_url:
        gs_url = ""
    if not gs_url and not is_multi_isp and gs_ip and effective_port > 0:
        gs_url = f"ws://{gs_ip}:{effective_port}"

    signal_domain = str(_pick("signalDomain", "signal_domain") or "").strip()
    ws_url = str(_pick("wsUrl", "ws_url") or "").strip()
    if not ws_url:
        if signal_domain:
            ws_url = signal_domain.rstrip("/")
            if not ws_url.endswith("/ws-proxy"):
                ws_url = f"{ws_url}/ws-proxy"
        else:
            ws_url = DEFAULT_WELINK_WS_URL

    t_info = tenant_info or {}
    isp_url = str(
        _pick("ispUrl", "IspUrl", "isp_url")
        or t_info.get("host_url")
        or DEFAULT_WELINK_ISP_URL
    ).strip()
    tenant_key = str(_pick("tenantKey", "tenant_key") or t_info.get("tenant_key") or "").strip()
    is_old_gs = bool(_pick("isOldGS", "is_old_gs") or False)

    packed_data = _pick("packedData", "packed_data")
    if isinstance(packed_data, (dict, list)):
        packed_data = json.dumps(packed_data, separators=(",", ":"), ensure_ascii=False)
    packed_data_str = str(packed_data or "")

    user_id = str(_pick("userId", "user_id") or "").strip()
    gsm_token = str(_pick("gsmToken", "gsm_token") or "").strip()
    player_id = str(_pick("playerId", "player_id") or "").strip()
    raw_player_role = _pick("playerRole", "player_role")
    player_role = "" if raw_player_role is None else str(raw_player_role).strip()
    codec_type = _safe_int(_pick("codecType", "codec_type"), 18) or 18
    sdk_version = str(_pick("sdkVersion", "sdk_version") or DEFAULT_WELINK_SDK_VERSION).strip()

    sdp_info = _pick("sdpInfo", "sdp_info")
    if isinstance(sdp_info, str):
        try:
            loaded_sdp = json.loads(sdp_info)
            sdp_info = loaded_sdp if isinstance(loaded_sdp, dict) else {}
        except Exception:
            sdp_info = {}
    if not isinstance(sdp_info, dict) or not sdp_info:
        w, h = int(resolution[0]), int(resolution[1])
        sdp_info = build_welink_client_sdp_info(
            width=w,
            height=h,
            codec_type=codec_type,
            sdk_version=sdk_version,
            user_id=user_id,
            gsm_token=gsm_token,
            player_id=player_id,
            player_role=player_role,
        )

    auth = str(_pick("auth") or "").strip()
    verify = str(_pick("verify") or "").strip()

    result: dict[str, Any] = {
        "ws_url": ws_url,
        "gs_url": gs_url,
        "gs_ip": gs_ip,
        "webrtc_port": effective_port,
        "gs_ver": gs_ver,
        "gs_port": gs_port,
        "isp_url": isp_url,
        "tenant_key": tenant_key,
        "is_old_gs": is_old_gs,
        "packed_data": packed_data_str,
        "sdp_info": sdp_info,
        "user_id": user_id,
        "gsm_token": gsm_token,
        "player_id": player_id,
        "player_role": player_role,
        "codec_type": codec_type,
        "sdk_version": sdk_version,
        "auth": auth,
        "verify": verify,
    }
    if signal_domain:
        result["signal_domain"] = signal_domain
    return result


extract_welink_dispatch = _extract_welink_config_from_sdk_msg


def _has_welink_endpoint(cfg: dict[str, Any] | None) -> bool:
    """Return True when a parsed WeLink config has a routable ``gs_url`` or ``gs_ip``+``webrtc_port``."""
    if not isinstance(cfg, dict):
        return False
    if str(cfg.get("gs_url") or "").strip():
        return True
    gs_ip = str(cfg.get("gs_ip") or "").strip()
    port = _safe_int(cfg.get("webrtc_port") or cfg.get("gs_port"), 0)
    return bool(gs_ip and port > 0)


def _summarize_sdk_msg_shape(sdk_msg: Any) -> str:
    """Return a redacted structural summary of ``sdk_msg`` (key names only, never secrets)."""
    if sdk_msg is None:
        return "None"
    parsed: Any = sdk_msg
    if isinstance(sdk_msg, str):
        text = sdk_msg.strip()
        if not text:
            return "empty-str"
        try:
            parsed = json.loads(text)
        except Exception:
            return f"str(len={len(text)})"
    if isinstance(parsed, dict):
        keys = sorted(str(k) for k in parsed.keys())
        nested_info = ""
        for nest_key in ("schedule", "dispatchResult", "dispatchMsg"):
            val = parsed.get(nest_key)
            if isinstance(val, str) and val.strip().startswith("{"):
                try:
                    val = json.loads(val)
                except Exception:
                    val = None
            if isinstance(val, dict):
                nested_info += f", {nest_key}.keys={sorted(str(k) for k in val.keys())[:12]}"
        return f"dict(keys={keys[:16]}{nested_info})"
    return f"{type(parsed).__name__}"


# ── Chromium Local Storage LevelDB Read-Only Fallback Scanner ──

_LEVELDB_TABLE_MAGIC = b"\x57\xfb\x80\x8b\x24\x75\x47\xdb"
_HG_TOKEN_VALUE_RE = re.compile(r"^[A-Za-z0-9._:+/=-]{8,256}$")
_ASCII_DEVICE_ID_RE = re.compile(
    rb"hg_sdk_device_id[\x00-\x1f]{1,12}([0-9a-fA-F-]{16,64})"
)
_ASCII_DEVICE_TOKEN_RE = re.compile(
    rb"(hg_sdk_device_token(?::[A-Za-z0-9_-]{1,64}:[A-Za-z0-9_-]{4,64})?)"
    rb"[\x00-\x1f]{1,12}"
    rb"([A-Za-z0-9._:+/=-]{16,256})"
)
_UTF16_MARKER_DEVICE_ID_RE = re.compile(
    rb"hg_sdk_device_id.{1,12}?\x00((?:[0-9a-fA-F-]\x00){16,64})",
    re.DOTALL,
)
_UTF16_MARKER_DEVICE_TOKEN_RE = re.compile(
    rb"(hg_sdk_device_token(?::[A-Za-z0-9_-]{1,64}:[A-Za-z0-9_-]{4,64})?)"
    rb".{1,12}?\x00((?:[A-Za-z0-9._:+/=-]\x00){16,256})",
    re.DOTALL,
)
_UTF16_FULL_DEVICE_ID_RE = re.compile(
    rb"h\x00g\x00_\x00s\x00d\x00k\x00_\x00d\x00e\x00v\x00i\x00c\x00e\x00_\x00i\x00d\x00"
    rb".{0,16}?((?:[0-9a-fA-F-]\x00){16,64})",
    re.DOTALL,
)


def _snappy_decompress(src: bytes, *, max_len: int = _SNAPPY_MAX_UNCOMPRESSED_BYTES) -> bytes | None:
    """Minimal stdlib Snappy block decompressor for reading Chromium LevelDB ``.ldb`` data blocks."""
    n = len(src)
    if n == 0:
        return None
    pos = 0
    uncompressed_len = 0
    shift = 0
    while pos < n and shift < 35:
        b = src[pos]
        pos += 1
        uncompressed_len |= (b & 0x7F) << shift
        if not (b & 0x80):
            break
        shift += 7
    else:
        return None
    if uncompressed_len <= 0 or uncompressed_len > max_len:
        return None

    out = bytearray()
    while pos < n and len(out) < uncompressed_len:
        tag = src[pos]
        pos += 1
        tag_type = tag & 0x03
        if tag_type == 0:
            lit_len = (tag >> 2) + 1
            if lit_len > 60:
                extra = lit_len - 60
                if pos + extra > n:
                    return None
                lit_len = int.from_bytes(src[pos : pos + extra], "little") + 1
                pos += extra
            if pos + lit_len > n or len(out) + lit_len > uncompressed_len:
                return None
            out.extend(src[pos : pos + lit_len])
            pos += lit_len
        else:
            if tag_type == 1:
                length = ((tag >> 2) & 0x07) + 4
                if pos >= n:
                    return None
                offset = ((tag & 0xE0) << 3) | src[pos]
                pos += 1
            elif tag_type == 2:
                length = (tag >> 2) + 1
                if pos + 2 > n:
                    return None
                offset = src[pos] | (src[pos + 1] << 8)
                pos += 2
            else:
                length = (tag >> 2) + 1
                if pos + 4 > n:
                    return None
                offset = int.from_bytes(src[pos : pos + 4], "little")
                pos += 4
            if offset <= 0 or offset > len(out) or len(out) + length > uncompressed_len:
                return None
            if offset >= length:
                start = len(out) - offset
                out.extend(out[start : start + length])
            else:
                for _ in range(length):
                    out.append(out[-offset])
    return bytes(out) if len(out) == uncompressed_len else None


def _decode_leveldb_sstable_blocks(blob: bytes) -> list[bytes]:
    """Extract and decompress LevelDB SSTable data blocks (for Chromium ``.ldb`` files)."""
    if len(blob) < 48 or blob[-8:] != _LEVELDB_TABLE_MAGIC:
        return []
    blocks: list[bytes] = []
    # Parse footer: metaindex BlockHandle + index BlockHandle (varint offset, varint size)
    footer = blob[-48:-8]

    def _read_varint(buf: bytes, idx: int) -> tuple[int, int] | None:
        val = 0
        shift = 0
        while idx < len(buf) and shift < 64:
            b = buf[idx]
            idx += 1
            val |= (b & 0x7F) << shift
            if not (b & 0x80):
                return val, idx
            shift += 7
        return None

    def _read_handle(buf: bytes, idx: int) -> tuple[int, int, int] | None:
        r1 = _read_varint(buf, idx)
        if r1 is None:
            return None
        off, idx = r1
        r2 = _read_varint(buf, idx)
        if r2 is None:
            return None
        sz, idx = r2
        return off, sz, idx

    def _read_block(off: int, sz: int) -> bytes | None:
        if off < 0 or sz <= 0 or off + sz + 5 > len(blob):
            return None
        raw = blob[off : off + sz]
        comp_type = blob[off + sz]
        if comp_type == 0:
            return raw
        if comp_type == 1:
            return _snappy_decompress(raw)
        return None

    meta_h = _read_handle(footer, 0)
    if meta_h is None:
        return blocks
    idx_h = _read_handle(footer, meta_h[2])
    if idx_h is None:
        return blocks
    index_block = _read_block(idx_h[0], idx_h[1])
    if not index_block or len(index_block) < 4:
        return blocks

    num_restarts = struct.unpack_from("<I", index_block, len(index_block) - 4)[0]
    entries_end = len(index_block) - 4 - num_restarts * 4
    if entries_end <= 0:
        return blocks

    pos = 0
    while pos < entries_end and len(blocks) < 256:
        r_shared = _read_varint(index_block, pos)
        if r_shared is None:
            break
        _, pos = r_shared
        r_non_shared = _read_varint(index_block, pos)
        if r_non_shared is None:
            break
        non_shared, pos = r_non_shared
        r_val_len = _read_varint(index_block, pos)
        if r_val_len is None:
            break
        val_len, pos = r_val_len
        pos += non_shared
        if pos + val_len > entries_end:
            break
        val_slice = index_block[pos : pos + val_len]
        pos += val_len
        bh = _read_handle(val_slice, 0)
        if bh is None:
            continue
        data_block = _read_block(bh[0], bh[1])
        if data_block:
            blocks.append(data_block)
    return blocks


def _extract_hg_device_entries_from_bytes(blob: bytes) -> dict[str, str]:
    """Extract ``hg_sdk_device_id`` and ``hg_sdk_device_token[:hgId:appCode]`` from raw LevelDB bytes."""
    found: dict[str, str] = {}
    if not blob:
        return found

    for m in _ASCII_DEVICE_ID_RE.finditer(blob):
        val = m.group(1).decode("ascii", errors="ignore").strip()
        if _HG_TOKEN_VALUE_RE.match(val):
            found[_HG_DEVICE_ID_KEY] = val

    for m in _UTF16_MARKER_DEVICE_ID_RE.finditer(blob):
        val = m.group(1).decode("utf-16le", errors="ignore").strip()
        if _HG_TOKEN_VALUE_RE.match(val):
            found[_HG_DEVICE_ID_KEY] = val

    for m in _UTF16_FULL_DEVICE_ID_RE.finditer(blob):
        val = m.group(1).decode("utf-16le", errors="ignore").strip()
        if _HG_TOKEN_VALUE_RE.match(val):
            found[_HG_DEVICE_ID_KEY] = val

    for m in _ASCII_DEVICE_TOKEN_RE.finditer(blob):
        key = m.group(1).decode("ascii", errors="ignore").strip()
        val = m.group(2).decode("ascii", errors="ignore").strip()
        if key.startswith(_HG_DEVICE_TOKEN_PREFIX) and _HG_TOKEN_VALUE_RE.match(val):
            found[key] = val

    for m in _UTF16_MARKER_DEVICE_TOKEN_RE.finditer(blob):
        key = m.group(1).decode("ascii", errors="ignore").strip()
        val = m.group(2).decode("utf-16le", errors="ignore").strip()
        if key.startswith(_HG_DEVICE_TOKEN_PREFIX) and _HG_TOKEN_VALUE_RE.match(val):
            found[key] = val

    return found


def _scan_chromium_profile_for_hg_device(profile_dir: Path | str | None) -> dict[str, str]:
    """Read-only stdlib scan of Chromium Local Storage LevelDB for ``hg_sdk_device_id`` / ``hg_sdk_device_token*``."""
    if not profile_dir:
        return {}
    base = Path(profile_dir).expanduser()
    ldb_dirs = [
        base / "Default" / "Local Storage" / "leveldb",
        base / "Local Storage" / "leveldb",
    ]
    ldb_dir = next((d for d in ldb_dirs if d.is_dir()), None)
    if ldb_dir is None:
        return {}

    candidates = sorted(
        list(ldb_dir.glob("*.log")) + list(ldb_dir.glob("*.ldb")),
        key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
        reverse=True,
    )
    merged: dict[str, str] = {}
    for fpath in candidates[:16]:
        try:
            blob = fpath.read_bytes()
        except OSError:
            continue
        file_entries = _extract_hg_device_entries_from_bytes(blob)
        if fpath.suffix.lower() == ".ldb":
            for blk in _decode_leveldb_sstable_blocks(blob):
                file_entries.update(_extract_hg_device_entries_from_bytes(blk))
        # Preserve values found in newer files while backfilling missing keys from older files
        for k, v in file_entries.items():
            if k not in merged:
                merged[k] = v
    return merged


class HypergryphCloudHttpClient:
    """Pure-HTTP Hypergryph Cloud Endfield control-plane client (no Chromium needed)."""

    def __init__(
        self,
        *,
        account_tag: str = "default",
        sessions_dir: str | Path = "configs/cloud_sessions",
        profile_dir: str | Path | None = None,
        resolution: tuple[int, int] = (1920, 1080),
        web_api_base: str = HYPERGRYPH_WEB_API_BASE,
        as_api_base: str = HYPERGRYPH_AS_API_BASE,
        u8_api_base: str = HYPERGRYPH_U8_API_BASE,
        cloud_api_base: str = HYPERGRYPH_CLOUD_API_BASE,
        server_app_code: str = DEFAULT_SERVER_APP_CODE,
        hg_app_code: str = DEFAULT_HG_APP_CODE,
        u8_app_code: str = DEFAULT_U8_APP_CODE,
        client_app_version: str = DEFAULT_CLIENT_APP_VERSION,
        game_version: str = DEFAULT_GAME_VERSION,
        session: requests.Session | None = None,
        timeout: float = 15.0,
    ):
        self.account_tag = sanitize_account_tag(account_tag)
        self.sessions_dir = Path(sessions_dir)
        self.profile_dir: Path | None = Path(profile_dir) if profile_dir else None
        self.resolution = (int(resolution[0]), int(resolution[1]))
        self.web_api_base = web_api_base.rstrip("/")
        self.as_api_base = as_api_base.rstrip("/")
        self.u8_api_base = u8_api_base.rstrip("/")
        self.cloud_api_base = cloud_api_base.rstrip("/")
        self.server_app_code = server_app_code
        self.hg_app_code = hg_app_code
        self.u8_app_code = u8_app_code
        self.client_app_version = client_app_version
        self.game_version = game_version
        self.timeout = max(2.0, float(timeout))
        self._session = session or requests.Session()
        self._owns_session = session is None

        # Persisted credentials loaded from Playwright storage snapshot / Chromium LevelDB
        self.cookies: dict[str, str] = {}
        self.local_storage: dict[str, str] = {}
        self.device_id: str = ""
        self.device_token: str = ""

        # Runtime auth & session state
        self.hg_token: str = ""
        self.hg_id: str = ""
        self.hg_uid: str = ""
        self.oauth_code: str = ""
        self.oauth_token: str = ""
        self.u8_token: str = ""
        self.u8_uid: str = ""
        self.login_session_id: str = ""
        self.tenant_info: dict[str, Any] = {}
        self.cloud_quota: dict[str, Any] = default_cloud_quota()
        self.current_session_id: str = ""
        self.queue_info: dict[str, Any] | None = None
        self._time_offset_sec: int = 0
        self._pipeline_connected_sessions: set[str] = set()

    def close(self) -> None:
        if self._owns_session:
            try:
                self._session.close()
            except Exception:
                pass

    # ── Credential loading from persisted storage_state snapshot ──

    def snapshot_path(self) -> Path:
        return self.sessions_dir / f"{self.account_tag}.json"

    def _resolve_device_token(self, hg_id: str = "", app_code: str = "") -> str:
        """Resolve ``hg_sdk_device_token`` matching ``hg-account-web-sdk@3.6.4`` key format.

        Resolution priority:
        1. Exact ``hg_sdk_device_token:{hgId}:{appCode}`` (official SDK key)
        2. Any ``hg_sdk_device_token:*:{appCode}`` entry for this app
        3. Bare ``hg_sdk_device_token`` / ``HG_SDK_DEVICE_TOKEN`` (legacy fallback)
        4. Explicitly pre-populated ``self.device_token``
        """
        eff_app = str(app_code or self.hg_app_code or "").strip()
        eff_hg_id = str(hg_id or self.hg_id or self.hg_uid or "").strip()
        ls = self.local_storage or {}

        if eff_hg_id and eff_app:
            exact = str(ls.get(f"{_HG_DEVICE_TOKEN_PREFIX}:{eff_hg_id}:{eff_app}") or "").strip()
            if exact:
                return exact

        if eff_app:
            suffix = f":{eff_app}"
            for key, val in ls.items():
                if key.startswith(f"{_HG_DEVICE_TOKEN_PREFIX}:") and key.endswith(suffix):
                    cleaned = str(val or "").strip()
                    if cleaned:
                        return cleaned

        for key in (_HG_DEVICE_TOKEN_PREFIX, _HG_DEVICE_TOKEN_PREFIX.upper()):
            cleaned = str(ls.get(key) or "").strip()
            if cleaned:
                return cleaned

        return str(self.device_token or "").strip()

    def _as_device_headers(self, *, json_body: bool = False) -> dict[str, str]:
        """Return exact ``getDeviceHeaders()`` headers sent by ``hg-account-web-sdk@3.6.4``."""
        headers: dict[str, str] = {
            "Accept": "application/json",
            "Origin": "https://endfield.hypergryph.com",
            "Referer": "https://endfield.hypergryph.com/cloud/",
            "X-DeviceModel": DEFAULT_AS_DEVICE_MODEL,
            "X-DeviceType": DEFAULT_AS_DEVICE_TYPE,
            "X-OSVer": DEFAULT_AS_OS_VER,
            "X-DeviceId": self.device_id or "",
            "X-Captcha-Version": DEFAULT_AS_CAPTCHA_VERSION,
        }
        if json_body:
            headers["Content-Type"] = "application/json"
        return headers

    def load_persisted_session(self, snapshot: dict[str, Any] | str | Path | None = None) -> dict[str, Any]:
        """Load ``ACCOUNT`` cookie (.hypergryph.com) and localStorage (``hg_sdk_device_id``, ``hg_sdk_device_token:*``)."""
        data: dict[str, Any]
        if isinstance(snapshot, dict):
            data = snapshot
        else:
            path = Path(snapshot) if snapshot is not None else self.snapshot_path()
            if not path.is_file():
                raise CloudLoginRequiredError(
                    f"未找到账号 '{self.account_tag}' 的持久化登录快照 ({path})，请先通过 Web 控制台完成一次登录"
                )
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception as err:
                raise CloudLoginRequiredError(f"读取持久化登录快照失败 ({path}): {err}") from err

        cookies_map: dict[str, str] = {}
        for item in data.get("cookies") or []:
            if not isinstance(item, dict):
                continue
            domain = str(item.get("domain") or "").strip().lower().lstrip(".")
            name = str(item.get("name") or "").strip()
            value = str(item.get("value") or "")
            if not name:
                continue
            if not domain or domain == "hypergryph.com" or domain.endswith(".hypergryph.com"):
                cookies_map[name] = value

        ls_map: dict[str, str] = {}
        for origin in data.get("origins") or []:
            if not isinstance(origin, dict):
                continue
            origin_url = str(origin.get("origin") or "").lower()
            if origin_url and "hypergryph.com" not in origin_url:
                continue
            for entry in origin.get("localStorage") or []:
                if isinstance(entry, dict) and entry.get("name"):
                    ls_map[str(entry["name"])] = str(entry.get("value") or "")
        raw_ls = data.get("local_storage")
        if isinstance(raw_ls, dict):
            for k, v in raw_ls.items():
                ls_map[str(k)] = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)

        # Zero-relogin fallback: backfill missing hg_sdk_device_id / hg_sdk_device_token:*
        # from the account's Chromium profile Local Storage LevelDB (read-only).
        has_dev_id = bool(ls_map.get(_HG_DEVICE_ID_KEY) or ls_map.get(_HG_DEVICE_ID_KEY.upper()) or ls_map.get("device_id"))
        has_dev_tok = any(
            (k == _HG_DEVICE_TOKEN_PREFIX or k == _HG_DEVICE_TOKEN_PREFIX.upper() or k.startswith(f"{_HG_DEVICE_TOKEN_PREFIX}:"))
            and str(v or "").strip()
            for k, v in ls_map.items()
        )
        if (not has_dev_id or not has_dev_tok) and self.profile_dir is not None:
            scanned = _scan_chromium_profile_for_hg_device(self.profile_dir)
            if scanned:
                for k, v in scanned.items():
                    if not str(ls_map.get(k) or "").strip():
                        ls_map[k] = v

        self.cookies = cookies_map
        self.local_storage = ls_map
        self.device_id = str(
            ls_map.get(_HG_DEVICE_ID_KEY)
            or ls_map.get(_HG_DEVICE_ID_KEY.upper())
            or ls_map.get("device_id")
            or self.device_id
            or uuid.uuid4().hex
        ).strip()
        self.device_token = self._resolve_device_token(self.hg_id or self.hg_uid, self.hg_app_code)

        account_cookie = cookies_map.get("ACCOUNT") or ""
        if not account_cookie and not self.hg_token:
            # Check if a direct token was stored in localStorage
            fallback_tok = str(ls_map.get("HG_TOKEN") or ls_map.get("hg_token") or "").strip()
            if fallback_tok:
                self.hg_token = fallback_tok
            else:
                raise CloudLoginRequiredError(
                    f"账号 '{self.account_tag}' 快照缺少 .hypergryph.com ACCOUNT Cookie，请先通过浏览器重新登录"
                )
        return {
            "has_account_cookie": bool(account_cookie),
            "device_id": self.device_id,
            "has_device_token": bool(self.device_token),
        }

    # ── Signed Cloud API request helper ──

    def _cloud_headers(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        timestamp: int | None = None,
    ) -> dict[str, str]:
        ts = str(int(timestamp if timestamp is not None else (time.time() - self._time_offset_sec)))
        auth = f"Bearer {self.login_session_id}" if self.login_session_id else ""
        sig = compute_hypergryph_signature(method, path, ts, auth, body)
        headers: dict[str, str] = {
            "X-Signature": sig,
            "X-Timestamp": ts,
            "X-APP-CODE": self.server_app_code,
            "X-Client-App-Version": self.client_app_version,
            "X-Client-Device-Id": self.device_id or "okef-native-web",
            "X-Client-Platform": "web",
            "X-Client-Device-Model": "Chrome/131.0",
            "X-Client-Os-Version": "Linux",
            "Accept": "application/json",
        }
        if auth:
            headers["Authorization"] = auth
        if body is not None:
            headers["Content-Type"] = "application/json"
        return headers

    def _cloud_request(
        self,
        method: str,
        path: str,
        *,
        data: Any = None,
        params: dict[str, Any] | None = None,
        raise_on_error: bool = True,
    ) -> dict[str, Any]:
        full_path = path
        if params:
            qs = urlencode(sorted((str(k), str(v)) for k, v in params.items()))
            sep = "&" if "?" in full_path else "?"
            full_path = f"{full_path}{sep}{qs}"
        body_str = serialize_hypergryph_body(data) if data is not None else None
        headers = self._cloud_headers(method, full_path, body_str if body_str is not None else None)
        url = f"{self.cloud_api_base}{full_path}"
        resp = self._session.request(
            method.upper(),
            url,
            data=body_str.encode("utf-8") if body_str is not None else None,
            headers=headers,
            timeout=self.timeout,
        )
        if resp.status_code >= 500:
            raise RuntimeError(f"Hypergryph Cloud HTTP {resp.status_code} on {path}: {resp.text[:200]}")
        payload = resp.json()
        if not isinstance(payload, dict):
            raise RuntimeError(f"Invalid JSON response from {path}: {payload!r}")

        # Sync server timestamp skew if returned
        srv_ts = payload.get("timestamp")
        if isinstance(srv_ts, (int, float)) and srv_ts > 0:
            skew = int(time.time()) - int(srv_ts)
            if abs(skew) > 30:
                self._time_offset_sec = skew

        code = payload.get("code")
        if code is None and "status" in payload:
            code = payload.get("status")
        msg = str(payload.get("msg") or payload.get("message") or "")
        if code not in (None, 0):
            err_code = int(code)
            if err_code in ERR_CODE_TOKEN_EXPIRED:
                raise CloudLoginRequiredError(f"Hypergryph 云游戏登录态已失效 (code={err_code}): {msg}")
            if err_code == ERR_CODE_MAINTENANCE:
                raise ServerMaintenanceError(f"《云·终末地》服务器维护中 (code={err_code})", detail=msg)
            if raise_on_error:
                raise RuntimeError(f"Hypergryph Cloud API error on {path} (code={err_code}): {msg}")
            return {"ok": False, "code": err_code, "msg": msg, "data": payload.get("data"), "raw": payload}
        return {"ok": True, "code": 0, "msg": msg, "data": payload.get("data"), "raw": payload}

    # ── Auth Exchange Chain ──

    def check_account_cookie(self) -> str:
        """Validate ``ACCOUNT`` cookie via ``POST web-api.hypergryph.com/account/info/hg/check``."""
        account_cookie = self.cookies.get("ACCOUNT") or ""
        if not account_cookie and self.hg_token:
            return self.hg_token
        if not account_cookie:
            raise CloudLoginRequiredError("缺少 ACCOUNT Cookie，无法校验 Hypergryph 登录态")

        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": "https://endfield.hypergryph.com",
            "Referer": "https://endfield.hypergryph.com/cloud/",
        }
        if self.device_id:
            headers["X-DeviceId"] = self.device_id

        resp = self._session.post(
            f"{self.web_api_base}/account/info/hg/check",
            json={},
            cookies=dict(self.cookies),
            headers=headers,
            timeout=self.timeout,
        )
        if resp.status_code in (401, 403):
            raise CloudLoginRequiredError(f"Hypergryph ACCOUNT Cookie 已失效 (HTTP {resp.status_code})")
        resp.raise_for_status()
        body = resp.json()
        status = body.get("status", body.get("code", -1))
        if status != 0:
            raise CloudLoginRequiredError(
                f"Hypergryph account/info/hg/check 失败 (status={status}): {body.get('msg') or ''}"
            )
        data = body.get("data") or {}
        token = str(data.get("content") or data.get("token") or data.get("hg_token") or "").strip()
        if not token:
            raise CloudLoginRequiredError("Hypergryph account/info/hg/check 未返回有效的 hg_token")
        self.hg_token = token
        if data.get("hgId"):
            self.hg_id = str(data["hgId"])
        if data.get("uid"):
            self.hg_uid = str(data["uid"])
        return token

    def get_account_basic_info(self, hg_token: str | None = None) -> dict[str, Any]:
        """Call ``GET as.hypergryph.com/user/info/v1/basic`` to obtain ``hgId`` for ``hg_sdk_device_token`` lookup."""
        tok = str(hg_token or self.hg_token or "").strip()
        if not tok:
            raise CloudLoginRequiredError("缺少 hg_token，无法获取 Hypergryph 账号基础信息")
        try:
            resp = self._session.get(
                f"{self.as_api_base}/user/info/v1/basic",
                params={"token": tok},
                headers=self._as_device_headers(),
                cookies=dict(self.cookies),
                timeout=self.timeout,
            )
        except TypeError:
            # Backward compatibility with lightweight mock sessions whose get() only accepts (url, timeout=...)
            resp = self._session.get(
                f"{self.as_api_base}/user/info/v1/basic?{urlencode({'token': tok})}",
                timeout=self.timeout,
            )
        if resp.status_code in (401, 403):
            raise CloudLoginRequiredError(f"Hypergryph user/info/v1/basic 登录态已失效 (HTTP {resp.status_code})")
        resp.raise_for_status()
        body = resp.json()
        if not isinstance(body, dict):
            return {}
        status = body.get("status", body.get("code", -1))
        if status == AS_ERR_INVALID_TOKEN:
            raise CloudLoginRequiredError(
                f"Hypergryph user/info/v1/basic 失败 (status={status}): {body.get('msg') or ''}"
            )
        if status != 0:
            logger.debug("Hypergryph user/info/v1/basic returned status=%s: %s", status, body.get("msg") or "")
            return {}
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        hg_id = str(data.get("hgId") or "").strip()
        if hg_id:
            self.hg_id = hg_id
            if not self.hg_uid:
                self.hg_uid = hg_id
            resolved_dev_tok = self._resolve_device_token(hg_id, self.hg_app_code)
            if resolved_dev_tok:
                self.device_token = resolved_dev_tok
        return dict(data)

    def grant_silent(self, hg_token: str | None = None, *, grant_type: int = 0) -> dict[str, str]:
        """Call ``POST as.hypergryph.com/user/oauth2/v2/grant`` (grantSilent) -> ``{code, uid, token}``."""
        tok = str(hg_token or self.hg_token or "").strip()
        if not tok:
            raise CloudLoginRequiredError("缺少 hg_token，无法执行 grantSilent")
        eff_type = int(grant_type)
        dev_tok = self._resolve_device_token(self.hg_id or self.hg_uid, self.hg_app_code)
        if dev_tok:
            self.device_token = dev_tok
        payload: dict[str, Any] = {"token": tok, "appCode": self.hg_app_code, "type": eff_type}
        if eff_type == 0 and dev_tok:
            payload["deviceToken"] = dev_tok
        resp = self._session.post(
            f"{self.as_api_base}/user/oauth2/v2/grant",
            json=payload,
            cookies=dict(self.cookies),
            headers=self._as_device_headers(json_body=True),
            timeout=self.timeout,
        )
        resp.raise_for_status()
        body = resp.json()
        status = body.get("status", body.get("code", -1))
        if status != 0:
            msg = str(body.get("msg") or "")
            if int(status) == AS_ERR_NEED_DEVICE_VERIFY:
                if dev_tok:
                    detail = (
                        f"Hypergryph grantSilent 失败 (status=109): {msg or '需要进行设备验证'}"
                        "（已携带 deviceToken 但服务端仍要求验证，请先在浏览器模式重新完成设备验证登录）"
                    )
                else:
                    detail = (
                        f"Hypergryph grantSilent 失败 (status=109): {msg or '需要进行设备验证'}"
                        "（本地快照及浏览器配置均缺少 hg_sdk_device_token，请先在浏览器模式登录或运行一次以刷新设备凭证）"
                    )
                raise CloudLoginRequiredError(detail)
            raise CloudLoginRequiredError(
                f"Hypergryph grantSilent 失败 (status={status}): {msg}"
            )
        data = body.get("data") or {}
        code = str(data.get("code") or "").strip()
        uid = str(data.get("uid") or self.hg_uid or "").strip()
        new_token = str(data.get("token") or tok).strip()
        if not code:
            raise CloudLoginRequiredError("Hypergryph grantSilent 未返回 oauth2 code")
        self.oauth_code = code
        if data.get("token"):
            self.oauth_token = str(data.get("token") or "").strip()
        if uid:
            self.hg_uid = uid
        return {"code": code, "uid": uid, "token": new_token}

    def token_by_oauth2_code(self, oauth_code: str | None = None) -> dict[str, str]:
        """Exchange OAuth2 code at ``POST u8.hypergryph.com/u8/user/auth/v2/token_by_channel_token``."""
        code = str(oauth_code or self.oauth_code or "").strip()
        if not code:
            raise CloudLoginRequiredError("缺少 OAuth2 code，无法换取 U8 token")
        payload = {
            "appCode": self.u8_app_code,
            "channelMasterId": DEFAULT_U8_CHANNEL_MASTER_ID,
            "channelToken": {"type": 1, "code": code},
            "type": 0,
            "platform": DEFAULT_U8_PLATFORM,
        }
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": "https://endfield.hypergryph.com",
            "Referer": "https://endfield.hypergryph.com/cloud/",
            "X-Captcha-Version": DEFAULT_AS_CAPTCHA_VERSION,
        }
        resp = self._session.post(
            f"{self.u8_api_base}/u8/user/auth/v2/token_by_channel_token",
            json=payload,
            headers=headers,
            timeout=self.timeout,
        )
        resp.raise_for_status()
        body = resp.json()
        status = body.get("status", body.get("code", 0))
        if status != 0:
            raise CloudLoginRequiredError(
                f"Hypergryph tokenByOauth2Code 失败 (status={status}): {body.get('msg') or ''}"
            )
        data = body.get("data") if isinstance(body.get("data"), dict) else body
        u8_token = str(data.get("token") or "").strip()
        u8_uid = str(data.get("uid") or "").strip()
        if not u8_token:
            raise CloudLoginRequiredError("Hypergryph tokenByOauth2Code 未返回 u8_token")
        self.u8_token = u8_token
        self.u8_uid = u8_uid
        return {"token": u8_token, "uid": u8_uid}

    def exchange_cloud_session(
        self,
        hg_token: str | None = None,
        u8_token: str | None = None,
        *,
        static_properties: dict[str, Any] | str | None = None,
    ) -> dict[str, Any]:
        """Call ``POST /api/v1/user/exchange`` with ephemeral P-256 ``epk_jwk`` & decrypt ``vlink_tenant_data`` JWE."""
        h_tok = str(hg_token or self.oauth_token or self.hg_token or "").strip()
        u_tok = str(u8_token or self.u8_token or "").strip()
        if not h_tok or not u_tok:
            raise CloudLoginRequiredError("缺少 hg_token 或 u8_token，无法执行 /api/v1/user/exchange")

        priv_key, pub_jwk = generate_ecdh_p256_keypair()
        props: dict[str, Any] = {
            "#channel1": "1",
            "#channel2": "87101098",
            "#is_cloudgame_client": True,
        }
        if isinstance(static_properties, str):
            static_props_str = static_properties
        else:
            if isinstance(static_properties, dict):
                props.update(static_properties)
            props.setdefault("platform", "web")
            props.setdefault("device_id", self.device_id or "okef-native-web")
            if self.device_token:
                props.setdefault("device_token", self.device_token)
            static_props_str = json.dumps(props, separators=(",", ":"), ensure_ascii=False)

        req_body = {
            "hg_token": h_tok,
            "u8_token": u_tok,
            "static_properties": static_props_str,
            "epk_jwk": json.dumps(pub_jwk, separators=(",", ":")),
        }
        res = self._cloud_request("POST", "/api/v1/user/exchange", data=req_body)
        data = res.get("data") or {}
        session_id = str(data.get("login_session_id") or "").strip()
        if not session_id:
            raise CloudLoginRequiredError("Hypergryph /api/v1/user/exchange 未返回 login_session_id")
        self.login_session_id = session_id

        jwe_str = str(data.get("vlink_tenant_data") or data.get("tenant_params") or "").strip()
        if not jwe_str:
            raise RuntimeError("Hypergryph /api/v1/user/exchange 未返回 vlink_tenant_data")

        try:
            decrypted_bytes = decrypt_jwe_ecdh_es(jwe_str, priv_key)
            tenant = json.loads(decrypted_bytes.decode("utf-8"))
        except Exception as err:
            self.login_session_id = ""
            raise RuntimeError(f"解密 vlink_tenant_data JWE 失败: {err}") from err

        for req_key in ("tenant_key", "tenant_params", "host_url", "game_id"):
            if not isinstance(tenant.get(req_key), str) or not tenant[req_key]:
                self.login_session_id = ""
                raise RuntimeError(f"解密后的 vlink_tenant_data 缺少必需字段 '{req_key}'")

        self.tenant_info = {
            "tenant_key": tenant["tenant_key"],
            "tenant_params": tenant["tenant_params"],
            "host_url": tenant["host_url"],
            "game_id": tenant["game_id"],
        }
        if data.get("game_version"):
            self.game_version = str(data["game_version"])
        return {
            "login_session_id": self.login_session_id,
            **self.tenant_info,
        }

    def authenticate(self, snapshot: dict[str, Any] | str | Path | None = None) -> dict[str, Any]:
        """Execute full pure-HTTP auth exchange chain: snapshot -> hg/check -> basic(hgId) -> grantSilent -> u8 -> exchange."""
        if snapshot is not None or (not self.cookies and not self.hg_token):
            self.load_persisted_session(snapshot)
        hg_tok = self.check_account_cookie()
        self.get_account_basic_info(hg_tok)
        grant = self.grant_silent(hg_tok)
        self.oauth_token = grant.get("token") or ""
        u8 = self.token_by_oauth2_code(grant["code"])
        return self.exchange_cloud_session(grant.get("token") or hg_tok, u8["token"])

    # ── Wallet / Quota, Node List, Dispatch, Poll, Cancel ──

    def get_wallet_info(self) -> dict[str, Any]:
        """Query ``GET /api/v1/user/wallet_info`` and return unified ``cloud_quota``."""
        res = self._cloud_request("GET", "/api/v1/user/wallet_info")
        raw_wallet = res.get("data") if isinstance(res.get("data"), dict) else {}
        quota = _parse_wallet_to_cloud_quota(raw_wallet)
        self.cloud_quota = quota
        return quota

    def get_node_list(self, nodes: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        """Query ``POST /api/v1/game/node_list`` and return ranked candidate nodes."""
        candidates = list(nodes or [])
        if not candidates and self.tenant_info.get("tenant_key"):
            try:
                digest = hashlib.md5(f"{self.tenant_info['tenant_key']}H5".encode("utf-8")).hexdigest()
                ping_resp = self._session.get(
                    f"{WELINK_PING_CONFIG_BASE}/ping/{digest}.html",
                    timeout=5.0,
                )
                if ping_resp.status_code == 200:
                    raw_content = getattr(ping_resp, "content", None)
                    if isinstance(raw_content, (bytes, bytearray)) and raw_content:
                        ping_data = json.loads(raw_content.decode("utf-8", errors="replace"))
                    else:
                        ping_data = ping_resp.json()
                    raw_nodes = (
                        ping_data.get("lines") or ping_data.get("data")
                        if isinstance(ping_data, dict)
                        else ping_data
                    )
                    if isinstance(raw_nodes, list):
                        seen_node_ids: set[str] = set()
                        for item in raw_nodes:
                            if not isinstance(item, dict):
                                continue
                            nid = str(item.get("nodeId") or item.get("node_id") or item.get("id") or "").strip()
                            if not nid or nid in seen_node_ids:
                                continue
                            seen_node_ids.add(nid)
                            candidates.append(
                                {
                                    "node_id": nid,
                                    "node_name": str(item.get("nodeName") or item.get("node_name") or nid),
                                    "delay": int(item.get("delay") or 30),
                                }
                            )
            except Exception as err:
                logger.debug("Optional Welink ping node list fetch skipped: %s", err)

        res = self._cloud_request("POST", "/api/v1/game/node_list", data={"node_list": candidates})
        data = res.get("data") or {}
        returned = data.get("node_list") if isinstance(data, dict) else None
        if isinstance(returned, list) and returned:
            return returned
        return candidates

    def _build_cmd_line(self) -> str:
        w, h = self.resolution
        return f"-cloud_platform=7 -cloud_display_resolution={w}x{h} -cloud_safe_area=0x0x0x0 -cloud_is_web=true"

    def _resolve_native_bitrate(self, bit_rate: int | None = None) -> int:
        if bit_rate is not None:
            return int(bit_rate)
        raw = str(os.environ.get("OKEF_NATIVE_BITRATE", "") or "").strip()
        if raw:
            try:
                val = int(raw)
                if 1000 <= val <= 30000:
                    return val
            except ValueError:
                pass
        return 6000

    def dispatch_session(
        self,
        *,
        node_id: str = "",
        default_node_id: str = "",
        pay_type: int = 1,
        fps: int = 60,
        bit_rate: int | None = None,
        codec_type: int = 18,
        biz_data: str = "",
    ) -> dict[str, Any]:
        """Call ``POST /api/v1/session/dispatch`` (non-raising for retryable codes like 21002)."""
        w, h = self.resolution
        effective_bitrate = self._resolve_native_bitrate(bit_rate)
        if not biz_data:
            biz_data = json.dumps(
                {
                    "btype": "",
                    "os": "Windows",
                    "osVer": "",
                    "clientVer": DEFAULT_WELINK_SDK_VERSION,
                    "osCategory": "H5",
                    "isOneLine": 1,
                    "extSDK": json.dumps({"certHash": True}, separators=(",", ":")),
                },
                separators=(",", ":"),
            )
        payload = {
            "tenant_key": str(self.tenant_info.get("tenant_key") or ""),
            "node": str(node_id or ""),
            "default_node_id": str(default_node_id or node_id or ""),
            "gameId": str(self.tenant_info.get("game_id") or ""),
            "resolution": f"{w}x{h}",
            "bit_rate": effective_bitrate,
            "fps": int(fps),
            "codec_type": int(codec_type),
            "cmd_line": self._build_cmd_line(),
            "pay_type": int(pay_type),
            "version": self.game_version,
            "biz_data": biz_data,
        }
        res = self._cloud_request("POST", "/api/v1/session/dispatch", data=payload, raise_on_error=False)
        if res.get("ok") and isinstance(res.get("data"), dict):
            sid = str(res["data"].get("session_id") or "").strip()
            if sid:
                self.current_session_id = sid
        return res

    def poll_session(self, session_id: str) -> dict[str, Any]:
        """Call ``GET /api/v1/session/poll/{session_id}`` (non-raising for retryable codes like 21002)."""
        return self._cloud_request(
            "GET",
            f"/api/v1/session/poll/{session_id}",
            raise_on_error=False,
        )

    def cancel_session(self, session_id: str | None = None) -> bool:
        """Cancel an active/queued cloud session via ``POST /api/v1/session/cancel``."""
        sid = str(session_id or self.current_session_id or "").strip()
        if not sid or not self.login_session_id:
            return False
        try:
            res = self._cloud_request(
                "POST",
                "/api/v1/session/cancel",
                data={"session_id": sid},
                raise_on_error=False,
            )
            return bool(res.get("ok"))
        except Exception as err:
            logger.debug("cancel_session(%s) error: %s", sid, err)
            return False

    def dispatch_and_wait(
        self,
        *,
        node_id: str = "",
        timeout: float = 3600.0,
        poll_interval: float = 5.0,
        backoff_21002: float = 10.0,
        max_21002_retries: int = 8,
        stop_event: threading.Event | None = None,
        on_queue_update: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Dispatch a cloud session, handle ``21002`` data-processing backoff, poll queue, and return Welink config."""
        if not node_id:
            nodes = self.get_node_list()
            if nodes:
                best = sorted(
                    nodes,
                    key=lambda n: (
                        not bool(n.get("recommended")),
                        int(n.get("normal_wait_time") or 0),
                        int(n.get("delay") or 9999),
                    ),
                )[0]
                node_id = str(best.get("node_id") or best.get("nodeId") or "").strip()

        deadline = time.monotonic() + max(5.0, float(timeout))
        retries_21002 = 0
        session_id = ""

        def _sleep_interruptible(sec: float) -> bool:
            end = time.monotonic() + max(0.0, float(sec))
            while time.monotonic() < end:
                if stop_event is not None and stop_event.is_set():
                    return False
                time.sleep(min(0.2, max(0.01, end - time.monotonic())))
            return not (stop_event is not None and stop_event.is_set())

        # Step 1: Dispatch with 21002 / 12105 backoff
        incomplete_sdk_polls = 0
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                raise RuntimeError("已取消云游戏排队分配")
            disp = self.dispatch_session(node_id=node_id, default_node_id=node_id)
            if disp.get("ok"):
                data = disp.get("data") or {}
                session_id = str(data.get("session_id") or "").strip()
                sdk_msg = data.get("sdk_msg")
                if sdk_msg:
                    cfg = _extract_welink_config_from_sdk_msg(
                        sdk_msg,
                        tenant_info=self.tenant_info,
                        resolution=self.resolution,
                    )
                    if _has_welink_endpoint(cfg):
                        self.queue_info = None
                        return cfg
                    logger.warning(
                        "Hypergryph dispatch returned sdk_msg without gs_url/gs_ip "
                        "(session_id=%s, status=%r, shape=%s); %s",
                        session_id,
                        data.get("status"),
                        _summarize_sdk_msg_shape(sdk_msg),
                        "falling back to poll" if session_id else "cannot continue",
                    )
                    if not session_id:
                        raise RuntimeError(
                            "Hypergryph 会话调度返回的 sdk_msg 缺少有效游戏服地址 (gs_url/gs_ip)"
                        )
                if session_id:
                    self.queue_info = {
                        "session_id": session_id,
                        "status": data.get("status"),
                        "queuing_size": data.get("queuing_size"),
                        "queuing_seat_no": data.get("queuing_seat_no"),
                        "estimated_wait_time": data.get("estimated_wait_time"),
                    }
                    if callable(on_queue_update):
                        on_queue_update(dict(self.queue_info))
                    break
                raise RuntimeError(f"Hypergryph /api/v1/session/dispatch 未返回 session_id 或 sdk_msg: {data!r}")

            err_code = int(disp.get("code") or -1)
            err_msg = str(disp.get("msg") or "")
            if err_code in (ERR_CODE_DATA_PROCESSING, ERR_CODE_RATE_LIMIT):
                retries_21002 += 1
                if retries_21002 > max_21002_retries:
                    raise RuntimeError(f"Hypergryph dispatch 持续返回 code={err_code} ({err_msg})，重试已耗尽")
                logger.warning(
                    "Hypergryph dispatch returned code=%d (%s); backing off %.1fs (attempt %d/%d)",
                    err_code,
                    err_msg,
                    backoff_21002,
                    retries_21002,
                    max_21002_retries,
                )
                if not _sleep_interruptible(backoff_21002):
                    raise RuntimeError("已取消云游戏排队分配")
                continue
            raise RuntimeError(f"Hypergryph /api/v1/session/dispatch 失败 (code={err_code}): {err_msg}")

        if not session_id:
            raise RuntimeError(f"等待 Hypergryph 会话分配超时 ({int(timeout)}s)")

        # Step 2: Poll session until sdk_msg arrives (cancelling cleanly on stop_event)
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                self.cancel_session(session_id)
                raise RuntimeError("已取消云游戏排队")

            polled = self.poll_session(session_id)
            if polled.get("ok"):
                data = polled.get("data") or {}
                sdk_msg = data.get("sdk_msg")
                if sdk_msg:
                    cfg = _extract_welink_config_from_sdk_msg(
                        sdk_msg,
                        tenant_info=self.tenant_info,
                        resolution=self.resolution,
                    )
                    if _has_welink_endpoint(cfg):
                        self.queue_info = None
                        return cfg
                    incomplete_sdk_polls += 1
                    logger.warning(
                        "Hypergryph poll(%s) returned sdk_msg without gs_url/gs_ip "
                        "(attempt=%d, status=%r, shape=%s)",
                        session_id,
                        incomplete_sdk_polls,
                        data.get("status"),
                        _summarize_sdk_msg_shape(sdk_msg),
                    )
                    if incomplete_sdk_polls >= 3:
                        self.cancel_session(session_id)
                        raise RuntimeError(
                            "Hypergryph 会话轮询持续返回缺少游戏服地址的 sdk_msg (gs_url/gs_ip 为空)"
                        )
                self.queue_info = {
                    "session_id": session_id,
                    "status": data.get("status"),
                    "queuing_size": data.get("queuing_size"),
                    "queuing_seat_no": data.get("queuing_seat_no"),
                    "estimated_wait_time": data.get("estimated_wait_time"),
                }
                if callable(on_queue_update):
                    on_queue_update(dict(self.queue_info))
            else:
                err_code = int(polled.get("code") or -1)
                err_msg = str(polled.get("msg") or "")
                if err_code == ERR_CODE_DATA_PROCESSING:
                    retries_21002 += 1
                    if retries_21002 > max_21002_retries:
                        self.cancel_session(session_id)
                        raise RuntimeError(f"Hypergryph poll 持续返回 code=21002 ({err_msg})，重试已耗尽")
                    logger.warning(
                        "Hypergryph poll(%s) returned code=21002; backing off %.1fs (%d/%d)",
                        session_id,
                        backoff_21002,
                        retries_21002,
                        max_21002_retries,
                    )
                    if not _sleep_interruptible(backoff_21002):
                        self.cancel_session(session_id)
                        raise RuntimeError("已取消云游戏排队")
                    continue
                if err_code in (ERR_CODE_QUEUE_EXPIRED, ERR_CODE_NODE_CROWDED):
                    raise RuntimeError(f"Hypergryph 排队失败 (code={err_code}): {err_msg}")
                logger.warning("Hypergryph poll(%s) transient error (code=%d): %s", session_id, err_code, err_msg)

            if not _sleep_interruptible(poll_interval):
                self.cancel_session(session_id)
                raise RuntimeError("已取消云游戏排队")

        self.cancel_session(session_id)
        raise RuntimeError(f"等待 Hypergryph 云游戏排队超时 ({int(timeout)}s)")

    # ── In-Band GameData RPC Handling (RequestLaunchInfo / RequestLogin / GetSafeArea) ──

    def _fresh_oauth_code_for_game(self) -> str:
        """Obtain a fresh OAuth2 code via ``grant_silent`` for in-band game login (fallback to cached)."""
        if self.hg_token:
            try:
                res = self.grant_silent(self.hg_token)
                if res.get("code"):
                    return res["code"]
            except Exception as err:
                logger.warning("Fresh grantSilent for in-band game login failed (%s); falling back to cached code", err)
        return self.oauth_code

    def _build_launch_info_data(self) -> dict[str, Any]:
        w, h = self.resolution
        display_res = {"width": w, "height": h}
        safe_area = {"left": 0, "top": 0, "right": 0, "bottom": 0}
        code = self._fresh_oauth_code_for_game()
        login_info = (
            {"code": 0, "msg": {"code": code, "isSuc": True, "type": 1}}
            if code
            else {"code": 2, "msg": {"code": "", "isSuc": False, "type": 1}}
        )
        device_props = json.dumps(
            {
                "#os": "Linux",
                "#device_id": self.device_id or "okef-native-web",
                "#channel1": "1",
                "#channel2": "87101098",
            },
            separators=(",", ":"),
        )
        return {
            "platform": 7,
            "deviceProperties": device_props,
            "dpi": 1,
            "displayResolution": display_res,
            "safeArea": safe_area,
            "isWeb": True,
            "loginInfo": login_info,
        }

    def build_game_data_reply(
        self,
        key: str,
        payload: Any = None,
        *,
        event_id: int = 0,
    ) -> tuple[str, dict[str, Any]] | None:
        """Build the exact Hypergryph web-SDK reply ``(receiver_key, envelope_dict)`` for an in-band event."""
        parsed_payload: dict[str, Any] = {}
        if isinstance(payload, dict):
            parsed_payload = payload
        elif isinstance(payload, str) and payload.strip():
            try:
                loaded = json.loads(payload)
                if isinstance(loaded, dict):
                    parsed_payload = loaded
            except Exception:
                parsed_payload = {}

        eff_event_id = _safe_int(
            parsed_payload.get("eventId")
            if parsed_payload.get("eventId") is not None
            else (parsed_payload.get("event_id") if parsed_payload.get("event_id") is not None else event_id),
            0,
        )
        w, h = self.resolution
        display_res = {"width": w, "height": h}
        safe_area = {"left": 0, "top": 0, "right": 0, "bottom": 0}
        is_global_event = False

        if key == "GetSafeArea":
            receiver = "OnGetSafeArea"
            reply_data = {
                "displayResolution": display_res,
                "safeArea": safe_area,
            }
        elif key == "RequestLogin":
            receiver = "OnLoginResult"
            code = self._fresh_oauth_code_for_game()
            reply_data = (
                {"code": 0, "msg": {"code": code, "isSuc": True, "type": 1}}
                if code
                else {"code": 2, "msg": {"code": "", "isSuc": False, "type": 1}}
            )
        elif key == "RequestLaunchInfo":
            receiver = "OnRequestLaunchInfo"
            reply_data = self._build_launch_info_data()
        elif key == "PipelineConnected":
            receiver = "PipelineConnected"
            is_global_event = True
            eff_event_id = 0
            reply_data = self._build_launch_info_data()
        else:
            return None

        envelope = {
            "data": reply_data,
            "code": 0,
            "eventId": eff_event_id,
            "isGlobalEvent": is_global_event,
            "key": receiver,
            "message": "success",
        }
        return receiver, envelope

    def handle_game_data_event(
        self,
        event: dict[str, Any],
        sidecar: CgmSidecarHttpClient,
        session_id: str,
    ) -> bool:
        """Process an incoming sidecar ``/events`` message and post reply via ``POST /api/sessions/{id}/game_data``.

        Handles:
        - ``proto_ready`` -> sends proactive ``PipelineConnected`` once per session (matching live web client)
        - keyed ``game_data_with_key`` (``key`` + JSON ``payload``)
        - unkeyed ``game_data`` (JSON string ``payload`` carrying ``{"key": ...}``, or bare RPC name string)
        """
        if not isinstance(event, dict):
            return False

        ev_type = str(event.get("type") or event.get("event") or "").strip().lower()
        if ev_type == "proto_ready":
            if session_id in self._pipeline_connected_sessions:
                return False
            self._pipeline_connected_sessions.add(session_id)
            built = self.build_game_data_reply("PipelineConnected")
            if built is None:
                return False
            receiver_key, envelope = built
            logger.info("Sending proactive PipelineConnected on proto_ready for session %s", session_id)
            return sidecar.send_game_data(session_id, receiver_key, envelope)

        key = str(event.get("key") or event.get("data_key") or "").strip()
        payload = event.get("payload") if "payload" in event else event.get("data")
        event_id = _safe_int(
            event.get("eventId") if event.get("eventId") is not None else event.get("event_id"),
            0,
        )

        parsed_payload: dict[str, Any] | None = None
        if isinstance(payload, dict):
            parsed_payload = payload
        elif isinstance(payload, str) and payload.strip():
            stripped = payload.strip()
            if stripped.startswith("{"):
                try:
                    loaded = json.loads(stripped)
                    if isinstance(loaded, dict):
                        parsed_payload = loaded
                except Exception:
                    parsed_payload = None
            elif not key:
                # Bare unkeyed string payload (e.g., "RequestLogin", "RequestLaunchInfo", "GetSafeArea")
                key = stripped

        if not key and isinstance(parsed_payload, dict):
            key = str(
                parsed_payload.get("key")
                or parsed_payload.get("type")
                or parsed_payload.get("cmd")
                or ""
            ).strip()
        if not key and isinstance(event.get("data"), dict):
            ev_data = event["data"]
            key = str(ev_data.get("key") or ev_data.get("type") or ev_data.get("cmd") or "").strip()
        if not key:
            return False

        built = self.build_game_data_reply(
            key,
            parsed_payload if parsed_payload is not None else payload,
            event_id=event_id,
        )
        if built is None:
            return False
        receiver_key, envelope = built
        logger.info(
            "Responding to in-band %s event %s -> %s (eventId=%d)",
            ev_type or "game_data",
            key,
            receiver_key,
            envelope["eventId"],
        )
        return sidecar.send_game_data(session_id, receiver_key, envelope)


# ── NativeStreamCaptureMethod (Drop-in replacement for HeadlessBrowserCaptureMethod) ──


class NativeStreamCaptureMethod(_OkBaseCaptureMethod):
    """Browserless capture method talking directly to CloudGameManager's ``cgm-webrtc`` sidecar."""

    name = "Native WebRTC Capture"
    description = "Browserless cgm-webrtc native streaming capture (WeLink)"

    def __init__(
        self,
        config: dict[str, Any],
        exit_event: Any,
        global_config: Any = None,
        *,
        sidecar_client: CgmSidecarHttpClient | None = None,
    ):
        super().__init__()
        self.config = dict(config or {})
        self.exit_event = exit_event
        self.global_config = global_config

        res = self.config.get("resolution", (1920, 1080))
        self._size = (int(res[0]), int(res[1]))
        self.account_tag = sanitize_account_tag(self.config.get("account_tag", "default"))
        self.sidecar_url = str(
            self.config.get("native_sidecar_url")
            or os.environ.get("OKEF_NATIVE_SIDECAR_URL")
            or os.environ.get("CGM_NATIVE_SIDECAR_URL")
            or ""
        ).strip()
        self.sidecar_token = str(
            self.config.get("native_sidecar_token")
            or os.environ.get("OKEF_NATIVE_SIDECAR_TOKEN")
            or os.environ.get("CGM_NATIVE_SIDECAR_TOKEN")
            or ""
        ).strip()
        self.sidecar = sidecar_client or CgmSidecarHttpClient(self.sidecar_url, self.sidecar_token)
        self._owns_sidecar = sidecar_client is None

        self.session_id: str = ""
        self.transport_mode: str = "native"
        self._session_state: str = "idle"
        self._ended_reason: str = ""
        self._closed: bool = False
        self._frame_lock = threading.Lock()
        self._frame_seq: int = 0
        self._last_frame: Any = None
        self._last_frame_ts: float = 0.0
        self._frame_source: str = "Native WebRTC"
        self._video_color_space: dict[str, Any] | None = None
        self._last_http_error: tuple[int, str, float] | None = None
        self._max_capture_fps: float = _resolve_max_capture_fps(self.config)
        self._prefer_video_ws: bool = bool(self.config.get("prefer_video_ws", True))

        # Input priority coordination (parity with HeadlessBrowserCaptureMethod)
        self._input_active_lock = threading.Lock()
        self._input_active_count: int = 0
        self._input_idle_event = threading.Event()
        self._input_idle_event.set()

        # Win32-compat attributes expected by ok-script helpers
        self.hwnd = 0
        self.x_offset = 0
        self.y_offset = 0
        self.exe_full_path = ""

        # Background threads for /events WS and optional /video WS
        self._bg_stop = threading.Event()
        self._events_thread: threading.Thread | None = None
        self._game_data_handler: Callable[[dict[str, Any], CgmSidecarHttpClient, str], Any] | None = None
        self._on_session_ended: Callable[[str], None] | None = None

    def begin_input_action(self) -> None:
        with self._input_active_lock:
            self._input_active_count += 1
            self._input_idle_event.clear()

    def end_input_action(self) -> None:
        with self._input_active_lock:
            self._input_active_count = max(0, self._input_active_count - 1)
            if self._input_active_count == 0:
                self._input_idle_event.set()
        self._last_frame_ts = 0.0

    def invalidate_capture_throttle(self) -> None:
        self._last_frame_ts = 0.0

    def get_abs_cords(self, x: int, y: int) -> tuple[int, int]:
        return int(x), int(y)

    def clickable(self) -> bool:
        return self.connected()

    def connected(self) -> bool:
        return bool(
            not self._closed
            and self.session_id
            and self._session_state not in ("ended", "error", "closed")
        )

    @property
    def frame_source(self) -> str:
        return self._frame_source if self.connected() else "none"

    @property
    def last_http_error(self) -> tuple[int, str, float] | None:
        return self._last_http_error

    @property
    def video_color_space(self) -> dict[str, Any] | None:
        return dict(self._video_color_space) if isinstance(self._video_color_space, dict) else None

    def get_current_url(self) -> str:
        return str(self.config.get("url") or DEFAULT_CLOUD_URL)

    def start_browser(self) -> None:
        """Compatibility hook for ok-script StartController/DeviceManager."""
        if not self.connected():
            raise CaptureException("Native WebRTC session is not started or has disconnected.")

    def start_session(
        self,
        welink_config: dict[str, Any],
        *,
        game_data_handler: Callable[[dict[str, Any], CgmSidecarHttpClient, str], Any] | None = None,
        on_session_ended: Callable[[str], None] | None = None,
        connect_timeout: float = 45.0,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Create WeLink session on ``cgm-webrtc`` sidecar, bind events WS, and wait until streaming."""
        self._closed = False
        self._bg_stop.clear()
        self._ended_reason = ""
        self._game_data_handler = game_data_handler
        self._on_session_ended = on_session_ended

        ws_url_str = str(welink_config.get("ws_url") or "").strip()
        if ws_url_str.rstrip("/").endswith("/ws-proxy") and not _has_welink_endpoint(welink_config):
            raise CaptureException(
                "原生云游戏调度缺少有效游戏服地址 (gs_url/gs_ip 为空)，无法连接 WeLink ws-proxy"
            )

        w, h = self._size
        req_payload = {
            "game_id": "okef",
            "account_tag": self.account_tag,
            "protocol": "welink",
            "width": w,
            "height": h,
            "enable_audio": False,
            "welink": dict(welink_config),
        }
        created = self.sidecar.create_session(req_payload)
        self.session_id = str(created["session_id"])
        self._session_state = str(created.get("state") or "connecting")
        logger.info(
            "Created cgm-webrtc native session %s (protocol=%s, state=%s, size=%dx%d, gs_url=%s, port=%s)",
            self.session_id,
            created.get("protocol", "welink"),
            self._session_state,
            w,
            h,
            str(welink_config.get("gs_url") or "(multi-isp)"),
            welink_config.get("webrtc_port") or welink_config.get("gs_port") or 0,
        )

        # Start /events WebSocket listener immediately so early RequestLaunchInfo/RequestLogin RPCs are answered
        self._start_events_listener()

        # Poll /status until state == "streaming"
        deadline = time.monotonic() + max(2.0, float(connect_timeout))
        last_status: dict[str, Any] = dict(created)
        while time.monotonic() < deadline:
            if (stop_event is not None and stop_event.is_set()) or (
                self.exit_event is not None and self.exit_event.is_set()
            ):
                self.close()
                raise RuntimeError("原生云游戏连接已中止")
            try:
                st = self.sidecar.get_status(self.session_id, timeout=3.0)
                if st:
                    last_status = st
                    self._apply_status_snapshot(st)
            except Exception as err:
                logger.debug("Polling native session %s status failed: %s", self.session_id, err)

            if self._session_state == "streaming":
                return last_status
            if self._session_state in ("ended", "error"):
                reason = self._ended_reason or str(last_status.get("last_error") or self._session_state)
                self.close()
                raise CaptureException(f"原生云游戏会话建立失败 ({self._session_state}): {reason}")
            time.sleep(0.25)

        self.close()
        raise CaptureException(f"等待原生云游戏流就绪超时 ({int(connect_timeout)}s, state={self._session_state})")

    def _apply_status_snapshot(self, st: dict[str, Any]) -> None:
        if not isinstance(st, dict):
            return
        state = str(st.get("state") or "").strip().lower()
        if state:
            self._session_state = state
        ended_reason = str(st.get("ended_reason") or st.get("last_error") or "").strip()
        if ended_reason and state in ("ended", "error"):
            self._ended_reason = ended_reason
        w = int(st.get("width") or 0)
        h = int(st.get("height") or 0)
        if w > 0 and h > 0:
            self._size = (w, h)
        cs = st.get("color_space")
        if isinstance(cs, str) and cs:
            self._video_color_space = {"matrix": cs, "width": self._size[0], "height": self._size[1]}
        elif isinstance(cs, dict):
            self._video_color_space = dict(cs)

    def _start_events_listener(self) -> None:
        if not self.session_id:
            return
        if self._events_thread is not None and self._events_thread.is_alive():
            return

        def _worker() -> None:
            try:
                asyncio.run(self._events_ws_loop())
            except Exception as err:
                logger.debug("Native events WS thread exited: %s", err)

        self._events_thread = threading.Thread(
            target=_worker,
            daemon=True,
            name=f"NativeEventsWS-{self.session_id[:8]}",
        )
        self._events_thread.start()

    async def _events_ws_loop(self) -> None:
        try:
            import websockets
        except ImportError:
            logger.debug("websockets package unavailable; skipping /events WS listener.")
            return

        ws_uri = self.sidecar.ws_url(f"/api/sessions/{self.session_id}/events")
        while not self._bg_stop.is_set() and not self._closed and self.session_id:
            try:
                async with websockets.connect(
                    ws_uri,
                    open_timeout=5.0,
                    close_timeout=2.0,
                    ping_interval=20.0,
                ) as ws:
                    while not self._bg_stop.is_set() and not self._closed:
                        try:
                            raw_msg = await asyncio.wait_for(ws.recv(), timeout=1.0)
                        except asyncio.TimeoutError:
                            continue
                        if isinstance(raw_msg, bytes):
                            raw_msg = raw_msg.decode("utf-8", errors="replace")
                        try:
                            event = json.loads(raw_msg)
                        except Exception:
                            continue
                        if not isinstance(event, dict):
                            continue
                        self._handle_sidecar_event(event)
            except Exception as err:
                if self._bg_stop.is_set() or self._closed:
                    break
                logger.debug("Native /events WS reconnect after error: %s", err)
                await asyncio.sleep(0.5)

    def _handle_sidecar_event(self, event: dict[str, Any]) -> None:
        ev_type = str(event.get("type") or event.get("event") or "").strip().lower()
        state = str(event.get("state") or "").strip().lower()
        if ev_type in ("session_ended", "ended", "error", "disconnected") or state in ("ended", "error"):
            reason = str(
                event.get("ended_reason")
                or event.get("reason")
                or event.get("payload")
                or event.get("last_error")
                or event.get("message")
                or state
                or ev_type
            ).strip()
            self._session_state = "error" if (ev_type == "error" or state == "error") else "ended"
            self._ended_reason = reason
            logger.warning("Native session %s ended via event (%s): %s", self.session_id, ev_type or state, reason)
            if callable(self._on_session_ended):
                try:
                    self._on_session_ended(reason)
                except Exception:
                    pass
            return

        if ev_type == "proto_ready":
            handler = self._game_data_handler
            if callable(handler) and self.session_id:
                try:
                    handler(event, self.sidecar, self.session_id)
                except Exception as err:
                    logger.warning("Handling native proto_ready event failed: %s", err)
            return

        is_game_data = ev_type in ("game_data", "gamedata", "game_data_with_key") or (
            ev_type == "" and bool(event.get("key") or event.get("data_key"))
        )
        if is_game_data and (
            event.get("key")
            or event.get("data_key")
            or event.get("payload") is not None
            or event.get("data") is not None
        ):
            handler = self._game_data_handler
            if callable(handler) and self.session_id:
                try:
                    handler(event, self.sidecar, self.session_id)
                except Exception as err:
                    logger.warning("Handling native game_data event failed: %s", err)

    # ── Frame capture (OK-EF BaseCaptureMethod interface) ──

    def fetch_frame_via_ws(self, *, timeout: float = 2.0) -> Any | None:
        """Fetch a single CGMF BGR24 frame from ``WS /api/sessions/{id}/video``."""
        if not self.connected():
            return None

        async def _once() -> tuple[Any | None, int, int, int]:
            import websockets

            ws_uri = self.sidecar.ws_url(f"/api/sessions/{self.session_id}/video")
            async with websockets.connect(ws_uri, open_timeout=timeout, close_timeout=1.0, max_size=32 * 1024 * 1024) as ws:
                await ws.send("REQ")
                raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
                if isinstance(raw, (bytes, bytearray)):
                    return parse_cgmf_frame(raw)
                return None, 0, 0, 0

        try:
            frame, w, h, seq = asyncio.run(_once())
            if frame is not None:
                if w > 0 and h > 0:
                    self._size = (w, h)
                if seq > 0:
                    self._frame_seq = seq
                return frame
        except Exception as err:
            logger.debug("fetch_frame_via_ws failed: %s", err)
        return None

    def do_get_frame(self):
        return self.do_get_frame_wait(0)

    def do_get_frame_wait(self, timeout: float):
        if self.exit_event is not None and self.exit_event.is_set():
            return None
        if not self.connected():
            return None

        acquired = self._frame_lock.acquire(timeout=timeout) if timeout > 0 else self._frame_lock.acquire(False)
        if not acquired:
            raise CaptureBusyException("Native stream capture is busy")
        try:
            now = time.monotonic()
            if (
                self._max_capture_fps > 0
                and self._last_frame is not None
                and self._last_frame_ts > 0.0
                and (now - self._last_frame_ts) < (1.0 / self._max_capture_fps)
            ):
                return self._last_frame

            timeout_ms = max(250, min(5000, int(timeout * 1000))) if timeout > 0 else 2000
            frame = None
            video_transport = str(self.config.get("video_transport") or "http").strip().lower()
            if video_transport == "ws":
                frame = self.fetch_frame_via_ws(timeout=max(1.0, timeout_ms / 1000.0))
                if frame is not None:
                    self._frame_source = "Native WebRTC (CGMF)"
            if frame is None:
                try:
                    frame, w, h, seq, cs = self.sidecar.get_frame_bgr(
                        self.session_id,
                        wait_seq=0,
                        timeout_ms=timeout_ms,
                    )
                    if frame is not None:
                        if w > 0 and h > 0:
                            self._size = (w, h)
                        if seq > 0:
                            self._frame_seq = seq
                        if cs:
                            self._video_color_space = {"matrix": cs, "width": self._size[0], "height": self._size[1]}
                        self._frame_source = "Native WebRTC (BGR)"
                except Exception as err:
                    logger.debug("Native /frame.bgr fetch failed: %s", err)
                    if self._prefer_video_ws and video_transport != "ws":
                        frame = self.fetch_frame_via_ws(timeout=max(1.0, timeout_ms / 1000.0))
                        if frame is not None:
                            self._frame_source = "Native WebRTC (CGMF)"

            if frame is not None:
                self._last_frame = frame
                self._last_frame_ts = time.monotonic()
                return frame
            return self._last_frame
        finally:
            self._frame_lock.release()

    def capture_bgr(self) -> Any:
        try:
            frame = self.do_get_frame()
        except Exception:
            frame = self._last_frame
        return frame

    def capture_jpeg(self, quality: int = 75, width: int | None = 1280) -> bytes | None:
        if not self.connected():
            return None
        try:
            jpg = self.sidecar.get_frame_jpeg(self.session_id, quality=quality, width=width)
            if jpg:
                return jpg
        except Exception as err:
            logger.debug("Native /frame.jpg failed (%s); falling back to local BGR encode", err)

        bgr = self.capture_bgr()
        if bgr is None:
            return None
        try:
            import cv2

            img = bgr
            if width is not None and int(width) > 0 and img.shape[1] > int(width):
                new_w = int(width)
                new_h = max(1, int(round(img.shape[0] * (new_w / float(img.shape[1])))))
                img = cv2.resize(img, (new_w, new_h), interpolation=cv2.INTER_AREA)
            ok, enc = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), max(10, min(95, int(quality)))])
            return bytes(enc.tobytes()) if ok else None
        except Exception:
            return None

    def capture_png(self) -> bytes | None:
        bgr = self.capture_bgr()
        if bgr is None:
            return None
        try:
            import cv2

            ok, enc = cv2.imencode(".png", bgr)
            if ok:
                return bytes(enc.tobytes())
        except Exception:
            pass
        try:
            from PIL import Image

            buf = io.BytesIO()
            Image.fromarray(bgr[:, :, ::-1]).save(buf, format="PNG")
            return buf.getvalue()
        except Exception:
            return None

    def has_live_webrtc_video(self) -> bool:
        return self.connected() and self._session_state == "streaming"

    def focus_game_surface(self) -> bool:
        return self.connected()

    # ── Sidecar Health Watchdog ──

    def get_sidecar_status(self) -> dict[str, Any] | None:
        if not self.session_id or self._closed:
            return None
        try:
            st = self.sidecar.get_status(self.session_id, timeout=3.0)
            self._apply_status_snapshot(st)
            return st
        except requests.HTTPError as err:
            resp = getattr(err, "response", None)
            if resp is not None and resp.status_code == 404:
                self._session_state = "ended"
                self._ended_reason = "session_not_found"
            return None
        except Exception as err:
            logger.debug("Native sidecar status poll failed: %s", err)
            return None

    def check_runtime_session_health(self) -> dict[str, Any]:
        """Inspect sidecar ``state`` / ``ended_reason`` for in-task session watchdog."""
        if self._closed or not self.session_id:
            return {
                "healthy": False,
                "kind": "browser_closed",
                "marker": "native_session_closed",
                "reason": "原生云游戏会话已关闭",
            }
        if self._session_state in ("ended", "error"):
            reason = self._ended_reason or self._session_state
            return {
                "healthy": False,
                "kind": "session_ended",
                "marker": reason,
                "reason": f"原生云游戏会话已结束（{reason}）",
            }

        st = self.get_sidecar_status()
        if st is None:
            if self._session_state in ("ended", "error"):
                reason = self._ended_reason or self._session_state
                return {
                    "healthy": False,
                    "kind": "session_ended",
                    "marker": reason,
                    "reason": f"原生云游戏会话已结束（{reason}）",
                }
            return {
                "healthy": False,
                "kind": "connection_error",
                "marker": "sidecar_unreachable",
                "reason": "cgm-webrtc 侧车连接异常或无响应",
            }

        state = str(st.get("state") or self._session_state).strip().lower()
        ended_reason = str(st.get("ended_reason") or st.get("last_error") or self._ended_reason or "").strip()
        if state in ("ended", "error") or ended_reason:
            marker = ended_reason or state or "session_ended"
            return {
                "healthy": False,
                "kind": "session_ended",
                "marker": marker,
                "reason": f"原生云游戏会话已结束（{marker}）",
            }
        return {"healthy": True, "kind": "ok", "marker": "", "reason": ""}

    # ── Input forwarding (hooks.py & runtime.py operator_call contract) ──

    def send_input(self, payload: dict[str, Any]) -> bool:
        if not self.connected():
            return False
        self.begin_input_action()
        try:
            return self.sidecar.send_input(self.session_id, payload)
        except Exception as err:
            logger.warning("Native send_input(%s) failed: %s", payload.get("op"), err)
            return False
        finally:
            self.end_input_action()

    def remote_click(self, x: float, y: float, button: str = "left", delay_ms: int = 30) -> bool:
        btn = "right" if button == "right" else ("middle" if button == "middle" else "left")
        payload: dict[str, Any] = {
            "op": "mouse_click",
            "button": btn,
            "hold_ms": max(MIN_CLICK_HOLD_MS, int(delay_ms or 0)),
        }
        if float(x) >= 0 and float(y) >= 0:
            payload["x"] = int(round(float(x)))
            payload["y"] = int(round(float(y)))
        return self.send_input(payload)

    def remote_pointer(self, action: str, x: float, y: float, button: str = "left") -> bool:
        btn = "right" if button == "right" else ("middle" if button == "middle" else "left")
        act = str(action or "").strip().lower()
        if act == "move":
            return self.send_input({"op": "mouse_move", "x": int(round(float(x))), "y": int(round(float(y)))})
        if act == "down":
            payload: dict[str, Any] = {"op": "mouse_down", "button": btn}
            if float(x) >= 0 and float(y) >= 0:
                payload["x"] = int(round(float(x)))
                payload["y"] = int(round(float(y)))
            return self.send_input(payload)
        if act == "up":
            payload = {"op": "mouse_up", "button": btn}
            if float(x) >= 0 and float(y) >= 0:
                payload["x"] = int(round(float(x)))
                payload["y"] = int(round(float(y)))
            return self.send_input(payload)
        raise ValueError(f"Unsupported pointer action: {action}")

    def remote_drag(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        duration_ms: int = 350,
        steps: int = 16,
        button: str = "left",
    ) -> bool:
        if not self.connected():
            return False
        btn = "right" if button == "right" else ("middle" if button == "middle" else "left")
        n = max(4, min(60, int(steps)))
        fx1, fy1, fx2, fy2 = float(x1), float(y1), float(x2), float(y2)
        if not self.send_input({"op": "mouse_move", "x": int(round(fx1)), "y": int(round(fy1))}):
            return False
        if not self.send_input({"op": "mouse_down", "button": btn, "x": int(round(fx1)), "y": int(round(fy1))}):
            return False
        sleep_s = max(0.002, (max(0, int(duration_ms)) / 1000.0) / n)
        try:
            for i in range(1, n + 1):
                ratio = i / n
                mx = int(round(fx1 + (fx2 - fx1) * ratio))
                my = int(round(fy1 + (fy2 - fy1) * ratio))
                self.send_input({"op": "mouse_move", "x": mx, "y": my})
                if sleep_s > 0:
                    time.sleep(sleep_s)
        finally:
            self.send_input({"op": "mouse_up", "button": btn, "x": int(round(fx2)), "y": int(round(fy2))})
        return True

    def remote_wheel(self, x: float, y: float, delta_y: float = 0, delta_x: float = 0) -> bool:
        # Playwright/DOM delta_y < 0 scrolls UP; WeLink WHEEL_DELTA > 0 scrolls UP.
        dy = float(delta_y or 0.0)
        if dy == 0.0:
            return True
        wheel_delta = SCROLL_TICK_DELTA_PX if dy < 0 else -SCROLL_TICK_DELTA_PX
        ticks = max(1, min(SCROLL_MAX_TICKS, int(round(abs(dy) / float(SCROLL_TICK_DELTA_PX)))))
        payload: dict[str, Any] = {"op": "mouse_wheel", "delta": wheel_delta, "ticks": ticks}
        if float(x) >= 0 and float(y) >= 0:
            payload["x"] = int(round(float(x)))
            payload["y"] = int(round(float(y)))
        return self.send_input(payload)

    def remote_key(self, key: str, action: str = "press", delay_ms: int = 30) -> bool:
        act = str(action or "press").strip().lower()
        if act == "down":
            return self.send_input({"op": "key_down", "key": str(key)})
        if act == "up":
            return self.send_input({"op": "key_up", "key": str(key)})
        return self.send_input({"op": "key_press", "key": str(key), "hold_ms": max(MIN_KEY_HOLD_MS, int(delay_ms or 0))})

    def remote_type_text(self, text: str, delay_ms: int = 20) -> bool:
        if not self.connected():
            return False
        for ch in str(text or ""):
            if not self.remote_key(ch, action="press", delay_ms=max(20, int(delay_ms))):
                return False
        return True

    def remote_mouse_delta(
        self,
        dx: int,
        dy: int,
        *,
        steps: int = 5,
        delay: float = 0.005,
    ) -> bool:
        """Dispatch relative camera mouse deltas directly to sidecar ``mouse_move_rel``."""
        if not self.connected():
            return False
        abs_steps = max(1, int(steps))
        base_dx = int(dx) // abs_steps
        rem_dx = int(dx) - base_dx * abs_steps
        base_dy = int(dy) // abs_steps
        rem_dy = int(dy) - base_dy * abs_steps

        for idx in range(abs_steps):
            step_dx = base_dx + (1 if rem_dx > 0 else (-1 if rem_dx < 0 else 0))
            step_dy = base_dy + (1 if rem_dy > 0 else (-1 if rem_dy < 0 else 0))
            if rem_dx > 0:
                rem_dx -= 1
            elif rem_dx < 0:
                rem_dx += 1
            if rem_dy > 0:
                rem_dy -= 1
            elif rem_dy < 0:
                rem_dy += 1
            if step_dx == 0 and step_dy == 0:
                continue
            if not self.send_input({"op": "mouse_move_rel", "dx": step_dx, "dy": step_dy}):
                return False
            if delay > 0 and idx + 1 < abs_steps:
                time.sleep(float(delay))
        return True

    def reload_page(self) -> bool:
        return False

    def goto_url(self, url: str) -> bool:
        return False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._bg_stop.set()
        sid = self.session_id
        self.session_id = ""
        self._session_state = "closed"
        if sid:
            try:
                self.sidecar.delete_session(sid, timeout=5.0)
                logger.info("Closed cgm-webrtc native session %s", sid)
            except Exception as err:
                logger.debug("Deleting native session %s failed: %s", sid, err)
        ev_thread = self._events_thread
        self._events_thread = None
        if ev_thread is not None and ev_thread.is_alive() and threading.current_thread() is not ev_thread:
            ev_thread.join(timeout=2.0)
        if self._owns_sidecar:
            self.sidecar.close()
        self._last_frame = None
        self._last_frame_ts = 0.0


# ── NativeStreamInteraction (Drop-in replacement for EfBrowserInteraction) ──

try:
    from ok.device.interaction_methods.base import BaseInteraction as _OkBaseInteraction
except ImportError:

    class _OkBaseInteraction:  # type: ignore[no-redef]
        KEY_LOG_INTERVAL = 1.0

        def __init__(self, capture: Any):
            self.capture = capture
            self._last_key_log_times: dict[str, float] = {}

        def should_capture(self) -> bool:
            return True

        def on_run(self) -> None:
            pass

        def on_destroy(self) -> None:
            pass

        def back(self) -> None:
            self.send_key("esc")


class NativeStreamInteraction(_OkBaseInteraction):
    """EfBrowserInteraction-compatible input controller sending direct sidecar commands."""

    key_down_rejections = 0

    _KEY_ALIASES: dict[str, str] = {
        "escape": "Escape",
        "esc": "Escape",
        "return": "Enter",
        "enter": "Enter",
        "space": "Space",
        "backspace": "Backspace",
        "tab": "Tab",
        "left": "ArrowLeft",
        "right": "ArrowRight",
        "up": "ArrowUp",
        "down": "ArrowDown",
        "shift": "ShiftLeft",
        "lshift": "ShiftLeft",
        "rshift": "ShiftRight",
        "ctrl": "ControlLeft",
        "control": "ControlLeft",
        "lctrl": "ControlLeft",
        "rctrl": "ControlRight",
        "alt": "AltLeft",
        "lalt": "AltLeft",
        "ralt": "AltRight",
        "f1": "F1",
        "f2": "F2",
        "f3": "F3",
        "f4": "F4",
        "f5": "F5",
        "f6": "F6",
        "f7": "F7",
        "f8": "F8",
        "f9": "F9",
        "f10": "F10",
        "f11": "F11",
        "f12": "F12",
    }

    def __init__(self, capture: Any):
        super().__init__(capture)
        self.capture = capture
        self.cursor_position = None
        self.activated = True
        self.key_map = dict(self._KEY_ALIASES)
        self._pressed_keys: dict[str, int] = {}
        self._mouse_button_down = False

    def should_capture(self) -> bool:
        return True

    def on_run(self) -> None:
        self.activated = True

    def on_destroy(self) -> None:
        for key in list(self._pressed_keys.keys()):
            try:
                self.send_key_up(key)
            except Exception:
                pass
        self._pressed_keys.clear()
        if self._mouse_button_down:
            try:
                self.mouse_up()
            except Exception:
                pass
            self._mouse_button_down = False

    def back(self) -> None:
        self.send_key("esc")

    def swipe(
        self,
        from_x: int,
        from_y: int,
        to_x: int,
        to_y: int,
        duration: float,
        settle_time: float = 0,
    ) -> None:
        self.smooth_drag((int(from_x), int(from_y)), (int(to_x), int(to_y)), duration=max(0.05, float(duration or 0.12)))
        if settle_time and settle_time > 0:
            time.sleep(float(settle_time))

    def input_text(self, text: str) -> None:
        for ch in str(text or ""):
            if ch:
                self.send_key(ch)

    def activate(self, hwnd: Any = None) -> None:
        self.activated = True

    def try_activate(self) -> None:
        self.activated = True

    def try_unclip(self, hwnd: Any = None) -> None:
        pass

    def send(self, msg: Any, wparam: Any, lparam: Any) -> None:
        pass

    def _map_key(self, key: Any) -> str:
        raw = str(key or "").strip()
        low = raw.lower()
        if low in self.key_map:
            return self.key_map[low]
        if len(raw) == 1:
            return low
        return raw

    def _normalize_key(self, key: Any) -> str:
        k = str(key).lower()
        return "esc" if k in ("esc", "escape") else k

    def send_key(self, key: Any, down_time: float = 0.02) -> None:
        mapped = self._map_key(key)
        hold_ms = max(MIN_KEY_HOLD_MS, int(round(float(down_time or 0.0) * 1000.0)))
        self.capture.send_input({"op": "key_press", "key": mapped, "hold_ms": hold_ms})

    def send_key_down(self, key: Any, activate: bool = True, foreground: bool = False) -> bool:
        mapped = self._map_key(key)
        ok = self.capture.send_input({"op": "key_down", "key": mapped})
        norm = self._normalize_key(key)
        self._pressed_keys[norm] = self._pressed_keys.get(norm, 0) + 1
        return bool(ok)

    def send_key_up(self, key: Any, foreground: bool = False) -> None:
        norm = self._normalize_key(key)
        if norm in self._pressed_keys:
            self._pressed_keys[norm] -= 1
            if self._pressed_keys[norm] <= 0:
                del self._pressed_keys[norm]
        mapped = self._map_key(key)
        self.capture.send_input({"op": "key_up", "key": mapped})

    def move(self, x: int, y: int) -> None:
        self.capture.send_input({"op": "mouse_move", "x": int(x), "y": int(y)})

    def scroll(self, x: int, y: int, scroll_amount: int) -> None:
        raw_amount = int(scroll_amount)
        ticks = min(abs(raw_amount), SCROLL_MAX_TICKS)
        if ticks <= 0:
            return
        # Positive scroll_amount = UP (+120); negative = DOWN (-120)
        delta = SCROLL_TICK_DELTA_PX if raw_amount > 0 else -SCROLL_TICK_DELTA_PX
        payload: dict[str, Any] = {"op": "mouse_wheel", "delta": delta, "ticks": ticks}
        if int(x) != -1 and int(y) != -1:
            payload["x"] = int(x)
            payload["y"] = int(y)
        else:
            payload["x"] = max(1, int(getattr(self.capture, "width", 1920) or 1920) // 2)
            payload["y"] = max(1, int(getattr(self.capture, "height", 1080) or 1080) // 2)
        self.capture.send_input(payload)

    def mouse_down(self, x: int = -1, y: int = -1, name: Any = None, key: str = "left") -> None:
        button = "right" if key == "right" else ("middle" if key == "middle" else "left")
        payload: dict[str, Any] = {"op": "mouse_down", "button": button}
        if int(x) != -1 and int(y) != -1:
            payload["x"] = int(x)
            payload["y"] = int(y)
        self.capture.send_input(payload)
        self._mouse_button_down = True

    def mouse_up(self, name: Any = None, key: str = "left") -> None:
        if name in ("left", "right", "middle") and key == "left":
            key = str(name)
        button = "right" if key == "right" else ("middle" if key == "middle" else "left")
        self.capture.send_input({"op": "mouse_up", "button": button})
        self._mouse_button_down = False

    def click(
        self,
        x: int = -1,
        y: int = -1,
        move_back: bool = False,
        name: Any = None,
        down_time: float = 0.01,
        move: bool = True,
        key: str = "left",
    ) -> None:
        button = "right" if key == "right" else ("middle" if key == "middle" else "left")
        hold_ms = max(MIN_CLICK_HOLD_MS, int(round(float(down_time or 0.0) * 1000.0)))
        payload: dict[str, Any] = {"op": "mouse_click", "button": button, "hold_ms": hold_ms}
        if int(x) != -1 and int(y) != -1:
            payload["x"] = int(x)
            payload["y"] = int(y)
        self.capture.send_input(payload)

    def send_mouse_delta(self, dx: int, dy: int, *, steps: int = 5, delay: float = 0.005) -> bool:
        return bool(self.capture.remote_mouse_delta(dx, dy, steps=steps, delay=delay))

    def smooth_drag(self, start: tuple[int, int], end: tuple[int, int], duration: float = 0.12) -> bool:
        return bool(
            self.capture.remote_drag(
                start[0],
                start[1],
                end[0],
                end[1],
                duration_ms=max(30, int(duration * 1000)),
                steps=max(4, int(duration * 60)),
            )
        )


# ── NativeCloudSessionManager (Task-session companion for HeadlessRuntime) ──


class NativeCloudSessionManager:
    """Orchestrates HypergryphCloudHttpClient + NativeStreamCaptureMethod for browserless task runs."""

    def __init__(
        self,
        *,
        capture: NativeStreamCaptureMethod,
        http_client: HypergryphCloudHttpClient,
        settings_getter: Callable[[], dict[str, Any]],
    ):
        self._capture = capture
        self.http_client = http_client
        self._settings_getter = settings_getter
        self._lock = threading.Lock()
        self.state: str = "stopped"
        self.detail: str = ""
        self.url: str = DEFAULT_CLOUD_URL
        self.queue_info: dict[str, Any] | None = None
        self.maintenance_info: dict[str, Any] | None = None
        self.cloud_quota: dict[str, Any] = default_cloud_quota()
        self.last_checked_at: float = 0.0

    def reset_maintenance(self) -> None:
        with self._lock:
            self.maintenance_info = None
            if self.state == "maintenance":
                self.state = "loading"

    def get_status(self) -> dict[str, Any]:
        connected = bool(self._capture.connected())
        with self._lock:
            eff_state = self.state if connected or self.state in ("in_queue", "maintenance") else "stopped"
            return {
                "state": eff_state,
                "transport_mode": "native",
                "connected": connected,
                "logged_in": eff_state in ("logged_in_lobby", "in_queue", "in_game"),
                "frame_source": self._capture.frame_source,
                "url": self.url,
                "detail": self.detail,
                "queue": self.queue_info,
                "maintenance": self.maintenance_info,
                "cloud_quota": dict(self.cloud_quota),
                "last_checked_at": self.last_checked_at,
                "session_id": self._capture.session_id,
            }

    def inspect_state(self) -> dict[str, Any]:
        self.check_runtime_session_health()
        return self.get_status()

    def enter_game(
        self,
        *,
        timeout: float | None = None,
        stop_event: threading.Event | None = None,
        account_tag: str = "default",
        on_quota: Callable[[dict[str, Any]], None] | None = None,
        poll_interval: float = 5.0,
        backoff_21002: float = 10.0,
    ) -> dict[str, Any]:
        cloud_cfg = (self._settings_getter() or {}).get("cloud") or {}
        max_wait = float(timeout if timeout is not None else cloud_cfg.get("queue_timeout", 3600))

        with self._lock:
            self.state = "loading"
            self.detail = "原生协议：正在校验 Hypergryph 登录态..."
            self.last_checked_at = time.time()

        self.http_client.authenticate()

        # Quota / wallet check before dispatch
        try:
            quota = self.http_client.get_wallet_info()
            with self._lock:
                self.cloud_quota = dict(quota)
            if quota.get("checked") and callable(on_quota):
                on_quota(dict(quota))
            if quota.get("exhausted") is True:
                raise CloudPlaytimeExhaustedError(CLOUD_NO_PLAYTIME_MESSAGE, cloud_quota=quota)
        except CloudPlaytimeExhaustedError:
            raise
        except ServerMaintenanceError:
            with self._lock:
                self.state = "maintenance"
                self.detail = "服务器维护中"
            raise
        except CloudLoginRequiredError:
            with self._lock:
                self.state = "need_login"
                self.detail = "登录态已过期"
            raise
        except Exception as err:
            logger.warning("Native wallet_info query failed (%s); continuing dispatch", err)

        def _on_queue(q_info: dict[str, Any]) -> None:
            with self._lock:
                self.state = "in_queue"
                self.queue_info = dict(q_info)
                self.detail = f"原生协议排队中 (seat={q_info.get('queuing_seat_no')}/{q_info.get('queuing_size')})"
                self.last_checked_at = time.time()

        welink_cfg = self.http_client.dispatch_and_wait(
            timeout=max_wait,
            poll_interval=poll_interval,
            backoff_21002=backoff_21002,
            stop_event=stop_event,
            on_queue_update=_on_queue,
        )

        with self._lock:
            self.state = "loading"
            self.queue_info = None
            self.detail = "原生协议：正在通过 cgm-webrtc 建立 WeLink 会话..."
            self.last_checked_at = time.time()

        def _on_ended(reason: str) -> None:
            with self._lock:
                self.state = "disconnected"
                self.detail = f"原生云游戏会话已结束（{reason}）"
                self.last_checked_at = time.time()

        self._capture.start_session(
            welink_cfg,
            game_data_handler=self.http_client.handle_game_data_event,
            on_session_ended=_on_ended,
            stop_event=stop_event,
        )

        with self._lock:
            self.state = "in_game"
            self.detail = "原生协议 WeLink 推流中"
            self.last_checked_at = time.time()
        return {"ok": True, "state": "in_game", "message": "已通过原生协议进入《云·终末地》"}

    def check_runtime_session_health(self) -> dict[str, Any]:
        health = self._capture.check_runtime_session_health()
        if health.get("healthy") is False:
            with self._lock:
                self.state = "disconnected"
                self.detail = str(health.get("reason") or "原生云游戏会话已断开")
                self.last_checked_at = time.time()
        return health

    def exit_game(self, *, timeout: float = 2.5) -> bool:
        try:
            if self.http_client.queue_info:
                self.http_client.cancel_session()
        except Exception:
            pass
        try:
            self._capture.close()
        except Exception:
            pass
        try:
            self.http_client.close()
        except Exception:
            pass
        with self._lock:
            self.state = "stopped"
            self.queue_info = None
            self.detail = "原生云游戏会话已退出"
            self.last_checked_at = time.time()
        return True
