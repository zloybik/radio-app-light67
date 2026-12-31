"""Zero-CPU Win32 global hotkeys for Radio APP Light 67.

Uses Windows RegisterHotKey + blocking GetMessageW loop (0.0% CPU idle,
no keyboard hook lag, works while gaming in fullscreen/borderless).
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import threading
from typing import Callable, Dict

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

# Virtual-Key codes
VK_SPACE = 0x20
VK_LEFT = 0x25
VK_UP = 0x26
VK_RIGHT = 0x27
VK_DOWN = 0x28
VK_M = 0x4D

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32


class GlobalHotkeys:
    """Registers Ctrl+Alt media hotkeys that work in-game with zero CPU load."""

    def __init__(self, callbacks: Dict[str, Callable[[], None]]) -> None:
        self._callbacks = callbacks
        self._thread: threading.Thread | None = None
        self._thread_id: int = 0
        self._bindings = [
            (1, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_SPACE, "play_pause"),
            (2, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_RIGHT, "next"),
            (3, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_LEFT, "prev"),
            (4, MOD_CONTROL | MOD_ALT, VK_UP, "vol_up"),
            (5, MOD_CONTROL | MOD_ALT, VK_DOWN, "vol_down"),
            (6, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_M, "mute"),
        ]

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        self._thread_id = kernel32.GetCurrentThreadId()
        registered = []
        for hk_id, mods, vk, _ in self._bindings:
            if user32.RegisterHotKey(None, hk_id, mods, vk):
                registered.append(hk_id)

        msg = wt.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY:
                    hk_id = msg.wParam
                    for b_id, _, _, action in self._bindings:
                        if b_id == hk_id and action in self._callbacks:
                            try:
                                self._callbacks[action]()
                            except Exception:
                                pass
                            break
        finally:
            for hk_id in registered:
                user32.UnregisterHotKey(None, hk_id)

    def stop(self) -> None:
        if self._thread_id:
            user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
