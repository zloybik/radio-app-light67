"""Semi-automatic browser login & Bearer token capture via Chrome DevTools Protocol.

Zero external dependencies beyond Python stdlib + `requests`:
- Launches installed Chromium browser (Microsoft Edge / Google Chrome / Brave)
  with a persistent `profile_dir` so the user stays signed in across runs.
- Connects to local Chrome DevTools Protocol (CDP) via a lightweight RFC 6455
  WebSocket client and listens to `Network.requestWillBeSent` /
  `Network.requestWillBeSentExtraInfo` events.
- Extracts the first fresh `Authorization: Bearer <token>` header sent to the
  target domain, then cleanly closes the browser (`Browser.close`) so cookies
  and profile data are flushed to disk.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.parse
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

logger = logging.getLogger(__name__)


def _debug_log_path() -> Path:
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
    else:
        base = Path(__file__).resolve().parent
    return base / "graphql_debug.log"


def mask_token(token: Optional[str]) -> str:
    """Return a masked token string (never logs the full secret)."""
    t = (token or "").strip()
    if not t:
        return "<empty>"
    if len(t) <= 10:
        return f"*** (len={len(t)})"
    return f"{t[:4]}...{t[-4:]} (len={len(t)})"


def _log_auth_diag(message: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] [browser_auth] {message}"
    print(line, flush=True)
    logger.info(message)
    try:
        with open(_debug_log_path(), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class BrowserAuthError(Exception):
    """Base exception for browser authentication errors."""


class BrowserAuthCancelledError(BrowserAuthError):
    """Raised when browser login is cancelled via `cancel_check`."""


class BrowserAuthTimeoutError(BrowserAuthError):
    """Raised when no Bearer token is captured within `timeout_sec`."""


class BrowserNotFoundError(BrowserAuthError):
    """Raised when no compatible Chromium browser executable can be found."""


class BrowserProfileLockedError(BrowserAuthError):
    """Raised when the browser user_data_dir is locked by another running instance."""


@dataclass
class BrowserAuthCapture:
    """Captured browser auth session data (Bearer token + persisted query & headers)."""

    bearer_token: str
    endpoint_url: str = ""
    operation_name: str = ""
    sha256_hash: str = ""
    source_url: str = ""
    method: str = "POST"
    extra_headers: Dict[str, str] = field(default_factory=dict)
    variables: Dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Browser discovery & domain helpers
# ---------------------------------------------------------------------------

def get_persistent_profile_dir(profile_dir: Optional[str] = None) -> str:
    """Return the fixed persistent Chromium `user_data_dir` path.

    Always uses a permanent directory (`<project_root>/.browser_profile` by
    default — never incognito, guest mode, or a temporary directory) so
    cookies and login sessions persist across launches.
    """
    if profile_dir and profile_dir.strip():
        resolved = Path(profile_dir.strip()).expanduser().resolve()
    else:
        if getattr(sys, "frozen", False):
            root = Path(sys.executable).resolve().parent
        else:
            root = Path(__file__).resolve().parent
        resolved = root / ".browser_profile"
    resolved.mkdir(parents=True, exist_ok=True)
    return str(resolved)


DEFAULT_PROFILE_DIR = get_persistent_profile_dir()
DEFAULT_PROFILE_NAME = "Default"


def find_chromium_browser(preferred_path: Optional[str] = None) -> str:
    """Locate an installed Chromium-based browser (Edge, Chrome, or Brave)."""
    if preferred_path and os.path.isfile(preferred_path):
        return preferred_path

    candidates: List[str] = []
    if os.name == "nt":
        pf = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        pf86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        local = os.environ.get("LOCALAPPDATA", "")
        candidates.extend(
            [
                os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
                os.path.join(pf86, "Google", "Chrome", "Application", "chrome.exe"),
                os.path.join(local, "Google", "Chrome", "Application", "chrome.exe"),
                os.path.join(pf86, "Microsoft", "Edge", "Application", "msedge.exe"),
                os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
                os.path.join(pf, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
                os.path.join(local, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
            ]
        )
        for name in ("chrome", "msedge", "brave"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
    else:
        for name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge", "brave-browser"):
            found = shutil.which(name)
            if found:
                candidates.append(found)

    for path in candidates:
        if path and os.path.isfile(path):
            return path

    raise BrowserNotFoundError(
        "No compatible Chromium browser (Chrome, Edge, or Brave) was found."
    )


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _extract_root_domain(url_or_host: str) -> str:
    """Return registrable-style base domain (e.g. 'open.example.com' -> 'example.com')."""
    text = (url_or_host or "").strip()
    if "://" in text:
        host = urllib.parse.urlparse(text).hostname or ""
    else:
        host = text.split("/")[0].split(":")[0]
    host = host.lower().strip(".")
    parts = [p for p in host.split(".") if p]
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return host


def _url_matches_domain(url: str, target_domain: str) -> bool:
    """Check whether `url` belongs to `target_domain` (exact host or subdomain)."""
    if not target_domain:
        return True
    host = (urllib.parse.urlparse(url).hostname or "").lower().strip(".")
    if not host:
        return False
    td = target_domain.lower().strip(".")
    return host == td or host.endswith(f".{td}")


def _is_profile_locked(profile_path: Path) -> bool:
    """Return True if Chromium/Edge holds an active lock on `profile_path`."""
    lockfile = profile_path / "lockfile"
    if lockfile.is_file():
        try:
            # On Windows, Chromium holds an exclusive lock on `lockfile` while running.
            with open(lockfile, "a+b"):
                pass
        except OSError:
            return True
    singleton_lock = profile_path / "SingletonLock"
    if singleton_lock.is_symlink() or singleton_lock.exists():
        # On POSIX, SingletonLock exists while browser is running.
        if os.name != "nt":
            return True
    return False


def _is_valid_sha256(value: Optional[str]) -> bool:
    s = (value or "").strip()
    return bool(s) and not all(ch == "0" for ch in s)


def _url_matches_endpoint(req_url: str, target_endpoint: Optional[str]) -> bool:
    if not target_endpoint or not req_url:
        return False
    p_req = urllib.parse.urlparse(req_url)
    p_tgt = urllib.parse.urlparse(target_endpoint)
    if not p_req.hostname or not p_tgt.hostname:
        return False
    if p_req.hostname.lower() != p_tgt.hostname.lower():
        return False
    tgt_path = (p_tgt.path or "").rstrip("/")
    req_path = (p_req.path or "").rstrip("/")
    return not tgt_path or req_path.startswith(tgt_path)


_SKIP_FORWARD_HEADERS = {
    "authorization",
    "content-length",
    "host",
    "connection",
    "accept-encoding",
    "cookie",
    "sec-fetch-dest",
    "sec-fetch-mode",
    "sec-fetch-site",
}


def _sanitize_forward_headers(headers: Any) -> Dict[str, str]:
    """Keep safe request headers (e.g. client-token, app-platform, user-agent, origin, referer)."""
    out: Dict[str, str] = {}
    if not isinstance(headers, dict):
        return out
    for k, v in headers.items():
        if not isinstance(k, str) or not isinstance(v, str):
            continue
        kl = k.strip().lower()
        if not kl or kl.startswith(":") or kl in _SKIP_FORWARD_HEADERS:
            continue
        val = v.strip()
        if val:
            out[k.strip()] = val
    return out


def _extract_persisted_query_info(
    req_url: str,
    post_data: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str], Dict[str, Any]]:
    """Extract `(operationName, sha256Hash, extra_variables)` from a GraphQL request."""
    op_name: Optional[str] = None
    sha_hash: Optional[str] = None
    extra_vars: Dict[str, Any] = {}

    def _from_dict(obj: Any) -> None:
        nonlocal op_name, sha_hash, extra_vars
        if not isinstance(obj, dict):
            return
        if not op_name and isinstance(obj.get("operationName"), str) and obj["operationName"].strip():
            op_name = obj["operationName"].strip()
        vars_obj = obj.get("variables")
        if isinstance(vars_obj, str):
            try:
                vars_obj = json.loads(vars_obj)
            except ValueError:
                vars_obj = None
        if isinstance(vars_obj, dict) and not extra_vars:
            extra_vars = {
                k: v for k, v in vars_obj.items()
                if k not in ("offset", "limit")
            }
        ext = obj.get("extensions")
        if isinstance(ext, str):
            try:
                ext = json.loads(ext)
            except ValueError:
                ext = None
        if isinstance(ext, dict):
            pq = ext.get("persistedQuery")
            if isinstance(pq, dict):
                h = pq.get("sha256Hash")
                if not sha_hash and isinstance(h, str) and h.strip():
                    sha_hash = h.strip()

    if post_data and isinstance(post_data, str):
        try:
            _from_dict(json.loads(post_data))
        except ValueError:
            pass

    if (not op_name or not sha_hash or not extra_vars) and req_url:
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(req_url).query)
            if not op_name and qs.get("operationName"):
                val = qs["operationName"][0].strip()
                if val:
                    op_name = val
            if not extra_vars and qs.get("variables"):
                _from_dict({"variables": qs["variables"][0]})
            if not sha_hash and qs.get("extensions"):
                ext_obj = json.loads(qs["extensions"][0])
                _from_dict({"extensions": ext_obj})
        except Exception:
            pass

    return op_name, sha_hash, extra_vars


def _extract_bearer_from_headers(headers: Any) -> Optional[str]:
    """Extract a valid Bearer token from a CDP headers dict (case-insensitive)."""
    if not isinstance(headers, dict):
        return None
    for key, val in headers.items():
        if not isinstance(key, str) or key.lower() != "authorization":
            continue
        if not isinstance(val, str):
            continue
        stripped = val.strip()
        if stripped.lower().startswith("bearer "):
            token = stripped[7:].strip()
            if (
                len(token) >= 20
                and not any(ch.isspace() for ch in token)
                and token.lower() not in ("null", "undefined", "none")
            ):
                return token
    return None


# ---------------------------------------------------------------------------
# Minimal RFC 6455 WebSocket client for localhost CDP
# ---------------------------------------------------------------------------

class _CDPWebSocket:
    """Lightweight, zero-dependency WebSocket client for local Chrome DevTools."""

    def __init__(self, ws_url: str, timeout: float = 0.5) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        self._sock = socket.create_connection((host, port), timeout=5.0)
        self._sock.settimeout(timeout)
        self._buf = bytearray()
        self._handshake(host, port, path)

    def _handshake(self, host: str, port: int, path: str) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        ).encode("ascii")
        self._sock.sendall(req)

        raw = b""
        while b"\r\n\r\n" not in raw:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise BrowserAuthError("CDP WebSocket closed during handshake.")
            raw += chunk

        header_part, rest = raw.split(b"\r\n\r\n", 1)
        if rest:
            self._buf.extend(rest)

        status_line = header_part.split(b"\r\n", 1)[0]
        if b"101" not in status_line:
            raise BrowserAuthError(f"CDP WebSocket handshake failed: {status_line.decode('latin1', 'replace')}")

        expected = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if expected.encode("ascii") not in header_part:
            raise BrowserAuthError("CDP WebSocket handshake key mismatch.")

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise ConnectionError("CDP WebSocket closed.")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def send_json(self, payload: Dict[str, Any]) -> None:
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        mask = os.urandom(4)
        length = len(data)
        header = bytearray([0x81])  # FIN + text frame
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
        self._sock.sendall(bytes(header) + masked)

    def _send_pong(self, payload: bytes) -> None:
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x8A, 0x80 | min(length, 125)])
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload[:125]))
        try:
            self._sock.sendall(bytes(header) + masked)
        except OSError:
            pass

    def recv_json(self) -> Optional[Dict[str, Any]]:
        """Receive one JSON message, or return None on socket timeout."""
        try:
            first_two = self._recv_exact(2)
        except socket.timeout:
            return None

        opcode = first_two[0] & 0x0F
        masked = bool(first_two[1] & 0x80)
        length = first_two[1] & 0x7F

        if length == 126:
            length = struct.unpack("!H", self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._recv_exact(8))[0]

        mask_key = self._recv_exact(4) if masked else b""
        payload = self._recv_exact(length) if length else b""
        if masked:
            payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

        if opcode == 0x8:  # close
            raise ConnectionError("CDP WebSocket closed by browser.")
        if opcode == 0x9:  # ping
            self._send_pong(payload)
            return None
        if opcode == 0x1:  # text
            try:
                msg = json.loads(payload.decode("utf-8", errors="replace"))
                return msg if isinstance(msg, dict) else None
            except ValueError:
                return None
        return None

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _wait_for_cdp_page_ws(
    port: int,
    deadline: float,
    proc: subprocess.Popen,
    profile_path: Path,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> str:
    """Poll CDP `/json` endpoint until a debuggable page target appears."""
    url = f"http://127.0.0.1:{port}/json"
    started_at = time.monotonic()
    while time.monotonic() < deadline:
        if cancel_check and cancel_check():
            raise BrowserAuthCancelledError("Browser login cancelled.")
        rc = proc.poll()
        if rc is not None:
            elapsed = time.monotonic() - started_at
            # Chromium/Edge exits almost immediately with code 0 when another
            # browser instance already owns the same user_data_dir.
            if (rc == 0 and elapsed < 4.0) or _is_profile_locked(profile_path):
                msg = (
                    f"Browser profile is locked by another running browser window "
                    f"({profile_path}). Close it and try again."
                )
                print(f"[browser_auth] {msg}", flush=True)
                logger.warning(msg)
                raise BrowserProfileLockedError(msg)
            msg = f"Browser window was closed before login completed (exit_code={rc})."
            print(f"[browser_auth] {msg}", flush=True)
            logger.warning(msg)
            raise BrowserAuthError(msg)
        try:
            resp = requests.get(url, timeout=1.0)
            if resp.status_code == 200:
                targets = resp.json()
                if isinstance(targets, list):
                    for t in targets:
                        if (
                            isinstance(t, dict)
                            and t.get("type") == "page"
                            and isinstance(t.get("webSocketDebuggerUrl"), str)
                        ):
                            return t["webSocketDebuggerUrl"]
        except Exception:
            pass
        time.sleep(0.25)

    raise BrowserAuthTimeoutError("Timed out waiting for browser DevTools endpoint.")


def _wait_for_cdp_response(
    ws: _CDPWebSocket,
    expected_id: int,
    timeout: float = 2.0,
) -> Optional[Dict[str, Any]]:
    """Wait briefly for a CDP command response matching `expected_id`."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            msg = ws.recv_json()
        except ConnectionError:
            return None
        if isinstance(msg, dict) and msg.get("id") == expected_id:
            return msg
    return None


def _has_session_cookie(
    ws: _CDPWebSocket,
    cmd_id: int,
    url: str,
    cookie_name: str,
) -> bool:
    """Check via CDP `Network.getCookies` whether `cookie_name` is set for `url`."""
    try:
        ws.send_json(
            {
                "id": cmd_id,
                "method": "Network.getCookies",
                "params": {"urls": [url]},
            }
        )
        resp = _wait_for_cdp_response(ws, expected_id=cmd_id, timeout=2.0)
        cookies = (resp or {}).get("result", {}).get("cookies")
        if isinstance(cookies, list):
            for c in cookies:
                if isinstance(c, dict) and c.get("name") == cookie_name and c.get("value"):
                    return True
    except Exception:
        pass
    return False


def _terminate_browser(proc: Optional[subprocess.Popen], ws: Optional[_CDPWebSocket]) -> None:
    """Gracefully ask the browser to close (flushing cookies/profile to disk), then force-stop if needed."""
    if ws is not None:
        try:
            ws.send_json({"id": 9999, "method": "Browser.close"})
            time.sleep(0.15)
        except Exception:
            pass
        ws.close()

    if proc is None:
        return

    try:
        proc.wait(timeout=5.0)
        return
    except Exception:
        pass

    try:
        proc.terminate()
        proc.wait(timeout=2.0)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def acquire_graphql_session_via_browser(
    start_url: str,
    timeout_sec: float = 180.0,
    profile_dir: Optional[str] = None,
    on_status: Optional[Callable[[str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    *,
    target_domain: Optional[str] = None,
    target_endpoint: Optional[str] = None,
    preferred_operation: Optional[str] = None,
    wait_for_hash_sec: float = 10.0,
    browser_path: Optional[str] = None,
) -> BrowserAuthCapture:
    """Launch a Chromium browser with a persistent profile and capture both:
    - an authenticated `Authorization: Bearer <token>`, and
    - outgoing GraphQL persisted query metadata (`endpoint_url`, `operationName`, `sha256Hash`).
    """
    start_url = (start_url or "").strip()
    if not start_url:
        raise ValueError("start_url must be a non-empty URL.")
    if not (start_url.startswith("http://") or start_url.startswith("https://")):
        start_url = f"https://{start_url}"

    if cancel_check and cancel_check():
        raise BrowserAuthCancelledError("Browser login cancelled.")

    exe = find_chromium_browser(preferred_path=browser_path)
    user_data_dir = get_persistent_profile_dir(profile_dir)
    profile_path = Path(user_data_dir)
    cookies_file = profile_path / DEFAULT_PROFILE_NAME / "Network" / "Cookies"
    existing_items = sum(1 for _ in profile_path.iterdir()) if profile_path.is_dir() else 0

    log_line = (
        f"Launching browser: {exe} | "
        f"user_data_dir={user_data_dir} | profile={DEFAULT_PROFILE_NAME} "
        f"(existing_items={existing_items}, has_cookies={cookies_file.is_file()})"
    )
    _log_auth_diag(log_line)

    if _is_profile_locked(profile_path):
        lock_msg = (
            f"Browser profile is locked by an already-running browser window "
            f"({user_data_dir}). Close it and retry."
        )
        _log_auth_diag(lock_msg)
        if on_status:
            on_status(lock_msg)
        raise BrowserProfileLockedError(lock_msg)

    domain_filter = _extract_root_domain(target_domain or target_endpoint or start_url)
    port = _find_free_port()

    # Strictly persistent Chromium user_data_dir (no incognito, guest, or temp dir)
    cmd = [
        exe,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={user_data_dir}",
        f"--profile-directory={DEFAULT_PROFILE_NAME}",
        "--no-first-run",
        "--no-default-browser-check",
        "--new-window",
        start_url,
    ]

    if on_status:
        on_status(
            f"Waiting for browser login... (profile: {user_data_dir} [{DEFAULT_PROFILE_NAME}])"
        )

    proc: Optional[subprocess.Popen] = None
    ws: Optional[_CDPWebSocket] = None
    deadline = time.monotonic() + max(5.0, float(timeout_sec))

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        ws_url = _wait_for_cdp_page_ws(
            port=port,
            deadline=deadline,
            proc=proc,
            profile_path=profile_path,
            cancel_check=cancel_check,
        )
        ws = _CDPWebSocket(ws_url, timeout=0.4)

        # Enable network inspection + auto-attach to child targets (iframes/workers)
        ws.send_json({"id": 1, "method": "Network.enable"})
        ws.send_json(
            {
                "id": 2,
                "method": "Target.setAutoAttach",
                "params": {
                    "autoAttach": True,
                    "waitForDebuggerOnStart": False,
                    "flatten": True,
                },
            }
        )

        # request_id -> dict(url, method, op, hash, vars, headers)
        request_meta: Dict[str, Dict[str, Any]] = {}
        next_cmd_id = 10
        require_spotify_login = domain_filter == "spotify.com"
        pref_op_low = (preferred_operation or "").strip().lower()

        captured_token: str = ""
        captured_token_url: str = ""
        token_captured_at: Optional[float] = None
        captured_ep: str = ""
        captured_op: str = ""
        captured_hash: str = ""
        captured_method: str = "POST"
        captured_vars: Dict[str, Any] = {}
        captured_headers: Dict[str, str] = {}
        matched_preferred: bool = False
        matched_collection: bool = False

        def _accept_token(candidate: str, req_url: str) -> bool:
            nonlocal next_cmd_id
            if not candidate or len(candidate) < 20:
                return False
            if not require_spotify_login:
                return True
            host = (urllib.parse.urlparse(req_url).hostname or "").lower()
            if host and not (
                host == "api.spotify.com"
                or host == "api-partner.spotify.com"
                or host.endswith(".spotify.com")
            ):
                return False
            next_cmd_id += 1
            if _has_session_cookie(ws, next_cmd_id, "https://open.spotify.com", "sp_dc"):
                return True
            return False

        def _merge_headers(existing: Dict[str, str], incoming: Dict[str, str]) -> Dict[str, str]:
            merged = dict(existing)
            existing_lower = {k.lower(): k for k in merged}
            for k, v in incoming.items():
                kl = k.lower()
                if kl in existing_lower:
                    merged[existing_lower[kl]] = v
                else:
                    merged[k] = v
                    existing_lower[kl] = k
            return merged

        def _record_persisted_query(meta: Dict[str, Any]) -> None:
            nonlocal captured_ep, captured_op, captured_hash, captured_method
            nonlocal captured_vars, captured_headers, matched_preferred, matched_collection

            req_url = str(meta.get("url") or "")
            op_name = meta.get("op")
            sha_hash = meta.get("hash")
            if not _is_valid_sha256(sha_hash):
                return
            is_target_ep = _url_matches_endpoint(req_url, target_endpoint)
            if target_endpoint and not is_target_ep and not _url_matches_domain(req_url, domain_filter):
                return

            clean_ep = req_url.split("?", 1)[0]
            op_str = (op_name or "").strip()
            hash_str = (sha_hash or "").strip()
            op_low = op_str.lower()
            is_pref = bool(pref_op_low and op_low == pref_op_low)
            is_collection_like = any(
                kw in op_low for kw in ("librarytracks", "fetchlibrarytracks", "collection", "playlist", "liked")
            )
            should_take = (
                is_pref
                or (not matched_preferred and is_collection_like)
                or (not matched_preferred and not matched_collection and is_target_ep and not captured_hash)
                or (not captured_hash)
            )
            if should_take:
                captured_ep = clean_ep
                captured_op = op_str
                captured_hash = hash_str
                captured_method = str(meta.get("method") or "POST").upper()
                captured_vars = dict(meta.get("vars") or {})
                captured_headers = _merge_headers(captured_headers, meta.get("headers") or {})
                if is_pref:
                    matched_preferred = True
                if is_collection_like:
                    matched_collection = True
                hdr_keys = sorted(captured_headers.keys())
                _log_auth_diag(
                    f"Captured persisted query: {captured_method} {clean_ep} | "
                    f"operationName={op_str or '-'} | sha256Hash={hash_str} | "
                    f"headers={hdr_keys}"
                )

        def _record_token(token: str, meta: Dict[str, Any]) -> None:
            nonlocal captured_token, captured_token_url, token_captured_at, captured_headers
            req_url = str(meta.get("url") or "")
            first_capture = not captured_token
            captured_token = token
            captured_token_url = req_url.split("?", 1)[0] if req_url else ""
            if token_captured_at is None:
                token_captured_at = time.monotonic()
            captured_headers = _merge_headers(captured_headers, meta.get("headers") or {})
            if _is_valid_sha256(meta.get("hash")):
                _record_persisted_query(meta)
            if first_capture:
                hdr_keys = sorted(captured_headers.keys())
                has_ct = any(k.lower() == "client-token" for k in hdr_keys)
                _log_auth_diag(
                    f"Bearer token captured ({mask_token(token)}) from: {captured_token_url or '<unknown>'} | "
                    f"op={captured_op or '-'} | sha256={captured_hash or '-'} | "
                    f"has_client_token={has_ct} | headers={hdr_keys}"
                )
                if on_status:
                    if captured_hash and (matched_preferred or matched_collection):
                        on_status(f"Token & query captured ({captured_op or 'GraphQL'})")
                    else:
                        on_status("Bearer token captured, waiting for library GraphQL query...")

        while time.monotonic() < deadline:
            if cancel_check and cancel_check():
                raise BrowserAuthCancelledError("Browser login cancelled.")
            if proc.poll() is not None:
                if captured_token:
                    break
                closed_msg = "Browser window was closed before login completed."
                _log_auth_diag(closed_msg)
                raise BrowserAuthError(closed_msg)

            has_client_token = any(k.lower() == "client-token" for k in captured_headers)
            # Stop immediately once we have token + preferred/collection query + client-token (on Spotify)
            if captured_token and captured_hash and (not require_spotify_login or has_client_token):
                if matched_preferred or matched_collection or not pref_op_low:
                    break

            # Otherwise wait up to `wait_for_hash_sec` after token capture so the library page finishes loading
            if (
                captured_token
                and token_captured_at is not None
                and (time.monotonic() - token_captured_at) >= max(0.0, float(wait_for_hash_sec))
            ):
                break

            try:
                msg = ws.recv_json()
            except ConnectionError:
                if captured_token:
                    break
                closed_msg = "Browser connection closed before token was captured."
                _log_auth_diag(closed_msg)
                raise BrowserAuthError(closed_msg)

            if not msg:
                continue

            method = msg.get("method")
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

            if method == "Target.attachedToTarget":
                sid = params.get("sessionId")
                if isinstance(sid, str) and sid:
                    next_cmd_id += 1
                    try:
                        ws.send_json({"id": next_cmd_id, "method": "Network.enable", "sessionId": sid})
                    except Exception:
                        pass
                continue

            if method == "Network.requestWillBeSent":
                req_id = params.get("requestId")
                req_obj = params.get("request") if isinstance(params.get("request"), dict) else {}
                req_url = str(req_obj.get("url") or "")
                http_method = str(req_obj.get("method") or "POST").upper()
                post_data = req_obj.get("postData") if isinstance(req_obj.get("postData"), str) else None
                op_name, sha_hash, extra_vars = _extract_persisted_query_info(req_url, post_data)
                safe_hdrs = _sanitize_forward_headers(req_obj.get("headers"))
                meta = {
                    "url": req_url,
                    "method": http_method,
                    "op": op_name,
                    "hash": sha_hash,
                    "vars": extra_vars,
                    "headers": safe_hdrs,
                }
                if isinstance(req_id, str) and req_url:
                    request_meta[req_id] = meta
                    if len(request_meta) > 2000:
                        request_meta.clear()
                if _is_valid_sha256(sha_hash):
                    _record_persisted_query(meta)
                if _url_matches_domain(req_url, domain_filter):
                    token = _extract_bearer_from_headers(req_obj.get("headers"))
                    if token and _accept_token(token, req_url):
                        _record_token(token, meta)

            elif method == "Network.requestWillBeSentExtraInfo":
                req_id = params.get("requestId")
                meta = request_meta.get(req_id) if isinstance(req_id, str) else None
                extra_hdrs = _sanitize_forward_headers(params.get("headers"))
                if meta is not None:
                    meta["headers"] = _merge_headers(meta.get("headers") or {}, extra_hdrs)
                    req_url = str(meta.get("url") or "")
                    if _is_valid_sha256(meta.get("hash")):
                        _record_persisted_query(meta)
                else:
                    req_url = ""
                    meta = {"url": "", "method": "POST", "op": None, "hash": None, "vars": {}, "headers": extra_hdrs}
                if not req_url or _url_matches_domain(req_url, domain_filter):
                    token = _extract_bearer_from_headers(params.get("headers"))
                    if token and _accept_token(token, req_url):
                        _record_token(token, meta)

        if captured_token:
            return BrowserAuthCapture(
                bearer_token=captured_token,
                endpoint_url=captured_ep,
                operation_name=captured_op,
                sha256_hash=captured_hash,
                source_url=captured_token_url,
                method=captured_method,
                extra_headers=captured_headers,
                variables=captured_vars,
            )

        raise BrowserAuthTimeoutError("Browser login timed out.")
    finally:
        _terminate_browser(proc, ws)


def acquire_bearer_token_via_browser(
    start_url: str,
    timeout_sec: float = 180.0,
    profile_dir: Optional[str] = None,
    on_status: Optional[Callable[[str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    *,
    target_domain: Optional[str] = None,
    browser_path: Optional[str] = None,
) -> str:
    """Launch a Chromium browser with a persistent profile and capture a Bearer token."""
    capture = acquire_graphql_session_via_browser(
        start_url=start_url,
        timeout_sec=timeout_sec,
        profile_dir=profile_dir,
        on_status=on_status,
        cancel_check=cancel_check,
        target_domain=target_domain,
        wait_for_hash_sec=0.0,
        browser_path=browser_path,
    )
    return capture.bearer_token
