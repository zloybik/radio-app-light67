<div align="center">

# ⚡ Radio APP Light 67

**Zero-FPS Windows Music & Internet Radio Player for Gamers**

*Listen to **Radio Medved**, **Spotify** (links & studio originals), **SoundCloud**, and **30,000+ radio stations** without sacrificing a single frame in CS2, Valorant, Dota 2, or Fortnite.*

![Platform](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011-0078D6?style=for-the-badge&logo=windows&logoColor=white)
![GPU Usage](https://img.shields.io/badge/GPU%20Usage-0%25-3ee68a?style=for-the-badge)
![RAM](https://img.shields.io/badge/RAM-~7%E2%80%9315%20MB-00e5ff?style=for-the-badge)
![Cold Start](https://img.shields.io/badge/Cold%20Start-~190%20ms-a87ffb?style=for-the-badge)
![Discord RPC](https://img.shields.io/badge/Discord%20RPC-Toggleable-5865F2?style=for-the-badge&logo=discord&logoColor=white)

</div>

---

## 📊 Why Light 67?

Modern music apps wrap an entire Chromium browser just to decode an audio stream — eating gigabytes of RAM, GPU compositing cycles, and tanking your `1% low` FPS.

| Metric | Spotify Desktop | Browser Web Player | **⚡ Radio APP Light 67** |
| :--- | :---: | :---: | :---: |
| **RAM Usage (Active)** | 400 – 900 MB | 350 – 1,200 MB | **~7 – 15 MB** *(after trim)* |
| **GPU Usage** | 2 – 8% (Chromium) | 3 – 12% | **0%** (`--vo=null`, native GDI) |
| **Background UI CPU** | Constant polling | Constant polling | **0.0%** *(Zero-Render Sleep)* |
| **Core 0/1 Interference** | Yes | Yes | **No** *(CPU Affinity pinned)* |
| **Cold Start** | 3 – 6 sec | 2 – 5 sec | **~190 ms** *(lazy `yt-dlp`)* |

---

## ✨ Features

- **📻 Live Internet Radio & Radio Medved**
  - Direct integration with [`radiomedved.ru`](https://radiomedved.ru) (**Medved 320k** & **Zoomer Radio 320k**) with live now-playing track info and real cover art.
  - Built-in gaming/chill presets (*Radio Record, Phonk, Lo-Fi, Russian Mix, Trap, Nightride FM*).
  - Search **30,000+ global stations** via Radio Browser API or add any custom `.mp3` / `.aac` / `.m3u8` stream URL.
- **🟢 Spotify (No Client, No Login)**
  - Paste any Spotify **track**, **playlist**, **album**, or `spotify.link` short URL — or search by text.
  - Automatically matches **official studio masters** (filters out concert fan-cams, 8D edits, and slowed reuploads unless you explicitly search for them) with automatic **SoundCloud fallback**.
- **🟠 SoundCloud**
  - Direct track search and playlist/track URL streaming.
- **🎮 Translucent `GAME BAR` Mode**
  - Collapses into a sleek always-on-top compact bar (`90%` opacity) with clickable seekbar, volume control, and instant RAM trim.
- **🎚️ Built-in Audio Equalizer (`EQ`)** *(runs natively inside `mpv`, ~0.05% CPU)*
  - `FLAT` — clean studio output
  - `BASS` — +5 dB sub-bass punch for phonk & radio
  - `GAMING` — light low-cut + vocal clarity so in-game footsteps stay sharp over music
  - `NIGHT` — gentle dynamic compression for late-night sessions
- **💬 Toggleable Discord Rich Presence (`RPC: OFF / ON`)**
  - **Off by default** (0% overhead). Zero external libraries — talks directly to Discord's local Windows Named Pipe.
  - Displays `Listening` status with **real album cover art** and track progress timer.
  - **Right-click `RPC`** in the header to set your own custom Discord Application ID.
- **📂 Full Local Playlist System & 1-Click Importer (`PLAYLISTS ★`)**
  - Built-in **★ Liked Songs** + unlimited custom playlists (create, rename, delete, right-click any track to add).
  - **Direct Spotify Account Sync (OAuth PKCE)**: 1-click browser login syncs **all Liked Songs + all private & public playlists** directly into Light 67 (zero extra dependencies, 0% idle CPU).
  - Also imports Spotify playlist/album URLs, SoundCloud Likes (`soundcloud.com/<user>/likes`) & sets, Exportify `.csv`, `.m3u/.m3u8`, or `.txt` — plus `SAVE PL` button on Spotify & SoundCloud tabs.
- **🔄 Full Automatic Self-Updater**
  - Checks GitHub Releases silently on startup, pops up a dark **Changelog** notification (`UPDATE NOW` / `LATER`), downloads the new `.exe` with a live progress bar, atomically replaces itself, and relaunches automatically — zero manual steps.
- **⏱️ Extras**
  - Sleep timer (`15m / 30m / 60m`), Shuffle (`🔀`), Repeat (`🔁 / 🔂`), Quick Seek (`-10s / +10s`), Favorites (`★`), right-click context menu, and persistent settings (`config.json`).

---

## ⚙️ Under the Hood (FPS & RAM Engineering)

1. **Headless `mpv` over Windows Named Pipe IPC** — launched with `--vo=null --no-video --no-osc --no-osd-bar --no-sub --ad-lavc-threads=1 --demuxer-max-bytes=1MiB` and automatic live-stream reconnection.
2. **CPU Core Affinity Pinning** — `mpv.exe` is pinned to the last 2 logical CPU cores (`SetProcessAffinityMask`), keeping Core 0/1 completely clear for game render threads.
3. **Windows 11 Efficiency Mode (EcoQoS) + Below Normal Priority** — the UI process runs at `BELOW_NORMAL_PRIORITY_CLASS` with Win11 power throttling so Windows always schedules your game first.
4. **Dual-Process Working Set Trim (`⚡ RAM`)** — runs Python `gc.collect()` and `SetProcessWorkingSetSize(-1, -1)` on both UI and `mpv`, slashing active RAM down to **~5–15 MB**.
5. **Zero-Render Sleep on Minimize** — minimizing the window pauses UI timers and trims memory immediately.
6. **Lazy `yt-dlp` + Next-Track Pre-Resolve** — `yt-dlp` is never imported until you touch Spotify/SoundCloud, and the next playlist track is silently pre-resolved in the background for instant skipping.
7. **HTTP Keep-Alive Pooling + Tuned GC + Bounded LRU Cache** — reuses TLS sockets for zero handshake spam, raises cyclic GC thresholds so Python never pauses mid-game, and auto-trims RAM after every track start.
8. **Native Windows 11 Dark Titlebar** — styled via Win32 `DwmSetWindowAttribute` with zero GPU overhead.

---

## ⌨️ Global In-Game Hotkeys

Uses native Win32 `RegisterHotKey` (blocking message loop, **0.0% idle CPU**, works in borderless/fullscreen games):

| Shortcut | Action |
| :--- | :--- |
| `Ctrl + Alt + Space` | Play / Pause |
| `Ctrl + Alt + Right` / `Left` | Next / Previous track or station |
| `Ctrl + Alt + Up` / `Down` | Volume ±5% |
| `Ctrl + Alt + M` | Mute / Unmute |

---

## 🚀 Quick Start

### Prerequisite
Install [`mpv`](https://mpv.io/) (audio backend) via Winget — or drop a portable `mpv.exe` next to the app:
```powershell
winget install shinchiro.mpv
```

### Option 1: Standalone `.exe` (Recommended)
1. Download `RadioAppLight67.exe` from [**Releases**](https://github.com/zloybik/radio-app-light67/releases).
2. Double-click `RadioAppLight67.exe` — if `mpv` isn't installed yet, the app offers **1-click automatic installation** via `winget` and starts immediately.

### Option 2: Run from Source
```powershell
git clone https://github.com/zloybik/radio-app-light67.git
cd radio-app-light67
pip install -r requirements.txt
.\START_LIGHT67.bat
```

### Build Your Own Standalone `.exe`
```powershell
pip install pyinstaller
.\build_exe.bat
```
Output: `dist\RadioAppLight67.exe` (~22 MB single-file executable).

---

<div align="center">
<sub>Built for gamers who refuse to give 800 MB of RAM to a music player.</sub>
</div>
