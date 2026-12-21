"""OK-EF (ok-end-field) Headless Cloud Gaming Plugin (zero-invasion drop-in package).

Provides Windows headless & Linux/Docker cloud gaming support for ok-end-field
against https://endfield.hypergryph.com/cloud without modifying any upstream files.
"""

from __future__ import annotations

__all__ = [
    "PLUGIN_NAME",
    "PLUGIN_VERSION",
    "EXIT_OK",
    "EXIT_ERROR",
    "EXIT_CANCELLED",
    "EXIT_MAINTENANCE",
    "EXIT_LOGIN_REQUIRED",
    "EXIT_NO_PLAYTIME",
    "HeadlessCloudError",
    "ServerMaintenanceError",
    "CloudLoginRequiredError",
    "CloudPlaytimeExhaustedError",
    "CloudSessionDisconnectedError",
    "LlmVisionError",
]

PLUGIN_NAME = "headless_cloud"
PLUGIN_VERSION = "1.0.0"

# Standardized CLI exit codes for cron / external orchestration
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CANCELLED = 130
EXIT_MAINTENANCE = 20
EXIT_LOGIN_REQUIRED = 21
EXIT_NO_PLAYTIME = 22


class HeadlessCloudError(RuntimeError):
    """Base exception for the headless cloud plugin."""


class ServerMaintenanceError(HeadlessCloudError):
    """Raised when cloud platform or game server maintenance is detected."""

    def __init__(self, message: str, detail: str = "", screenshot_path: str = ""):
        super().__init__(message)
        self.detail = detail
        self.screenshot_path = screenshot_path


class CloudLoginRequiredError(HeadlessCloudError):
    """Raised when cloud session is missing/expired and requires login."""


class CloudPlaytimeExhaustedError(HeadlessCloudError):
    """Raised when cloud account has no active pass and 0 remaining playtime."""

    def __init__(self, message: str, cloud_quota: dict | None = None):
        super().__init__(message)
        self.cloud_quota: dict = dict(cloud_quota) if isinstance(cloud_quota, dict) else {}


class CloudSessionDisconnectedError(HeadlessCloudError):
    """Raised when the cloud game session disconnects or is kicked mid-task."""

    def __init__(self, message: str, detail: str = ""):
        super().__init__(message)
        self.detail = detail


class LlmVisionError(HeadlessCloudError):
    """Raised when multimodal LLM vision request fails or returns invalid output."""
