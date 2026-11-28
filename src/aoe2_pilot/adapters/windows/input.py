"""Windows input backend for explicitly authorized AoE2 actions.

Each request sends one mouse or keyboard down/up pair via ``SendInput`` after
rechecking the game window, process, foreground, geometry and held inputs.
Mouse requests also check the hit target and cursor position.

``win32api.SetCursorPos`` follows the pywin32 convention: it returns ``None`` on
success and raises on failure. Success is therefore never inferred from the
return value; the actual cursor is read back with ``GetCursorPos`` and compared
with the requested point before any button event is sent.

The Win32 import is lazy and lives in ``_Win32Platform``; the backend is written
against a tiny platform seam so failure handling can be tested offline.
"""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes

from .capture import WindowInfo, _process_basename
from .wgc import system_dpi_context
from .input_types import AOE2_PROCESS_NAMES, ClickReceipt, ClickRequest

MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
AOE2_HOTKEYS = {key: ord(key) for key in "HQWERA"}
AOE2_HOTKEYS["."] = 0xBE
AOE2_HOTKEYS["Escape"] = 0x1B
VK_CONTROL = 0x11
VK_SHIFT = 0x10
VK_MENU = 0x12
VK_LBUTTON = 0x01
VK_RBUTTON = 0x02
VK_MBUTTON = 0x04
VK_XBUTTON1 = 0x05
VK_XBUTTON2 = 0x06
HELD_KEYS = {
    "ctrl": VK_CONTROL,
    "shift": VK_SHIFT,
    "alt": VK_MENU,
    "left_button": VK_LBUTTON,
    "right_button": VK_RBUTTON,
    "middle_button": VK_MBUTTON,
    "xbutton1": VK_XBUTTON1,
    "xbutton2": VK_XBUTTON2,
}

ULONG_PTR = ctypes.c_ulonglong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_ulong


class _MouseInput(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _KeyboardInput(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _InputUnion(ctypes.Union):
    _fields_ = [("mi", _MouseInput), ("ki", _KeyboardInput)]


class _Input(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _InputUnion)]


class DpiClicker:
    """Wrap the real backend so checks/SendInput run in the physical DPI context."""

    def __init__(self):
        self.backend = Win32ClickBackend()

    def left_click(self, request):
        with system_dpi_context():
            return self.backend.left_click(request)

    def ctrl_left_click(self, request):
        with system_dpi_context():
            return self.backend.ctrl_left_click(request)

    def right_click(self, request):
        with system_dpi_context():
            return self.backend.right_click(request)

    def move_cursor(self, request):
        with system_dpi_context():
            return self.backend.move_cursor(request)

    def press_key(self, window, key, *, expires_at):
        with system_dpi_context():
            return self.backend.press_key(window, key, expires_at=expires_at)


class Win32ClickBackend:
    """Re-verify, move the cursor, then send at most one down/up pair."""

    def __init__(self, *, platform=None, clock=time.monotonic) -> None:
        self._platform = platform
        self.clock = clock

    def left_click(self, request: ClickRequest) -> ClickReceipt:
        return self._click(request, "left")

    def right_click(self, request: ClickRequest) -> ClickReceipt:
        return self._click(request, "right")

    def ctrl_left_click(self, request: ClickRequest) -> ClickReceipt:
        try:
            platform = self._platform or _Win32Platform()
        except Exception as error:
            return ClickReceipt("rejected", code="input_backend_unavailable", detail=str(error))
        rejection = self._move_to_target(request, platform)
        if rejection is not None:
            return rejection
        failure = self._pre_send_check(request, platform)
        if failure or platform.keys_down():
            return ClickReceipt("rejected", code=failure or "modifier_or_button_held")
        try:
            count = int(platform.send_ctrl_left_click())
        except Exception:
            count = -1
        if count == 4:
            return ClickReceipt("sent", code="sent", sent_count=4, down_sent=True, up_sent=True)
        if count == 0:
            return ClickReceipt("rejected", code="sendinput_failed")
        # Never repeat the click after a partial or unknown send.
        if count in (-1, 2):
            try:
                platform.send_left_up()
            except Exception:
                pass
        try:
            platform.send_key_up(VK_CONTROL)
        except Exception:
            pass
        return ClickReceipt("uncertain", code="partial_input", sent_count=max(0, count))

    def move_cursor(self, request: ClickRequest) -> ClickReceipt:
        try:
            platform = self._platform or _Win32Platform()
        except Exception as error:
            return ClickReceipt("rejected", code="input_backend_unavailable", detail=str(error))
        rejection = self._move_to_target(request, platform)
        if rejection is not None:
            return rejection
        failure = self._pre_send_check(request, platform)
        if failure is not None:
            return ClickReceipt("rejected", code=failure, detail="hover verification failed")
        return ClickReceipt("sent", code="cursor_moved", detail="Cursor moved to the requested point")

    def press_key(self, window: WindowInfo, key: str, *, expires_at: float) -> ClickReceipt:
        if not isinstance(key, str) or key not in AOE2_HOTKEYS:
            return ClickReceipt("rejected", code="unsupported_hotkey")
        vk = AOE2_HOTKEYS[key]
        try:
            platform = self._platform or _Win32Platform()
        except Exception as error:
            return ClickReceipt("rejected", code="input_backend_unavailable", detail=str(error))
        failure = self._verify_window(window, expires_at, AOE2_PROCESS_NAMES, platform)
        if failure is None and platform.keys_down():
            failure = "modifier_or_button_held"
        if failure is None and platform.key_down(vk):
            failure = "hotkey_already_held"
        if failure is None and self.clock() >= expires_at:
            failure = "request_expired"
        if failure is None and platform.foreground_handle() != window.handle:
            failure = "window_not_foreground"
        if failure is not None:
            return ClickReceipt("rejected", code=failure, detail="pre-hotkey verification failed")
        return self._send_pair(
            key, lambda: platform.send_key_down_up(vk), lambda: platform.send_key_up(vk)
        )

    def _click(self, request: ClickRequest, button: str) -> ClickReceipt:
        if button not in ("left", "right"):
            raise ValueError(f"unsupported mouse button {button!r}")
        try:
            platform = self._platform or _Win32Platform()
        except Exception as error:
            return ClickReceipt(
                "rejected",
                code="input_backend_unavailable",
                detail=f"{type(error).__name__}: {error}",
            )
        rejection = self._move_to_target(request, platform)
        if rejection is not None:
            return rejection
        failure = self._pre_send_check(request, platform)
        if failure is not None:
            return ClickReceipt(
                "rejected",
                code=failure,
                detail="final cursor/foreground/deadline check failed; no button was sent",
            )
        send_pair = getattr(platform, f"send_{button}_down_up")
        send_up = getattr(platform, f"send_{button}_up")
        return self._send_pair(button, send_pair, send_up)

    def _move_to_target(self, request: ClickRequest, platform) -> ClickReceipt | None:
        failure = self._verify(request, platform)
        if failure is not None:
            return ClickReceipt(
                "rejected", code=failure, detail="pre-click verification failed"
            )
        try:
            moved = platform.set_cursor(request.screen_point)
        except Exception as error:
            moved = False
            move_detail = f"{type(error).__name__}: {error}"
        else:
            move_detail = "SetCursorPos rejected the requested point"
        if not moved:
            return ClickReceipt(
                "rejected",
                code="cursor_move_failed",
                detail=move_detail,
            )
        actual = platform.cursor_pos()
        if actual is None:
            return ClickReceipt(
                "rejected",
                code="cursor_position_unreadable",
                detail="GetCursorPos failed after SetCursorPos",
            )
        if tuple(actual) != request.screen_point:
            return ClickReceipt(
                "rejected",
                code="cursor_move_mismatch",
                detail=(
                    f"requested {request.screen_point}, actual {tuple(actual)}; "
                    "no button was sent"
                ),
            )
        failure = self._verify(request, platform)  # after moving the cursor
        if failure is not None:
            return ClickReceipt(
                "rejected",
                code=failure,
                detail="post-move verification failed; no button was sent",
            )
        return None

    @staticmethod
    def _send_pair(button, send_pair, send_up):
        try:
            count = int(send_pair())
        except Exception as error:
            return ClickReceipt(
                "uncertain",
                code="input_exception",
                detail=f"{type(error).__name__}: {error}",
                checks={"input_may_have_been_sent": True},
            )
        if count == 2:
            return ClickReceipt(
                "sent",
                code="sent",
                detail=f"SendInput accepted the {button} down/up pair",
                sent_count=count,
                down_sent=True,
                up_sent=True,
            )
        if count == 1:
            # Only one event was accepted. Never send a second down; try one up.
            up_count = 0
            try:
                up_count = int(send_up())
            except Exception:
                up_count = 0
            return ClickReceipt(
                "uncertain",
                code="partial_input",
                detail=f"SendInput accepted one of two {button} events",
                sent_count=1,
                down_sent=True,
                up_sent=up_count >= 1,
            )
        if count == 0:
            return ClickReceipt(
                "rejected",
                code="sendinput_failed",
                detail="SendInput accepted no events",
                sent_count=0,
            )
        return ClickReceipt(
            "uncertain",
            code="unexpected_input_count",
            detail=f"SendInput reported an unexpected count {count}",
            sent_count=count,
        )

    def _pre_send_check(self, request: ClickRequest, platform) -> str | None:
        """Tight check immediately before SendInput: cursor, foreground, deadline."""
        if request.expires_at and self.clock() >= request.expires_at:
            return "request_expired"
        if platform.foreground_handle() != request.handle:
            return "window_not_foreground"
        actual = platform.cursor_pos()
        if actual is None:
            return "cursor_position_unreadable"
        if tuple(actual) != request.screen_point:
            return "cursor_moved_before_send"
        return None

    def _verify(self, request: ClickRequest, platform) -> str | None:
        failure = self._verify_window(request, request.expires_at, request.expected_process_names, platform)
        if failure is not None:
            return failure
        if platform.root_at(request.screen_point) != request.handle:
            return "hit_test_mismatch"
        if platform.keys_down():
            return "modifier_or_button_held"
        return None

    def _verify_window(self, request, expires_at, expected_process_names, platform) -> str | None:
        if expires_at and self.clock() >= expires_at:
            return "request_expired"
        if not platform.is_window(request.handle):
            return "window_missing"
        if platform.foreground_handle() != request.handle:
            return "window_not_foreground"
        if platform.process_id(request.handle) != request.process_id:
            return "process_id_mismatch"
        name = platform.process_name(request.process_id)
        if not name:
            return "process_unverified"
        if name.lower() not in expected_process_names:
            return "process_not_aoe2"
        if name.lower() != request.process.lower():
            return "process_name_mismatch"
        if platform.client_size(request.handle) != request.client_size:
            return "client_size_changed"
        if platform.client_origin(request.handle) != request.client_origin:
            return "client_origin_changed"
        return None


class _Win32Platform:
    """Real Win32 platform; all imports and SendInput structures live here.

    ``api``/``gui``/``process``/``user32`` are injectable only so the native
    wrapper can be exercised offline with fakes; the defaults are the real
    pywin32 modules and ``user32``.
    """

    def __init__(self, *, api=None, gui=None, process=None, user32=None) -> None:
        if api is None or gui is None or process is None:
            import win32api
            import win32con  # noqa: F401
            import win32gui
            import win32process

            api = win32api if api is None else api
            gui = win32gui if gui is None else gui
            process = win32process if process is None else process
        self._api = api
        self._gui = gui
        self._process = process
        if user32 is None:
            self._user32 = ctypes.windll.user32
            self._user32.SendInput.argtypes = (
                wintypes.UINT,
                ctypes.POINTER(_Input),
                ctypes.c_int,
            )
            self._user32.SendInput.restype = wintypes.UINT
        else:
            self._user32 = user32

    def is_window(self, handle: int) -> bool:
        return bool(self._gui.IsWindow(handle))

    def foreground_handle(self) -> int:
        return int(self._gui.GetForegroundWindow() or 0)

    def process_id(self, handle: int) -> int:
        return int(self._process.GetWindowThreadProcessId(handle)[1] or 0)

    def process_name(self, process_id: int) -> str:
        return _process_basename(process_id)

    def client_origin(self, handle: int) -> tuple[int, int]:
        point = self._gui.ClientToScreen(handle, (0, 0))
        return (int(point[0]), int(point[1]))

    def client_size(self, handle: int) -> tuple[int, int]:
        left, top, right, bottom = self._gui.GetClientRect(handle)
        return (int(right - left), int(bottom - top))

    def root_at(self, point: tuple[int, int]) -> int:
        hit = self._gui.WindowFromPoint(point)
        return int(self._gui.GetAncestor(hit, 2) or 0)

    def keys_down(self) -> tuple[str, ...]:
        pressed = []
        for name, code in HELD_KEYS.items():
            if self._api.GetAsyncKeyState(code) & 0x8000:
                pressed.append(name)
        return tuple(pressed)

    def key_down(self, code: int) -> bool:
        return bool(self._api.GetAsyncKeyState(code) & 0x8000)

    def set_cursor(self, point: tuple[int, int]) -> bool:
        """pywin32 SetCursorPos returns None on success and raises on failure."""
        try:
            self._api.SetCursorPos(point)
        except Exception:
            return False
        return True

    def cursor_pos(self) -> tuple[int, int] | None:
        try:
            point = self._api.GetCursorPos()
        except Exception:
            return None
        try:
            return (int(point[0]), int(point[1]))
        except Exception:
            return None

    def send_left_down_up(self) -> int:
        events = (_Input * 2)()
        events[0].type = 0
        events[0].mi.dwFlags = MOUSEEVENTF_LEFTDOWN
        events[1].type = 0
        events[1].mi.dwFlags = MOUSEEVENTF_LEFTUP
        return int(self._user32.SendInput(2, events, ctypes.sizeof(_Input)))

    def send_ctrl_left_click(self) -> int:
        events = (_Input * 4)()
        events[0].type = events[3].type = INPUT_KEYBOARD
        events[0].ki.wVk = events[3].ki.wVk = VK_CONTROL
        events[1].mi.dwFlags = MOUSEEVENTF_LEFTDOWN
        events[2].mi.dwFlags = MOUSEEVENTF_LEFTUP
        events[3].ki.dwFlags = KEYEVENTF_KEYUP
        return int(self._user32.SendInput(4, events, ctypes.sizeof(_Input)))

    def send_left_up(self) -> int:
        event = (_Input * 1)()
        event[0].type = 0
        event[0].mi.dwFlags = MOUSEEVENTF_LEFTUP
        return int(self._user32.SendInput(1, event, ctypes.sizeof(_Input)))

    def send_right_down_up(self) -> int:
        events = (_Input * 2)()
        events[0].type = 0
        events[0].mi.dwFlags = MOUSEEVENTF_RIGHTDOWN
        events[1].type = 0
        events[1].mi.dwFlags = MOUSEEVENTF_RIGHTUP
        return int(self._user32.SendInput(2, events, ctypes.sizeof(_Input)))

    def send_right_up(self) -> int:
        event = (_Input * 1)()
        event[0].type = 0
        event[0].mi.dwFlags = MOUSEEVENTF_RIGHTUP
        return int(self._user32.SendInput(1, event, ctypes.sizeof(_Input)))

    def send_key_down_up(self, code: int) -> int:
        return self._send_key_events(code, (0, KEYEVENTF_KEYUP))

    def send_key_up(self, code: int) -> int:
        return self._send_key_events(code, (KEYEVENTF_KEYUP,))

    def _send_key_events(self, code: int, flags: tuple[int, ...]) -> int:
        events = (_Input * len(flags))()
        for event, flag in zip(events, flags):
            event.type = INPUT_KEYBOARD
            event.ki.wVk = code
            event.ki.dwFlags = flag
        return int(self._user32.SendInput(len(events), events, ctypes.sizeof(_Input)))
