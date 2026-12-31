"""Music & Radio providers for Radio APP Light 67.

Supports:
- Radio Medved (radiomedved.ru live channels + live now-playing API)
- Built-in gaming/chill radio presets + Radio Browser search (30,000+ stations)
- SoundCloud search, tracks, and playlists via yt-dlp
- Spotify tracks, playlists, albums (via public embed metadata) & search,
  resolved to ultra-light audio-only streams without needing the Spotify app.
"""
from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import asdict, dataclass
from typing import List, Optional, Tuple

import requests


def _app_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))

_yt_dlp = None


def _get_yt_dlp():
    """Lazy-load yt_dlp only when Spotify/SoundCloud is used (saves ~25 MB on radio startup)."""
    global _yt_dlp
    if _yt_dlp is None:
        import yt_dlp as _mod
        _yt_dlp = _mod
    return _yt_dlp

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
}

FAVORITES_FILE = os.path.join(_app_dir(), "favorites.json")
CONFIG_FILE = os.path.join(_app_dir(), "config.json")

NOISE_WORDS = (
    "slowed", "sped up", "speed up", "nightcore", "8d", "reverb",
    "акапелла", "acapella", "концерт", "live", "cover", "кавер",
    "karaoke", "караоке", "instrumental", "минус", "remix", "ремикс",
)


def _score_match(query: str, title: str, artist: str) -> float:
    """Rank studio originals highest and demote slowed/8D/live unless requested."""
    q_low = query.lower()
    q_tokens = [w for w in re.findall(r"[a-zа-яё0-9]+", q_low) if len(w) > 1]
    hay = f"{artist} {title}".lower()
    if not q_tokens:
        return 0.0
    hits = sum(1 for w in q_tokens if w in hay)
    score = hits / len(q_tokens)
    for bad in NOISE_WORDS:
        if bad in hay and bad not in q_low:
            score -= 0.45
    return score


@dataclass(slots=True)
class Track:
    title: str
    artist: str
    source: str  # "radio", "medved", "soundcloud", "spotify"
    url: str  # stream URL, SoundCloud URL, or search query
    is_live: bool = False
    channel_id: str = ""  # for Radio Medved now-playing polling
    stream_url: str = ""  # resolved direct audio URL cache
    cover_url: str = ""  # album / station cover art for Discord RPC

    def display_name(self) -> str:
        if self.artist and self.artist.lower() not in self.title.lower():
            return f"{self.artist} — {self.title}"
        return self.title


# Curated ultra-reliable radio presets (320/128kbps direct streams)
BUILTIN_RADIO_STATIONS: List[Track] = [
    Track(
        title="Radio Medved (Main 320k)",
        artist="radiomedved.ru",
        source="medved",
        url="https://air.radiomedved.ru/rm320_main",
        is_live=True,
        channel_id="medved",
        stream_url="https://air.radiomedved.ru/rm320_main",
    ),
    Track(
        title="Zoomer Radio (320k)",
        artist="radiomedved.ru",
        source="medved",
        url="https://air.radiomedved.ru/mzr320_main",
        is_live=True,
        channel_id="zoomer",
        stream_url="https://air.radiomedved.ru/mzr320_main",
    ),
    Track(
        title="Radio Record",
        artist="Dance / Electronic",
        source="radio",
        url="https://radiorecord.hostingradio.ru/rr_main96.aacp",
        is_live=True,
        stream_url="https://radiorecord.hostingradio.ru/rr_main96.aacp",
    ),
    Track(
        title="Record Phonk",
        artist="Phonk / Drift",
        source="radio",
        url="https://radiorecord.hostingradio.ru/phonk96.aacp",
        is_live=True,
        stream_url="https://radiorecord.hostingradio.ru/phonk96.aacp",
    ),
    Track(
        title="Record Lo-Fi",
        artist="Chill / Study / Focus",
        source="radio",
        url="https://radiorecord.hostingradio.ru/lofi96.aacp",
        is_live=True,
        stream_url="https://radiorecord.hostingradio.ru/lofi96.aacp",
    ),
    Track(
        title="Record Russian Mix",
        artist="Russian Hits",
        source="radio",
        url="https://radiorecord.hostingradio.ru/rus96.aacp",
        is_live=True,
        stream_url="https://radiorecord.hostingradio.ru/rus96.aacp",
    ),
    Track(
        title="Record Trap / Bass",
        artist="Trap / Gaming",
        source="radio",
        url="https://radiorecord.hostingradio.ru/trap96.aacp",
        is_live=True,
        stream_url="https://radiorecord.hostingradio.ru/trap96.aacp",
    ),
    Track(
        title="Nightride FM",
        artist="Synthwave / Retrowave",
        source="radio",
        url="https://stream.nightride.fm/nightride.m4a",
        is_live=True,
        stream_url="https://stream.nightride.fm/nightride.m4a",
    ),
]


def fetch_radiomedved_channels() -> List[Track]:
    """Fetch live channel list directly from radiomedved.ru/api/channels."""
    try:
        r = requests.get("https://radiomedved.ru/api/channels", headers=HEADERS, timeout=6)
        r.raise_for_status()
        items = r.json().get("items", [])
        tracks: List[Track] = []
        for ch in items:
            if ch.get("status") != "active":
                continue
            s_url = ch.get("stream_url", "")
            if not s_url:
                continue
            tracks.append(
                Track(
                    title=f"{ch.get('name', 'Medved')} ({ch.get('description', 'Radio Medved')})",
                    artist="radiomedved.ru",
                    source="medved",
                    url=s_url,
                    is_live=True,
                    channel_id=ch.get("id", "medved"),
                    stream_url=s_url,
                )
            )
        return tracks
    except Exception:
        return [t for t in BUILTIN_RADIO_STATIONS if t.source == "medved"]


def fetch_radiomedved_now_playing(channel_id: str) -> Optional[Tuple[str, str]]:
    """Poll current (track_text, cover_url) on a Radio Medved channel."""
    try:
        r = requests.get(
            f"https://radiomedved.ru/api/now-playing?channel={channel_id}",
            headers=HEADERS,
            timeout=5,
        )
        r.raise_for_status()
        data = r.json()
        title = (data.get("title") or "").strip()
        artist = (data.get("artist") or "").strip()
        cover = (data.get("cover") or "").strip()
        if cover.startswith("/"):
            cover = f"https://radiomedved.ru{cover}"
        text = f"{artist} — {title}" if (artist and title) else title
        return (text, cover) if text else None
    except Exception:
        return None


def search_radio_browser(query: str, limit: int = 15) -> List[Track]:
    """Search global internet radio stations via Radio Browser API."""
    query = query.strip()
    if not query:
        return []
    servers = [
        "https://de1.api.radio-browser.info",
        "https://fi1.api.radio-browser.info",
        "https://nl1.api.radio-browser.info",
    ]
    for srv in servers:
        try:
            r = requests.get(
                f"{srv}/json/stations/search",
                params={
                    "name": query,
                    "limit": limit,
                    "hidebroken": "true",
                    "order": "clickcount",
                    "reverse": "true",
                },
                headers={"User-Agent": "RadioAppLight67/1.0"},
                timeout=6,
            )
            r.raise_for_status()
            out: List[Track] = []
            for st in r.json():
                stream = st.get("url_resolved") or st.get("url")
                if not stream:
                    continue
                br = st.get("bitrate")
                tag = f"{st.get('countrycode', '')} {br}k".strip() if br else st.get("countrycode", "Radio")
                out.append(
                    Track(
                        title=(st.get("name") or "Radio").strip(),
                        artist=tag or "Internet Radio",
                        source="radio",
                        url=stream,
                        is_live=True,
                        stream_url=stream,
                    )
                )
            return out
        except Exception:
            continue
    return []


def search_soundcloud(query: str, limit: int = 12) -> List[Track]:
    """Search SoundCloud tracks or load a SoundCloud URL / playlist."""
    query = query.strip()
    if not query:
        return []

    is_url = query.startswith("http://") or query.startswith("https://")
    target = query if is_url else f"scsearch{limit}:{query}"

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "skip_download": True,
    }
    tracks: List[Track] = []
    with _get_yt_dlp().YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(target, download=False)
        if not info:
            return []
        entries = info.get("entries")
        if entries is not None:
            for e in entries:
                if not e:
                    continue
                url = e.get("webpage_url") or e.get("url")
                if not url:
                    continue
                tracks.append(
                    Track(
                        title=e.get("title") or "SoundCloud Track",
                        artist=e.get("uploader") or "SoundCloud",
                        source="soundcloud",
                        url=url,
                        is_live=False,
                    )
                )
        else:
            url = info.get("webpage_url") or info.get("url") or query
            tracks.append(
                Track(
                    title=info.get("title") or "SoundCloud Track",
                    artist=info.get("uploader") or "SoundCloud",
                    source="soundcloud",
                    url=url,
                    is_live=False,
                )
            )
    return tracks


SPOTIFY_RE = re.compile(
    r"https?://open\.spotify\.com/(?:intl-[a-z]{2}/)?(track|playlist|album|artist)/([A-Za-z0-9]+)"
)


def search_ytm_songs(query: str, limit: int = 12) -> List[Track]:
    """Search official studio songs via YouTube Music Songs-only API.

    Returns official distributor-delivered studio masters (same releases as
    Spotify) without concert videos, 8D remixes, or fan reuploads.
    """
    url = "https://music.youtube.com/youtubei/v1/search?prettyPrint=false"
    payload = {
        "context": {
            "client": {
                "clientName": "WEB_REMIX",
                "clientVersion": "1.20250101.01.00",
                "hl": "ru",
                "gl": "RU",
            }
        },
        "query": query,
        "params": "EgWKAQIIAWoKEAkQBRAKEAMQBA%3D%3D",  # Songs-only filter
    }
    r = requests.post(url, json=payload, headers=HEADERS, timeout=8)
    r.raise_for_status()
    data = r.json()

    tracks: List[Track] = []
    seen: set[str] = set()

    def walk(obj) -> None:
        if len(tracks) >= limit:
            return
        if isinstance(obj, dict):
            if "musicResponsiveListItemRenderer" in obj:
                item = obj["musicResponsiveListItemRenderer"]
                vid = (
                    item.get("overlay", {})
                    .get("musicItemThumbnailOverlayRenderer", {})
                    .get("content", {})
                    .get("musicPlayButtonRenderer", {})
                    .get("playNavigationEndpoint", {})
                    .get("watchEndpoint", {})
                    .get("videoId")
                )
                if vid and vid not in seen:
                    cols = item.get("flexColumns", [])
                    texts = []
                    for c in cols:
                        runs = (
                            c.get("musicResponsiveListItemFlexColumnRenderer", {})
                            .get("text", {})
                            .get("runs", [])
                        )
                        texts.append("".join(x.get("text", "") for x in runs).strip())
                    if texts and texts[0]:
                        seen.add(vid)
                        title = texts[0]
                        sub = texts[1] if len(texts) > 1 else ""
                        artist = sub.split("•")[0].strip() if sub else "Studio Original"
                        thumbs = (
                            item.get("thumbnail", {})
                            .get("musicThumbnailRenderer", {})
                            .get("thumbnail", {})
                            .get("thumbnails", [])
                        )
                        cover = thumbs[-1].get("url", "") if thumbs else f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
                        tracks.append(
                            Track(
                                title=title,
                                artist=artist,
                                source="spotify",
                                url=f"https://music.youtube.com/watch?v={vid}",
                                is_live=False,
                                cover_url=cover,
                            )
                        )
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for v in obj:
                walk(v)

    walk(data)
    return tracks


def resolve_spotify_input(query: str) -> Tuple[str, List[Track]]:
    """Parse a Spotify track/playlist/album/artist URL or search by text.

    Returns (label, tracks).
    """
    query = query.strip()
    if not query:
        return ("", [])

    # Expand spotify.link short URLs automatically
    if "spotify.link/" in query or "spoti.fi/" in query:
        try:
            resp = requests.get(query, headers=HEADERS, timeout=8, allow_redirects=True)
            query = resp.url
        except Exception:
            pass

    m = SPOTIFY_RE.search(query)
    if m:
        kind, item_id = m.group(1), m.group(2)
        embed_url = f"https://open.spotify.com/embed/{kind}/{item_id}"
        r = requests.get(embed_url, headers=HEADERS, timeout=10)
        r.raise_for_status()
        nm = re.search(
            r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.DOTALL
        )
        if not nm:
            raise ValueError("Не удалось прочитать метаданные Spotify. Проверь ссылку.")

        data = json.loads(nm.group(1))
        ent = data["props"]["pageProps"]["state"]["data"]["entity"]

        if kind == "track":
            title = ent.get("name", "Unknown Track")
            artists = ", ".join(a.get("name", "") for a in ent.get("artists", []) if a.get("name"))
            return (
                f"Spotify Track: {title}",
                [
                    Track(
                        title=title,
                        artist=artists or "Spotify",
                        source="spotify",
                        url=f"{artists} {title}".strip(),
                        is_live=False,
                    )
                ],
            )
        else:
            name = ent.get("name", f"Spotify {kind}")
            track_list = ent.get("trackList", [])
            tracks: List[Track] = []
            for item in track_list:
                t_title = (item.get("title") or "").strip()
                t_artist = (item.get("subtitle") or "").replace("\xa0", " ").strip()
                if not t_title:
                    continue
                tracks.append(
                    Track(
                        title=t_title,
                        artist=t_artist or "Spotify",
                        source="spotify",
                        url=f"{t_artist} {t_title}".strip(),
                        is_live=False,
                    )
                )
            return (f"Spotify {kind.title()}: {name} ({len(tracks)})", tracks)

    # Text search -> official studio songs via YouTube Music Songs-only API
    # with smart scoring + automatic SoundCloud fallback for underground/missing tracks.
    combined: List[Track] = []
    try:
        ytm_tracks = search_ytm_songs(query, limit=12)
        ytm_tracks.sort(key=lambda t: _score_match(query, t.title, t.artist), reverse=True)
        combined.extend(ytm_tracks)
    except Exception:
        pass

    best_score = (
        _score_match(query, combined[0].title, combined[0].artist) if combined else 0.0
    )
    if best_score < 0.75:
        try:
            sc_tracks = search_soundcloud(query, limit=6)
            sc_tracks.sort(key=lambda t: _score_match(query, t.title, t.artist), reverse=True)
            if not combined:
                combined.extend(sc_tracks)
            else:
                # Put strong SoundCloud originals right near the top if YTM missed
                combined = sc_tracks[:3] + combined[:9]
        except Exception:
            pass

    if combined:
        return (f"Оригиналы: {query} ({len(combined)})", combined)

    # Fallback to yt-dlp search if YTM API is unavailable
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "skip_download": True,
    }
    tracks = []
    with _get_yt_dlp().YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(f"ytsearch12:{query} audio", download=False)
        for e in (info or {}).get("entries", []) or []:
            if not e:
                continue
            vid_url = e.get("webpage_url") or (
                f"https://www.youtube.com/watch?v={e['id']}" if e.get("id") else e.get("url")
            )
            if not vid_url:
                continue
            tracks.append(
                Track(
                    title=e.get("title") or query,
                    artist=e.get("channel") or e.get("uploader") or "Spotify/YT Audio",
                    source="spotify",
                    url=vid_url,
                    is_live=False,
                )
            )
    return (f"Поиск: {query}", tracks)


def resolve_playable_stream(track: Track) -> Tuple[str, str]:
    """Resolve any Track into (direct_audio_url, user_agent) for mpv."""
    if track.is_live and track.stream_url:
        return (track.stream_url, HEADERS["User-Agent"])
    if track.is_live:
        return (track.url, HEADERS["User-Agent"])

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "format": "bestaudio[protocol^=http][ext=m4a]/bestaudio[protocol^=http]/bestaudio/best",
        "noplaylist": True,
        "skip_download": True,
    }

    target = track.url
    targets = [target]
    if track.source == "spotify" and not (
        target.startswith("http://") or target.startswith("https://")
    ):
        # Spotify track metadata -> find official studio master via YTM Songs first
        targets = []
        try:
            ytm_hit = search_ytm_songs(target, limit=1)
            if ytm_hit:
                targets.append(ytm_hit[0].url)
        except Exception:
            pass
        targets.extend([f"ytsearch1:{target} audio", f"scsearch1:{target}"])

    last_err: Optional[Exception] = None
    with _get_yt_dlp().YoutubeDL(ydl_opts) as ydl:
        for cand in targets:
            try:
                info = ydl.extract_info(cand, download=False)
                if not info:
                    continue
                if "entries" in info and info["entries"]:
                    info = info["entries"][0]
                stream = info.get("url")
                if stream:
                    ua = (info.get("http_headers") or {}).get("User-Agent", "")
                    return (stream, ua)
            except Exception as exc:
                last_err = exc
    raise RuntimeError(f"Не удалось получить аудиопоток: {last_err or 'не найдено'}")


def load_favorites() -> List[Track]:
    if not os.path.isfile(FAVORITES_FILE):
        return []
    try:
        with open(FAVORITES_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        return [Track(**item) for item in raw if isinstance(item, dict)]
    except Exception:
        return []


def save_favorites(tracks: List[Track]) -> None:
    try:
        with open(FAVORITES_FILE, "w", encoding="utf-8") as f:
            json.dump([asdict(t) for t in tracks], f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def load_config() -> dict:
    defaults = {
        "volume": 75,
        "shuffle": False,
        "repeat": "all",
        "eq": "FLAT",
        "discord_rpc": False,
        "discord_client_id": "",
    }
    if not os.path.isfile(CONFIG_FILE):
        return defaults
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            defaults.update(data)
    except Exception:
        pass
    return defaults


def save_config(cfg: dict) -> None:
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass
