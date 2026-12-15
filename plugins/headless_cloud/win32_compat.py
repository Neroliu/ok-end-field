"""Lightweight Win32 & headless Qt compatibility shim for running ok-script & ok-end-field on Linux/macOS.

Activated when ``sys.platform != 'win32'`` (or when PySide6/qfluentwidgets are absent in headless mode).
Installed BEFORE importing ``ok`` or ``src.*`` so upstream Windows/Qt-centric modules import cleanly
without modifying any upstream source files.
"""

from __future__ import annotations

import ctypes
import importlib.util
import logging
import os
import sys
import tempfile
import types
from pathlib import Path
from typing import Any

logger = logging.getLogger("headless_cloud.win32_compat")

_INSTALLED = False
_LOCK_FD: int | None = None


def _resolve_compat_base_dir() -> Path:
    """Resolve writable runtime/cache directory outside repo_dir when configured."""
    for env_key in ("OKEF_RUNTIME_DIR", "OKEF_LOGS_DIR"):
        raw = (os.environ.get(env_key) or "").strip()
        if raw:
            return Path(raw).resolve() / ".runtime"
    return Path(tempfile.gettempdir()) / "okef_headless_runtime"


class _NoOpCallable:
    """Safe callable stub returning neutral values for unused Win32/GUI API calls."""

    def __init__(self, name: str, return_value: Any = 0):
        self._name = name
        self._return_value = return_value
        self.argtypes = None
        self.restype = None

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self._return_value

    def __getattr__(self, item: str) -> Any:
        if item.startswith("__") and item.endswith("__"):
            raise AttributeError(item)
        return _NoOpCallable(f"{self._name}.{item}")


class _FakeWinDLL:
    """Stub for ctypes.windll / ctypes.WinDLL on non-Windows platforms."""

    def __init__(self, name: str = "windll", *args: Any, **kwargs: Any):
        self._name = name

    def __getattr__(self, item: str) -> Any:
        if item.startswith("__") and item.endswith("__"):
            raise AttributeError(item)
        if self._name == "windll":
            return _FakeWinDLL(item)
        return _NoOpCallable(f"{self._name}.{item}", return_value=0)


class _StubModule(types.ModuleType):
    """Module stub returning safe defaults for Win32 constants and functions."""

    def __init__(self, name: str, attrs: dict[str, Any] | None = None):
        super().__init__(name)
        self.__path__ = []  # allow submodule imports if accessed as package
        if attrs:
            for k, v in attrs.items():
                setattr(self, k, v)

    def __getattr__(self, item: str) -> Any:
        if item.startswith("__") and item.endswith("__"):
            raise AttributeError(item)
        if item.isupper():
            return 0
        return _NoOpCallable(f"{self.__name__}.{item}", return_value=0)


class _DummySignalInstance:
    def connect(self, *args: Any, **kwargs: Any) -> None:
        pass

    def disconnect(self, *args: Any, **kwargs: Any) -> None:
        pass

    def emit(self, *args: Any, **kwargs: Any) -> None:
        pass


class _DummySignalDescriptor:
    def __init__(self, *args: Any, **kwargs: Any):
        pass

    def __get__(self, instance: Any, owner: Any = None) -> Any:
        if instance is None:
            return self
        return _DummySignalInstance()


class _DummyBase:
    """Generic base class that upstream Qt / FluentIcon subclasses can safely inherit from."""

    def __init__(self, *args: Any, **kwargs: Any):
        pass

    def __getattr__(self, item: str) -> Any:
        if item.startswith("__") and item.endswith("__"):
            raise AttributeError(item)
        return _NoOpCallable(f"{type(self).__name__}.{item}", return_value=None)


class _DummyQObject(_DummyBase):
    def __init__(self, parent: Any = None, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._parent = parent


class _DummyQWidget(_DummyQObject):
    def update(self, *args: Any, **kwargs: Any) -> None:
        pass

    def show(self) -> None:
        pass

    def hide(self) -> None:
        pass

    def close(self) -> bool:
        return True


class _DummyQIcon(_DummyBase):
    Normal = 0
    Disabled = 1
    Active = 2
    Selected = 3


class _DummyQIconEngine(_DummyBase):
    pass


class _DummyQMovie(_DummyQObject):
    CacheAll = 1
    Running = 2
    NotRunning = 0

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.frameChanged = _DummySignalInstance()

    def state(self) -> int:
        return self.NotRunning

    def currentPixmap(self) -> "_DummyQPixmap":
        return _DummyQPixmap()


class _DummyQPixmap(_DummyBase):
    def isNull(self) -> bool:
        return True

    def scaled(self, *args: Any, **kwargs: Any) -> "_DummyQPixmap":
        return self


class _DummyQRectF(_DummyBase):
    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)

    def toRect(self) -> "_DummyQRectF":
        return self

    def isEmpty(self) -> bool:
        return True

    def x(self) -> int:
        return 0

    def y(self) -> int:
        return 0

    def width(self) -> int:
        return 0

    def height(self) -> int:
        return 0


class _DummyQSize(_DummyBase):
    def __init__(self, w: int = 0, h: int = 0):
        self._w = w
        self._h = h

    def width(self) -> int:
        return self._w

    def height(self) -> int:
        return self._h


class _DummyQPoint(_DummyBase):
    def __init__(self, x: int = 0, y: int = 0):
        self._x = x
        self._y = y

    def x(self) -> int:
        return self._x

    def y(self) -> int:
        return self._y


class _DummyQTimer(_DummyQObject):
    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.timeout = _DummySignalInstance()

    @staticmethod
    def singleShot(_ms: int, _cb: Any = None) -> None:
        pass


class _DummyQt:
    KeepAspectRatio = 1
    SmoothTransformation = 1
    AlignCenter = 0x0084
    AlignLeft = 0x0001
    AlignRight = 0x0002
    FramelessWindowHint = 0x00000800
    WindowStaysOnTopHint = 0x00040000
    Tool = 0x0000000B
    WindowTransparentForInput = 0x00080000
    WA_TranslucentBackground = 120
    WA_TransparentForMouseEvents = 51

    def __getattr__(self, item: str) -> Any:
        if item.startswith("__") and item.endswith("__"):
            raise AttributeError(item)
        return 0


class _DummyFluentIconBase(_DummyBase):
    def path(self, theme: Any = None) -> str:
        return ""

    def icon(self, theme: Any = None, color: Any = None) -> _DummyQIcon:
        return _DummyQIcon()

    def render(self, *args: Any, **kwargs: Any) -> None:
        pass


class _DummyFluentIconMeta(type):
    def __getattr__(cls, item: str) -> Any:
        if item.startswith("__") and item.endswith("__"):
            raise AttributeError(item)
        return _DummyFluentIconBase()


class _DummyFluentIcon(_DummyFluentIconBase, metaclass=_DummyFluentIconMeta):
    pass


class _DummyTheme:
    AUTO = "Auto"
    LIGHT = "Light"
    DARK = "Dark"


class _DummyQConfig(_DummyBase):
    theme = _DummyTheme.DARK


class _QtStubModule(types.ModuleType):
    """Module stub for PySide6.* / qfluentwidgets.* returning dummy classes for subclassing."""

    def __init__(self, name: str, attrs: dict[str, Any] | None = None):
        super().__init__(name)
        self.__path__ = []
        if attrs:
            for k, v in attrs.items():
                setattr(self, k, v)

    def __getattr__(self, item: str) -> Any:
        if item.startswith("__") and item.endswith("__"):
            raise AttributeError(item)
        if item[:1].isupper():
            cls = type(item, (_DummyBase,), {})
            setattr(self, item, cls)
            return cls
        return _NoOpCallable(f"{self.__name__}.{item}", return_value=None)


def _dummy_slot(*args: Any, **kwargs: Any):
    def _decorator(fn: Any) -> Any:
        return fn

    if len(args) == 1 and callable(args[0]) and not isinstance(args[0], type) and not kwargs:
        return args[0]
    return _decorator


def _install_qt_headless_stubs(force: bool = False) -> None:
    """Provide lightweight PySide6 / qfluentwidgets stubs when Qt GUI is not installed or headless."""
    has_pyside = importlib.util.find_spec("PySide6") is not None
    has_qfluent = importlib.util.find_spec("qfluentwidgets") is not None
    need_qt = force or (not has_pyside) or (sys.platform != "win32" and not os.environ.get("DISPLAY"))

    if need_qt and "PySide6" not in sys.modules:
        qt_core = _QtStubModule(
            "PySide6.QtCore",
            {
                "QObject": _DummyQObject,
                "QRectF": _DummyQRectF,
                "QRect": _DummyQRectF,
                "QSize": _DummyQSize,
                "QPoint": _DummyQPoint,
                "QPointF": _DummyQPoint,
                "QTimer": _DummyQTimer,
                "Qt": _DummyQt(),
                "Signal": _DummySignalDescriptor,
                "Slot": _dummy_slot,
                "QCoreApplication": type("QCoreApplication", (_DummyQObject,), {"instance": staticmethod(lambda: None)}),
                "QUrl": _DummyBase,
                "QEvent": _DummyBase,
                "QEasingCurve": _DummyBase,
                "QPropertyAnimation": _DummyQObject,
                "QVariantAnimation": _DummyQObject,
            },
        )
        qt_gui = _QtStubModule(
            "PySide6.QtGui",
            {
                "QIcon": _DummyQIcon,
                "QIconEngine": _DummyQIconEngine,
                "QMovie": _DummyQMovie,
                "QPixmap": _DummyQPixmap,
                "QImage": _DummyQPixmap,
                "QColor": _DummyBase,
                "QFont": _DummyBase,
                "QFontDatabase": _DummyBase,
                "QFontMetrics": _DummyBase,
                "QPainter": _DummyBase,
                "QPen": _DummyBase,
                "QBrush": _DummyBase,
                "QPolygonF": _DummyBase,
                "QRegion": _DummyBase,
                "QCursor": _DummyBase,
                "QGuiApplication": type("QGuiApplication", (_DummyQObject,), {"instance": staticmethod(lambda: None), "screens": staticmethod(lambda: [])}),
            },
        )
        qt_widgets = _QtStubModule(
            "PySide6.QtWidgets",
            {
                "QWidget": _DummyQWidget,
                "QDialog": _DummyQWidget,
                "QApplication": type("QApplication", (_DummyQObject,), {"instance": staticmethod(lambda: None)}),
                "QLabel": _DummyQWidget,
                "QPushButton": _DummyQWidget,
                "QCheckBox": _DummyQWidget,
                "QAbstractButton": _DummyQWidget,
                "QBoxLayout": _DummyQObject,
                "QHBoxLayout": _DummyQObject,
                "QVBoxLayout": _DummyQObject,
                "QSizePolicy": _DummyBase,
                "QStyle": _DummyBase,
                "QStyleOptionButton": _DummyBase,
            },
        )
        qt_web = _QtStubModule("PySide6.QtWebEngineWidgets", {"QWebEngineView": _DummyQWidget})
        pyside_root = _QtStubModule(
            "PySide6",
            {
                "QtCore": qt_core,
                "QtGui": qt_gui,
                "QtWidgets": qt_widgets,
                "QtWebEngineWidgets": qt_web,
            },
        )
        sys.modules["PySide6"] = pyside_root
        sys.modules["PySide6.QtCore"] = qt_core
        sys.modules["PySide6.QtGui"] = qt_gui
        sys.modules["PySide6.QtWidgets"] = qt_widgets
        sys.modules["PySide6.QtWebEngineWidgets"] = qt_web

    if (need_qt or not has_qfluent) and "qfluentwidgets" not in sys.modules:
        qfw_common = _QtStubModule("qfluentwidgets.common", {})
        qfw_common_icon = _QtStubModule(
            "qfluentwidgets.common.icon",
            {"FluentIcon": _DummyFluentIcon, "FluentIconBase": _DummyFluentIconBase},
        )
        qfw = _QtStubModule(
            "qfluentwidgets",
            {
                "FluentIcon": _DummyFluentIcon,
                "FluentIconBase": _DummyFluentIconBase,
                "Theme": _DummyTheme,
                "isDarkTheme": lambda: True,
                "qconfig": _DummyQConfig(),
                "NavigationItemPosition": _DummyBase,
                "SettingCardGroup": _DummyQWidget,
                "ExpandSettingCard": _DummyQWidget,
                "SettingCard": _DummyQWidget,
                "FlowLayout": _DummyQObject,
                "ToolTipFilter": _DummyQObject,
                "ToolTipPosition": _DummyBase,
                "ComboBox": _DummyQWidget,
                "LineEdit": _DummyQWidget,
                "PushButton": _DummyQWidget,
                "FluentStyleSheet": _DummyBase,
                "common": qfw_common,
            },
        )
        sys.modules["qfluentwidgets"] = qfw
        sys.modules["qfluentwidgets.common"] = qfw_common
        sys.modules["qfluentwidgets.common.icon"] = qfw_common_icon
        sys.modules["qfluentwidgets.components"] = _QtStubModule("qfluentwidgets.components", {})
        sys.modules["qfluentwidgets.components.widgets"] = _QtStubModule("qfluentwidgets.components.widgets", {})
        sys.modules["qfluentwidgets.components.navigation"] = _QtStubModule("qfluentwidgets.components.navigation", {})


def _ensure_wintypes() -> None:
    if hasattr(ctypes, "wintypes"):
        return

    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    class SIZE(ctypes.Structure):
        _fields_ = [("cx", ctypes.c_long), ("cy", ctypes.c_long)]

    class MSG(ctypes.Structure):
        _fields_ = [
            ("hWnd", ctypes.c_void_p),
            ("message", ctypes.c_uint),
            ("wParam", ctypes.c_size_t),
            ("lParam", ctypes.c_ssize_t),
            ("time", ctypes.c_uint32),
            ("pt", POINT),
        ]

    wintypes = types.ModuleType("ctypes.wintypes")
    wintypes.RECT = RECT  # type: ignore[attr-defined]
    wintypes.POINT = POINT  # type: ignore[attr-defined]
    wintypes.SIZE = SIZE  # type: ignore[attr-defined]
    wintypes.MSG = MSG  # type: ignore[attr-defined]
    wintypes.BYTE = ctypes.c_byte  # type: ignore[attr-defined]
    wintypes.WORD = ctypes.c_ushort  # type: ignore[attr-defined]
    wintypes.DWORD = ctypes.c_uint32  # type: ignore[attr-defined]
    wintypes.CHAR = ctypes.c_char  # type: ignore[attr-defined]
    wintypes.WCHAR = ctypes.c_wchar  # type: ignore[attr-defined]
    wintypes.UINT = ctypes.c_uint  # type: ignore[attr-defined]
    wintypes.INT = ctypes.c_int  # type: ignore[attr-defined]
    wintypes.DOUBLE = ctypes.c_double  # type: ignore[attr-defined]
    wintypes.FLOAT = ctypes.c_float  # type: ignore[attr-defined]
    wintypes.BOOLEAN = ctypes.c_byte  # type: ignore[attr-defined]
    wintypes.BOOL = ctypes.c_int  # type: ignore[attr-defined]
    wintypes.ULONG = ctypes.c_ulong  # type: ignore[attr-defined]
    wintypes.LONG = ctypes.c_long  # type: ignore[attr-defined]
    wintypes.USHORT = ctypes.c_ushort  # type: ignore[attr-defined]
    wintypes.SHORT = ctypes.c_short  # type: ignore[attr-defined]
    wintypes.LARGE_INTEGER = ctypes.c_longlong  # type: ignore[attr-defined]
    wintypes.ULARGE_INTEGER = ctypes.c_ulonglong  # type: ignore[attr-defined]
    wintypes.LPCOLESTR = ctypes.c_wchar_p  # type: ignore[attr-defined]
    wintypes.LPOLESTR = ctypes.c_wchar_p  # type: ignore[attr-defined]
    wintypes.OLESTR = ctypes.c_wchar_p  # type: ignore[attr-defined]
    wintypes.LPCWSTR = ctypes.c_wchar_p  # type: ignore[attr-defined]
    wintypes.LPWSTR = ctypes.c_wchar_p  # type: ignore[attr-defined]
    wintypes.LPCSTR = ctypes.c_char_p  # type: ignore[attr-defined]
    wintypes.LPSTR = ctypes.c_char_p  # type: ignore[attr-defined]
    wintypes.LPCVOID = ctypes.c_void_p  # type: ignore[attr-defined]
    wintypes.LPVOID = ctypes.c_void_p  # type: ignore[attr-defined]
    wintypes.WPARAM = ctypes.c_size_t  # type: ignore[attr-defined]
    wintypes.LPARAM = ctypes.c_ssize_t  # type: ignore[attr-defined]
    wintypes.ATOM = ctypes.c_ushort  # type: ignore[attr-defined]
    wintypes.LANGID = ctypes.c_ushort  # type: ignore[attr-defined]
    wintypes.COLORREF = ctypes.c_uint32  # type: ignore[attr-defined]
    wintypes.LGRPID = ctypes.c_uint32  # type: ignore[attr-defined]
    wintypes.LCTYPE = ctypes.c_uint32  # type: ignore[attr-defined]
    wintypes.LCID = ctypes.c_uint32  # type: ignore[attr-defined]
    for hname in (
        "HANDLE", "HACCEL", "HBITMAP", "HBRUSH", "HCOLORSPACE", "HDC", "HDESK",
        "HDWP", "HENHMETAFILE", "HFONT", "HGDIOBJ", "HGLOBAL", "HHOOK", "HICON",
        "HINSTANCE", "HKEY", "HKL", "HLOCAL", "HMENU", "HMETAFILE", "HMODULE",
        "HMONITOR", "HPALETTE", "HPEN", "HRGN", "HRSRC", "HSTR", "HTASK",
        "HWINSTA", "HWND", "SC_HANDLE", "SERVICE_STATUS_HANDLE",
    ):
        setattr(wintypes, hname, ctypes.c_void_p)
    ctypes.wintypes = wintypes  # type: ignore[attr-defined]
    sys.modules["ctypes.wintypes"] = wintypes


def posix_check_mutex(
    wait_time: float = 5,
    kill_wait_time: float = 3,
    gui: bool = False,
    lock_path: str | Path | None = None,
    *_args: Any,
    **_kwargs: Any,
) -> bool:
    """POSIX flock replacement for ok.util.process.check_mutex on non-Windows."""
    _ = (wait_time, kill_wait_time, gui)
    global _LOCK_FD
    if _LOCK_FD is not None:
        return True
    try:
        import fcntl
    except ImportError:
        return True

    target = Path(lock_path) if lock_path else _resolve_compat_base_dir() / "okef_headless.lock"
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(target), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return False
    os.ftruncate(fd, 0)
    os.write(fd, f"{os.getpid()}\n".encode("ascii"))
    _LOCK_FD = fd
    return True


def release_posix_mutex() -> None:
    """Release POSIX process lock if currently held."""
    global _LOCK_FD
    if _LOCK_FD is None:
        return
    try:
        import fcntl

        fcntl.flock(_LOCK_FD, fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        os.close(_LOCK_FD)
    except OSError:
        pass
    _LOCK_FD = None


def _find_system_font() -> Path | None:
    """Locate a real system CJK/Latin font on Linux/macOS for Pillow & ok.core.screenshot."""
    preferred = (
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"),
    )
    for cand in preferred:
        if cand.is_file():
            return cand
    fonts_root = Path("/usr/share/fonts")
    if fonts_root.is_dir():
        for ext in ("*.ttc", "*.ttf", "*.otf"):
            for found in fonts_root.rglob(ext):
                if found.is_file():
                    return found
    return None


def _ensure_win_env_vars() -> None:
    """Provide safe Windows-style environment variables & a Fonts directory on non-Windows."""
    compat_root = (_resolve_compat_base_dir() / "win_compat").resolve()
    win_dir = Path(os.environ.get("WINDIR") or (compat_root / "Windows"))
    fonts_dir = win_dir / "Fonts"
    try:
        fonts_dir.mkdir(parents=True, exist_ok=True)
        local_app = compat_root / "AppData" / "Local"
        roam_app = compat_root / "AppData" / "Roaming"
        local_app.mkdir(parents=True, exist_ok=True)
        roam_app.mkdir(parents=True, exist_ok=True)
        target_font = fonts_dir / "msyh.ttc"
        if not target_font.exists():
            sys_font = _find_system_font()
            if sys_font is not None:
                try:
                    target_font.symlink_to(sys_font)
                except OSError:
                    pass
    except OSError as e:
        logger.debug("Could not prepare win_compat directory: %s", e)

    os.environ.setdefault("WINDIR", str(win_dir))
    os.environ.setdefault("SYSTEMROOT", str(win_dir))
    os.environ.setdefault("USERPROFILE", os.path.expanduser("~"))
    os.environ.setdefault("LOCALAPPDATA", str(compat_root / "AppData" / "Local"))
    os.environ.setdefault("APPDATA", str(compat_root / "AppData" / "Roaming"))
    os.environ.setdefault("TEMP", "/tmp")
    os.environ.setdefault("TMP", "/tmp")
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")


def install_win32_compat(force: bool = False) -> bool:
    """Install lightweight Win32 & headless Qt compatibility stubs on non-Windows platforms.

    Returns True if stubs were installed, False if skipped (e.g. running on Windows with GUI libs).
    """
    global _INSTALLED
    if _INSTALLED:
        return True
    if sys.platform == "win32" and not force:
        _install_qt_headless_stubs(force=False)
        return False

    _ensure_win_env_vars()
    _ensure_wintypes()
    _install_qt_headless_stubs(force=True)

    if not hasattr(ctypes, "windll"):
        ctypes.windll = _FakeWinDLL("windll")  # type: ignore[attr-defined]
    if not hasattr(ctypes, "oledll"):
        ctypes.oledll = _FakeWinDLL("oledll")  # type: ignore[attr-defined]
    if not hasattr(ctypes, "WinDLL"):
        ctypes.WinDLL = _FakeWinDLL  # type: ignore[attr-defined]
    if not hasattr(ctypes, "WINFUNCTYPE"):
        ctypes.WINFUNCTYPE = ctypes.CFUNCTYPE  # type: ignore[attr-defined]
    if not hasattr(ctypes, "HRESULT"):
        ctypes.HRESULT = ctypes.c_long  # type: ignore[attr-defined]
    if not hasattr(ctypes, "WinError"):
        ctypes.WinError = lambda code=0, descr=None: OSError(code, descr or "WinError stub")  # type: ignore[attr-defined]
    if not hasattr(ctypes, "get_last_error"):
        ctypes.get_last_error = lambda: 0  # type: ignore[attr-defined]

    class _Win32Error(OSError):
        def __init__(self, winerror: int = 0, *args: Any):
            super().__init__(winerror, *args)
            self.winerror = winerror

    stub_specs: dict[str, dict[str, Any]] = {
        "pywintypes": {"error": _Win32Error},
        "win32api": {
            "GetCursorPos": lambda: (0, 0),
            "SetCursorPos": lambda pos: None,
            "GetSystemMetrics": lambda idx: 1920 if idx == 0 else (1080 if idx == 1 else 0),
            "SetConsoleCtrlHandler": lambda *a, **kw: True,
            "MAKELONG": lambda low, high: ((high & 0xFFFF) << 16) | (low & 0xFFFF),
            "OpenProcess": lambda *a, **kw: 0,
            "TerminateProcess": lambda *a, **kw: None,
            "CloseHandle": lambda *a, **kw: None,
            "keybd_event": lambda *a, **kw: None,
        },
        "win32con": {
            "WM_COMMAND": 0x0111,
            "WM_ACTIVATE": 0x0006,
            "WA_ACTIVE": 1,
            "WM_KEYDOWN": 0x0100,
            "WM_KEYUP": 0x0101,
            "WM_LBUTTONDOWN": 0x0201,
            "WM_LBUTTONUP": 0x0202,
            "WM_RBUTTONDOWN": 0x0204,
            "WM_RBUTTONUP": 0x0205,
            "MK_LBUTTON": 0x0001,
            "MK_RBUTTON": 0x0002,
            "VK_ESCAPE": 0x1B,
            "VK_MENU": 0x12,
            "KEYEVENTF_KEYUP": 0x0002,
            "PROCESS_TERMINATE": 0x0001,
            "SWP_NOMOVE": 0x0002,
            "SWP_NOZORDER": 0x0004,
            "SWP_NOACTIVATE": 0x0010,
            "CTRL_C_EVENT": 0,
            "CTRL_CLOSE_EVENT": 2,
            "CTRL_LOGOFF_EVENT": 5,
            "CTRL_SHUTDOWN_EVENT": 6,
            "SRCCOPY": 0x00CC0020,
        },
        "win32gui": {
            "error": _Win32Error,
            "IsWindow": lambda hwnd: False,
            "IsWindowVisible": lambda hwnd: False,
            "IsIconic": lambda hwnd: False,
            "ShowWindow": lambda hwnd, cmd: True,
            "GetForegroundWindow": lambda: 0,
            "SetForegroundWindow": lambda hwnd: None,
            "GetClassName": lambda hwnd: "",
            "GetWindowText": lambda hwnd: "",
            "GetClientRect": lambda hwnd: (0, 0, 1920, 1080),
            "GetWindowRect": lambda hwnd: (0, 0, 1920, 1080),
            "ClientToScreen": lambda hwnd, pt: pt,
            "EnumWindows": lambda cb, extra: None,
            "EnumChildWindows": lambda hwnd, cb, extra: None,
            "GetParent": lambda hwnd: 0,
            "GetDlgCtrlID": lambda hwnd: 0,
            "SetWindowPos": lambda *a, **kw: True,
            "SendMessage": lambda *a, **kw: 0,
            "PostMessage": lambda *a, **kw: True,
            "GetDC": lambda hwnd: 0,
            "ReleaseDC": lambda hwnd, dc: 0,
            "DeleteObject": lambda obj: True,
        },
        "win32process": {
            "GetWindowThreadProcessId": lambda hwnd: (0, 0),
        },
        "win32clipboard": {
            "CF_UNICODETEXT": 13,
            "CF_DIB": 8,
            "OpenClipboard": lambda *a, **kw: None,
            "CloseClipboard": lambda *a, **kw: None,
            "EmptyClipboard": lambda *a, **kw: None,
            "SetClipboardData": lambda *a, **kw: None,
            "GetClipboardData": lambda *a, **kw: "",
        },
        "win32ui": {},
        "win32file": {},
        "win32pipe": {},
        "win32service": {},
        "win32ts": {},
        "win32crypt": {},
        "win32com": {},
        "win32com.client": {"Dispatch": _NoOpCallable("win32com.client.Dispatch", None)},
        "win32com.shell": {},
        "win32com.shell.shell": {},
        "win32com.shell.shellcon": {},
        "win32event": {},
        "win32security": {},
        "pythoncom": {
            "CoInitialize": lambda *a, **kw: None,
            "CoUninitialize": lambda *a, **kw: None,
        },
        "winsound": {},
        "wmi": {},
        "pycaw": {},
        "pycaw.pycaw": {
            "AudioUtilities": _NoOpCallable("AudioUtilities", None),
            "IAudioEndpointVolume": object,
            "ISimpleAudioVolume": object,
        },
        "comtypes": {"CLSCTX_ALL": 0, "CoInitialize": lambda: None, "CoUninitialize": lambda: None},
        "pydirectinput": {},
        "mouse": {},
    }

    # Stub pynput/pyautogui/pyperclip/GUI helpers when DISPLAY is absent OR package is not installed
    no_display = not os.environ.get("DISPLAY")
    if (no_display or importlib.util.find_spec("pynput") is None) and "pynput" not in sys.modules:
        stub_specs["pynput"] = {}
        stub_specs["pynput.keyboard"] = {
            "Controller": _NoOpCallable("pynput.keyboard.Controller"),
            "Key": _NoOpCallable("pynput.keyboard.Key"),
            "KeyCode": _NoOpCallable("pynput.keyboard.KeyCode"),
            "Listener": _NoOpCallable("pynput.keyboard.Listener"),
        }
        stub_specs["pynput.mouse"] = {
            "Controller": _NoOpCallable("pynput.mouse.Controller"),
            "Button": _NoOpCallable("pynput.mouse.Button"),
            "Listener": _NoOpCallable("pynput.mouse.Listener"),
        }
    if (no_display or importlib.util.find_spec("pyautogui") is None) and "pyautogui" not in sys.modules:
        stub_specs["pyautogui"] = {
            "size": lambda: (1920, 1080),
            "position": lambda: (0, 0),
            "FAILSAFE": False,
            "PAUSE": 0,
        }
    if importlib.util.find_spec("pyperclip") is None and "pyperclip" not in sys.modules:
        stub_specs["pyperclip"] = {
            "copy": lambda _text="": None,
            "paste": lambda: "",
        }
    if importlib.util.find_spec("shiboken6") is None and "shiboken6" not in sys.modules:
        stub_specs["shiboken6"] = {"isValid": lambda _obj=None: False}
    if importlib.util.find_spec("qframelesswindow") is None and "qframelesswindow" not in sys.modules:
        stub_specs["qframelesswindow"] = {}
        stub_specs["qframelesswindow.titlebar"] = {}
        stub_specs["qframelesswindow.titlebar.title_bar_buttons"] = {
            "MinimizeButton": _DummyQWidget,
            "MaximizeButton": _DummyQWidget,
            "CloseButton": _DummyQWidget,
        }

    for mod_name, attrs in stub_specs.items():
        if mod_name not in sys.modules:
            sys.modules[mod_name] = _StubModule(mod_name, attrs)

    _INSTALLED = True
    logger.debug("Installed non-Windows Win32 & headless Qt compatibility stubs.")
    return True


def is_win32_compat_installed() -> bool:
    return _INSTALLED
