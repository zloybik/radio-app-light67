"""Ultra-lightweight mpv audio engine using Windows Named Pipe IPC.

Zero GPU usage (--vo=null), minimal RAM (Working Set trimmed for both UI and mpv),
~0.1-0.3% CPU, BELOW_NORMAL process priority, EQ presets, and live radio auto-reconnect.
"""
from __future__ import annotations

import ctypes
import gc
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from typing import Callable, Optional

_kernel32 = ctypes.windll.kernel32 if os.name == "nt" else None
_psapi = ctypes.windll.psapi if os.name == "nt" else None
if _kernel32 is not None:
    _kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    _kernel32.OpenProcess.restype = ctypes.c_void_p
    _kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    _kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    _kernel32.SetProcessWorkingSetSize.argtypes = [
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_size_t,
    ]
    _kernel32.SetProcessAffinityMask.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    _kernel32.SetProcessInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_ulong,
    ]
if _psapi is not None:
    _psapi.GetProcessMemoryInfo.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_ulong,
    ]


class _PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
    _fields_ = [
        ("Version", ctypes.c_ulong),
        ("ControlMask", ctypes.c_ulong),
        ("StateMask", ctypes.c_ulong),
    ]


def tune_python_gc() -> None:
    """Raise GC thresholds so cyclic GC never pauses during gameplay."""
    try:
        gc.set_threshold(50000, 20, 20)
    except Exception:
        pass


def enable_win11_efficiency_mode() -> bool:
    """Enable Windows 11 Efficiency Mode (EcoQoS) for the UI process.

    Schedules UI strictly on E-cores / low power states so P-cores stay 100%
    dedicated to games. Never call this on mpv so audio stays glitch-free.
    """
    if os.name != "nt" or not _kernel32:
        return False
    try:
        ProcessPowerThrottling = 4
        PROCESS_POWER_THROTTLING_CURRENT_VERSION = 1
        PROCESS_POWER_THROTTLING_EXECUTION_SPEED = 0x1
        state = _PROCESS_POWER_THROTTLING_STATE(
            Version=PROCESS_POWER_THROTTLING_CURRENT_VERSION,
            ControlMask=PROCESS_POWER_THROTTLING_EXECUTION_SPEED,
            StateMask=PROCESS_POWER_THROTTLING_EXECUTION_SPEED,
        )
        handle = _kernel32.GetCurrentProcess()
        res = _kernel32.SetProcessInformation(
            handle,
            ProcessPowerThrottling,
            ctypes.byref(state),
            ctypes.sizeof(state),
        )
        return bool(res)
    except Exception:
        return False


def pin_process_to_last_cores(pid: int, core_count: int = 2) -> bool:
    """Pin a background process to the last N logical CPU cores (off Core 0/1)."""
    if os.name != "nt" or not _kernel32:
        return False
    cpus = os.cpu_count() or 1
    if cpus < 4:
        return False
    PROCESS_SET_INFORMATION = 0x0200
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    mask = 0
    for idx in range(max(0, cpus - core_count), cpus):
        mask |= 1 << idx
    handle = None
    try:
        handle = _kernel32.OpenProcess(
            PROCESS_SET_INFORMATION | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
        )
        if handle:
            return bool(_kernel32.SetProcessAffinityMask(handle, ctypes.c_size_t(mask)))
    except Exception:
        pass
    finally:
        if handle:
            _kernel32.CloseHandle(handle)
    return False


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_ulong),
        ("PageFaultCount", ctypes.c_ulong),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


EQ_PRESETS = {
    "FLAT": "",
    "BASS": "lavfi=[equalizer=f=60:t=q:w=1.2:g=5,equalizer=f=120:t=q:w=1.2:g=3]",
    "GAMING": "lavfi=[highpass=f=110,equalizer=f=250:t=q:w=1.0:g=-3,equalizer=f=3000:t=q:w=1.2:g=2]",
    "NIGHT": "lavfi=[acompressor=threshold=-20dB:ratio=4:attack=10:release=150,equalizer=f=60:t=q:w=1.0:g=-3]",
}


def get_process_ram_mb(pid: Optional[int] = None) -> float:
    """Return Working Set RAM of a process in MB using native Win32."""
    if os.name != "nt" or not _kernel32 or not _psapi:
        return 0.0
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    PROCESS_VM_READ = 0x0010
    handle = None
    close_handle = False
    try:
        if pid is None:
            handle = _kernel32.GetCurrentProcess()
        else:
            handle = _kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, False, int(pid)
            )
            close_handle = True
        if not handle:
            return 0.0
        pmc = _PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(pmc)
        if _psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
            return pmc.WorkingSetSize / (1024.0 * 1024.0)
    except Exception:
        pass
    finally:
        if close_handle and handle:
            _kernel32.CloseHandle(handle)
    return 0.0


def trim_process_ram(pid: Optional[int] = None) -> None:
    """Ask Windows to trim unused Working Set pages of current or child process."""
    if os.name != "nt" or not _kernel32:
        return
    PROCESS_SET_QUOTA = 0x0100
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    handle = None
    close_handle = False
    try:
        if pid is None:
            handle = _kernel32.GetCurrentProcess()
        else:
            handle = _kernel32.OpenProcess(
                PROCESS_SET_QUOTA | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
            )
            close_handle = True
        if handle:
            _kernel32.SetProcessWorkingSetSize(
                handle, ctypes.c_size_t(-1), ctypes.c_size_t(-1)
            )
    except Exception:
        pass
    finally:
        if close_handle and handle:
            _kernel32.CloseHandle(handle)


def trim_current_process_ram() -> None:
    trim_process_ram(None)


def find_mpv() -> Optional[str]:
    """Locate mpv.exe on PATH or standard Windows install directories."""
    found = shutil.which("mpv")
    if found:
        return found
    base_dir = (
        os.path.dirname(os.path.abspath(sys.executable))
        if getattr(sys, "frozen", False)
        else os.path.dirname(os.path.abspath(__file__))
    )
    candidates = [
        os.path.join(base_dir, "mpv.exe"),
        r"C:\Program Files\MPV Player\mpv.exe",
        r"C:\Program Files (x86)\MPV Player\mpv.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\mpv\mpv.exe"),
        os.path.expandvars(r"%USERPROFILE%\scoop\shims\mpv.exe"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def install_mpv_via_winget() -> tuple[bool, str]:
    """Silently install mpv via Windows winget. Returns (ok, message)."""
    winget = shutil.which("winget")
    if not winget:
        return (False, "winget is not available. Please install mpv manually from mpv.io.")
    creation_flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        res = subprocess.run(
            [
                winget,
                "install",
                "--id",
                "shinchiro.mpv",
                "-e",
                "--accept-source-agreements",
                "--accept-package-agreements",
                "--silent",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=180,
            creationflags=creation_flags,
        )
        if find_mpv():
            return (True, "mpv audio engine installed! Ready to play.")
        return (False, f"winget exited with code {res.returncode}, mpv.exe still not found.")
    except Exception as exc:
        return (False, f"Auto-install failed: {exc}")


class MpvEngine:
    """Headless audio-only mpv controller over Windows Named Pipe IPC."""

    def __init__(
        self,
        on_track_end: Optional[Callable[[], None]] = None,
        on_metadata: Optional[Callable[[str], None]] = None,
        on_state: Optional[Callable[[dict], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        initial_volume: int = 75,
        initial_eq: str = "FLAT",
    ) -> None:
        self.on_track_end = on_track_end
        self.on_metadata = on_metadata
        self.on_state = on_state
        self.on_error = on_error

        self.pipe_name = rf"\\.\pipe\light67_mpv_{os.getpid()}"
        self._proc: Optional[subprocess.Popen] = None
        self._read_pipe = None
        self._lock = threading.Lock()
        self._running = False
        self._req_id = 0
        self._reader_thread: Optional[threading.Thread] = None

        self.volume: int = max(0, min(120, int(initial_volume)))
        self.eq_mode: str = initial_eq if initial_eq in EQ_PRESETS else "FLAT"
        self.muted: bool = False
        self.paused: bool = False
        self.playing: bool = False
        self.current_url: str = ""
        self.is_live: bool = False
        self.duration: float = 0.0
        self.position: float = 0.0
        self.icy_title: str = ""
        self._ignore_next_end: bool = False

    def start(self) -> None:
        mpv_path = find_mpv()
        if not mpv_path:
            raise FileNotFoundError(
                "mpv.exe not found. Install it with: winget install shinchiro.mpv"
            )

        creation_flags = 0
        if os.name == "nt":
            creation_flags = (
                subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
            )

        cmd = [
            mpv_path,
            "--no-config",
            "--load-scripts=no",
            "--no-osc",
            "--no-osd-bar",
            "--osd-level=0",
            "--no-input-default-bindings",
            "--no-input-builtin-bindings",
            "--ytdl=no",
            "--vo=null",
            "--no-video",
            "--audio-display=no",
            "--audio-file-auto=no",
            "--sub-auto=no",
            "--no-sub",
            "--no-resume-playback",
            "--no-keep-open",
            "--image-display-duration=0",
            "--ad-lavc-threads=1",
            "--idle=yes",
            "--no-terminal",
            "--really-quiet",
            "--cache=yes",
            "--cache-secs=8",
            "--demuxer-max-bytes=1MiB",
            "--demuxer-max-back-bytes=256KiB",
            "--audio-buffer=0.15",
            "--network-timeout=15",
            "--stream-lavf-o=reconnect=1,reconnect_streamed=1,reconnect_delay_max=3",
            "--audio-client-name=Radio APP Light 67",
            f"--volume={self.volume}",
            f"--input-ipc-server={self.pipe_name}",
        ]
        if EQ_PRESETS.get(self.eq_mode):
            cmd.append(f"--af={EQ_PRESETS[self.eq_mode]}")

        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=creation_flags,
        )
        # Keep mpv off Core 0/1 where game render threads run
        pin_process_to_last_cores(self._proc.pid, core_count=2)
        self._running = True

        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            try:
                self._read_pipe = open(self.pipe_name, "r+b", buffering=0)
                break
            except OSError:
                time.sleep(0.05)

        if self._read_pipe is None:
            self.shutdown()
            raise RuntimeError("Failed to connect to mpv audio engine.")

        for obs_id, prop in [
            (1, "pause"),
            (2, "media-title"),
            (3, "duration"),
            (4, "core-idle"),
            (5, "volume"),
            (6, "mute"),
        ]:
            payload = (
                json.dumps({"command": ["observe_property", obs_id, prop]}) + "\n"
            ).encode("utf-8")
            self._read_pipe.write(payload)

        self._reader_thread = threading.Thread(target=self._read_loop, daemon=True)
        self._reader_thread.start()

    def get_total_ram_mb(self) -> float:
        ui_mb = get_process_ram_mb(None)
        mpv_mb = get_process_ram_mb(self._proc.pid) if self._proc else 0.0
        return ui_mb + mpv_mb

    def trim_all_ram(self) -> None:
        """Run Python GC and trim Working Set of both UI and mpv audio engine."""
        gc.collect()
        trim_process_ram(None)
        if self._proc:
            trim_process_ram(self._proc.pid)

    def _send(self, command: list) -> Optional[dict]:
        replies = self._send_batch([command])
        return replies[0] if replies else None

    def _send_batch(self, commands: list[list]) -> list[dict]:
        if not self._running or not commands:
            return []
        with self._lock:
            lines = []
            for cmd in commands:
                self._req_id += 1
                lines.append(
                    json.dumps({"command": cmd, "request_id": self._req_id}) + "\n"
                )
            payload = "".join(lines).encode("utf-8")
            expected = len(commands)
            for _ in range(10):
                try:
                    if _kernel32 is not None:
                        _kernel32.WaitNamedPipeW(self.pipe_name, 2000)
                    with open(self.pipe_name, "r+b", buffering=0) as cmd_pipe:
                        cmd_pipe.write(payload)
                        buf = b""
                        while buf.count(b"\n") < expected and len(buf) < 16384:
                            chunk = cmd_pipe.read(1024)
                            if not chunk:
                                break
                            buf += chunk
                    out = []
                    for raw_line in buf.split(b"\n"):
                        if raw_line.strip():
                            try:
                                out.append(json.loads(raw_line.decode("utf-8", errors="ignore")))
                            except json.JSONDecodeError:
                                pass
                    return out
                except OSError:
                    time.sleep(0.04)
            return []

    def get_position(self) -> float:
        """Query current playback time-pos on demand (zero background polling)."""
        if self.is_live or not self.playing or not self.current_url:
            return 0.0
        resp = self._send(["get_property", "time-pos"])
        if resp and isinstance(resp.get("data"), (int, float)):
            self.position = float(resp["data"])
            return self.position
        return self.position

    def _read_loop(self) -> None:
        buf = b""
        while self._running and self._read_pipe:
            try:
                chunk = self._read_pipe.read(4096)
                if not chunk:
                    time.sleep(0.05)
                    continue
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    try:
                        msg = json.loads(line.decode("utf-8", errors="ignore"))
                    except json.JSONDecodeError:
                        continue
                    self._handle_event(msg)
            except OSError:
                if not self._running:
                    break
                time.sleep(0.1)

    def _handle_event(self, msg: dict) -> None:
        ev = msg.get("event")
        if ev == "property-change":
            name = msg.get("name")
            data = msg.get("data")
            if name == "pause" and isinstance(data, bool):
                self.paused = data
                self._emit_state()
            elif name == "mute" and isinstance(data, bool):
                self.muted = data
                self._emit_state()
            elif name == "volume" and isinstance(data, (int, float)):
                self.volume = int(round(data))
                self._emit_state()
            elif name == "duration" and isinstance(data, (int, float)):
                self.duration = float(data)
                self._emit_state()
            elif name == "media-title" and isinstance(data, str):
                if data and not data.startswith("http"):
                    self.icy_title = data
                    if self.on_metadata:
                        self.on_metadata(data)
            elif name == "core-idle" and isinstance(data, bool):
                self.playing = (not data) and bool(self.current_url)
                self._emit_state()
        elif ev == "end-file":
            reason = msg.get("reason", "")
            if self._ignore_next_end:
                self._ignore_next_end = False
                return
            if reason == "error":
                err_detail = str(msg.get("file_error") or "mpv stream error")
                self.playing = False
                self.paused = False
                self._emit_state()
                if self.on_error:
                    self.on_error(err_detail)
                return
            if reason == "eof" and not self.is_live:
                self.playing = False
                self._emit_state()
                if self.on_track_end:
                    self.on_track_end()

    def _emit_state(self) -> None:
        if self.on_state:
            self.on_state(
                {
                    "playing": self.playing,
                    "paused": self.paused,
                    "volume": self.volume,
                    "muted": self.muted,
                    "duration": self.duration,
                }
            )

    def play(self, url: str, is_live: bool = False, user_agent: str = "") -> None:
        if self.current_url:
            self._ignore_next_end = True
        self.current_url = url
        self.is_live = is_live
        self.duration = 0.0
        self.position = 0.0
        self.icy_title = ""
        self.paused = False
        self.playing = True
        cmds: list[list] = []
        if user_agent:
            cmds.append(["set_property", "user-agent", user_agent])
        cmds.append(["set_property", "pause", False])
        cmds.append(["loadfile", url, "replace"])
        self._send_batch(cmds)
        self._emit_state()

    def set_eq(self, mode: str) -> None:
        if mode not in EQ_PRESETS:
            mode = "FLAT"
        self.eq_mode = mode
        self._send(["set_property", "af", EQ_PRESETS[mode]])

    def toggle_pause(self) -> None:
        if not self.current_url:
            return
        self.paused = not self.paused
        self._send(["set_property", "pause", self.paused])
        self._emit_state()

    def stop(self) -> None:
        if self.current_url:
            self._ignore_next_end = True
        self.current_url = ""
        self.playing = False
        self.paused = False
        self.duration = 0.0
        self.position = 0.0
        self._send(["stop"])
        self._emit_state()

    def set_volume(self, vol: int) -> None:
        vol = max(0, min(120, int(vol)))
        self.volume = vol
        self._send(["set_property", "volume", vol])
        self._emit_state()

    def change_volume(self, delta: int) -> None:
        self.set_volume(self.volume + delta)

    def toggle_mute(self) -> None:
        self.muted = not self.muted
        self._send(["set_property", "mute", self.muted])
        self._emit_state()

    def seek(self, seconds: float) -> None:
        if self.is_live or not self.current_url:
            return
        self._send(["seek", seconds, "relative"])

    def seek_absolute(self, seconds: float) -> None:
        if self.is_live or not self.current_url or self.duration <= 0:
            return
        sec = max(0.0, min(self.duration, float(seconds)))
        self.position = sec
        self._send(["seek", sec, "absolute"])

    def shutdown(self) -> None:
        try:
            self._send(["quit"])
        except Exception:
            pass
        self._running = False
        if self._read_pipe:
            try:
                self._read_pipe.close()
            except OSError:
                pass
            self._read_pipe = None
        if self._proc:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=1.5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
