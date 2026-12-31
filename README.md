# Radio APP Light 67

Ультралёгкий музыкальный и радиоплеер для Windows, который **не крадёт FPS**.  
**0% GPU**, **~5–15 МБ RAM** (UI + `mpv` после Working Set trim), без Electron/Chromium.

## Возможности
- **Radio Medved (`radiomedved.ru`)**: живые каналы **Medved 320k** и **Zoomer Radio 320k** с автообновлением текущего трека и обложки, + пресеты (Record, Phonk, Lo-Fi, Trap, Nightride FM) + поиск по 30 000+ станций + добавление своих URL.
- **Spotify**: вставка ссылок на треки, плейлисты и альбомы (без клиента Spotify и без логина) + поиск студийных оригиналов с автоматическим фоллбэком на SoundCloud.
- **SoundCloud**: прямой поиск и воспроизведение треков/плейлистов.
- **Discord Rich Presence** (выключен по умолчанию): кнопка `RPC: OFF / ON` в шапке, реальные обложки треков и прогресс-бар, ПКМ по кнопке `RPC` для смены Application ID.
- **Эквалайзер (`EQ`)**: `FLAT`, `BASS`, `GAMING` (чистые шаги в шутерах поверх музыки), `NIGHT`.
- **GAME BAR**: полупрозрачная мини-панель поверх окон + **Zero-Render Sleep** при сворачивании.
- **Оптимизации под игры**:
  - `BELOW_NORMAL_PRIORITY_CLASS` + Windows 11 Efficiency Mode (EcoQoS) для UI.
  - Привязка `mpv` к последним ядрам CPU (`SetProcessAffinityMask`) — не трогает Core 0/1.
  - Однопоточный аудиодекодер (`--ad-lavc-threads=1`), `--vo=null` (0% GPU), авто-реконнект радио.
  - Ленивая загрузка `yt-dlp` (холодный старт ~190 мс) + префетч следующего трека.

## Глобальные хоткеи (работают в игре, 0% CPU)
| Комбинация | Действие |
| --- | --- |
| `Ctrl + Alt + Space` | Play / Pause |
| `Ctrl + Alt + →` / `←` | Следующий / предыдущий трек |
| `Ctrl + Alt + ↑` / `↓` | Громкость ±5% |
| `Ctrl + Alt + M` | Mute |

## Требования
- Windows 10 / 11
- [mpv](https://mpv.io/) (`winget install shinchiro.mpv` или положить `mpv.exe` рядом с `.exe`)

## Запуск из исходников
```powershell
pip install -r requirements.txt
.\START_LIGHT67.bat
```

## Сборка standalone `.exe`
```powershell
pip install pyinstaller
.\build_exe.bat
```
Готовый файл появится в `dist\RadioAppLight67.exe`.
