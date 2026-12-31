"""Zero-dependency Spotify OAuth 2.0 PKCE account sync for Radio APP Light 67.

Syncs the user's full Spotify library directly into local playlists:
- All Liked Songs (/v1/me/tracks)
- All Public & Private Playlists (/v1/me/playlists + tracks)

Uses a temporary localhost callback server (127.0.0.1:8889) that runs ONLY
during the OAuth login flow and shuts down immediately afterward (0% idle CPU).
"""
from __future__ import annotations

import base64
import hashlib
import http.server
import secrets
import threading
import urllib.parse
import webbrowser
from typing import Callable, Dict, List, Optional, Tuple

import requests

from providers import Track

REDIRECT_PORT = 8889
REDIRECT_URI = f"http://127.0.0.1:{REDIRECT_PORT}/callback"
SCOPES = "user-library-read playlist-read-private playlist-read-collaborative"


def _pkce_pair() -> Tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(64)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def authenticate_spotify_pkce(client_id: str, timeout: int = 120) -> str:
    """Open browser for Spotify OAuth PKCE login and return an access token."""
    client_id = client_id.strip()
    if not client_id:
        raise ValueError("Spotify Client ID is required.")

    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(16)
    result: Dict[str, Optional[str]] = {"code": None, "error": None}
    done = threading.Event()

    class CallbackHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            qs = urllib.parse.parse_qs(parsed.query)
            if qs.get("state", [None])[0] != state:
                result["error"] = "OAuth state mismatch."
            elif "error" in qs:
                result["error"] = qs["error"][0]
            elif "code" in qs:
                result["code"] = qs["code"][0]
            else:
                result["error"] = "Missing authorization code."

            ok = result["code"] is not None
            html = (
                "<html><body style='background:#090b10;color:#00e5ff;font-family:Segoe UI,sans-serif;"
                "display:flex;align-items:center;justify-content:center;height:100vh;margin:0'>"
                f"<div style='text-align:center'><h2>{'Spotify Connected!' if ok else 'Login Failed'}</h2>"
                "<p style='color:#8b95a8'>You can close this tab and return to Radio APP Light 67.</p></div>"
                "</body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            done.set()

        def log_message(self, format: str, *args) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", REDIRECT_PORT), CallbackHandler)
    server.timeout = 1.0

    def serve() -> None:
        while not done.is_set():
            server.handle_request()

    srv_thread = threading.Thread(target=serve, daemon=True)
    srv_thread.start()

    params = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "response_type": "code",
            "redirect_uri": REDIRECT_URI,
            "state": state,
            "scope": SCOPES,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
        }
    )
    webbrowser.open(f"https://accounts.spotify.com/authorize?{params}")

    try:
        if not done.wait(timeout=timeout):
            raise TimeoutError("Spotify login timed out. Please try again.")
    finally:
        done.set()
        try:
            server.server_close()
        except Exception:
            pass

    if result["error"]:
        raise RuntimeError(f"Spotify auth error: {result['error']}")
    if not result["code"]:
        raise RuntimeError("No authorization code received.")

    tok_resp = requests.post(
        "https://accounts.spotify.com/api/token",
        data={
            "client_id": client_id,
            "grant_type": "authorization_code",
            "code": result["code"],
            "redirect_uri": REDIRECT_URI,
            "code_verifier": verifier,
        },
        timeout=15,
    )
    tok_resp.raise_for_status()
    token = tok_resp.json().get("access_token")
    if not token:
        raise RuntimeError("Spotify did not return an access token.")
    return token


def _track_from_spotify_obj(obj: dict) -> Optional[Track]:
    if not isinstance(obj, dict):
        return None
    title = (obj.get("name") or "").strip()
    if not title:
        return None
    artists = ", ".join(
        a.get("name", "") for a in (obj.get("artists") or []) if isinstance(a, dict) and a.get("name")
    )
    images = (obj.get("album") or {}).get("images") or []
    cover = images[0].get("url", "") if images else ""
    return Track(
        title=title,
        artist=artists or "Spotify",
        source="spotify",
        url=f"{artists} {title}".strip(),
        is_live=False,
        cover_url=cover,
    )


def sync_spotify_account(
    client_id: str,
    on_status: Optional[Callable[[str], None]] = None,
) -> Tuple[List[Track], Dict[str, List[Track]]]:
    """Authenticate and fetch (liked_songs, {playlist_name: [Track, ...]})."""
    if on_status:
        on_status("Waiting for Spotify login in browser...")
    token = authenticate_spotify_pkce(client_id)

    sess = requests.Session()
    sess.headers.update({"Authorization": f"Bearer {token}"})

    # 1. Fetch all Liked Songs
    liked: List[Track] = []
    liked_err: Optional[str] = None
    next_url: Optional[str] = "https://api.spotify.com/v1/me/tracks?limit=50"
    while next_url:
        r = sess.get(next_url, timeout=15)
        if r.status_code == 403:
            detail = ""
            try:
                detail = r.json().get("error", {}).get("message") or r.text[:100]
            except Exception:
                detail = r.text[:100]
            liked_err = f"403 ({detail.strip()})"
            break
        r.raise_for_status()
        data = r.json()
        for item in data.get("items") or []:
            t = _track_from_spotify_obj((item or {}).get("track"))
            if t:
                liked.append(t)
        if on_status:
            on_status(f"Syncing Liked Songs ({len(liked)})...")
        next_url = data.get("next")

    # 2. Fetch all Playlists
    pl_meta: List[Tuple[str, str]] = []
    next_url = "https://api.spotify.com/v1/me/playlists?limit=50"
    while next_url:
        r = sess.get(next_url, timeout=15)
        if r.status_code == 403:
            detail = ""
            try:
                detail = r.json().get("error", {}).get("message") or r.text[:100]
            except Exception:
                detail = r.text[:100]
            if not liked:
                sess.close()
                raise RuntimeError(
                    f"Spotify 403: {detail.strip() or 'Enable Web API & add your email in User Management, or use Exportify (Step 1)'}"
                )
            break
        r.raise_for_status()
        data = r.json()
        for pl in data.get("items") or []:
            if not pl:
                continue
            name = (pl.get("name") or "").strip()
            tracks_href = (pl.get("tracks") or {}).get("href")
            if name and tracks_href:
                pl_meta.append((name, tracks_href))
        next_url = data.get("next")

    # 3. Fetch tracks for each playlist
    playlists_out: Dict[str, List[Track]] = {}
    for idx, (pl_name, href) in enumerate(pl_meta, start=1):
        if on_status:
            on_status(f"Syncing playlist {idx}/{len(pl_meta)}: {pl_name}...")
        pl_tracks: List[Track] = []
        p_url: Optional[str] = f"{href}?limit=100" if "?" not in href else href
        while p_url:
            r = sess.get(p_url, timeout=15)
            if r.status_code != 200:
                break
            data = r.json()
            for item in data.get("items") or []:
                t = _track_from_spotify_obj((item or {}).get("track"))
                if t:
                    pl_tracks.append(t)
            p_url = data.get("next")
        if pl_tracks:
            playlists_out[pl_name] = pl_tracks

    sess.close()
    if not liked and not playlists_out and liked_err:
        raise RuntimeError(f"Spotify {liked_err} — use Exportify (Step 1) or enable Web API in Dashboard")
    return (liked, playlists_out)
