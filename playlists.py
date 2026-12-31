"""Local Playlist & Library Manager for Radio APP Light 67.

Supports:
- Built-in "Liked Songs" playlist (auto-migrates legacy favorites.json)
- Unlimited custom playlists (create, rename, delete, add/remove tracks)
- 1-click import from:
  * Spotify playlist / album URLs
  * SoundCloud Likes (soundcloud.com/<user>/likes), sets, and user profiles
  * Spotify Liked Songs CSV (Exportify / TuneMyMusic / Soundiiz)
  * Plain text lists ("Artist - Title" per line) and .m3u / .m3u8 files
"""
from __future__ import annotations

import csv
import json
import os
import re
from dataclasses import asdict
from typing import Dict, List, Optional, Tuple

from providers import (
    FAVORITES_FILE,
    Track,
    _app_dir,
    resolve_spotify_input,
    search_soundcloud,
)

PLAYLISTS_FILE = os.path.join(_app_dir(), "playlists.json")
LIKED_NAME = "★ Liked Songs"


class PlaylistManager:
    """Lightweight JSON-backed playlist store with zero background overhead."""

    def __init__(self) -> None:
        self.playlists: Dict[str, List[Track]] = {LIKED_NAME: []}
        self.load()

    def load(self) -> None:
        if os.path.isfile(PLAYLISTS_FILE):
            try:
                with open(PLAYLISTS_FILE, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    loaded: Dict[str, List[Track]] = {}
                    for name, items in raw.items():
                        if isinstance(name, str) and isinstance(items, list):
                            loaded[name] = [
                                Track(**it) for it in items if isinstance(it, dict)
                            ]
                    if LIKED_NAME not in loaded:
                        loaded = {LIKED_NAME: [], **loaded}
                    self.playlists = loaded
                    return
            except Exception:
                pass

        # Migrate legacy favorites.json into Liked Songs if present
        liked: List[Track] = []
        if os.path.isfile(FAVORITES_FILE):
            try:
                with open(FAVORITES_FILE, "r", encoding="utf-8") as f:
                    raw_fav = json.load(f)
                if isinstance(raw_fav, list):
                    liked = [Track(**it) for it in raw_fav if isinstance(it, dict)]
            except Exception:
                pass
        self.playlists = {LIKED_NAME: liked}
        self.save()

    def save(self) -> None:
        try:
            payload = {
                name: [asdict(t) for t in tracks]
                for name, tracks in self.playlists.items()
            }
            with open(PLAYLISTS_FILE, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def names(self) -> List[str]:
        others = [k for k in self.playlists.keys() if k != LIKED_NAME]
        return [LIKED_NAME] + others

    def get(self, name: str) -> List[Track]:
        return self.playlists.get(name, [])

    def create(self, name: str) -> str:
        clean = name.strip()
        if not clean:
            clean = "New Playlist"
        base = clean
        n = 2
        while clean in self.playlists:
            clean = f"{base} ({n})"
            n += 1
        self.playlists[clean] = []
        self.save()
        return clean

    def delete(self, name: str) -> bool:
        if name == LIKED_NAME or name not in self.playlists:
            return False
        del self.playlists[name]
        self.save()
        return True

    def rename(self, old_name: str, new_name: str) -> Optional[str]:
        new_clean = new_name.strip()
        if (
            old_name == LIKED_NAME
            or old_name not in self.playlists
            or not new_clean
            or new_clean in self.playlists
        ):
            return None
        rebuilt: Dict[str, List[Track]] = {}
        for k, v in self.playlists.items():
            rebuilt[new_clean if k == old_name else k] = v
        self.playlists = rebuilt
        self.save()
        return new_clean

    def add_track(self, playlist_name: str, track: Track) -> bool:
        if playlist_name not in self.playlists:
            self.playlists[playlist_name] = []
        tracks = self.playlists[playlist_name]
        if any(t.url == track.url for t in tracks):
            return False
        tracks.append(track)
        self.save()
        return True

    def add_tracks(self, playlist_name: str, new_tracks: List[Track]) -> int:
        if playlist_name not in self.playlists:
            self.playlists[playlist_name] = []
        tracks = self.playlists[playlist_name]
        existing = {t.url for t in tracks}
        added = 0
        for t in new_tracks:
            if t.url not in existing:
                tracks.append(t)
                existing.add(t.url)
                added += 1
        if added:
            self.save()
        return added

    def remove_index(self, playlist_name: str, index: int) -> bool:
        tracks = self.playlists.get(playlist_name)
        if not tracks or index < 0 or index >= len(tracks):
            return False
        tracks.pop(index)
        self.save()
        return True

    def toggle_liked(self, track: Track) -> bool:
        """Toggle track in Liked Songs. Returns True if now liked."""
        liked = self.playlists.setdefault(LIKED_NAME, [])
        for i, t in enumerate(liked):
            if t.url == track.url:
                liked.pop(i)
                self.save()
                return False
        liked.append(track)
        self.save()
        return True

    def is_liked(self, track: Optional[Track]) -> bool:
        if not track:
            return False
        return any(t.url == track.url for t in self.playlists.get(LIKED_NAME, []))


def import_from_url(url: str) -> Tuple[str, List[Track]]:
    """Import tracks from a Spotify playlist/album or SoundCloud likes/set URL."""
    url = url.strip()
    if not url:
        raise ValueError("Empty URL.")

    if "open.spotify.com" in url or "spotify.link/" in url or "spoti.fi/" in url:
        label, tracks = resolve_spotify_input(url)
        if not tracks:
            raise ValueError("No tracks found in Spotify link.")
        # Clean playlist name from label like "Spotify Playlist: Name (50)"
        clean_name = re.sub(r"^Spotify\s+\w+:\s*", "", label)
        clean_name = re.sub(r"\s*\(\d+\)\s*$", "", clean_name).strip() or "Spotify Import"
        return (clean_name, tracks)

    if "soundcloud.com/" in url:
        tracks = search_soundcloud(url, limit=200)
        if not tracks:
            raise ValueError("No tracks found at this SoundCloud link.")
        # Derive a nice name from URL path (e.g. "SoundCloud Likes" or set name)
        m_likes = re.search(r"soundcloud\.com/([^/]+)/likes", url)
        m_set = re.search(r"soundcloud\.com/[^/]+/sets/([^/?#]+)", url)
        if m_likes:
            name = f"SC Likes ({m_likes.group(1)})"
        elif m_set:
            name = f"SC: {m_set.group(1).replace('-', ' ').title()}"
        else:
            name = "SoundCloud Import"
        return (name, tracks)

    raise ValueError("Unsupported URL. Use a Spotify playlist/album or SoundCloud likes/playlist link.")


def import_from_file(path: str) -> Tuple[str, List[Track]]:
    """Import tracks from Exportify Spotify CSV, plain TXT, or M3U/M3U8."""
    ext = os.path.splitext(path)[1].lower()
    base_name = os.path.splitext(os.path.basename(path))[0] or "Imported Playlist"
    tracks: List[Track] = []

    if ext == ".csv":
        with open(path, "r", encoding="utf-8-sig", errors="ignore", newline="") as f:
            reader = csv.DictReader(f)
            headers_map = {h.lower().strip(): h for h in (reader.fieldnames or [])}
            title_col = (
                headers_map.get("track name")
                or headers_map.get("title")
                or headers_map.get("name")
                or headers_map.get("song")
            )
            artist_col = (
                headers_map.get("artist name(s)")
                or headers_map.get("artist")
                or headers_map.get("artists")
                or headers_map.get("artist name")
            )
            if not title_col:
                raise ValueError("CSV must contain a 'Track Name' or 'Title' column (e.g. Exportify CSV).")
            for row in reader:
                title = (row.get(title_col) or "").strip()
                artist = (row.get(artist_col) or "").replace(";", ", ").strip() if artist_col else ""
                if not title:
                    continue
                tracks.append(
                    Track(
                        title=title,
                        artist=artist or "Spotify Import",
                        source="spotify",
                        url=f"{artist} {title}".strip(),
                        is_live=False,
                    )
                )
        return (base_name, tracks)

    if ext in (".m3u", ".m3u8"):
        pending_title = ""
        with open(path, "r", encoding="utf-8-sig", errors="ignore") as f:
            for raw in f:
                line = raw.strip()
                if not line:
                    continue
                if line.startswith("#EXTINF:"):
                    parts = line.split(",", 1)
                    pending_title = parts[1].strip() if len(parts) > 1 else ""
                elif not line.startswith("#"):
                    is_http = line.startswith("http://") or line.startswith("https://")
                    tracks.append(
                        Track(
                            title=pending_title or os.path.basename(line),
                            artist="M3U Stream" if is_http else "Local",
                            source="radio" if is_http else "spotify",
                            url=line,
                            is_live=is_http,
                            stream_url=line if is_http else "",
                        )
                    )
                    pending_title = ""
        return (base_name, tracks)

    # Plain .txt: "Artist - Title" per line
    with open(path, "r", encoding="utf-8-sig", errors="ignore") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if " - " in line:
                artist, title = line.split(" - ", 1)
            elif " — " in line:
                artist, title = line.split(" — ", 1)
            else:
                artist, title = "", line
            tracks.append(
                Track(
                    title=title.strip(),
                    artist=artist.strip() or "Imported",
                    source="spotify",
                    url=f"{artist.strip()} {title.strip()}".strip(),
                    is_live=False,
                )
            )
    return (base_name, tracks)
