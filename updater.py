"""Full automatic self-replacing GitHub Releases updater for Radio APP Light 67.

Checks https://api.github.com/repos/zloybik/radio-app-light67/releases/latest
once in the background after startup. When the user confirms an update:
- Frozen .exe mode: downloads the new .exe with live progress, spawns a hidden
  self-deleting Windows swapper script, exits cleanly, replaces the binary, and
  relaunches the updated app automatically.
- Source mode: runs `git pull --ff-only` and relaunches Light67.pyw.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from typing import Callable, Optional, Tuple

import requests

APP_VERSION = "1.3.3"
GITHUB_REPO = "zloybik/radio-app-light67"
LATEST_RELEASE_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"

HEADERS = {
    "User-Agent": f"RadioAppLight67/{APP_VERSION}",
    "Accept": "application/vnd.github+json",
}


@dataclass(slots=True)
class UpdateInfo:
    current_version: str
    latest_version: str
    tag_name: str
    title: str
    changelog: str
    download_url: str
    asset_name: str
    asset_size: int
    html_url: str


def parse_version(ver: str) -> Tuple[int, ...]:
    nums = re.findall(r"\d+", ver or "")
    return tuple(int(x) for x in nums) if nums else (0,)


def is_newer_version(latest: str, current: str = APP_VERSION) -> bool:
    a = parse_version(latest)
    b = parse_version(current)
    max_len = max(len(a), len(b))
    a += (0,) * (max_len - len(a))
    b += (0,) * (max_len - len(b))
    return a > b


def check_for_update() -> Optional[UpdateInfo]:
    """Query GitHub latest release. Returns UpdateInfo if a newer version exists."""
    try:
        r = requests.get(LATEST_RELEASE_API, headers=HEADERS, timeout=6)
        if r.status_code != 200:
            return None
        data = r.json()
        if data.get("draft") or data.get("prerelease"):
            return None

        tag = (data.get("tag_name") or "").strip()
        latest_ver = tag.lstrip("vV").strip()
        if not latest_ver or not is_newer_version(latest_ver, APP_VERSION):
            return None

        # Find the Windows .exe asset
        download_url = ""
        asset_name = ""
        asset_size = 0
        for asset in data.get("assets", []) or []:
            name = (asset.get("name") or "").strip()
            if name.lower().endswith(".exe"):
                download_url = asset.get("browser_download_url") or ""
                asset_name = name
                asset_size = int(asset.get("size") or 0)
                break

        # In frozen exe mode we require a downloadable .exe asset
        if getattr(sys, "frozen", False) and not download_url:
            return None

        changelog = (data.get("body") or "Bug fixes and performance improvements.").strip()
        return UpdateInfo(
            current_version=APP_VERSION,
            latest_version=latest_ver,
            tag_name=tag,
            title=(data.get("name") or f"Release {tag}").strip(),
            changelog=changelog,
            download_url=download_url,
            asset_name=asset_name,
            asset_size=asset_size,
            html_url=data.get("html_url") or f"https://github.com/{GITHUB_REPO}/releases",
        )
    except Exception:
        return None


def download_new_exe(
    info: UpdateInfo,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> str:
    """Download the updated .exe next to the running binary as *.new.exe."""
    target_dir = os.path.dirname(os.path.abspath(sys.executable))
    staged_path = os.path.join(target_dir, f"{info.asset_name or 'RadioAppLight67.exe'}.new")

    with requests.get(info.download_url, headers=HEADERS, stream=True, timeout=30) as r:
        r.raise_for_status()
        total = int(r.headers.get("Content-Length") or info.asset_size or 0)
        downloaded = 0
        with open(staged_path, "wb") as f:
            for chunk in r.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                f.write(chunk)
                downloaded += len(chunk)
                if on_progress:
                    on_progress(downloaded, total)

    if os.path.getsize(staged_path) < 1024 * 1024:
        try:
            os.remove(staged_path)
        except OSError:
            pass
        raise RuntimeError("Downloaded update file is incomplete or corrupted.")
    return staged_path


def launch_self_replace_and_restart(staged_exe_path: str) -> None:
    """Spawn a hidden PowerShell script that waits for exit, swaps .exe, and relaunches.

    Uses UTF-8 with BOM (.ps1) so Unicode paths (Japanese, Cyrillic, etc.) work reliably.
    """
    current_exe = os.path.abspath(sys.executable)
    pid = os.getpid()
    ps1_path = os.path.join(tempfile.gettempdir(), f"light67_updater_{pid}.ps1")

    def _ps_quote(p: str) -> str:
        return "'" + p.replace("'", "''") + "'"

    script = f"""$ErrorActionPreference = 'SilentlyContinue'
$pidToWait = {pid}
$src = {_ps_quote(staged_exe_path)}
$dst = {_ps_quote(current_exe)}

for ($i = 0; $i -lt 40; $i++) {{
    if (-not (Get-Process -Id $pidToWait -ErrorAction SilentlyContinue)) {{
        break
    }}
    Start-Sleep -Milliseconds 300
}}
Start-Sleep -Milliseconds 500

$swapped = $false
for ($tries = 0; $tries -lt 25; $tries++) {{
    try {{
        if (Test-Path -LiteralPath $src) {{
            Move-Item -LiteralPath $src -Destination $dst -Force -ErrorAction Stop
            $swapped = $true
            break
        }}
    }} catch {{
        Start-Sleep -Milliseconds 500
    }}
}}

if ($swapped -and (Test-Path -LiteralPath $dst)) {{
    # Clear inherited PyInstaller env vars so the new onefile .exe unpacks cleanly
    foreach ($var in @('_MEIPASS', '_MEIPASS2', '_PYI_ARCHIVE_FILE', '_PYI_APPLICATION_HOME_DIR', '_PYI_PARENT_PROCESS_LEVEL', '_PYI_SPLASH_IPC', 'TCL_LIBRARY', 'TK_LIBRARY')) {{
        Remove-Item -Path "Env:$var" -ErrorAction SilentlyContinue
    }}
    Start-Process -FilePath $dst -WorkingDirectory (Split-Path -Parent $dst)
}}
Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue
"""
    with open(ps1_path, "w", encoding="utf-8-sig") as f:
        f.write(script)

    clean_env = {
        k: v for k, v in os.environ.items()
        if not k.upper().startswith(("_MEI", "_PYI_"))
        and k.upper() not in ("TCL_LIBRARY", "TK_LIBRARY")
    }
    creation_flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-WindowStyle",
            "Hidden",
            "-File",
            ps1_path,
        ],
        env=clean_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        creationflags=creation_flags,
    )


def update_source_repo_and_restart() -> Tuple[bool, str]:
    """Update via git pull when running from source, then relaunch."""
    repo_dir = os.path.dirname(os.path.abspath(__file__))
    creation_flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        res = subprocess.run(
            ["git", "pull", "--ff-only", "origin", "main"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=creation_flags,
        )
        if res.returncode != 0:
            return (False, (res.stderr or res.stdout or "git pull failed").strip()[:120])
        launcher = os.path.join(repo_dir, "Light67.pyw")
        py_exe = sys.executable.replace("python.exe", "pythonw.exe")
        if not os.path.isfile(py_exe):
            py_exe = sys.executable
        subprocess.Popen(
            [py_exe, launcher],
            cwd=repo_dir,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creation_flags,
        )
        return (True, "Updated! Restarting...")
    except Exception as exc:
        return (False, str(exc))
