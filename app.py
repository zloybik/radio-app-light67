"""Radio APP Light 67 — Ultra-lightweight Music & Radio player for gamers.

Zero Chromium, zero Electron, zero GPU compositing, zero-render sleep when
minimized. Native Windows 11 dark titlebar, clickable seekbar, EQ presets
(FLAT/BASS/GAMING/NIGHT), next-track pre-resolve, and dual-process RAM trim.
"""
from __future__ import annotations

import ctypes
import os
import random
import sys
import threading
import time
import tkinter as tk
import webbrowser
from tkinter import filedialog, messagebox, simpledialog
from typing import Dict, List, Optional, Tuple

from discord_rpc import DiscordRPC
from engine import (
    MpvEngine,
    enable_win11_efficiency_mode,
    install_mpv_via_winget,
    tune_python_gc,
)
from hotkeys import GlobalHotkeys
from playlists import LIKED_NAME, PlaylistManager, import_from_file, import_from_url
from spotify_sync import REDIRECT_URI as SPOTIFY_REDIRECT_URI, sync_spotify_account
from updater import (
    APP_VERSION,
    UpdateInfo,
    check_for_update,
    download_new_exe,
    launch_self_replace_and_restart,
    update_source_repo_and_restart,
)
from providers import (
    BUILTIN_RADIO_STATIONS,
    Track,
    fetch_radiomedved_channels,
    fetch_radiomedved_now_playing,
    load_config,
    resolve_playable_stream,
    resolve_spotify_input,
    save_config,
    search_radio_browser,
    search_soundcloud,
)

# Obsidian Gamer Palette
BG_ROOT = "#090b10"
BG_CARD = "#10141e"
BG_LIST = "#0d1018"
BG_INPUT = "#151b28"
BG_BTN = "#181f2e"
BG_BTN_HOVER = "#232d42"
BORDER_SUBTLE = "#1e2638"

FG_TEXT = "#f0f4fa"
FG_DIM = "#7e8a9f"
FG_MUTED = "#556075"

ACCENT_CYAN = "#00e5ff"
ACCENT_GREEN = "#3ee68a"
ACCENT_SPOTIFY = "#1db954"
ACCENT_SC = "#ff6a00"
ACCENT_RADIO = "#ff4757"
ACCENT_GOLD = "#f5c542"
ACCENT_PURPLE = "#a87ffb"
ACCENT_DISCORD = "#5865f2"

FONT_BRAND = ("Segoe UI", 11, "bold")
FONT_MAIN = ("Segoe UI", 10)
FONT_BOLD = ("Segoe UI", 9, "bold")
FONT_TITLE = ("Segoe UI", 10, "bold")
FONT_SMALL = ("Segoe UI", 8)
FONT_MONO = ("Consolas", 8)


def set_below_normal_priority() -> None:
    """Lower UI process priority so games always get 100% CPU scheduling."""
    if os.name == "nt":
        try:
            BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            ctypes.windll.kernel32.SetPriorityClass(handle, BELOW_NORMAL_PRIORITY_CLASS)
        except Exception:
            pass


def apply_win11_dark_titlebar(root: tk.Tk) -> None:
    """Enable native Windows 10/11 dark titlebar & obsidian caption color (0% GPU)."""
    if os.name != "nt":
        return
    try:
        root.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
        if not hwnd:
            hwnd = root.winfo_id()
        dwmapi = ctypes.windll.dwmapi
        dark_val = ctypes.c_int(1)
        # DWMWA_USE_IMMERSIVE_DARK_MODE (20 on Win11 / newer Win10, 19 on older Win10)
        dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark_val), ctypes.sizeof(dark_val))
        # DWMWA_CAPTION_COLOR = 35 (COLORREF is 0x00BBGGRR -> #10141e => 0x001E1410)
        caption_color = ctypes.c_int(0x001E1410)
        dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(caption_color), ctypes.sizeof(caption_color))
    except Exception:
        pass


def fmt_time(sec: float) -> str:
    if sec <= 0:
        return "0:00"
    s = int(sec)
    return f"{s // 60}:{s % 60:02d}"


def bind_hover(btn: tk.Button, normal_bg: str, hover_bg: str) -> None:
    btn.bind("<Enter>", lambda _e: btn.configure(bg=hover_bg))
    btn.bind("<Leave>", lambda _e: btn.configure(bg=normal_bg))


def find_icon_path() -> Optional[str]:
    candidates = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            candidates.append(os.path.join(meipass, "light67.ico"))
        candidates.append(os.path.join(os.path.dirname(sys.executable), "light67.ico"))
    candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "light67.ico"))
    for p in candidates:
        if os.path.isfile(p):
            return p
    return None


class Light67App:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(f"Radio APP Light 67  v{APP_VERSION}")
        icon_path = find_icon_path()
        if icon_path:
            try:
                self.root.iconbitmap(icon_path)
            except Exception:
                pass
        self.root.geometry("680x560")
        self.root.minsize(600, 440)
        self.root.configure(bg=BG_ROOT)

        self.compact_mode = False
        self.normal_geometry = "680x560"
        self._window_minimized = False

        # Persistent config
        self.config = load_config()
        self.shuffle_enabled: bool = bool(self.config.get("shuffle", False))
        self.repeat_mode: str = str(self.config.get("repeat", "all"))
        self.eq_mode: str = str(self.config.get("eq", "FLAT"))
        self.rpc_enabled: bool = bool(self.config.get("discord_rpc", False))
        self.rpc = DiscordRPC(client_id=str(self.config.get("discord_client_id", "")))
        self.sleep_minutes: int = 0
        self._sleep_job: Optional[str] = None
        self._ram_job: Optional[str] = None
        self._progress_job: Optional[str] = None

        # Bounded LRU stream pre-resolve cache (max 40 entries -> zero RAM creep)
        self._stream_cache: Dict[str, Tuple[str, str, float]] = {}

        # Playlist library manager (auto-migrates legacy favorites.json)
        self.pl_manager = PlaylistManager()
        self.active_playlist_name: str = LIKED_NAME

        # State
        self.active_tab = "radio"
        self.tab_tracks: dict[str, List[Track]] = {
            "radio": list(BUILTIN_RADIO_STATIONS),
            "spotify": [],
            "soundcloud": [],
            "favs": self.pl_manager.get(LIKED_NAME),
        }
        self.current_playlist: List[Track] = list(BUILTIN_RADIO_STATIONS)
        self.current_index: int = -1
        self.current_track: Optional[Track] = None
        self._play_token: int = 0
        self._medved_poll_job: Optional[str] = None

        # Audio engine
        self.engine = MpvEngine(
            on_track_end=self._on_engine_track_end,
            on_metadata=self._on_engine_metadata,
            on_state=self._on_engine_state,
            initial_volume=int(self.config.get("volume", 75)),
            initial_eq=self.eq_mode,
        )

        self._build_ui()
        apply_win11_dark_titlebar(self.root)
        self._start_engine_and_hotkeys()
        self._render_list()
        self._refresh_medved_channels_async()

        # Minimize/restore zero-render sleep hooks
        self.root.bind("<Unmap>", self._on_minimize)
        self.root.bind("<Map>", self._on_restore)

        self.root.after(1500, self._trim_ram_quietly)
        self.root.after(3000, self._check_updates_async)
        self._schedule_ram_update()
        self._schedule_progress_update()

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ------------------------------------------------------------------ UI --
    def _build_ui(self) -> None:
        # Top Header Bar
        self.header_frame = tk.Frame(
            self.root, bg=BG_CARD, padx=14, pady=9,
            highlightbackground=BORDER_SUBTLE, highlightthickness=1,
        )
        self.header_frame.pack(fill=tk.X)

        tk.Label(
            self.header_frame,
            text="LIGHT 67",
            bg=BG_CARD,
            fg=ACCENT_CYAN,
            font=FONT_BRAND,
        ).pack(side=tk.LEFT)

        self.ram_var = tk.StringVar(value="  •  -- MB  |  0% GPU")
        tk.Label(
            self.header_frame,
            textvariable=self.ram_var,
            bg=BG_CARD,
            fg=ACCENT_GREEN,
            font=FONT_MONO,
        ).pack(side=tk.LEFT, padx=(4, 0))

        # Header Right Pills
        self.btn_compact = tk.Button(
            self.header_frame,
            text="GAME BAR",
            command=self.toggle_compact_mode,
            bg=BG_BTN,
            fg=ACCENT_CYAN,
            activebackground=BG_BTN_HOVER,
            activeforeground=ACCENT_CYAN,
            relief=tk.FLAT,
            font=FONT_BOLD,
            padx=9,
            pady=3,
            cursor="hand2",
        )
        self.btn_compact.pack(side=tk.RIGHT)
        bind_hover(self.btn_compact, BG_BTN, BG_BTN_HOVER)

        self.btn_trim = tk.Button(
            self.header_frame,
            text="⚡ RAM",
            command=self._trim_ram_manual,
            bg=BG_BTN,
            fg=ACCENT_GREEN,
            activebackground=BG_BTN_HOVER,
            activeforeground=ACCENT_GREEN,
            relief=tk.FLAT,
            font=FONT_SMALL,
            padx=7,
            pady=3,
            cursor="hand2",
        )
        self.btn_trim.pack(side=tk.RIGHT, padx=(0, 5))
        bind_hover(self.btn_trim, BG_BTN, BG_BTN_HOVER)

        self.btn_eq = tk.Button(
            self.header_frame,
            text=f"EQ: {self.eq_mode}",
            command=self.cycle_eq,
            bg=BG_BTN,
            fg=ACCENT_PURPLE if self.eq_mode != "FLAT" else FG_DIM,
            activebackground=BG_BTN_HOVER,
            activeforeground=ACCENT_PURPLE,
            relief=tk.FLAT,
            font=FONT_SMALL,
            padx=7,
            pady=3,
            cursor="hand2",
        )
        self.btn_eq.pack(side=tk.RIGHT, padx=(0, 5))
        bind_hover(self.btn_eq, BG_BTN, BG_BTN_HOVER)

        self.btn_sleep = tk.Button(
            self.header_frame,
            text="⏱ OFF",
            command=self.cycle_sleep_timer,
            bg=BG_BTN,
            fg=FG_DIM,
            activebackground=BG_BTN_HOVER,
            activeforeground=ACCENT_GOLD,
            relief=tk.FLAT,
            font=FONT_SMALL,
            padx=7,
            pady=3,
            cursor="hand2",
        )
        self.btn_sleep.pack(side=tk.RIGHT, padx=(0, 5))
        bind_hover(self.btn_sleep, BG_BTN, BG_BTN_HOVER)

        self.btn_rpc = tk.Button(
            self.header_frame,
            text="RPC: ON" if self.rpc_enabled else "RPC: OFF",
            command=self.toggle_discord_rpc,
            bg=BG_BTN,
            fg=ACCENT_DISCORD if self.rpc_enabled else FG_MUTED,
            activebackground=BG_BTN_HOVER,
            activeforeground=ACCENT_DISCORD,
            relief=tk.FLAT,
            font=FONT_SMALL,
            padx=7,
            pady=3,
            cursor="hand2",
        )
        self.btn_rpc.pack(side=tk.RIGHT, padx=(0, 5))
        bind_hover(self.btn_rpc, BG_BTN, BG_BTN_HOVER)
        self.btn_rpc.bind("<Button-3>", lambda _e: self._prompt_discord_client_id())

        # Main Body (hidden in compact Game Bar mode)
        self.body_frame = tk.Frame(self.root, bg=BG_ROOT)
        self.body_frame.pack(fill=tk.BOTH, expand=True, padx=12, pady=(10, 6))

        # Tabs Row with Accent Underlines
        tabs_row = tk.Frame(self.body_frame, bg=BG_ROOT)
        tabs_row.pack(fill=tk.X, pady=(0, 10))

        self.tab_buttons: dict[str, tk.Button] = {}
        self.tab_bars: dict[str, tk.Frame] = {}
        tab_defs = [
            ("radio", "RADIO / MEDVED", ACCENT_RADIO),
            ("spotify", "SPOTIFY", ACCENT_SPOTIFY),
            ("soundcloud", "SOUNDCLOUD", ACCENT_SC),
            ("favs", "PLAYLISTS ★", ACCENT_GOLD),
        ]
        for idx, (key, label, color) in enumerate(tab_defs):
            col = tk.Frame(tabs_row, bg=BG_ROOT)
            col.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0 if idx == 0 else 5, 0))
            btn = tk.Button(
                col,
                text=label,
                command=lambda k=key: self.switch_tab(k),
                bg=BG_CARD,
                fg=FG_DIM,
                activebackground=BG_BTN_HOVER,
                activeforeground=color,
                relief=tk.FLAT,
                font=FONT_BOLD,
                pady=7,
                cursor="hand2",
            )
            btn.pack(fill=tk.X)
            bar = tk.Frame(col, bg=BORDER_SUBTLE, height=2)
            bar.pack(fill=tk.X)
            self.tab_buttons[key] = btn
            self.tab_bars[key] = bar

        # Search / URL Card
        self.search_frame = tk.Frame(
            self.body_frame, bg=BG_CARD, padx=8, pady=6,
            highlightbackground=BORDER_SUBTLE, highlightthickness=1,
        )
        self.search_frame.pack(fill=tk.X, pady=(0, 6))

        self.search_var = tk.StringVar()
        self.search_entry = tk.Entry(
            self.search_frame,
            textvariable=self.search_var,
            bg=BG_INPUT,
            fg=FG_TEXT,
            insertbackground=ACCENT_CYAN,
            relief=tk.FLAT,
            font=FONT_MAIN,
        )
        self.search_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=5, padx=(0, 8))
        self.search_entry.bind("<Return>", lambda _e: self.on_search())

        self.btn_search = tk.Button(
            self.search_frame,
            text="SEARCH",
            command=self.on_search,
            bg=ACCENT_CYAN,
            fg="#071017",
            activebackground="#5cf0ff",
            relief=tk.FLAT,
            font=FONT_BOLD,
            padx=14,
            pady=4,
            cursor="hand2",
        )
        self.btn_search.pack(side=tk.LEFT, padx=(0, 5))

        self.btn_extra = tk.Button(
            self.search_frame,
            text="+ URL",
            command=self.on_extra_action,
            bg=BG_BTN,
            fg=FG_TEXT,
            activebackground=BG_BTN_HOVER,
            relief=tk.FLAT,
            font=FONT_BOLD,
            padx=10,
            pady=4,
            cursor="hand2",
        )
        self.btn_extra.pack(side=tk.LEFT)
        bind_hover(self.btn_extra, BG_BTN, BG_BTN_HOVER)

        self.btn_save_pl = tk.Button(
            self.search_frame,
            text="SAVE PL",
            command=self.save_current_tab_as_playlist,
            bg=BG_BTN,
            fg=ACCENT_GOLD,
            activebackground=BG_BTN_HOVER,
            activeforeground=ACCENT_GOLD,
            relief=tk.FLAT,
            font=FONT_BOLD,
            padx=8,
            pady=4,
            cursor="hand2",
        )
        bind_hover(self.btn_save_pl, BG_BTN, BG_BTN_HOVER)

        # Playlist Management Bar (shown only on PLAYLISTS ★ tab)
        self.pl_bar = tk.Frame(
            self.body_frame, bg=BG_CARD, padx=8, pady=6,
            highlightbackground=BORDER_SUBTLE, highlightthickness=1,
        )
        self.pl_var = tk.StringVar(value=self.active_playlist_name)
        self.pl_menu = tk.OptionMenu(
            self.pl_bar, self.pl_var, *self.pl_manager.names(),
            command=self._on_playlist_selected,
        )
        self.pl_menu.configure(
            bg=BG_INPUT, fg=ACCENT_GOLD, activebackground=BG_BTN_HOVER,
            activeforeground=ACCENT_GOLD, highlightthickness=0, relief=tk.FLAT,
            font=FONT_BOLD, width=22, anchor="w", cursor="hand2",
        )
        self.pl_menu["menu"].configure(
            bg=BG_CARD, fg=FG_TEXT, activebackground=BG_BTN_HOVER,
            activeforeground=ACCENT_CYAN, font=FONT_SMALL,
        )
        self.pl_menu.pack(side=tk.LEFT, padx=(0, 6))

        def mk_pl_btn(text: str, cmd, fg: str = FG_TEXT) -> tk.Button:
            b = tk.Button(
                self.pl_bar, text=text, command=cmd, bg=BG_BTN, fg=fg,
                activebackground=BG_BTN_HOVER, activeforeground=ACCENT_CYAN,
                relief=tk.FLAT, font=FONT_SMALL, padx=8, pady=4, cursor="hand2",
            )
            b.pack(side=tk.LEFT, padx=(0, 4))
            bind_hover(b, BG_BTN, BG_BTN_HOVER)
            return b

        mk_pl_btn("+ NEW", self.create_new_playlist, fg=ACCENT_GREEN)
        mk_pl_btn("IMPORT", self.open_import_modal, fg=ACCENT_CYAN)
        self.btn_pl_rename = mk_pl_btn("RENAME", self.rename_active_playlist, fg=FG_DIM)
        self.btn_pl_del = mk_pl_btn("DEL", self.delete_active_playlist, fg=ACCENT_RADIO)

        # Context Hint Label
        self.hint_var = tk.StringVar()
        tk.Label(
            self.body_frame,
            textvariable=self.hint_var,
            bg=BG_ROOT,
            fg=FG_DIM,
            font=FONT_SMALL,
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 5))

        # Track List Card
        list_wrap = tk.Frame(
            self.body_frame, bg=BG_LIST,
            highlightbackground=BORDER_SUBTLE, highlightthickness=1,
        )
        list_wrap.pack(fill=tk.BOTH, expand=True)

        scrollbar = tk.Scrollbar(list_wrap, bg=BG_CARD, troughcolor=BG_ROOT, relief=tk.FLAT)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        self.listbox = tk.Listbox(
            list_wrap,
            bg=BG_LIST,
            fg=FG_TEXT,
            selectbackground="#1c273b",
            selectforeground=ACCENT_CYAN,
            activestyle="none",
            relief=tk.FLAT,
            highlightthickness=0,
            font=FONT_MAIN,
            yscrollcommand=scrollbar.set,
        )
        self.listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=6, pady=6)
        scrollbar.config(command=self.listbox.yview)

        self.listbox.bind("<Double-Button-1>", lambda _e: self.play_selected())
        self.listbox.bind("<Return>", lambda _e: self.play_selected())
        self.listbox.bind("<Button-3>", self._on_list_right_click)

        # Right-click context menu
        self.ctx_menu = tk.Menu(
            self.root, tearoff=0, bg=BG_CARD, fg=FG_TEXT,
            activebackground=BG_BTN_HOVER, activeforeground=ACCENT_CYAN,
            relief=tk.FLAT, font=FONT_SMALL,
        )
        self.add_to_pl_menu = tk.Menu(
            self.ctx_menu, tearoff=0, bg=BG_CARD, fg=FG_TEXT,
            activebackground=BG_BTN_HOVER, activeforeground=ACCENT_GOLD,
            relief=tk.FLAT, font=FONT_SMALL,
        )
        self.ctx_menu.add_command(label="▶  Play", command=self.play_selected)
        self.ctx_menu.add_command(label="★  Toggle Liked Songs", command=self._toggle_fav_selected)
        self.ctx_menu.add_cascade(label="+  Add to Playlist", menu=self.add_to_pl_menu)
        self.ctx_menu.add_command(label="📋 Copy Title", command=self._copy_selected_name)

        # Bottom Player Card (always visible, even in Game Bar mode)
        self.player_frame = tk.Frame(
            self.root, bg=BG_CARD, padx=14, pady=10,
            highlightbackground=BORDER_SUBTLE, highlightthickness=1,
        )
        self.player_frame.pack(fill=tk.X, side=tk.BOTTOM)

        # Now Playing Row + Time/LIVE Badge
        top_info = tk.Frame(self.player_frame, bg=BG_CARD)
        top_info.pack(fill=tk.X)

        self.now_title_var = tk.StringVar(value="Ready — pick a station or track")
        tk.Label(
            top_info,
            textvariable=self.now_title_var,
            bg=BG_CARD,
            fg=FG_TEXT,
            font=FONT_TITLE,
            anchor="w",
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.time_var = tk.StringVar(value="")
        self.time_label = tk.Label(
            top_info,
            textvariable=self.time_var,
            bg=BG_CARD,
            fg=FG_DIM,
            font=FONT_MONO,
            anchor="e",
        )
        self.time_label.pack(side=tk.RIGHT, padx=(8, 0))

        self.now_sub_var = tk.StringVar(
            value="Hotkeys: Ctrl+Alt+Space (Play) • ←/→ (Track) • ↑/↓ (Vol) • M (Mute)"
        )
        tk.Label(
            self.player_frame,
            textvariable=self.now_sub_var,
            bg=BG_CARD,
            fg=ACCENT_CYAN,
            font=FONT_SMALL,
            anchor="w",
        ).pack(fill=tk.X, pady=(1, 6))

        # Clickable Minimal Seekbar (5px tall, 0% GPU, updates 1x/sec only when visible)
        self.seek_canvas = tk.Canvas(
            self.player_frame,
            height=5,
            bg=BG_INPUT,
            highlightthickness=0,
            cursor="hand2",
        )
        self.seek_canvas.pack(fill=tk.X, pady=(0, 8))
        self.seek_fill = self.seek_canvas.create_rectangle(0, 0, 0, 5, fill=ACCENT_CYAN, width=0)
        self.seek_canvas.bind("<Button-1>", self._on_seek_click)

        # Controls Row
        ctrl = tk.Frame(self.player_frame, bg=BG_CARD)
        ctrl.pack(fill=tk.X)

        def mk_btn(text: str, cmd, fg: str = FG_TEXT, width: int = 3) -> tk.Button:
            b = tk.Button(
                ctrl,
                text=text,
                command=cmd,
                bg=BG_BTN,
                fg=fg,
                activebackground=BG_BTN_HOVER,
                activeforeground=ACCENT_CYAN,
                relief=tk.FLAT,
                font=FONT_BOLD,
                width=width,
                pady=4,
                cursor="hand2",
            )
            b.pack(side=tk.LEFT, padx=(0, 4))
            bind_hover(b, BG_BTN, BG_BTN_HOVER)
            return b

        mk_btn("⏮", self.play_prev, width=3)
        mk_btn("-10", lambda: self.engine.seek(-10), fg=FG_DIM, width=3)
        self.btn_play = mk_btn("▶", self.toggle_play_pause, fg=ACCENT_CYAN, width=4)
        mk_btn("+10", lambda: self.engine.seek(10), fg=FG_DIM, width=3)
        mk_btn("⏭", self.play_next, width=3)
        mk_btn("⏹", self.stop_playback, width=3)
        self.btn_shuffle = mk_btn(
            "🔀",
            self.toggle_shuffle,
            fg=ACCENT_CYAN if self.shuffle_enabled else FG_MUTED,
            width=3,
        )
        self.btn_repeat = mk_btn(
            "🔂" if self.repeat_mode == "one" else "🔁",
            self.toggle_repeat,
            fg=ACCENT_CYAN if self.repeat_mode == "one" else FG_MUTED,
            width=3,
        )
        self.btn_fav = mk_btn("★", self.toggle_favorite_current, fg=ACCENT_GOLD, width=3)

        # Volume on the right
        vol_box = tk.Frame(ctrl, bg=BG_CARD)
        vol_box.pack(side=tk.RIGHT)

        self.btn_mute = tk.Button(
            vol_box,
            text="🔊",
            command=self.toggle_mute,
            bg=BG_CARD,
            fg=FG_TEXT,
            activebackground=BG_CARD,
            relief=tk.FLAT,
            font=FONT_MAIN,
            cursor="hand2",
        )
        self.btn_mute.pack(side=tk.LEFT, padx=(4, 2))

        init_vol = int(self.config.get("volume", 75))
        self.vol_var = tk.IntVar(value=init_vol)
        self.vol_slider = tk.Scale(
            vol_box,
            from_=0,
            to=120,
            orient=tk.HORIZONTAL,
            variable=self.vol_var,
            command=self._on_volume_slide,
            bg=BG_CARD,
            fg=FG_DIM,
            troughcolor=BG_INPUT,
            activebackground=ACCENT_CYAN,
            highlightthickness=0,
            showvalue=False,
            length=100,
            sliderlength=12,
            cursor="hand2",
        )
        self.vol_slider.pack(side=tk.LEFT, padx=(0, 4))

        self.vol_label = tk.Label(
            vol_box,
            text=f"{init_vol}%",
            bg=BG_CARD,
            fg=FG_DIM,
            font=FONT_MONO,
            width=4,
            anchor="e",
        )
        self.vol_label.pack(side=tk.LEFT)

        self._update_tab_styles()

    def _start_engine_and_hotkeys(self) -> None:
        try:
            self.engine.start()
        except FileNotFoundError:
            self._offer_mpv_auto_install()
        except Exception as exc:
            messagebox.showerror("Light 67 — Audio Engine", str(exc))

        self.hotkeys = GlobalHotkeys(
            {
                "play_pause": lambda: self.root.after(0, self.toggle_play_pause),
                "next": lambda: self.root.after(0, self.play_next),
                "prev": lambda: self.root.after(0, self.play_prev),
                "vol_up": lambda: self.root.after(0, lambda: self.change_volume(5)),
                "vol_down": lambda: self.root.after(0, lambda: self.change_volume(-5)),
                "mute": lambda: self.root.after(0, self.toggle_mute),
            }
        )
        self.hotkeys.start()
        if self.rpc_enabled:
            threading.Thread(target=lambda: self.rpc.set_enabled(True), daemon=True).start()

    def _offer_mpv_auto_install(self) -> None:
        yes = messagebox.askyesno(
            "Light 67 — First-Time Setup",
            "mpv audio engine is not installed on this PC.\n\n"
            "Install it automatically now via winget? (~38 MB, takes ~15s)",
            parent=self.root,
        )
        if not yes:
            self.now_sub_var.set("mpv missing — install via: winget install shinchiro.mpv")
            return

        self.now_sub_var.set("Installing mpv audio engine via winget... please wait")

        def worker():
            ok, msg = install_mpv_via_winget()
            if ok:
                try:
                    self.engine.start()
                    self.root.after(0, lambda: self.now_sub_var.set(msg))
                except Exception as exc:
                    err = str(exc)
                    self.root.after(0, lambda: messagebox.showerror("Light 67 — Audio Engine", err))
            else:
                self.root.after(0, lambda: self.now_sub_var.set(msg))
                self.root.after(0, lambda: messagebox.showerror("Light 67 — Setup Failed", msg))

        threading.Thread(target=worker, daemon=True).start()

    # -------------------------------------------------------------- Tabs ----
    def switch_tab(self, tab: str) -> None:
        self.active_tab = tab
        self._update_tab_styles()
        self._render_list()

    def _update_tab_styles(self) -> None:
        colors = {
            "radio": ACCENT_RADIO,
            "spotify": ACCENT_SPOTIFY,
            "soundcloud": ACCENT_SC,
            "favs": ACCENT_GOLD,
        }
        hints = {
            "radio": "Radio Medved (radiomedved.ru) + presets. Type a name to search 30,000+ stations.",
            "spotify": "Paste a Spotify link (track/playlist/album) OR search — click SAVE PL to store it locally.",
            "soundcloud": "Search SoundCloud OR paste track/playlist/likes URL — click SAVE PL to store it locally.",
            "favs": "Your local playlists & Liked Songs. Click IMPORT to bring playlists from Spotify, SoundCloud, or CSV.",
        }
        for key, btn in self.tab_buttons.items():
            if key == self.active_tab:
                btn.configure(bg=BG_BTN, fg=FG_TEXT)
                self.tab_bars[key].configure(bg=colors[key])
            else:
                btn.configure(bg=BG_CARD, fg=FG_DIM)
                self.tab_bars[key].configure(bg=BORDER_SUBTLE)

        self.hint_var.set(hints[self.active_tab])
        self.btn_save_pl.pack_forget()
        self.pl_bar.pack_forget()

        if self.active_tab == "radio":
            self.btn_extra.configure(text="+ URL")
            self.btn_search.configure(text="SEARCH", bg=ACCENT_RADIO, fg=FG_TEXT)
        elif self.active_tab == "spotify":
            self.btn_extra.configure(text="PASTE")
            self.btn_search.configure(text="LOAD", bg=ACCENT_SPOTIFY, fg="#06120a")
            self.btn_save_pl.pack(side=tk.LEFT, padx=(5, 0))
        elif self.active_tab == "soundcloud":
            self.btn_extra.configure(text="PASTE")
            self.btn_search.configure(text="SEARCH", bg=ACCENT_SC, fg="#140900")
            self.btn_save_pl.pack(side=tk.LEFT, padx=(5, 0))
        else:
            self.btn_extra.configure(text="REMOVE")
            self.btn_search.configure(text="FILTER", bg=ACCENT_GOLD, fg="#141004")
            self.pl_bar.pack(fill=tk.X, pady=(0, 6), before=self.search_frame)
            self._sync_active_playlist_view()

    def _render_list(self, filter_text: str = "") -> None:
        self.listbox.delete(0, tk.END)
        tracks = self.tab_tracks.get(self.active_tab, [])
        ft = filter_text.strip().lower()
        tag_map = {
            "medved": "● MEDVED ",
            "radio": "● RADIO  ",
            "spotify": "♫ SPOT   ",
            "soundcloud": "☁ SC     ",
        }
        for t in tracks:
            line = f" {tag_map.get(t.source, '♪ AUDIO  ')}  {t.display_name()}"
            if ft and ft not in line.lower():
                continue
            is_cur = bool(self.current_track and t.url == self.current_track.url)
            if is_cur:
                line = f" ▶ {t.display_name()}"
            self.listbox.insert(tk.END, line)
            if is_cur:
                self.listbox.itemconfig(self.listbox.size() - 1, fg=ACCENT_CYAN)

    # ----------------------------------------------------------- Context ----
    def _on_list_right_click(self, event) -> None:
        idx = self.listbox.nearest(event.y)
        if idx >= 0:
            self.listbox.selection_clear(0, tk.END)
            self.listbox.selection_set(idx)
            # Rebuild dynamic "Add to Playlist" submenu
            self.add_to_pl_menu.delete(0, tk.END)
            for pname in self.pl_manager.names():
                self.add_to_pl_menu.add_command(
                    label=pname,
                    command=lambda p=pname: self._add_selected_to_playlist(p),
                )
            self.ctx_menu.tk_popup(event.x_root, event.y_root)

    def _add_selected_to_playlist(self, playlist_name: str) -> None:
        sel = self.listbox.curselection()
        if not sel:
            return
        tracks = self.tab_tracks.get(self.active_tab, [])
        if 0 <= sel[0] < len(tracks):
            t = tracks[sel[0]]
            added = self.pl_manager.add_track(playlist_name, t)
            self.now_sub_var.set(
                f"Added to '{playlist_name}'" if added else f"Already in '{playlist_name}'"
            )
            if self.active_tab == "favs" and self.active_playlist_name == playlist_name:
                self._sync_active_playlist_view()

    def _toggle_fav_selected(self) -> None:
        sel = self.listbox.curselection()
        if not sel:
            return
        tracks = self.tab_tracks.get(self.active_tab, [])
        if 0 <= sel[0] < len(tracks):
            t = tracks[sel[0]]
            liked = self.pl_manager.toggle_liked(t)
            self.now_sub_var.set("Added to ★ Liked Songs" if liked else "Removed from ★ Liked Songs")
            if self.active_tab == "favs":
                self._sync_active_playlist_view()

    def _copy_selected_name(self) -> None:
        sel = self.listbox.curselection()
        if not sel:
            return
        tracks = self.tab_tracks.get(self.active_tab, [])
        if 0 <= sel[0] < len(tracks):
            self.root.clipboard_clear()
            self.root.clipboard_append(tracks[sel[0]].display_name())
            self.now_sub_var.set("Title copied to clipboard")

    # ----------------------------------------------------------- Actions ----
    def _refresh_medved_channels_async(self) -> None:
        def worker():
            channels = fetch_radiomedved_channels()
            if not channels:
                return
            other = [t for t in BUILTIN_RADIO_STATIONS if t.source != "medved"]
            merged = channels + other
            self.root.after(0, lambda: self._set_radio_list(merged))

        threading.Thread(target=worker, daemon=True).start()

    def _set_radio_list(self, stations: List[Track]) -> None:
        self.tab_tracks["radio"] = stations
        if self.active_tab == "radio":
            self._render_list()

    def on_search(self) -> None:
        query = self.search_var.get().strip()
        if self.active_tab == "favs":
            self._render_list(query)
            return

        if not query:
            if self.active_tab == "radio":
                self._refresh_medved_channels_async()
            return

        self.now_sub_var.set(f"Searching: {query}...")

        def worker():
            try:
                if self.active_tab == "radio":
                    found = search_radio_browser(query)
                    if not found:
                        self.root.after(0, lambda: self.now_sub_var.set("No stations found."))
                        return
                    medved = [t for t in self.tab_tracks["radio"] if t.source == "medved"]
                    result = medved + found
                    self.root.after(
                        0,
                        lambda: self._apply_search_results(
                            "radio", result, f"Found {len(found)} stations"
                        ),
                    )
                elif self.active_tab == "soundcloud":
                    found = search_soundcloud(query)
                    is_sc_url = "soundcloud.com/" in query
                    self.root.after(
                        0,
                        lambda: self._apply_search_results(
                            "soundcloud",
                            found,
                            f"SoundCloud: {len(found)} tracks",
                            autoplay=is_sc_url,
                        ),
                    )
                elif self.active_tab == "spotify":
                    label, found = resolve_spotify_input(query)
                    is_sp_url = "open.spotify.com" in query or "spotify.link/" in query
                    self.root.after(
                        0,
                        lambda: self._apply_search_results(
                            "spotify",
                            found,
                            label or f"Found: {len(found)}",
                            autoplay=is_sp_url,
                        ),
                    )
            except Exception as exc:
                msg = str(exc)
                self.root.after(0, lambda: self.now_sub_var.set(f"Error: {msg[:80]}"))

        threading.Thread(target=worker, daemon=True).start()

    def _apply_search_results(
        self, tab: str, tracks: List[Track], status: str, autoplay: bool = False
    ) -> None:
        self.tab_tracks[tab] = tracks
        if self.active_tab == tab:
            self._render_list()
        self.now_sub_var.set(status)
        if autoplay and tracks:
            self.play_track_from_list(list(tracks), 0)

    def on_extra_action(self) -> None:
        if self.active_tab == "radio":
            url = simpledialog.askstring(
                "Add Custom Radio",
                "Paste a direct stream URL (.mp3 / .aac / .m3u8):",
                parent=self.root,
            )
            if not url or not url.strip():
                return
            name = simpledialog.askstring(
                "Station Name",
                "Enter a name for this station:",
                initialvalue="Custom Radio",
                parent=self.root,
            )
            track = Track(
                title=(name or "Custom Radio").strip(),
                artist="Custom Stream",
                source="radio",
                url=url.strip(),
                is_live=True,
                stream_url=url.strip(),
            )
            self.tab_tracks["radio"].insert(0, track)
            self.pl_manager.add_track(LIKED_NAME, track)
            self._render_list()
            self.play_track_from_list(self.tab_tracks["radio"], 0)
        elif self.active_tab in ("spotify", "soundcloud"):
            try:
                clip = self.root.clipboard_get().strip()
                if clip:
                    self.search_var.set(clip)
                    self.on_search()
            except tk.TclError:
                pass
        elif self.active_tab == "favs":
            sel = self.listbox.curselection()
            if not sel:
                return
            if self.pl_manager.remove_index(self.active_playlist_name, sel[0]):
                self._sync_active_playlist_view()

    # ------------------------------------------------- Playlist Management --
    def _rebuild_playlist_dropdown(self) -> None:
        menu = self.pl_menu["menu"]
        menu.delete(0, tk.END)
        names = self.pl_manager.names()
        if self.active_playlist_name not in names:
            self.active_playlist_name = LIKED_NAME
        self.pl_var.set(self.active_playlist_name)
        for name in names:
            count = len(self.pl_manager.get(name))
            menu.add_command(
                label=f"{name}  ({count})",
                command=lambda n=name: self._on_playlist_selected(n),
            )

    def _on_playlist_selected(self, name: str) -> None:
        self.active_playlist_name = name
        self.pl_var.set(name)
        self._sync_active_playlist_view()

    def _sync_active_playlist_view(self) -> None:
        self._rebuild_playlist_dropdown()
        self.tab_tracks["favs"] = self.pl_manager.get(self.active_playlist_name)
        is_liked = self.active_playlist_name == LIKED_NAME
        state = tk.DISABLED if is_liked else tk.NORMAL
        self.btn_pl_rename.configure(state=state)
        self.btn_pl_del.configure(state=state)
        if self.active_tab == "favs":
            self._render_list()

    def create_new_playlist(self) -> None:
        name = simpledialog.askstring(
            "New Playlist", "Enter playlist name:", parent=self.root
        )
        if not name or not name.strip():
            return
        created = self.pl_manager.create(name)
        self.active_playlist_name = created
        self._sync_active_playlist_view()
        self.now_sub_var.set(f"Created playlist '{created}'")

    def rename_active_playlist(self) -> None:
        if self.active_playlist_name == LIKED_NAME:
            return
        new_name = simpledialog.askstring(
            "Rename Playlist",
            "Enter new playlist name:",
            initialvalue=self.active_playlist_name,
            parent=self.root,
        )
        if not new_name:
            return
        renamed = self.pl_manager.rename(self.active_playlist_name, new_name)
        if renamed:
            self.active_playlist_name = renamed
            self._sync_active_playlist_view()
            self.now_sub_var.set(f"Renamed to '{renamed}'")

    def delete_active_playlist(self) -> None:
        if self.active_playlist_name == LIKED_NAME:
            return
        if not messagebox.askyesno(
            "Delete Playlist",
            f"Delete playlist '{self.active_playlist_name}'?",
            parent=self.root,
        ):
            return
        deleted = self.active_playlist_name
        self.pl_manager.delete(deleted)
        self.active_playlist_name = LIKED_NAME
        self._sync_active_playlist_view()
        self.now_sub_var.set(f"Deleted playlist '{deleted}'")

    def save_current_tab_as_playlist(self) -> None:
        tracks = self.tab_tracks.get(self.active_tab, [])
        if not tracks:
            self.now_sub_var.set("Nothing loaded to save.")
            return
        default_name = self.search_var.get().strip()
        if default_name.startswith("http"):
            default_name = "Imported Playlist"
        name = simpledialog.askstring(
            "Save as Local Playlist",
            f"Save {len(tracks)} tracks into a local playlist:",
            initialvalue=default_name or "My Playlist",
            parent=self.root,
        )
        if not name or not name.strip():
            return
        pl_name = name.strip()
        if pl_name not in self.pl_manager.playlists:
            pl_name = self.pl_manager.create(pl_name)
        added = self.pl_manager.add_tracks(pl_name, list(tracks))
        self.active_playlist_name = pl_name
        self._rebuild_playlist_dropdown()
        self.now_sub_var.set(f"Saved {added} tracks to '{pl_name}'")

    def open_import_modal(self) -> None:
        win = tk.Toplevel(self.root)
        win.title("Import Playlists & Liked Songs")
        win.geometry("520x420")
        win.resizable(False, False)
        win.configure(bg=BG_ROOT)
        win.transient(self.root)
        win.grab_set()
        icon_path = find_icon_path()
        if icon_path:
            try:
                win.iconbitmap(icon_path)
            except Exception:
                pass
        apply_win11_dark_titlebar(win)

        hdr = tk.Frame(win, bg=BG_CARD, padx=14, pady=10)
        hdr.pack(fill=tk.X)
        tk.Label(
            hdr,
            text="IMPORT PLAYLISTS & LIKED SONGS",
            bg=BG_CARD, fg=ACCENT_CYAN, font=FONT_TITLE, anchor="w",
        ).pack(fill=tk.X)
        tk.Label(
            hdr,
            text="Choose the easiest way below — no complicated setup needed.",
            bg=BG_CARD, fg=FG_DIM, font=FONT_SMALL, anchor="w",
        ).pack(fill=tk.X, pady=(2, 0))

        body = tk.Frame(win, bg=BG_ROOT, padx=14, pady=10)
        body.pack(fill=tk.BOTH, expand=True)

        # --- SECTION 1: Easiest 1-Click Liked Songs via Exportify Auto-Import ---
        tk.Label(
            body,
            text="1. EASIEST — Auto-Import Spotify Liked Songs / Playlists (Free & Premium):",
            bg=BG_ROOT, fg=ACCENT_GOLD, font=FONT_BOLD, anchor="w",
        ).pack(fill=tk.X)
        tk.Label(
            body,
            text="Click button -> Log in on Exportify -> Click 'Export'. Light 67 auto-imports the downloaded .csv!",
            bg=BG_ROOT, fg=FG_DIM, font=FONT_SMALL, anchor="w",
        ).pack(fill=tk.X, pady=(1, 6))

        exp_row = tk.Frame(body, bg=BG_ROOT)
        exp_row.pack(fill=tk.X, pady=(0, 10))

        watch_stop = threading.Event()
        win.bind("<Destroy>", lambda _e: watch_stop.set())

        def start_exportify_auto_sync() -> None:
            downloads = os.path.join(os.path.expanduser("~"), "Downloads")
            start_ts = time.time()
            webbrowser.open("https://exportify.net/")
            status_var.set("Watching Downloads for Exportify .csv... Click Export in your browser!")
            btn_exp.configure(text="WATCHING DOWNLOADS...", state=tk.DISABLED)

            def watcher():
                deadline = time.monotonic() + 180.0
                while not watch_stop.is_set() and time.monotonic() < deadline:
                    try:
                        if os.path.isdir(downloads):
                            newest = None
                            newest_mt = start_ts
                            for fn in os.listdir(downloads):
                                if not fn.lower().endswith(".csv"):
                                    continue
                                full = os.path.join(downloads, fn)
                                mt = os.path.getmtime(full)
                                if mt > newest_mt and os.path.getsize(full) > 40:
                                    newest = full
                                    newest_mt = mt
                            if newest:
                                time.sleep(0.5)
                                try:
                                    name, tracks = import_from_file(newest)
                                    if tracks:
                                        watch_stop.set()
                                        self.root.after(0, lambda n=name, t=tracks: finish_import(n, t))
                                        return
                                except Exception:
                                    pass
                    except Exception:
                        pass
                    time.sleep(1.0)
                if not watch_stop.is_set():
                    self.root.after(
                        0,
                        lambda: (
                            btn_exp.configure(text="1) AUTO-SYNC VIA EXPORTIFY", state=tk.NORMAL),
                            status_var.set("Watch timed out. You can still pick the .csv manually."),
                        ),
                    )

            threading.Thread(target=watcher, daemon=True).start()

        btn_exp = tk.Button(
            exp_row,
            text="1) AUTO-SYNC VIA EXPORTIFY",
            command=start_exportify_auto_sync,
            bg=ACCENT_SPOTIFY, fg="#06120a", relief=tk.FLAT,
            font=FONT_BOLD, padx=10, pady=5, cursor="hand2",
        )
        btn_exp.pack(side=tk.LEFT, padx=(0, 6))

        btn_file = tk.Button(
            exp_row,
            text="OR PICK .CSV / .M3U FILE",
            bg=BG_BTN, fg=ACCENT_GOLD, activebackground=BG_BTN_HOVER,
            relief=tk.FLAT, font=FONT_BOLD, padx=10, pady=5, cursor="hand2",
        )
        btn_file.pack(side=tk.LEFT)
        bind_hover(btn_file, BG_BTN, BG_BTN_HOVER)

        # --- SECTION 2: Direct URL Import (Spotify Playlist / SoundCloud Likes) ---
        tk.Frame(body, bg=BORDER_SUBTLE, height=1).pack(fill=tk.X, pady=(0, 8))
        tk.Label(
            body,
            text="2. Paste Spotify Playlist/Album OR SoundCloud Likes URL:",
            bg=BG_ROOT, fg=ACCENT_CYAN, font=FONT_BOLD, anchor="w",
        ).pack(fill=tk.X)

        url_row = tk.Frame(body, bg=BG_ROOT)
        url_row.pack(fill=tk.X, pady=(4, 4))
        url_var = tk.StringVar()
        tk.Entry(
            url_row, textvariable=url_var, bg=BG_INPUT, fg=FG_TEXT,
            insertbackground=ACCENT_CYAN, relief=tk.FLAT, font=FONT_MAIN,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=4, padx=(0, 6))

        btn_url = tk.Button(
            url_row, text="IMPORT URL",
            bg=ACCENT_CYAN, fg="#061016", relief=tk.FLAT,
            font=FONT_BOLD, padx=10, pady=4, cursor="hand2",
        )
        btn_url.pack(side=tk.LEFT)

        to_liked_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            body,
            text="Save imported tracks directly into ★ Liked Songs (uncheck to create a new playlist)",
            variable=to_liked_var,
            bg=BG_ROOT, fg=FG_DIM, selectcolor=BG_INPUT,
            activebackground=BG_ROOT, activeforeground=FG_TEXT, font=FONT_SMALL,
        ).pack(anchor="w", pady=(2, 10))

        # --- SECTION 3: Advanced Direct Spotify OAuth Sync ---
        tk.Frame(body, bg=BORDER_SUBTLE, height=1).pack(fill=tk.X, pady=(0, 8))
        sp_hdr = tk.Frame(body, bg=BG_ROOT)
        sp_hdr.pack(fill=tk.X)
        tk.Label(
            sp_hdr,
            text="3. Advanced — Direct Spotify Account Sync (All Playlists):",
            bg=BG_ROOT, fg=FG_DIM, font=FONT_BOLD, anchor="w",
        ).pack(side=tk.LEFT)

        def copy_uri() -> None:
            win.clipboard_clear()
            win.clipboard_append(SPOTIFY_REDIRECT_URI)
            status_var.set(f"Copied Redirect URI: {SPOTIFY_REDIRECT_URI}")

        def show_sp_help() -> None:
            messagebox.showinfo(
                "How to get Spotify Client ID (30 sec)",
                "1. Open developer.spotify.com/dashboard -> Create App.\n"
                f"2. Add Redirect URI:  {SPOTIFY_REDIRECT_URI}\n"
                "3. Copy 'Client ID', paste it into the box, and click SYNC.\n\n"
                "Tip: For a faster 1-click option without creating an app,\n"
                "just use Section 1 (Exportify) above!",
                parent=win,
            )

        for lbl, cmd in [("?", show_sp_help), ("COPY URI", copy_uri), ("DASHBOARD", lambda: webbrowser.open("https://developer.spotify.com/dashboard"))]:
            b = tk.Button(
                sp_hdr, text=lbl, command=cmd, bg=BG_BTN, fg=FG_DIM,
                activebackground=BG_BTN_HOVER, activeforeground=ACCENT_CYAN,
                relief=tk.FLAT, font=FONT_SMALL, padx=6, pady=1, cursor="hand2",
            )
            b.pack(side=tk.RIGHT, padx=(4, 0))
            bind_hover(b, BG_BTN, BG_BTN_HOVER)

        sp_row = tk.Frame(body, bg=BG_ROOT)
        sp_row.pack(fill=tk.X, pady=(5, 8))
        saved_cid = str(self.config.get("spotify_client_id", ""))
        cid_var = tk.StringVar(value=saved_cid)
        cid_entry = tk.Entry(
            sp_row, textvariable=cid_var, bg=BG_INPUT, fg=FG_TEXT,
            insertbackground=ACCENT_SPOTIFY, relief=tk.FLAT, font=FONT_MONO,
        )
        cid_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=4, padx=(0, 6))
        if not saved_cid:
            cid_entry.insert(0, "Paste Spotify Client ID here...")
            cid_entry.configure(fg=FG_MUTED)
            def clear_ph(_e):
                if cid_var.get() == "Paste Spotify Client ID here...":
                    cid_var.set("")
                    cid_entry.configure(fg=FG_TEXT)
            cid_entry.bind("<FocusIn>", clear_ph)

        status_var = tk.StringVar(value="Ready to import.")
        tk.Label(
            body, textvariable=status_var, bg=BG_ROOT, fg=ACCENT_CYAN,
            font=FONT_SMALL, anchor="w", wraplength=480,
        ).pack(fill=tk.X, pady=(4, 0))

        def finish_import(name: str, tracks: List[Track]) -> None:
            if not tracks:
                status_var.set("No tracks found.")
                return
            target = LIKED_NAME if to_liked_var.get() else self.pl_manager.create(name)
            added = self.pl_manager.add_tracks(target, tracks)
            self.active_playlist_name = target
            self._sync_active_playlist_view()
            self.now_sub_var.set(f"Imported {added} tracks into '{target}'")
            win.destroy()

        def do_url_import() -> None:
            u = url_var.get().strip()
            if not u:
                status_var.set("Paste a Spotify or SoundCloud link first.")
                return
            status_var.set("Importing tracks... please wait")
            btn_url.configure(state=tk.DISABLED)

            def worker():
                try:
                    name, tracks = import_from_url(u)
                    self.root.after(0, lambda: finish_import(name, tracks))
                except Exception as exc:
                    err = str(exc)
                    def fail():
                        status_var.set(f"Error: {err[:75]}")
                        btn_url.configure(state=tk.NORMAL)
                    self.root.after(0, fail)

            threading.Thread(target=worker, daemon=True).start()

        def do_file_import() -> None:
            path = filedialog.askopenfilename(
                parent=win,
                title="Select Spotify CSV (Exportify), M3U, or TXT",
                filetypes=[
                    ("Playlist Files", "*.csv *.m3u *.m3u8 *.txt"),
                    ("All Files", "*.*"),
                ],
            )
            if not path:
                return
            try:
                name, tracks = import_from_file(path)
                finish_import(name, tracks)
            except Exception as exc:
                status_var.set(f"Error: {str(exc)[:75]}")

        def do_spotify_account_sync() -> None:
            cid = cid_var.get().strip()
            if not cid or cid == "Paste Spotify Client ID here...":
                show_sp_help()
                return
            self.config["spotify_client_id"] = cid
            self._persist_config()
            btn_sp_sync.configure(state=tk.DISABLED, text="SYNCING...")
            btn_url.configure(state=tk.DISABLED)

            def on_stat(msg: str) -> None:
                self.root.after(0, lambda m=msg: status_var.set(m))

            def worker():
                try:
                    liked, pl_dict = sync_spotify_account(cid, on_status=on_stat)
                    def apply_all():
                        added_liked = self.pl_manager.add_tracks(LIKED_NAME, liked)
                        pl_count = 0
                        for pname, ptracks in pl_dict.items():
                            target = pname if pname in self.pl_manager.playlists else self.pl_manager.create(pname)
                            self.pl_manager.add_tracks(target, ptracks)
                            pl_count += 1
                        self.active_playlist_name = LIKED_NAME
                        self._sync_active_playlist_view()
                        self.now_sub_var.set(
                            f"Spotify Sync complete: +{added_liked} Liked Songs & {pl_count} playlists!"
                        )
                        win.destroy()
                    self.root.after(0, apply_all)
                except Exception as exc:
                    err = str(exc)
                    def fail():
                        status_var.set(f"Sync failed: {err[:75]}")
                        btn_sp_sync.configure(state=tk.NORMAL, text="SYNC")
                        btn_url.configure(state=tk.NORMAL)
                    self.root.after(0, fail)

            threading.Thread(target=worker, daemon=True).start()

        btn_url.configure(command=do_url_import)
        btn_file.configure(command=do_file_import)

        btn_sp_sync = tk.Button(
            sp_row, text="SYNC", command=do_spotify_account_sync,
            bg=BG_BTN, fg=ACCENT_SPOTIFY, activebackground=BG_BTN_HOVER,
            relief=tk.FLAT, font=FONT_BOLD, padx=12, pady=4, cursor="hand2",
        )
        btn_sp_sync.pack(side=tk.LEFT)
        bind_hover(btn_sp_sync, BG_BTN, BG_BTN_HOVER)

    # ---------------------------------------------------------- Playback ----
    def play_selected(self) -> None:
        sel = self.listbox.curselection()
        if not sel:
            return
        idx = sel[0]
        tracks = self.tab_tracks.get(self.active_tab, [])
        if 0 <= idx < len(tracks):
            self.play_track_from_list(list(tracks), idx)

    def _cache_stream(self, key: str, stream: str, ua: str) -> None:
        if len(self._stream_cache) >= 40:
            oldest = min(self._stream_cache, key=lambda k: self._stream_cache[k][2])
            self._stream_cache.pop(oldest, None)
        self._stream_cache[key] = (stream, ua, time.monotonic())

    def _get_cached_or_resolve(self, track: Track) -> Tuple[str, str]:
        if not track.is_live:
            cached = self._stream_cache.get(track.url)
            if cached and (time.monotonic() - cached[2]) < 600:
                return (cached[0], cached[1])
        stream, ua = resolve_playable_stream(track)
        if not track.is_live:
            self._cache_stream(track.url, stream, ua)
        return (stream, ua)

    def _preresolve_next_async(self, token: int) -> None:
        """Silently pre-resolve the next track in playlist for instant skipping."""
        if not self.current_playlist or len(self.current_playlist) < 2:
            return
        if self.shuffle_enabled:
            return
        nxt_idx = (self.current_index + 1) % len(self.current_playlist)
        nxt_track = self.current_playlist[nxt_idx]
        if nxt_track.is_live or nxt_track.url in self._stream_cache:
            return

        def worker():
            time.sleep(2.0)
            if token != self._play_token:
                return
            try:
                stream, ua = resolve_playable_stream(nxt_track)
                self._cache_stream(nxt_track.url, stream, ua)
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def play_track_from_list(self, playlist: List[Track], index: int) -> None:
        if not playlist or index < 0 or index >= len(playlist):
            return
        self.current_playlist = playlist
        self.current_index = index
        track = playlist[index]
        self.current_track = track
        self._play_token += 1
        token = self._play_token

        self._stop_medved_poll()
        self.now_title_var.set(track.display_name())
        self.now_sub_var.set("Connecting to stream...")
        self.time_var.set("● LIVE" if track.is_live else "0:00")
        self.time_label.configure(fg=ACCENT_RADIO if track.is_live else FG_DIM)
        self._set_seekbar_ratio(1.0 if track.is_live else 0.0)
        self._render_list()

        def worker():
            try:
                stream, ua = self._get_cached_or_resolve(track)
                if token != self._play_token:
                    return
                self.engine.play(stream, is_live=track.is_live, user_agent=ua)
                self.root.after(0, lambda: self._on_stream_started(track, token))
                self._preresolve_next_async(token)
            except Exception as exc:
                if token != self._play_token:
                    return
                err = str(exc)
                self.root.after(
                    0, lambda: self.now_sub_var.set(f"Playback failed: {err[:70]}")
                )

        threading.Thread(target=worker, daemon=True).start()

    def _on_stream_started(self, track: Track, token: int) -> None:
        if token != self._play_token:
            return
        src_labels = {
            "medved": "LIVE • radiomedved.ru",
            "radio": "LIVE • Internet Radio",
            "spotify": "STUDIO • Spotify / YT Music",
            "soundcloud": "AUDIO • SoundCloud",
        }
        sub = src_labels.get(track.source, "Playing")
        self.now_sub_var.set(sub)
        self.btn_play.configure(text="⏸")
        self.rpc.update_async(
            track.display_name(),
            sub,
            is_live=track.is_live,
            paused=False,
            cover_url=track.cover_url,
            duration=self.engine.duration,
        )
        # Keep RAM pinned low after each new stream initializes
        self.root.after(3000, self._trim_ram_quietly)
        if track.source == "medved" and track.channel_id:
            self._poll_medved_now_playing(track.channel_id, token)

    def _poll_medved_now_playing(self, channel_id: str, token: int) -> None:
        if token != self._play_token:
            return

        def worker():
            res = fetch_radiomedved_now_playing(channel_id)
            if token == self._play_token and res:
                info, cover = res
                self.root.after(0, lambda: self.now_sub_var.set(f"LIVE • {info}"))
                if self.current_track:
                    self.current_track.cover_url = cover
                    self.rpc.update_async(
                        info,
                        f"Radio Medved • {self.current_track.title}",
                        is_live=True,
                        paused=self.engine.paused,
                        cover_url=cover,
                    )

        if not self._window_minimized:
            threading.Thread(target=worker, daemon=True).start()
        self._medved_poll_job = self.root.after(
            18000, lambda: self._poll_medved_now_playing(channel_id, token)
        )

    def _stop_medved_poll(self) -> None:
        if self._medved_poll_job is not None:
            try:
                self.root.after_cancel(self._medved_poll_job)
            except Exception:
                pass
            self._medved_poll_job = None

    def toggle_play_pause(self) -> None:
        if not self.current_track or not self.engine.current_url:
            sel = self.listbox.curselection()
            tracks = self.tab_tracks.get(self.active_tab, [])
            if tracks:
                idx = sel[0] if sel else 0
                self.play_track_from_list(list(tracks), idx)
            return
        self.engine.toggle_pause()

    def stop_playback(self) -> None:
        self._play_token += 1
        self._stop_medved_poll()
        self.engine.stop()
        self.rpc.clear_async()
        self.btn_play.configure(text="▶")
        self.now_sub_var.set("Stopped")
        self.time_var.set("")
        self._set_seekbar_ratio(0.0)

    def play_next(self) -> None:
        if not self.current_playlist:
            return
        if self.shuffle_enabled and len(self.current_playlist) > 1:
            choices = [i for i in range(len(self.current_playlist)) if i != self.current_index]
            nxt = random.choice(choices)
        else:
            nxt = (self.current_index + 1) % len(self.current_playlist)
        self.play_track_from_list(self.current_playlist, nxt)

    def play_prev(self) -> None:
        if not self.current_playlist:
            return
        prv = (self.current_index - 1) % len(self.current_playlist)
        self.play_track_from_list(self.current_playlist, prv)

    def toggle_shuffle(self) -> None:
        self.shuffle_enabled = not self.shuffle_enabled
        self.btn_shuffle.configure(fg=ACCENT_CYAN if self.shuffle_enabled else FG_MUTED)
        self._persist_config()

    def toggle_repeat(self) -> None:
        self.repeat_mode = "one" if self.repeat_mode == "all" else "all"
        self.btn_repeat.configure(
            text="🔂" if self.repeat_mode == "one" else "🔁",
            fg=ACCENT_CYAN if self.repeat_mode == "one" else FG_MUTED,
        )
        self._persist_config()

    def cycle_eq(self) -> None:
        order = ["FLAT", "BASS", "GAMING", "NIGHT"]
        nxt = order[(order.index(self.eq_mode) + 1) % len(order)] if self.eq_mode in order else "FLAT"
        self.eq_mode = nxt
        self.engine.set_eq(nxt)
        self.btn_eq.configure(
            text=f"EQ: {nxt}",
            fg=ACCENT_PURPLE if nxt != "FLAT" else FG_DIM,
        )
        eq_desc = {
            "FLAT": "EQ: FLAT (clean studio sound)",
            "BASS": "EQ: BASS (+5 dB bass boost)",
            "GAMING": "EQ: GAMING (clear in-game footsteps + light music)",
            "NIGHT": "EQ: NIGHT (gentle dynamic compression)",
        }
        self.now_sub_var.set(eq_desc[nxt])
        self._persist_config()

    def cycle_sleep_timer(self) -> None:
        if self._sleep_job is not None:
            try:
                self.root.after_cancel(self._sleep_job)
            except Exception:
                pass
            self._sleep_job = None
        cycle = {0: 15, 15: 30, 30: 60, 60: 0}
        self.sleep_minutes = cycle.get(self.sleep_minutes, 0)
        if self.sleep_minutes > 0:
            self.btn_sleep.configure(text=f"⏱ {self.sleep_minutes}m", fg=ACCENT_GOLD)
            self._sleep_job = self.root.after(
                self.sleep_minutes * 60 * 1000, self._on_sleep_timer_fire
            )
            self.now_sub_var.set(f"Sleep timer: stops in {self.sleep_minutes} min")
        else:
            self.btn_sleep.configure(text="⏱ OFF", fg=FG_DIM)
            self.now_sub_var.set("Sleep timer disabled")

    def _on_sleep_timer_fire(self) -> None:
        self._sleep_job = None
        self.sleep_minutes = 0
        self.btn_sleep.configure(text="⏱ OFF", fg=FG_DIM)
        self.stop_playback()
        self.now_sub_var.set("Stopped by sleep timer")

    # ---------------------------------------------------- Seek & Progress ---
    def _set_seekbar_ratio(self, ratio: float) -> None:
        w = max(1, self.seek_canvas.winfo_width())
        fill_w = int(w * max(0.0, min(1.0, ratio)))
        color = ACCENT_RADIO if (self.current_track and self.current_track.is_live) else ACCENT_CYAN
        self.seek_canvas.coords(self.seek_fill, 0, 0, fill_w, 5)
        self.seek_canvas.itemconfig(self.seek_fill, fill=color)

    def _on_seek_click(self, event) -> None:
        if not self.current_track or self.current_track.is_live or self.engine.duration <= 0:
            return
        w = max(1, self.seek_canvas.winfo_width())
        ratio = max(0.0, min(1.0, event.x / w))
        target_sec = ratio * self.engine.duration
        self.engine.seek_absolute(target_sec)
        self._set_seekbar_ratio(ratio)
        self.time_var.set(f"{fmt_time(target_sec)} / {fmt_time(self.engine.duration)}")

    def _schedule_progress_update(self) -> None:
        if (
            not self._window_minimized
            and self.engine.playing
            and not self.engine.paused
            and not self.engine.is_live
            and self.engine.duration > 0
        ):
            pos = self.engine.get_position()
            dur = self.engine.duration
            self._set_seekbar_ratio(pos / dur)
            self.time_var.set(f"{fmt_time(pos)} / {fmt_time(dur)}")
        self._progress_job = self.root.after(1000, self._schedule_progress_update)

    # -------------------------------------------------- RAM & Sleep Mode ----
    def _on_minimize(self, event) -> None:
        if event.widget is self.root and self.root.state() == "iconic":
            self._window_minimized = True
            self.engine.trim_all_ram()

    def _on_restore(self, event) -> None:
        if event.widget is self.root and self.root.state() == "normal":
            self._window_minimized = False
            self._update_ram_badge()

    def _trim_ram_quietly(self) -> None:
        self.engine.trim_all_ram()
        self._update_ram_badge()

    def _trim_ram_manual(self) -> None:
        self.engine.trim_all_ram()
        self._update_ram_badge()
        self.now_sub_var.set("RAM trimmed (UI + mpv Working Set)")

    def _schedule_ram_update(self) -> None:
        if not self._window_minimized:
            self._update_ram_badge()
        self._ram_job = self.root.after(10000, self._schedule_ram_update)

    def _update_ram_badge(self) -> None:
        mb = self.engine.get_total_ram_mb()
        if mb > 0:
            self.ram_var.set(f"  •  {mb:.0f} MB  |  0% GPU")

    def _prompt_discord_client_id(self) -> None:
        cur = str(self.config.get("discord_client_id", ""))
        new_id = simpledialog.askstring(
            "Custom Discord App ID",
            "Paste Application ID from discord.com/developers/applications\n"
            "(leave blank to use default):",
            initialvalue=cur,
            parent=self.root,
        )
        if new_id is None:
            return
        new_id = new_id.strip()
        self.config["discord_client_id"] = new_id
        self._persist_config()

        def worker():
            ok = self.rpc.set_client_id(new_id)
            if ok and self.current_track and self.engine.playing:
                self.rpc.update_async(
                    self.current_track.display_name(),
                    self.now_sub_var.get(),
                    is_live=self.current_track.is_live,
                    paused=self.engine.paused,
                    cover_url=self.current_track.cover_url,
                    duration=self.engine.duration,
                )
            self.root.after(
                0,
                lambda: self.now_sub_var.set(
                    "Discord App ID updated!" if new_id else "Reset to default App ID"
                ),
            )

        threading.Thread(target=worker, daemon=True).start()

    def toggle_discord_rpc(self) -> None:
        self.rpc_enabled = not self.rpc_enabled
        self.btn_rpc.configure(
            text="RPC: ON" if self.rpc_enabled else "RPC: OFF",
            fg=ACCENT_DISCORD if self.rpc_enabled else FG_MUTED,
        )
        self._persist_config()

        def worker():
            if not self.rpc_enabled:
                self.rpc.set_enabled(False)
                self.root.after(0, lambda: self.now_sub_var.set("Discord RPC disabled (0% overhead)"))
            else:
                ok = self.rpc.set_enabled(True)
                if ok:
                    self.root.after(0, lambda: self.now_sub_var.set("Discord RPC connected"))
                    if self.current_track and self.engine.playing:
                        self.rpc.update_async(
                            self.current_track.display_name(),
                            self.now_sub_var.get(),
                            is_live=self.current_track.is_live,
                            paused=self.engine.paused,
                        )
                    else:
                        self.rpc.update_async(
                            "Radio APP Light 67",
                            "Zero-FPS • Picking a track...",
                            is_live=False,
                            paused=False,
                        )
                else:
                    self.root.after(0, lambda: self.now_sub_var.set("Discord RPC enabled (waiting for Discord)"))

        threading.Thread(target=worker, daemon=True).start()

    def _persist_config(self) -> None:
        self.config["volume"] = int(self.vol_var.get())
        self.config["shuffle"] = self.shuffle_enabled
        self.config["repeat"] = self.repeat_mode
        self.config["eq"] = self.eq_mode
        self.config["discord_rpc"] = self.rpc_enabled
        save_config(self.config)

    def toggle_favorite_current(self) -> None:
        if not self.current_track:
            return
        liked = self.pl_manager.toggle_liked(self.current_track)
        self.now_sub_var.set("Added to ★ Liked Songs" if liked else "Removed from ★ Liked Songs")
        if self.active_tab == "favs":
            self._sync_active_playlist_view()

    def _on_volume_slide(self, value: str) -> None:
        vol = int(float(value))
        self.vol_label.configure(text=f"{vol}%")
        self.engine.set_volume(vol)

    def change_volume(self, delta: int) -> None:
        new_vol = max(0, min(120, self.vol_var.get() + delta))
        self.vol_var.set(new_vol)
        self.vol_label.configure(text=f"{new_vol}%")
        self.engine.set_volume(new_vol)

    def toggle_mute(self) -> None:
        self.engine.toggle_mute()

    # ------------------------------------------------------ Engine Events ---
    def _on_engine_track_end(self) -> None:
        if self.repeat_mode == "one" and self.current_playlist and self.current_index >= 0:
            self.root.after(
                0, lambda: self.play_track_from_list(self.current_playlist, self.current_index)
            )
        else:
            self.root.after(0, self.play_next)

    def _on_engine_metadata(self, title: str) -> None:
        if self.current_track and self.current_track.source == "radio":
            self.root.after(0, lambda: self.now_sub_var.set(f"LIVE • {title}"))

    def _on_engine_state(self, state: dict) -> None:
        def update():
            paused = state.get("paused", False)
            playing = state.get("playing", False)
            muted = state.get("muted", False)
            self.btn_play.configure(text="▶" if (paused or not playing) else "⏸")
            self.btn_mute.configure(text="🔇" if muted else "🔊")

        self.root.after(0, update)

    # ------------------------------------------------------- Game Bar Mode --
    def toggle_compact_mode(self) -> None:
        self.compact_mode = not self.compact_mode
        if self.compact_mode:
            self.normal_geometry = self.root.geometry()
            self.body_frame.pack_forget()
            self.root.minsize(520, 142)
            self.root.geometry("560x146")
            self.root.attributes("-topmost", True)
            self.root.attributes("-alpha", 0.90)
            self.btn_compact.configure(text="EXPAND")
            self._trim_ram_quietly()
        else:
            self.root.attributes("-topmost", False)
            self.root.attributes("-alpha", 1.0)
            self.root.minsize(600, 440)
            self.body_frame.pack(fill=tk.BOTH, expand=True, padx=12, pady=(10, 6))
            self.root.geometry(self.normal_geometry)
            self.btn_compact.configure(text="GAME BAR")

    # -------------------------------------------------------- Auto-Updater --
    def _check_updates_async(self) -> None:
        def worker():
            info = check_for_update()
            if info:
                self.root.after(0, lambda: self._show_update_modal(info))

        threading.Thread(target=worker, daemon=True).start()

    def _show_update_modal(self, info: UpdateInfo) -> None:
        win = tk.Toplevel(self.root)
        win.title(f"Update Available — v{info.latest_version}")
        win.geometry("460x360")
        win.resizable(False, False)
        win.configure(bg=BG_ROOT)
        win.transient(self.root)
        win.grab_set()

        icon_path = find_icon_path()
        if icon_path:
            try:
                win.iconbitmap(icon_path)
            except Exception:
                pass
        apply_win11_dark_titlebar(win)

        # Header
        hdr = tk.Frame(
            win, bg=BG_CARD, padx=14, pady=10,
            highlightbackground=BORDER_SUBTLE, highlightthickness=1,
        )
        hdr.pack(fill=tk.X)

        tk.Label(
            hdr,
            text=f"⚡ UPDATE AVAILABLE  •  v{info.current_version} → v{info.latest_version}",
            bg=BG_CARD,
            fg=ACCENT_CYAN,
            font=FONT_TITLE,
            anchor="w",
        ).pack(fill=tk.X)

        tk.Label(
            hdr,
            text=info.title,
            bg=BG_CARD,
            fg=FG_DIM,
            font=FONT_SMALL,
            anchor="w",
        ).pack(fill=tk.X, pady=(2, 0))

        # Changelog body
        body = tk.Frame(win, bg=BG_ROOT, padx=14, pady=10)
        body.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            body,
            text="CHANGELOG",
            bg=BG_ROOT,
            fg=FG_DIM,
            font=FONT_BOLD,
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 4))

        text_wrap = tk.Frame(
            body, bg=BG_LIST,
            highlightbackground=BORDER_SUBTLE, highlightthickness=1,
        )
        text_wrap.pack(fill=tk.BOTH, expand=True)

        sb = tk.Scrollbar(text_wrap, bg=BG_CARD, troughcolor=BG_ROOT, relief=tk.FLAT)
        sb.pack(side=tk.RIGHT, fill=tk.Y)

        txt = tk.Text(
            text_wrap,
            bg=BG_LIST,
            fg=FG_TEXT,
            relief=tk.FLAT,
            highlightthickness=0,
            font=FONT_MAIN,
            wrap=tk.WORD,
            padx=8,
            pady=6,
            yscrollcommand=sb.set,
        )
        txt.insert("1.0", info.changelog)
        txt.configure(state=tk.DISABLED)
        txt.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.config(command=txt.yview)

        # Progress bar + status
        status_var = tk.StringVar(
            value="Click UPDATE NOW to automatically install and restart."
        )
        tk.Label(
            body,
            textvariable=status_var,
            bg=BG_ROOT,
            fg=ACCENT_CYAN,
            font=FONT_SMALL,
            anchor="w",
        ).pack(fill=tk.X, pady=(8, 4))

        prog_canvas = tk.Canvas(body, height=6, bg=BG_INPUT, highlightthickness=0)
        prog_canvas.pack(fill=tk.X)
        prog_fill = prog_canvas.create_rectangle(0, 0, 0, 6, fill=ACCENT_CYAN, width=0)

        # Footer Buttons
        btns = tk.Frame(win, bg=BG_CARD, padx=14, pady=10)
        btns.pack(fill=tk.X, side=tk.BOTTOM)

        btn_later = tk.Button(
            btns,
            text="LATER",
            command=win.destroy,
            bg=BG_BTN,
            fg=FG_DIM,
            activebackground=BG_BTN_HOVER,
            activeforeground=FG_TEXT,
            relief=tk.FLAT,
            font=FONT_BOLD,
            padx=14,
            pady=5,
            cursor="hand2",
        )
        btn_later.pack(side=tk.RIGHT)
        bind_hover(btn_later, BG_BTN, BG_BTN_HOVER)

        def start_update() -> None:
            btn_update.configure(state=tk.DISABLED, text="UPDATING...")
            btn_later.configure(state=tk.DISABLED)

            def on_prog(done: int, total: int) -> None:
                def ui():
                    w = max(1, prog_canvas.winfo_width())
                    if total > 0:
                        ratio = min(1.0, done / total)
                        prog_canvas.coords(prog_fill, 0, 0, int(w * ratio), 6)
                        status_var.set(
                            f"Downloading... {ratio * 100:.0f}% "
                            f"({done / (1024 * 1024):.1f} / {total / (1024 * 1024):.1f} MB)"
                        )
                    else:
                        status_var.set(f"Downloading... {done / (1024 * 1024):.1f} MB")
                self.root.after(0, ui)

            def worker():
                try:
                    if getattr(sys, "frozen", False):
                        staged = download_new_exe(info, on_progress=on_prog)
                        self.root.after(0, lambda: status_var.set("Installing & restarting..."))
                        launch_self_replace_and_restart(staged)
                        self.root.after(200, self.on_close)
                    else:
                        self.root.after(0, lambda: status_var.set("Pulling latest version via git..."))
                        ok, msg = update_source_repo_and_restart()
                        if ok:
                            self.root.after(0, lambda: status_var.set(msg))
                            self.root.after(250, self.on_close)
                        else:
                            raise RuntimeError(msg)
                except Exception as exc:
                    err = str(exc)
                    def on_fail():
                        status_var.set(f"Update failed: {err[:70]}")
                        btn_update.configure(state=tk.NORMAL, text="RETRY")
                        btn_later.configure(state=tk.NORMAL)
                    self.root.after(0, on_fail)

            threading.Thread(target=worker, daemon=True).start()

        btn_update = tk.Button(
            btns,
            text="UPDATE NOW",
            command=start_update,
            bg=ACCENT_CYAN,
            fg="#061016",
            activebackground="#5cf0ff",
            relief=tk.FLAT,
            font=FONT_BOLD,
            padx=16,
            pady=5,
            cursor="hand2",
        )
        btn_update.pack(side=tk.RIGHT, padx=(0, 8))

    def on_close(self) -> None:
        self._stop_medved_poll()
        self._persist_config()
        for job in (self._sleep_job, self._ram_job, self._progress_job):
            if job is not None:
                try:
                    self.root.after_cancel(job)
                except Exception:
                    pass
        try:
            self.rpc.disconnect()
        except Exception:
            pass
        try:
            self.hotkeys.stop()
        except Exception:
            pass
        self.engine.shutdown()
        self.root.destroy()


def main() -> None:
    tune_python_gc()
    set_below_normal_priority()
    enable_win11_efficiency_mode()
    root = tk.Tk()
    Light67App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
