"""EfInteraction-compatible BrowserInteraction subclass for ok-end-field headless cloud mode."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

logger = logging.getLogger("headless_cloud.browser_interaction")

try:
    from ok.device.interaction_methods.browser import BrowserInteraction as _OkBrowserInteraction
except ImportError:
    try:
        from ok.device.interaction import BrowserInteraction as _OkBrowserInteraction  # type: ignore[no-redef]
    except ImportError:

        class _OkBrowserInteraction:  # type: ignore[no-redef]
            def __init__(self, capture: Any):
                self.capture = capture
                self.key_map: dict[str, str] = {}

            def _map_key(self, key: Any) -> str:
                return str(key)

            def _run_action(self, action_coro: Any) -> Any:
                if hasattr(self.capture, "run_in_loop"):
                    return self.capture.run_in_loop(action_coro)
                return None


class EfBrowserInteraction(_OkBrowserInteraction):
    """Bridges ok-script BrowserInteraction and ok-end-field EfInteraction call contracts."""

    key_down_rejections = 0

    def __init__(self, capture: Any):
        super().__init__(capture)
        self.cursor_position = None
        self.activated = True
        self._pressed_keys: dict[str, int] = {}
        self._mouse_button_down = False
        # Extra key aliases used by ok-end-field tasks (e.g. EfInteraction._convert_key)
        extra_map = {
            "escape": "Escape",
            "esc": "Escape",
            "lshift": "ShiftLeft",
            "rshift": "ShiftRight",
            "lctrl": "ControlLeft",
            "rctrl": "ControlRight",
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
        if isinstance(getattr(self, "key_map", None), dict):
            self.key_map.update(extra_map)
        else:
            self.key_map = extra_map

    def activate(self, hwnd: Any = None) -> None:
        self.activated = True

    def try_activate(self) -> None:
        self.activated = True

    def try_unclip(self, hwnd: Any = None) -> None:
        pass

    def send(self, msg: Any, wparam: Any, lparam: Any) -> None:
        pass

    def _normalize_key(self, key: Any) -> str:
        k = str(key).lower()
        return "esc" if k in ("esc", "escape") else k

    def send_key_down(self, key: Any, activate: bool = True, foreground: bool = False) -> bool:
        mapped_key = self._map_key(key)

        async def _act() -> None:
            await self.capture.page.keyboard.down(mapped_key)

        self._run_action(_act())
        norm = self._normalize_key(key)
        self._pressed_keys[norm] = self._pressed_keys.get(norm, 0) + 1
        return True

    def send_key_up(self, key: Any, foreground: bool = False) -> None:
        norm = self._normalize_key(key)
        if norm in self._pressed_keys:
            self._pressed_keys[norm] -= 1
            if self._pressed_keys[norm] <= 0:
                del self._pressed_keys[norm]
        mapped_key = self._map_key(key)

        async def _act() -> None:
            await self.capture.page.keyboard.up(mapped_key)

        self._run_action(_act())

    def mouse_down(self, x: int = -1, y: int = -1, name: Any = None, key: str = "left") -> None:
        button = "right" if key == "right" else ("middle" if key == "middle" else "left")

        async def _act() -> None:
            if x != -1 and y != -1:
                await self.capture.page.mouse.move(x, y)
            await self.capture.page.mouse.down(button=button)

        self._run_action(_act())
        self._mouse_button_down = True

    def mouse_up(self, name: Any = None, key: str = "left") -> None:
        # Handle both BrowserInteraction.mouse_up(key="left") and EfInteraction.mouse_up(name=None, key="right")
        if name in ("left", "right", "middle") and key == "left":
            key = str(name)
        button = "right" if key == "right" else ("middle" if key == "middle" else "left")

        async def _act() -> None:
            await self.capture.page.mouse.up(button=button)

        self._run_action(_act())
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

        async def _act() -> None:
            if x != -1 and y != -1:
                await self.capture.page.mouse.click(x, y, button=button, delay=max(1.0, down_time * 1000))
            else:
                await self.capture.page.mouse.down(button=button)
                await asyncio.sleep(max(0.001, down_time))
                await self.capture.page.mouse.up(button=button)

        self._run_action(_act())

    def send_mouse_delta(self, dx: int, dy: int, *, steps: int = 5, delay: float = 0.005) -> bool:
        if hasattr(self.capture, "remote_mouse_delta"):
            return bool(self.capture.remote_mouse_delta(dx, dy, steps=steps, delay=delay))
        return False

    def smooth_drag(self, start: tuple[int, int], end: tuple[int, int], duration: float = 0.12) -> bool:
        if hasattr(self.capture, "remote_drag"):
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
        time.sleep(max(0.0, duration))
        return False
