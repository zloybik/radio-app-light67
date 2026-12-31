# Radio APP Light 67

Ultra-lightweight **Zero-FPS** Windows music & internet radio player.  
**0% GPU**, **~5–15 MB total RAM** (UI + `mpv` after Working Set trim), zero Electron / Chromium bloat.

## Features
- **Internet Radio & Radio Medved**: built-in Radio Medved (`radiomedved.ru` — Medved 320k & Zoomer Radio 320k with live now-playing & cover art), curated presets (Record, Phonk, Lo-Fi, Trap, Nightride FM), search across 30,000+ Radio Browser stations, and custom stream URLs.
- **Spotify**: paste any Spotify track, playlist, or album link (no Spotify client or login required) or search by text — automatically matches official studio releases with SoundCloud fallback.
- **SoundCloud**: direct search and playback for tracks and playlists.
- **Discord Rich Presence** (off by default): toggleable `RPC: OFF / ON` pill in the header with real album cover art and track progress bar. Right-click `RPC` to set a custom Discord Application ID.
- **Built-in Equalizer (`EQ`)**: `FLAT`, `BASS` (+5 dB), `GAMING` (keeps in-game footsteps clear over music), `NIGHT` (gentle compression).
- **GAME BAR Mode**: compact translucent always-on-top mini bar + **Zero-Render Sleep** when minimized.
- **Gaming-First Optimizations**:
  - `BELOW_NORMAL_PRIORITY_CLASS` + Windows 11 Efficiency Mode (EcoQoS) for UI.
  - CPU core affinity pinning for `mpv` (`SetProcessAffinityMask`) to stay off Core 0/1.
  - Single-threaded audio decoding (`--ad-lavc-threads=1`), `--vo=null` (0% GPU), live radio auto-reconnect.
  - Lazy-loaded `yt-dlp` (~190 ms cold start) + background next-track pre-resolve cache.

## Global Hotkeys (Work In-Game, 0% Idle CPU)
| Shortcut | Action |
| --- | --- |
| `Ctrl + Alt + Space` | Play / Pause |
| `Ctrl + Alt + Right` / `Left` | Next / Previous track or station |
| `Ctrl + Alt + Up` / `Down` | Volume ±5% |
| `Ctrl + Alt + M` | Mute / Unmute |

## Requirements
- Windows 10 / 11
- [mpv](https://mpv.io/) (`winget install shinchiro.mpv` or place `mpv.exe` next to the `.exe`)

## Run from Source
```powershell
pip install -r requirements.txt
.\START_LIGHT67.bat
```

## Build Standalone `.exe`
```powershell
pip install pyinstaller
.\build_exe.bat
```
The standalone executable will be generated at `dist\RadioAppLight67.exe`.
