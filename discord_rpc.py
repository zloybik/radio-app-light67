r"""Zero-dependency, zero-polling Discord Rich Presence over Windows Named Pipe.

Talks directly to \\.\pipe\discord-ipc-0..9 using stdlib struct + json.
0.0% CPU when disabled; sends a single small IPC frame only on track/state changes.
"""
from __future__ import annotations

import json
import os
import struct
import threading
import time
import uuid
from typing import Optional

# User's custom Radio APP Light 67 Discord Application ID
DEFAULT_CLIENT_ID = "1588175054485852354"


class DiscordRPC:
    """Minimal event-driven Discord IPC Rich Presence client."""

    def __init__(self, client_id: str = DEFAULT_CLIENT_ID) -> None:
        self.client_id = (client_id or DEFAULT_CLIENT_ID).strip()
        self.enabled: bool = False
        self._pipe = None
        self._lock = threading.Lock()
        self._connected: bool = False

    def _pack(self, opcode: int, payload: dict) -> bytes:
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        return struct.pack("<II", opcode, len(data)) + data

    def _read_reply(self) -> Optional[dict]:
        if not self._pipe:
            return None
        try:
            header = self._pipe.read(8)
            if not header or len(header) < 8:
                return None
            _op, length = struct.unpack("<II", header)
            if length <= 0 or length > 65536:
                return None
            body = self._pipe.read(length)
            return json.loads(body.decode("utf-8", errors="ignore"))
        except Exception:
            return None

    def connect(self) -> bool:
        with self._lock:
            if self._connected and self._pipe:
                return True
            for i in range(10):
                pipe_path = rf"\\.\pipe\discord-ipc-{i}"
                try:
                    self._pipe = open(pipe_path, "r+b", buffering=0)
                    self._pipe.write(self._pack(0, {"v": 1, "client_id": self.client_id}))
                    reply = self._read_reply()
                    if reply and reply.get("evt") != "ERROR":
                        self._connected = True
                        return True
                    self._close_locked()
                except OSError:
                    self._close_locked()
            return False

    def _close_locked(self) -> None:
        self._connected = False
        if self._pipe:
            try:
                self._pipe.close()
            except OSError:
                pass
            self._pipe = None

    def disconnect(self) -> None:
        with self._lock:
            if self._connected and self._pipe:
                try:
                    # Clear activity before closing
                    self._pipe.write(
                        self._pack(
                            1,
                            {
                                "cmd": "SET_ACTIVITY",
                                "args": {"pid": os.getpid(), "activity": None},
                                "nonce": str(uuid.uuid4()),
                            },
                        )
                    )
                except OSError:
                    pass
            self._close_locked()

    def set_enabled(self, enabled: bool) -> bool:
        self.enabled = bool(enabled)
        if not self.enabled:
            self.disconnect()
            return False
        return self.connect()

    def set_client_id(self, client_id: str) -> bool:
        was_enabled = self.enabled
        self.disconnect()
        self.client_id = (client_id or DEFAULT_CLIENT_ID).strip()
        if was_enabled:
            return self.connect()
        return False

    def update_async(
        self,
        details: str,
        state: str,
        is_live: bool = False,
        paused: bool = False,
        cover_url: str = "",
        duration: float = 0.0,
    ) -> None:
        """Fire-and-forget update on a tiny daemon thread (never blocks UI)."""
        if not self.enabled:
            return

        def worker():
            if not self._connected and not self.connect():
                return
            activity: dict = {
                "type": 2,  # Listening
                "details": (details or "Radio APP Light 67")[:128],
                "state": ("⏸ Paused • " + state if paused else state)[:128],
            }
            if cover_url and cover_url.startswith("http"):
                activity["assets"] = {
                    "large_image": cover_url,
                    "large_text": "Radio APP Light 67",
                }
            if not paused:
                now = int(time.time())
                ts = {"start": now}
                if not is_live and duration > 1:
                    ts["end"] = now + int(duration)
                activity["timestamps"] = ts
            payload = {
                "cmd": "SET_ACTIVITY",
                "args": {"pid": os.getpid(), "activity": activity},
                "nonce": str(uuid.uuid4()),
            }
            with self._lock:
                if not self._pipe:
                    return
                try:
                    self._pipe.write(self._pack(1, payload))
                    self._read_reply()
                except OSError:
                    self._close_locked()

        threading.Thread(target=worker, daemon=True).start()

    def clear_async(self) -> None:
        if not self.enabled or not self._connected:
            return

        def worker():
            with self._lock:
                if not self._pipe:
                    return
                try:
                    self._pipe.write(
                        self._pack(
                            1,
                            {
                                "cmd": "SET_ACTIVITY",
                                "args": {"pid": os.getpid(), "activity": None},
                                "nonce": str(uuid.uuid4()),
                            },
                        )
                    )
                    self._read_reply()
                except OSError:
                    self._close_locked()

        threading.Thread(target=worker, daemon=True).start()
